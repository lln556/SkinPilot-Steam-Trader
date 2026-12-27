"""Private synthetic ledgers only. No service startup or real account/config reads."""
import time
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, event
from sqlmodel import Session

from app.database import BuyRun, Purchase
from app.trading_ledger import audit_purchase
from app.trading_models import TradeEvent


def test_no_verification_without_a_ledger_transaction():
    from app.services import legacy_handoff
    assert legacy_handoff.pin(None, lambda: True) is legacy_handoff.Verdict.TRANSACTION


@pytest.fixture
def h():
    from app.services import legacy_handoff
    return legacy_handoff


NOW = int(datetime(2026, 1, 1, 12, tzinfo=timezone.utc).timestamp())


@pytest.fixture
def ledger(monkeypatch):
    engine = create_engine("sqlite://")
    for table in (Purchase, TradeEvent, BuyRun):
        table.__table__.create(engine)
    monkeypatch.setattr(time, "time", lambda: NOW - 5)
    with Session(engine) as session:
        for i, cost in enumerate((11.22, 18.50, 2.00), 1):
            row = Purchase(id=i, account_id="prior" if i == 1 else "private-user",
                           at=NOW - 100 + i * 25, price=cost, goods_id=10 + i,
                           name="Challengers", buff_order_id=f"order-{i}",
                           buff_sell_order_id=f"sell-{i}", pending_receipt=i == 2,
                           archived_at=NOW - 6 if i == 3 else None,
                           archive_reason="order_closed" if i == 3 else "")
            session.add(row)
            audit_purchase(session, row, None)
        session.flush()
        session.execute(TradeEvent.__table__.update().values(recorded_at=NOW - 5))
        session.execute(TradeEvent.__table__.update().where(TradeEvent.purchase_id == 1)
                        .values(recorded_at=NOW - 74))
        session.commit()
    monkeypatch.setattr(time, "time", lambda: NOW)
    with engine.connect() as conn:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        yield conn
        conn.rollback()
    engine.dispose()


@pytest.fixture
def evidence(h):
    policy = h.Policy(strategy_id="actual.2", strategy_revision="rules.3", config_revision="cfg.4",
                      timezone="Asia/Shanghai", limited=True, start_hour=8, end_hour=22)
    grant = h.Grant(grant_id="original-authorization", account_id="private-user",
                    started_at=NOW - 60, opening_orders=("order-1",), budget_minor=22500,
                    policy=policy, stop_revision=3)
    orders = tuple(
        h.Order(order_id=f"order-{i}", sell_order_id=f"sell-{i}", buyer_id="private-user",
                goods_id=10 + i, platform="BUFF", app_id=730, paid_at=NOW - 101 + i * 25,
                cost_minor=cost, state=state)
        for i, cost, state in ((2, 1850, h.Payment.PAID), (3, 200, h.Payment.REFUNDED))
    )
    cut = h.Cut(handoff_id="transfer-a", grant_id=grant.grant_id, account_id=grant.account_id,
                started_at=grant.started_at, frozen_at=NOW - 2, fence="freeze-1", policy=policy,
                ceiling_minor=22500, spent_minor=2050, count=2, orders=orders)
    live = h.Controls(fence=cut.fence, account_id=grant.account_id, credential_id=grant.account_id,
                      buff_steam_id=grant.account_id, policy=policy, ceiling_minor=22500,
                      stop_revision=3, intent=h.Intent.FROZEN, executors=0, inflight=0,
                      checkout=h.Checkout.CLEAR, cooldown_until=0,
                      journal_revision="external-3", claims=())
    return h.Evidence(grant, cut, live)


def change(e, section, **fields):
    return replace(e, **{section: replace(getattr(e, section), **fields)})


