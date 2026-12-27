"""The original BUFF purchase event, not the current settings, owns payment evidence."""
import json

import pytest
from sqlalchemy import event, inspect
from sqlmodel import create_engine, select

from app import database as db
from app.trading_ledger import bootstrap_ledger
from app.trading_models import TradeEvent


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'ledger.db'}")
    monkeypatch.setattr(db, "_engine", engine)
    db.init_db()
    with db.get_session() as session:
        session.add(db.BuyRun(id=1, run_id="run", account_id="buyer", budget_minor=10000))
        session.commit()
    yield engine
    engine.dispose()


def purchase(**changes):
    return dict({
        "account_id": "buyer", "run_id": "run", "platform": "BUFF", "app_id": 730,
        "name": "Challengers", "goods_id": 12, "price": 1.23, "at": 100,
        "buff_order_id": "bill", "buff_sell_order_id": "sell",
        "pending_receipt": True, "fulfillment": "pending_receipt",
    }, **changes)


def original(session, pid=1):
    return session.exec(select(TradeEvent).where(
        TradeEvent.purchase_id == pid, TradeEvent.kind == "purchased",
    )).one()


@pytest.mark.parametrize("method", [49, 6])
def test_original_channel_survives_restart_bootstrap_and_edits(ledger, method):
    db.db_append_purchase(purchase(buff_pay_method=method))
    ledger.dispose()
    bootstrap_ledger()
    assert db.db_update_purchase_by_id(1, {"buff_pay_method": 6 if method == 49 else 49, "icon_url": "icon"})
    [row] = db.db_get_purchases()
    assert row["buff_pay_method"] == method
    assert "buff_pay_method" not in {col["name"] for col in inspect(ledger).get_columns("purchase")}
    with db.get_session() as session:
        details = json.loads(original(session).details)
        assert details["buff_pay_method"] == method
        assert (details["order_id"], details["name"], details["cost_minor"]) == ("bill", "Challengers", 123)
        run = session.get(db.BuyRun, 1)
        assert (run.count, run.spent_minor) == (1, 123)


@pytest.mark.parametrize("method", [None, "", "49", "6", 49.0, 6.0, True, False, 0, 7, [], {}])
def test_invalid_channel_never_records_or_charges(ledger, method):
    with pytest.raises(ValueError):
        db.db_append_purchase(purchase(buff_pay_method=method))
    assert not db.db_get_purchases()
    with db.get_session() as session:
        assert not session.exec(select(TradeEvent)).all()
        run = session.get(db.BuyRun, 1)
        assert (run.count, run.spent_minor) == (0, 0)


def test_failed_charge_rolls_back_original_event(ledger):
    with pytest.raises(ValueError):
        db.db_append_purchase(purchase(buff_pay_method=6, run_id="old"))
    assert not db.db_get_purchases()
    with db.get_session() as session:
        assert not session.exec(select(TradeEvent)).all()


def test_preexisting_event_key_cannot_silently_replace_new_evidence(ledger):
    with db.get_session() as session:
        session.add(TradeEvent(purchase_id=99, kind="purchased", dedupe_key="purchase:1", message="orphan"))
        session.commit()
    with pytest.raises(ValueError):
        db.db_append_purchase(purchase(buff_pay_method=49))
    assert not db.db_get_purchases()
    with db.get_session() as session:
        assert session.get(db.BuyRun, 1).spent_minor == 0


def test_old_event_without_channel_and_pre_run_history_stay_unannotated(ledger):
    db.db_append_purchase(purchase())
    with db.get_session() as session:
        assert "buff_pay_method" not in json.loads(original(session).details)
        session.add(db.Purchase(account_id="buyer", name="old", buff_order_id="old", pending_receipt=True))
        session.commit()
    for _ in range(2):
        first, old = db.db_get_purchases()
        assert "buff_pay_method" not in first and "buff_pay_method" not in old
        bootstrap_ledger()
    assert db.db_apply_receipt_reconciliation(first, assetid="one")
    assert db.db_apply_receipt_reconciliation(old, closed=True)


def test_batch_read_selects_only_active_buff_purchase_events(ledger):
    for i in range(8):
        db.db_append_purchase(purchase(buff_order_id=str(i), buff_pay_method=6))
    assert db.db_delete_purchase_by_id(1)
    db.db_append_purchase(purchase(run_id=None, platform="other", buff_order_id="unrelated"))
    with db.get_session() as session:
        original(session, 9).details = '{"buff_pay_method":49}'
        session.add(TradeEvent(purchase_id=2, kind="record_updated", message="edit",
                               details='{"buff_pay_method":49}'))
        session.commit()
    statements = []

    def capture(conn, cursor, statement, parameters, context, many):
        statements.append((statement, parameters))

    event.listen(ledger, "before_cursor_execute", capture)
    try:
        rows = db.db_get_purchases()
    finally:
        event.remove(ledger, "before_cursor_execute", capture)
    assert [r["buff_pay_method"] for r in rows[:-1]] == [6] * 7
    assert "buff_pay_method" not in rows[-1]
    assert len(statements) <= 2
    # Verify the SQL scope, not just that unrelated history gets discarded in Python.
    [(sql, args)] = [(sql, args) for sql, args in statements if "tradeevent" in sql.lower()]
    with ledger.connect() as conn:
        assert len(conn.exec_driver_sql(sql, args).all()) == 7


