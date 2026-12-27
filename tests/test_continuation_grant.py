"""One-shot administrator grant, with synthetic data and no external database."""
from hashlib import sha256
import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import event
from sqlalchemy.dialects.postgresql import psycopg
from sqlmodel import Session, create_engine, select

from app.database import BuyRun, Purchase
from app.services import buy_run, continuation_budget, continuation_store
from app.services.continuation_grant import open_continuation
from app.services import continuation_grant as grant
from app.trading_models import TradeEvent

pytestmark = pytest.mark.usefixtures("reviewed_terms")


OWNER = "fixture-owner"
CONTRACT = dict(owner=sha256(OWNER.encode()).hexdigest(), run_id="ab" * 16,
                budget_minor=21_000, legacy_count=50, legacy_max_id=56, legacy_cost_minor=13_500)
INITIAL = dict(count=0, spent_minor=0, remaining_minor=21_000, completed=False)
RUN, PURCHASE, EVENT = BuyRun.__table__, Purchase.__table__, TradeEvent.__table__


@pytest.fixture
def ledger(monkeypatch):
    monkeypatch.setattr(buy_run, "get_state", lambda: SimpleNamespace(stop_revision=lambda: 0))
    # Synthetic earlier records, an ID gap and a later batch.
    earlier = [300] * 40
    reviewed = [150] * 10
    purchases, originals = [], []
    for pk, cost in zip([*range(1, 41), *range(47, 57)], earlier + reviewed, strict=True):
        oid = f"order-{pk}"
        purchases.append(dict(id=pk, at=pk, name="Challengers", goods_id=7, account_id=OWNER,
                              price=cost / 100, buff_order_id=oid, buff_sell_order_id=f"sell-{pk}",
                              archived_at=200 if pk in (1, 47) else None,
                              sale_price=1.0 if pk == 48 else None, sold_at=210 if pk == 48 else None))
        if pk >= 47:
            originals.append(dict(id=f"event-{pk}", purchase_id=pk, kind="purchased", message="",
                                  occurred_at=pk, recorded_at=pk + .1, dedupe_key=f"purchase:{pk}",
                                  details=json.dumps(dict(order_id=oid, name="Challengers", cost_minor=cost))))
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as seed:
            for table in (RUN, PURCHASE, EVENT):
                table.create(seed)
            seed.execute(PURCHASE.insert(), purchases)
            seed.execute(EVENT.insert(), originals)
        with Session(engine) as session:
            yield session
    finally:
        engine.dispose()


def arguments(session, **overrides):
    return dict(owner=OWNER, contract=CONTRACT.copy(), verify=lambda: True, since=45.5,
                history_revision=buy_run._read_state(session, None)["history_revision"]) | overrides


def history(conn):
    return [conn.execute(table.select().order_by(table.c.id)).all() for table in (PURCHASE, EVENT)]


def reject(session, kwargs):
    with pytest.raises(ValueError) as exc:
        open_continuation(session, **kwargs)
    assert all(value not in str(exc.value) for value in (OWNER, CONTRACT["run_id"], CONTRACT["owner"]))
    assert session.exec(select(BuyRun)).all() == []


def test_only_insert_one_verified_grant_leave_commit_to_caller(ledger, monkeypatch):
    conn = ledger.connection()
    tx = conn.get_transaction()
    old = history(conn)
    calls, statements, result = [], [], []
    original = continuation_store.status

    def verify():
        calls.append(("verify", ledger.exec(select(BuyRun.id)).all()))
        return True

    def checked(connection, owner, contract):
        assert connection is conn and owner == OWNER and contract == CONTRACT
        calls.append(("status", ledger.exec(select(BuyRun.id)).all()))
        result.append(original(connection, owner, contract))
        return result[-1]

    monkeypatch.setattr(continuation_store, "status", checked)
    kw = arguments(ledger, verify=verify)
    event.listen(conn, "before_cursor_execute", lambda c, cur, sql, *args: statements.append(sql.upper()))
    begin = time.time()
    opened = open_continuation(ledger, **kw)
    assert opened == INITIAL and opened is result[0]
    assert calls == [("verify", []), ("status", [1]), ("verify", [1])]
    assert conn.get_transaction() is tx and tx.is_active and not conn.in_nested_transaction()
    assert conn.connection.driver_connection.in_transaction
    row = ledger.exec(select(BuyRun)).one()
    assert begin <= row.started_at <= time.time()
    assert row.model_dump() == dict(id=1, run_id=CONTRACT["run_id"], account_id=OWNER,
                                    started_at=row.started_at, spent_minor=0, budget_minor=21_000,
                                    count=0, completed=False)
    writes = [s for s in statements if s.startswith(("INSERT", "UPDATE", "DELETE", "REPLACE"))]
    assert len(writes) == 1 and writes[0].startswith("INSERT INTO BUYRUN ")
    assert history(conn) == old
    ledger.rollback()
    assert ledger.exec(select(BuyRun)).all() == [] and history(ledger.connection()) == old


