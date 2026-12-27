"""Synthetic, in-memory ledgers only. A budget comparison never opens a run."""
import json
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import event
from sqlmodel import Session, create_engine, select

from app.database import BuyRun, Purchase
from app.services import buy_run
from app.services.continuation_budget import continuation_budget
from app.trading_models import TradeEvent


@pytest.fixture
def ledger(monkeypatch):
    engine = create_engine("sqlite://")
    for model in (BuyRun, Purchase, TradeEvent):
        model.__table__.create(engine)
    monkeypatch.setattr(buy_run, "get_state", lambda: SimpleNamespace(stop_revision=lambda: 0))
    monkeypatch.setattr(time, "time", lambda: 1_800_000_000.0)
    with Session(engine) as session:
        yield session
    engine.dispose()


def purchase(session, pid, at, cost, owner="buyer", **fields):
    oid = f"order-{pid}"
    session.add(Purchase(id=pid, account_id=owner, at=at, price=cost / 100, goods_id=7,
                         name="Challengers", buff_order_id=oid, buff_sell_order_id=f"sell-{pid}",
                         **fields))
    session.add(TradeEvent(id=f"event-{pid}", purchase_id=pid, kind="purchased", message="",
                           occurred_at=at, recorded_at=at + 0.1, dedupe_key=f"purchase:{pid}",
                           details=json.dumps({"name": "Challengers", "order_id": oid, "cost_minor": cost})))


def revision(session):
    return buy_run._read_state(session, None)["history_revision"]


@pytest.fixture
def history(ledger):
    purchase(ledger, 1, 99, 350)
    purchase(ledger, 2, 100.5, 109, archived_at=104, archive_reason="order_closed")
    purchase(ledger, 3, 101, 1, sold_at=106, sale_price=8.0)
    ledger.add(TradeEvent(purchase_id=3, kind="sold", message="", occurred_at=106))
    ledger.flush()
    # Pre-policy imports do not all have application originals. Never count them.
    ledger.connection().exec_driver_sql("UPDATE tradeevent SET source='legacy' WHERE purchase_id=1")
    return dict(owner="buyer", since=100.5, budget_minor=501, spent_minor=110,
                count=2, history_revision=revision(ledger))


def test_reviewed_example_counts_archived_and_pending_at_full_cost(ledger):
    since = 1700000000.5
    # Synthetic distributions with the reviewed aggregates, not order data.
    prior = [300] * 40
    for pid, cost in enumerate(prior, 1):
        purchase(ledger, pid, since - 200 + pid, cost, owner="example",
                 archived_at=since - 1 if pid == 1 else None)
    for i, cost in enumerate([150] * 10, 1):
        purchase(ledger, len(prior) + i, since + i, cost, owner="example", pending_receipt=i == 2,
                 archived_at=since + 50 if i == 1 else None)
    ledger.flush()
    ledger.connection().exec_driver_sql("UPDATE tradeevent SET source='legacy' WHERE purchase_id<=20")
    assert buy_run._read_state(ledger, None)["history_total_minor"] == 13500
    assert continuation_budget(ledger, owner="example", since=since, budget_minor=22500,
                               spent_minor=1500, count=10, history_revision=revision(ledger)) == 21000


def test_only_selects_does_not_authorize_or_change_the_transaction(ledger, history):
    conn = ledger.connection()
    tx = conn.get_transaction()
    queries = []
    event.listen(conn, "before_cursor_execute", lambda c, cur, sql, *args: queries.append(sql))
    result = continuation_budget(ledger, **history)
    assert type(result) is int and result == 391
    assert queries and all(sql.lstrip().upper().startswith("SELECT ") for sql in queries)
    assert conn.get_transaction() is tx
    assert not (ledger.new or ledger.dirty or ledger.deleted)
    assert ledger.exec(select(BuyRun)).all() == []
    current = buy_run._read_state(ledger, None)
    assert current["requires_authorization"] and current["history_revision"] == history["history_revision"]
    with pytest.raises(ValueError):
        buy_run.check_run_authorization(current, account_id="buyer", budget=result / 100,
                                        expected_run_id="", new_round=False,
                                        confirmed_budget_minor=None, expected_history_revision="")