def test_only_selects_no_grant_no_inferred_resume_and_no_public_identifiers(h, ledger, evidence):
    queries = []
    event.listen(ledger, "before_cursor_execute", lambda conn, cur, sql, *a: queries.append(sql))
    tx = ledger.get_transaction()
    read = lambda: evidence
    with pytest.raises(TypeError):
        bool(h.Verdict.MATCHED_NOT_AUTHORIZED)
    assert h.precheck(ledger, read, expected=None) is h.Verdict.MISSING_PIN
    pin = h.pin(ledger, read)
    assert isinstance(pin, h.Pin)
    with pytest.raises(TypeError):
        bool(pin)
    assert h.precheck(ledger, read, expected=pin) is h.Verdict.MATCHED_NOT_AUTHORIZED
    assert h.precheck(ledger, read, expected=pin) is h.Verdict.MATCHED_NOT_AUTHORIZED
    assert queries and all(s.lstrip().upper().startswith("SELECT ") for s in queries)
    assert tx.is_active and ledger.get_transaction() is tx
    assert ledger.exec_driver_sql("SELECT count(*) FROM buyrun").scalar() == 0
    assert ledger.exec_driver_sql("SELECT count(run_id) FROM purchase").scalar() == 0
    with pytest.raises(FrozenInstanceError):
        evidence.cut.spent_minor = 0
    for secret in ("22500", "2050", "20450", "private-user", "order-2", "transfer-a"):
        assert secret not in repr((pin, evidence, evidence.grant, evidence.cut, evidence.live,
                                   evidence.cut.orders, list(h.Verdict)))


@pytest.mark.parametrize("section, fields, reason", [
    ("grant", {"grant_id": ""}, "MISSING_GRANT"),
    ("grant", {"started_at": 0}, "ROUND_BOUNDARY"),
    ("grant", {"opening_orders": None}, "ROUND_BOUNDARY"),
    ("grant", {"opening_orders": ()}, "ROUND_BOUNDARY"),
    ("grant", {"opening_orders": ("order-1", "order-2")}, "ROUND_BOUNDARY"),
    ("cut", {"started_at": NOW - 40}, "ROUND_BOUNDARY"),
    ("cut", {"grant_id": "another"}, "ROUND_BOUNDARY"),
    ("cut", {"handoff_id": ""}, "MISSING_HANDOFF"),
    ("cut", {"account_id": "other"}, "IDENTITY"),
    ("cut", {"frozen_at": NOW + 1}, "STALE"),
    ("cut", {"count": True}, "TOTALS"),
    ("cut", {"spent_minor": 1850}, "TOTALS"),
    ("cut", {"orders": ()}, "ORDERS"),
    ("cut", {"orders": []}, "ORDERS"),
    ("grant", {"budget_minor": True}, "AMOUNT"),
    ("grant", {"budget_minor": 22500.0}, "AMOUNT"),
    ("grant", {"budget_minor": 2050}, "EXHAUSTED"),
    ("live", {"ceiling_minor": 50000}, "POLICY"),
    ("live", {"credential_id": "other"}, "IDENTITY"),
    ("live", {"account_id": ""}, "IDENTITY"),
    ("live", {"buff_steam_id": "other"}, "IDENTITY"),
    ("live", {"fence": "different"}, "FENCE"),
    ("live", {"stop_revision": 4}, "STOPPED"),
    ("live", {"executors": 1}, "EXECUTOR"),
    ("live", {"inflight": 1}, "IN_FLIGHT"),
    ("live", {"inflight": False}, "IN_FLIGHT"),
    ("live", {"intent": True}, "INTENT_UNKNOWN"),
    ("live", {"checkout": True}, "CHECKOUT_UNKNOWN"),
    ("live", {"cooldown_until": NOW + 1}, "COOLDOWN"),
    ("live", {"journal_revision": ""}, "JOURNAL"),
    ("live", {"claims": None}, "JOURNAL"),
    ("live", {"claims": (("old", "a"), ("other", "a"))}, "JOURNAL"),
    ("live", {"claims": (("same", "a"), ("same", "b"))}, "JOURNAL"),
    ("live", {"claims": (("transfer-a", "other"),)}, "REPLAY"),
    ("live", {"claims": (("other", "original-authorization"),)}, "REPLAY"),
])
def test_missing_contradictory_or_replayed_evidence(h, ledger, evidence, section, fields, reason):
    assert h.pin(ledger, lambda: change(evidence, section, **fields)) is h.Verdict[reason]


@pytest.mark.parametrize("field, state, reason", [
    ("intent", "COMPLETED", "COMPLETED"), ("intent", "STOPPED", "STOPPED"),
    ("intent", "REVOKED", "REVOKED"), ("intent", "RUNNING", "EXECUTOR"),
    ("checkout", "UNBOUND", "UNBOUND_CHECKOUT"), ("checkout", "PENDING", "PENDING_PAYMENT"),
    ("checkout", "UNKNOWN", "CHECKOUT_UNKNOWN"), ("checkout", "RESTRICTED", "RESTRICTED"),
])
def test_no_override_of_live_interlocks(h, ledger, evidence, field, state, reason):
    pin = h.pin(ledger, lambda: evidence)
    value = (h.Intent if field == "intent" else h.Checkout)[state]
    assert h.precheck(ledger, lambda: change(evidence, "live", **{field: value}),
                      expected=pin) is h.Verdict[reason]