def test_replay_neither_reuses_nor_replaces_uncommitted_grant(ledger):
    kw = arguments(ledger)
    open_continuation(ledger, **kw)
    original = ledger.connection().execute(RUN.select()).one()
    for run_id in (CONTRACT["run_id"], "f" * 32):
        with pytest.raises(ValueError):
            open_continuation(ledger, **{**kw, "contract": dict(CONTRACT, run_id=run_id)})
        assert ledger.connection().execute(RUN.select()).one() == original


def test_original_review_is_checked_under_lock_on_the_callers_session(ledger, monkeypatch):
    kw = arguments(ledger)
    calls = []
    lock, compare = grant._lock_ledger, continuation_budget.continuation_budget

    def locked(conn):
        assert conn is ledger.connection()
        lock(conn)
        calls.append("locked")

    def reviewed(session, **params):
        assert session is ledger and calls == ["locked"]
        assert params == dict(owner=OWNER, history_revision=kw["history_revision"], since=45.5,
                              budget_minor=22_500, spent_minor=1_500, count=10)
        calls.append("reviewed")
        return compare(session, **params)

    monkeypatch.setattr(grant, "_lock_ledger", locked)
    monkeypatch.setattr(continuation_budget, "continuation_budget", reviewed)
    assert open_continuation(ledger, **kw) == INITIAL and calls == ["locked", "reviewed"]


@pytest.mark.parametrize("existing", [
    dict(id=1), dict(id=2), dict(id=1, run_id=CONTRACT["run_id"], completed=True),
    dict(id=1, run_id="a" * 32, spent_minor=1500, count=10, budget_minor=22_500),
])
def test_even_partial_completed_or_wrong_pk_is_not_a_first_grant(ledger, existing):
    kw = arguments(ledger)
    conn = ledger.connection()
    conn.execute(RUN.insert(), existing)
    before = conn.execute(RUN.select()).all()
    with pytest.raises(ValueError):
        open_continuation(ledger, **kw)
    assert conn.execute(RUN.select()).all() == before


@pytest.mark.parametrize("bad", [
    dict(budget_minor=50_000), dict(budget_minor=22_500), dict(budget_minor=20_999),
    dict(budget_minor=21_000.0), dict(legacy_count=50.0), dict(legacy_max_id=56.0),
    dict(legacy_cost_minor=13_500.0), dict(legacy_count=49), dict(legacy_max_id=57),
    dict(legacy_cost_minor=13_499), dict(owner=OWNER), dict(owner="b" * 64),
    dict(run_id=""), dict(run_id="g" * 32), dict(run_id="a" * 31), dict(run_id=None),
    dict(new_round=False), dict(confirmed_budget_minor=50_000),
])
def test_six_exact_pins_not_coerced_or_replaced_by_saved_settings(ledger, bad):
    reject(ledger, arguments(ledger, contract={**CONTRACT, **bad}))


@pytest.mark.parametrize("field", CONTRACT)
def test_missing_pin(ledger, field):
    kw = arguments(ledger)
    del kw["contract"][field]
    reject(ledger, kw)


@pytest.mark.parametrize("bad", [
    dict(owner="other"), dict(owner=None), dict(contract=None), dict(verify=None),
    dict(since=True), dict(since=47.1), dict(since=39), dict(since=float("nan")),
    dict(history_revision=""), dict(history_revision="c" * 64),
])
def test_independent_snapshot_and_owner_required(ledger, bad):
    reject(ledger, arguments(ledger, **bad))


@pytest.mark.parametrize("statements", [
    ("UPDATE purchase SET price=2.99 WHERE id=1",),
    ("DELETE FROM purchase WHERE id=2", "UPDATE purchase SET price=6.00 WHERE id=1"),
    ("UPDATE purchase SET id=57 WHERE id=56",
     "UPDATE tradeevent SET purchase_id=57,dedupe_key='purchase:57' WHERE purchase_id=56"),
    ("UPDATE tradeevent SET source='legacy' WHERE purchase_id=47",),
    ("DELETE FROM tradeevent WHERE purchase_id=55",),
    ("UPDATE purchase SET account_id='other' WHERE id=1",),
    ("UPDATE purchase SET run_id='old' WHERE id=1",),
    ("UPDATE purchase SET price=1.51 WHERE id=48",),
])
def test_wrong_history_rejected_before_insert_even_with_a_fresh_revision(ledger, statements):
    conn = ledger.connection()
    for statement in statements:
        conn.exec_driver_sql(statement)
    old = history(conn)
    queries = []
    event.listen(conn, "before_cursor_execute", lambda c, cur, sql, *args: queries.append(sql.upper()))
    reject(ledger, arguments(ledger))
    assert not any(s.startswith("INSERT") for s in queries)
    assert history(conn) == old