@pytest.mark.parametrize("change", [
    {"owner": ""}, {"owner": " buyer"}, {"owner": "other"}, {"owner": None},
    {"since": 0}, {"since": True}, {"since": float("nan")}, {"since": float("inf")},
    {"since": 100.50001}, {"since": 99}, {"since": "100.5"},
    {"budget_minor": 110}, {"budget_minor": 109}, {"budget_minor": 501.0},
    {"budget_minor": 2**53}, {"budget_minor": True}, {"spent_minor": 110.0},
    {"spent_minor": 1}, {"spent_minor": 0}, {"count": 2.0}, {"count": 1},
    {"history_revision": ""}, {"history_revision": "stale"}, {"history_revision": None},
    {"since": 110, "count": 0, "spent_minor": 0},
])
def test_invalid_or_mismatched_inputs_are_not_a_new_allowance(ledger, history, change):
    with pytest.raises(ValueError):
        continuation_budget(ledger, **{**history, **change})


@pytest.mark.parametrize("sql", [
    "UPDATE purchase SET account_id='' WHERE id=2",
    "UPDATE purchase SET account_id='other' WHERE id=1",
    "UPDATE purchase SET account_id='other' WHERE id=3",
    "UPDATE purchase SET run_id='' WHERE id=1",
    "UPDATE purchase SET run_id='another' WHERE id=3",
    "UPDATE purchase SET platform='BUFF' WHERE id=2",
    "UPDATE purchase SET app_id=730 WHERE id=3",
    "UPDATE purchase SET fulfillment='received' WHERE id=3",
    "UPDATE purchase SET batch_id='batch' WHERE id=3",
    "UPDATE purchase SET bill_order_id='other' WHERE id=2",
    "UPDATE purchase SET bill_order_id='order-2' WHERE id=1",
    "UPDATE purchase SET buff_order_id='order-2' WHERE id=1",
    "UPDATE purchase SET buff_sell_order_id='sell-2' WHERE id=1",
    "UPDATE purchase SET buff_order_id=' ' WHERE id=1",
    "UPDATE purchase SET buff_order_id=NULL WHERE id=2",
    "UPDATE purchase SET price=1.091 WHERE id=2",
    "UPDATE purchase SET price=0 WHERE id=1",
    "UPDATE purchase SET price='0_3.50' WHERE id=1",
    "UPDATE purchase SET at=0 WHERE id=1",
    "UPDATE purchase SET at=102 WHERE id=2",
    "UPDATE tradeevent SET source='legacy' WHERE purchase_id=2",
    "UPDATE tradeevent SET precision='estimated' WHERE purchase_id=3",
    "UPDATE tradeevent SET occurred_at=100 WHERE purchase_id=2",
    "UPDATE tradeevent SET occurred_at=100.5 WHERE purchase_id=1",
    "UPDATE tradeevent SET id=' event-2' WHERE purchase_id=2",
    "UPDATE tradeevent SET recorded_at=99 WHERE purchase_id=2",
    "UPDATE tradeevent SET recorded_at=1e999 WHERE purchase_id=2",
    "UPDATE tradeevent SET dedupe_key=NULL WHERE purchase_id=2",
    "UPDATE tradeevent SET kind='received' WHERE purchase_id=2",
    "DELETE FROM tradeevent WHERE purchase_id=3 AND kind='purchased'",
    "INSERT INTO tradeevent SELECT 'dup',NULL,purchase_id,kind,message,occurred_at,recorded_at,"
    "precision,source,details FROM tradeevent WHERE purchase_id=2",
    "UPDATE tradeevent SET dedupe_key='purchase:99' WHERE kind='sold'",
    "UPDATE tradeevent SET kind='purchased', purchase_id=99 WHERE kind='sold'",
])
def test_inconsistent_ledger_fails_even_with_current_purchase_revision(ledger, history, sql):
    ledger.connection().exec_driver_sql(sql)
    history["history_revision"] = revision(ledger)
    with pytest.raises(ValueError):
        continuation_budget(ledger, **history)