@pytest.mark.parametrize("fields", [
    {"strategy_id": "saved.1"}, {"config_revision": ""}, {"strategy_revision": "new"},
    {"start_hour": 7}, {"end_hour": 23}, {"limited": False}, {"timezone": "UTC"},
])
def test_saved_config_or_schedule_cannot_replace_effective_policy(h, ledger, evidence, fields):
    modified = replace(evidence.live.policy, **fields)
    assert h.pin(ledger, lambda: change(evidence, "live", policy=modified)) is h.Verdict.POLICY


@pytest.mark.parametrize("fields,reason", [
    (dict(start_hour=21, end_hour=6), "WINDOW_CLOSED"),
    (dict(start_hour=20, end_hour=6), None),
    (dict(start_hour=8, end_hour=20), "WINDOW_CLOSED"),
    (dict(limited=False, start_hour=21, end_hour=6), None),
    (dict(limited=0), "POLICY"), (dict(timezone="Missing/Zone"), "POLICY"),
])
def test_window_checked_in_effective_timezone_even_across_midnight(h, ledger, evidence, fields, reason):
    policy = replace(evidence.live.policy, **fields)
    for section in ("grant", "cut", "live"):
        evidence = change(evidence, section, policy=policy)
    result = h.pin(ledger, lambda: evidence)
    assert result is h.Verdict[reason] if reason else isinstance(result, h.Pin)


@pytest.mark.parametrize("cap,exhausted", [(2049, True), (2050, True), (2051, False)])
def test_lower_limit_charges_archived_refund_but_not_prior_history(h, ledger, evidence, cap, exhausted):
    e = change(change(evidence, "live", ceiling_minor=cap), "cut", ceiling_minor=cap)
    result = h.pin(ledger, lambda: e)
    assert result is h.Verdict.EXHAUSTED if exhausted else isinstance(result, h.Pin)


@pytest.mark.parametrize("fields", [
    {"buyer_id": "other"}, {"order_id": "order-3"}, {"sell_order_id": None},
    {"goods_id": 13}, {"cost_minor": 1850.0}, {"paid_at": NOW - 61}, {"paid_at": NOW},
    {"state": True}, {"app_id": 570}, {"platform": "other"},
])
def test_independent_original_order_proof(h, ledger, evidence, fields):
    first, last = evidence.cut.orders
    e = change(evidence, "cut", orders=(replace(first, **fields), last))
    assert h.pin(ledger, lambda: e) is h.Verdict.ORDERS


@pytest.mark.parametrize("sql,reason", [
    ("UPDATE purchase SET account_id='other' WHERE id=3", "IDENTITY"),
    ("UPDATE purchase SET price=18.501 WHERE id=2", "AMOUNT"),
    ("UPDATE purchase SET price=18.51 WHERE id=2", "EVENTS"),
    ("UPDATE purchase SET run_id='' WHERE id=1", "MIGRATED"),
    ("UPDATE purchase SET platform='BUFF' WHERE id=2", "MIGRATED"),
    ("UPDATE purchase SET batch_id='batch' WHERE id=3", "ORDERS"),
    ("UPDATE tradeevent SET recorded_at=occurred_at+50 WHERE purchase_id=1", "ROUND_BOUNDARY"),
    ("UPDATE purchase SET buff_sell_order_id='sell-2' WHERE id=1", "ORDERS"),
    (f"UPDATE purchase SET archived_at={NOW} WHERE id=3", "STALE"),
    ("DELETE FROM tradeevent WHERE purchase_id=1", "EVENTS"),
    ("DELETE FROM purchase WHERE id=3", "EVENTS"),
    ("UPDATE tradeevent SET source='legacy' WHERE purchase_id=2", "EVENTS"),
    ("UPDATE tradeevent SET occurred_at=1 WHERE purchase_id=2", "EVENTS"),
    ("UPDATE tradeevent SET details='not-json' WHERE purchase_id=1", "EVENTS"),
    ("UPDATE tradeevent SET details=replace(details,'1850','1850.0') WHERE purchase_id=2", "EVENTS"),
    ("UPDATE tradeevent SET details=replace(details,'1850','0,\"cost_minor\":1850') WHERE purchase_id=2", "EVENTS"),
    ("INSERT INTO tradeevent SELECT 'dup',null,purchase_id,kind,message,occurred_at,recorded_at,"
     "precision,source,details FROM tradeevent WHERE purchase_id=3", "EVENTS"),
    ("DROP TABLE buyrun", "UNAVAILABLE"),
])
def test_no_filtered_rows_synthetic_or_malformed_events(h, ledger, evidence, sql, reason):
    ledger.exec_driver_sql(sql)
    assert h.pin(ledger, lambda: evidence) is h.Verdict[reason]