def test_stale_history_revision_with_unchanged_amounts(ledger):
    kw = arguments(ledger)
    ledger.connection().exec_driver_sql("UPDATE purchase SET assetid='changed' WHERE id=1")
    reject(ledger, kw)


@pytest.mark.parametrize("stage", ["before", "after"])
@pytest.mark.parametrize("answer", [False, None, 1, "yes"])
def test_both_checks_require_literal_true_and_failure_leaves_no_grant(ledger, stage, answer):
    check = Mock(side_effect=[answer] if stage == "before" else [True, answer])
    kw = arguments(ledger, verify=check)
    conn = ledger.connection()
    tx = conn.get_transaction()
    # An earlier caller write must not be rolled back by this function.
    conn.exec_driver_sql("UPDATE purchase SET market_price=9 WHERE id=1")
    reject(ledger, kw)
    assert check.call_count == (1 if stage == "before" else 2)
    assert conn.get_transaction() is tx and tx.is_active
    assert conn.exec_driver_sql("SELECT market_price FROM purchase WHERE id=1").scalar_one() == 9


def test_exception_in_postcheck_does_not_leave_a_committable_grant(ledger):
    verify = Mock(side_effect=[True, RuntimeError("revoked")])
    with pytest.raises((RuntimeError, ValueError)):
        open_continuation(ledger, **arguments(ledger, verify=verify))
    assert verify.call_count == 2 and ledger.exec(select(BuyRun)).all() == []


@pytest.mark.parametrize("change", [dict(completed=True), dict(completed=0), dict(count=False),
                                    dict(spent_minor=1), dict(remaining_minor=50_000)])
def test_reject_noninitial_status_and_undo_only_the_insert(ledger, monkeypatch, change):
    monkeypatch.setattr(continuation_store, "status", lambda *a: {**INITIAL, **change})
    reject(ledger, arguments(ledger))


def test_contract_drift_during_final_check_is_not_authorization(ledger):
    kw = arguments(ledger)

    def verify():
        if ledger.exec(select(BuyRun.id)).first():
            kw["contract"]["run_id"] = "d" * 32
        return True

    reject(ledger, dict(kw, verify=verify))


def test_stop_while_writing_invalidates_the_review(ledger, monkeypatch):
    kw = arguments(ledger)
    stopped = SimpleNamespace(stop_revision=lambda: 1)

    @event.listens_for(ledger.connection(), "after_cursor_execute")
    def stop(conn, cur, statement, *args):
        if statement.upper().startswith("INSERT INTO BUYRUN"):
            monkeypatch.setattr(buy_run, "get_state", lambda: stopped)

    reject(ledger, kw)


@pytest.mark.parametrize("operation", ["new", "deleted", "dirty"])
def test_no_autoflush_of_caller_changes(ledger, operation):
    kw = arguments(ledger)
    row = ledger.get(Purchase, 1)
    if operation == "new":
        ledger.add(BuyRun(id=1))
    elif operation == "deleted":
        ledger.delete(row)
    else:
        row.price = 4.44
    queries = []
    event.listen(ledger.connection(), "before_cursor_execute", lambda c, cur, sql, *args: queries.append(sql))
    with pytest.raises(ValueError):
        open_continuation(ledger, **kw)
    assert getattr(ledger, operation) and not queries


def test_reject_a_shadow_copy_of_the_ledger(ledger):
    kw = arguments(ledger)
    ledger.connection().exec_driver_sql("CREATE TEMP VIEW purchase AS SELECT * FROM main.purchase")
    reject(ledger, kw)


def test_postgresql_lock_excludes_all_three_writers_without_server():
    # Exercise the PG lock path with a driver double, never a live connection.
    pg = Mock(dialect=psycopg.dialect())
    pg.connection.driver_connection.autocommit = False
    pg.exec_driver_sql.return_value.scalar_one.return_value = True
    grant._lock_ledger(pg)
    statements = [call.args[0].lower() for call in pg.exec_driver_sql.call_args_list]
    lock = statements[0]
    assert lock.startswith("lock table ") and "share row exclusive mode" in lock and "nowait" in lock
    assert all("public." + table in lock for table in ("buyrun", "purchase", "tradeevent"))
    pg.connection.driver_connection.autocommit = True
    with pytest.raises(ValueError):
        grant._lock_ledger(pg)
    pg.connection.driver_connection.autocommit = False
    pg.exec_driver_sql.return_value.scalar_one.return_value = False
    with pytest.raises(ValueError):
        grant._lock_ledger(pg)