@pytest.mark.parametrize("details", [
    "not JSON", "null", "[]", "{}",
    '{"name":"Challengers","order_id":"order-3","cost_minor":0,"cost_minor":1}',
    *[json.dumps({"name": "Challengers", "order_id": "order-3", "cost_minor": 1, **change})
      for change in ({"name": "other"}, {"order_id": "other"}, {"cost_minor": True},
                     {"cost_minor": "1"}, {"cost_minor": 1.0}, {"cost_minor": 2},
                     {"run_id": None}, {"buff_pay_method": 49}, {"account_id": "other"})],
])
def test_only_unambiguous_old_originals_count(ledger, history, details):
    ledger.connection().exec_driver_sql("UPDATE tradeevent SET details=? WHERE id='event-3'", (details,))
    with pytest.raises(ValueError):
        continuation_budget(ledger, **history)


@pytest.mark.parametrize("sql", [
    "UPDATE purchase SET assetid='changed' WHERE id=1",
    "UPDATE purchase SET archived_at=NULL WHERE id=2",
    "UPDATE purchase SET sale_price=42 WHERE id=3",
])
def test_same_count_same_spend_cannot_hide_history_drift(ledger, history, sql):
    ledger.connection().exec_driver_sql(sql)
    with pytest.raises(ValueError):
        continuation_budget(ledger, **history)


@pytest.mark.parametrize("row", [dict(id=1), dict(id=2, run_id="old", completed=True)])
def test_any_run_including_partial_or_non_singleton_blocks(ledger, history, row):
    ledger.add(BuyRun(**row))
    ledger.flush()
    with pytest.raises(ValueError):
        continuation_budget(ledger, **history)


def test_partial_restore_cannot_prove_the_absence_of_a_run(ledger, history):
    conn = ledger.connection()
    conn.exec_driver_sql("DROP TABLE buyrun")
    conn.exec_driver_sql("CREATE TABLE buyrun (id INTEGER)")
    with pytest.raises(ValueError):
        continuation_budget(ledger, **history)


def test_no_history_cannot_be_used_as_first_start(ledger):
    with pytest.raises(ValueError):
        continuation_budget(ledger, owner="buyer", since=100, budget_minor=50,
                            spent_minor=1, count=1, history_revision="a" * 64)


@pytest.mark.parametrize("operation", ["new", "dirty", "deleted"])
def test_pending_session_changes_are_never_flushed_or_discarded(ledger, history, operation):
    row = ledger.get(Purchase, 3)
    if operation == "new":
        ledger.add(BuyRun(id=1))
    elif operation == "dirty":
        row.price = 12
    else:
        ledger.delete(row)
    conn = ledger.connection()
    queries = []
    event.listen(conn, "before_cursor_execute", lambda c, cur, sql, *args: queries.append(sql))
    with pytest.raises(ValueError):
        continuation_budget(ledger, **history)
    assert getattr(ledger, operation)
    assert not queries


def test_stop_revision_drift_during_check_is_rejected(ledger, history, monkeypatch):
    revisions = iter([0, 1])
    monkeypatch.setattr(buy_run, "get_state", lambda: SimpleNamespace(stop_revision=lambda: next(revisions)))
    with pytest.raises(ValueError):
        continuation_budget(ledger, **history)


def test_event_change_during_check_is_not_covered_by_purchase_revision(ledger, history):
    # Replace an otherwise valid original between reads without changing a purchase.
    @event.listens_for(ledger.connection(), "after_cursor_execute")
    def change_original(conn, cursor, statement, *args):
        if "FROM tradeevent" in statement:
            conn.exec_driver_sql("UPDATE tradeevent SET recorded_at=recorded_at+1 WHERE kind='purchased'")

    with pytest.raises(ValueError):
        continuation_budget(ledger, **history)
    assert revision(ledger) == history["history_revision"]


@pytest.mark.parametrize("change", [{"spent_minor": True}, {"count": True}])
def test_one_cent_is_not_a_boolean(ledger, history, change):
    history.update(since=101, spent_minor=1, count=1)
    with pytest.raises(ValueError):
        continuation_budget(ledger, **{**history, **change})