@pytest.mark.parametrize("damage", [
    "missing", "detached", "wrong_key", "wrong_kind", "duplicate", "malformed", "not_object",
    "missing_order", "wrong_order", "null", "string", "float", "unsupported", "lost_channel",
    "changed_seller", "changed_run", "partial", "duplicate_field",
])
def test_broken_evidence_blocks_both_writes_without_poisoning_other_orders(ledger, damage):
    db.db_append_purchase(purchase(buff_pay_method=49))
    db.db_append_purchase(purchase(buff_pay_method=6, buff_order_id="other"))
    [expected, other] = db.db_get_purchases()
    with db.get_session() as session:
        ev = original(session)
        details = json.loads(ev.details)
        if damage == "missing":
            session.delete(ev)
        elif damage == "detached":
            ev.purchase_id = 99
        elif damage == "wrong_key":
            ev.dedupe_key = "purchase:99"
        elif damage == "wrong_kind":
            ev.kind = "record_updated"
        elif damage == "duplicate":
            session.add(TradeEvent(purchase_id=1, kind="purchased", details=ev.details, message="duplicate"))
        elif damage in ("malformed", "not_object"):
            ev.details = "{" if damage == "malformed" else "[]"
        elif damage == "partial":
            ev.details = '{"order_id":"bill"}'
        elif damage == "duplicate_field":
            ev.details = '{"buff_pay_method":6,' + ev.details[1:]
        elif damage == "changed_seller":
            session.get(db.Purchase, 1).buff_sell_order_id = "changed"
        elif damage == "changed_run":
            session.get(db.Purchase, 1).run_id = "changed"
        else:
            if damage == "missing_order":
                del details["order_id"]
            elif damage == "wrong_order":
                details["order_id"] = "other"
            elif damage == "lost_channel":
                details.pop("buff_pay_method", None)
            else:
                details["buff_pay_method"] = {"null": None, "string": "49", "float": 49.0, "unsupported": 5}[damage]
            ev.details = json.dumps(details)
        session.commit()
    for _ in range(2):
        row, healthy = db.db_get_purchases()
        assert row["buff_pay_method"] is None
        assert healthy == other and healthy["buff_pay_method"] == 6
        assert not db.db_apply_receipt_reconciliation(expected, assetid="asset")
        assert not db.db_apply_receipt_reconciliation(row, closed=True)
        row.pop("buff_pay_method")
        assert not db.db_apply_receipt_reconciliation(row, closed=True)
        bootstrap_ledger()


@pytest.mark.parametrize("closed", [True, False])
def test_write_rechecks_channel_and_order_links_even_if_caller_omits_them(ledger, closed):
    db.db_append_purchase(purchase(buff_pay_method=49))
    [expected] = db.db_get_purchases()
    for key, value in (
        ("buff_pay_method", None), ("buff_pay_method", 6), ("buff_pay_method", 49.0),
        ("buff_sell_order_id", "wrong"), ("run_id", "wrong"), ("bill_order_id", "wrong"),
        ("batch_id", "wrong"), ("platform", "wrong"), ("app_id", 570),
        ("fulfillment", "pending_offer"), ("at", 101),
    ):
        stale = dict(expected)
        stale.pop(key, None)
        if key in expected:
            assert not db.db_apply_receipt_reconciliation(stale, closed=closed, assetid="asset"), key
        stale[key] = value
        assert not db.db_apply_receipt_reconciliation(stale, closed=closed, assetid="asset"), key
    assert db.db_get_purchases() == [expected]
    assert db.db_apply_receipt_reconciliation(expected, closed=closed, assetid="asset")


def test_receipt_reloads_changed_channel_inside_write_transaction(ledger):
    db.db_append_purchase(purchase(buff_pay_method=49))
    [stale] = db.db_get_purchases()
    with db.get_session() as session:
        ev = original(session)
        ev.details = json.dumps(dict(json.loads(ev.details), buff_pay_method=6))
        session.commit()
    assert not db.db_apply_receipt_reconciliation(stale, assetid="one")
    [current] = db.db_get_purchases()
    assert current["buff_pay_method"] == 6
    reads_in_transaction = []

    def capture(conn, cursor, statement, parameters, context, many):
        if statement.startswith("SELECT") and "tradeevent" in statement.lower():
            reads_in_transaction.append(conn.connection.driver_connection.in_transaction)

    event.listen(ledger, "before_cursor_execute", capture)
    try:
        assert db.db_apply_receipt_reconciliation(current, assetid="one")
    finally:
        event.remove(ledger, "before_cursor_execute", capture)
    assert reads_in_transaction and all(reads_in_transaction)


@pytest.mark.parametrize("closed", [True, False])
def test_terminal_receipt_wins_against_late_offer_ack(ledger, closed):
    db.db_append_purchase(purchase(buff_pay_method=49, fulfillment="pending_offer"))
    [before] = db.db_get_purchases()
    assert db.db_apply_receipt_reconciliation(before, assetid="" if closed else "delivered", closed=closed)
    db.mark_offer_started("bill", "run")
    with db.get_session() as session:
        row = session.get(db.Purchase, 1)
        assert not row.pending_receipt
        assert row.fulfillment == ("closed" if closed else "received")
        assert bool(row.archived_at) is closed and bool(row.assetid) is not closed


def test_background_offer_ack_needs_the_unchanged_purchase_and_event(ledger):
    db.db_append_purchase(purchase(buff_pay_method=49, fulfillment="pending_offer"))
    [row] = db.db_get_purchases()
    for changes in [dict(buff_pay_method=6), dict(account_id="other"), dict(buff_sell_order_id="other"),
                    dict(run_id="other"), dict(price=3), dict(fulfillment="pending_receipt")]:
        assert not db.mark_missed_offer_started(dict(row, **changes))
    assert [row] == db.db_get_purchases()
    assert db.mark_missed_offer_started(row)
    assert not db.mark_missed_offer_started(row)
    assert db.db_get_purchases()[0] == dict(row, fulfillment="pending_receipt")