def test_even_an_incomplete_run_blocks_import(h, ledger, evidence):
    ledger.execute(BuyRun.__table__.insert().values(id=1))
    assert h.pin(ledger, lambda: evidence) is h.Verdict.MIGRATED


@pytest.mark.parametrize("sql", [
    "UPDATE purchase SET archive_reason='different' WHERE id=3",
    "UPDATE purchase SET assetid='changed' WHERE id=1",
    "UPDATE tradeevent SET id='replacement' WHERE purchase_id=3",
])
def test_same_total_same_count_drift_even_before_round(h, ledger, evidence, sql):
    pin = h.pin(ledger, lambda: evidence)
    ledger.exec_driver_sql(sql)
    assert h.precheck(ledger, lambda: evidence, expected=pin) is h.Verdict.DRIFT


def test_rollback_replay_fence_and_stale_snapshot(h, ledger, evidence, monkeypatch):
    pin = h.pin(ledger, lambda: evidence)
    drift = change(evidence, "live", journal_revision="newer")
    assert h.precheck(ledger, lambda: drift, expected=pin) is h.Verdict.DRIFT
    reads = iter((evidence, drift))
    assert h.precheck(ledger, lambda: next(reads), expected=pin) is h.Verdict.DRIFT
    monkeypatch.setattr(time, "time", lambda: NOW + 3600)
    assert h.precheck(ledger, lambda: evidence, expected=pin) is h.Verdict.STALE


def test_read_failure_and_missing_sources_never_become_a_boolean_approval(h, ledger, evidence):
    def broken():
        raise ValueError("private-user")
    assert h.pin(ledger, broken) is h.Verdict.UNAVAILABLE
    assert h.pin(ledger, lambda: True) is h.Verdict.MISSING_GRANT
    assert h.pin(ledger, lambda: replace(evidence, grant=None)) is h.Verdict.MISSING_GRANT
    ledger.rollback()
    assert h.pin(ledger, lambda: evidence) is h.Verdict.TRANSACTION


def test_replayed_claim_on_second_read_and_across_new_transaction(h, ledger, evidence):
    pin = h.pin(ledger, lambda: evidence)
    ledger.rollback()
    ledger.exec_driver_sql("SELECT 1")  # ORM/driver autobegin is not a SQLite snapshot.
    assert h.pin(ledger, lambda: evidence) is h.Verdict.TRANSACTION
    ledger.rollback()
    ledger.exec_driver_sql("BEGIN")
    assert h.precheck(ledger, lambda: evidence, expected=pin) is h.Verdict.MATCHED_NOT_AUTHORIZED
    claimed = change(evidence, "live", claims=(("other-handoff", evidence.grant.grant_id),))
    reads = iter((evidence, claimed))
    assert h.precheck(ledger, lambda: next(reads), expected=pin) is h.Verdict.REPLAY


def test_empty_restored_database_cannot_substitute_for_a_round(h, ledger, evidence):
    ledger.exec_driver_sql("DELETE FROM tradeevent")
    ledger.exec_driver_sql("DELETE FROM purchase")
    e = change(evidence, "grant", opening_orders=())
    e = change(e, "cut", orders=(), count=0, spent_minor=0)
    assert h.pin(ledger, lambda: e) is h.Verdict.ORDERS


def test_incomplete_migration_of_empty_run_table(h, ledger, evidence):
    ledger.exec_driver_sql("ALTER TABLE buyrun RENAME COLUMN completed TO other")
    assert h.pin(ledger, lambda: evidence) is h.Verdict.UNAVAILABLE
