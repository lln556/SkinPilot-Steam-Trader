"""Synthetic, in-memory ledgers only. No application bootstrap or account reads."""
import json
from decimal import Decimal
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.dialects.postgresql import psycopg
from sqlalchemy.sql.elements import TextClause
from sqlmodel import Session

from app.database import BuyRun, Purchase
from app.services.continuation_ledger import check_continuation
from app.trading_ledger import audit_purchase
from app.trading_models import TradeEvent

pytestmark = pytest.mark.usefixtures("reviewed_terms")


PIN = dict(owner="fixture-owner", run_id="a1" * 16, budget_minor=21_000,
           legacy_count=2, legacy_max_id=3, legacy_cost_minor=232)
RUN, PURCHASE, EVENT = BuyRun.__table__, Purchase.__table__, TradeEvent.__table__
EXPECTED = dict(spent_minor=30, count=2, remaining_minor=20_970, completed=False)


@pytest.fixture
def ledger():
    engine = create_engine("sqlite://")
    for table in (RUN, PURCHASE, EVENT):
        table.create(engine)
    try:
        with Session(engine) as session:
            session.add(BuyRun(id=1, run_id=PIN["run_id"], account_id=PIN["owner"], started_at=100,
                               budget_minor=21_000, spent_minor=30, count=2))
            # Both ranges have gaps. The second legacy debit is archived.
            for pid, price in ((1, 1.23), (3, 1.09), (5, 0.29), (6, 0.01)):
                row = Purchase(id=pid, account_id=PIN["owner"], name="Challengers", goods_id=22,
                               at=pid * 25, price=price, buff_order_id=f"bill-{pid}",
                               buff_sell_order_id=f"sale-{pid}", pending_receipt=pid > 3,
                               archived_at=90 if pid == 3 else None)
                session.add(row)
                if pid <= 3:
                    audit_purchase(session, row, None)
                else:
                    row.run_id, row.platform, row.app_id = PIN["run_id"], "BUFF", 730
                    row.fulfillment = "pending_offer" if pid == 5 else "pending_receipt"
                    audit_purchase(session, row, None, buff_pay_method=49)
            session.flush()
            yield session.connection()
    finally:
        engine.dispose()


def reject(ledger, **changes):
    with pytest.raises(ValueError) as error:
        check_continuation(ledger, **{**PIN, **changes})
    assert not any(s in str(error.value) for s in (PIN["owner"], PIN["run_id"], "bill-", "sale-"))


def change_details(conn, pid, **fields):
    original = EVENT.c.purchase_id == pid
    data = json.loads(conn.scalar(select(EVENT.c.details).where(original)))
    conn.execute(EVENT.update().where(original).values(details=json.dumps({**data, **fields})))


def test_one_read_only_statement_preserves_callers_transaction(ledger):
    statements = []
    event.listen(ledger, "before_cursor_execute", lambda conn, cur, sql, *args: statements.append(sql))
    tx = ledger.get_transaction()
    before = ledger.connection.driver_connection.total_changes
    assert check_continuation(ledger, **PIN) == EXPECTED
    reject(ledger, owner="other")
    assert len(statements) == 2 and all(sql.lstrip().startswith("SELECT ") for sql in statements)
    assert ledger.get_transaction() is tx and tx.is_active
    assert ledger.connection.driver_connection.total_changes == before


def test_existing_empty_run_is_not_a_missing_run(ledger):
    ledger.execute(EVENT.delete().where(EVENT.c.purchase_id > 3))
    ledger.execute(PURCHASE.delete().where(PURCHASE.c.id > 3))
    ledger.execute(RUN.update().values(spent_minor=0, count=0))
    assert check_continuation(ledger, **PIN) == dict(spent_minor=0, count=0, remaining_minor=21_000,
                                                   completed=False)
    ledger.execute(RUN.delete())
    reject(ledger)


def test_sale_archive_and_other_events_never_release_gross_debits(ledger):
    ledger.execute(PURCHASE.update().where(PURCHASE.c.id.in_([1, 5])).values(
        pending_receipt=False, sale_price=50, sold_at=200, listing_status="sold"))
    ledger.execute(PURCHASE.update().where(PURCHASE.c.id == 5).values(fulfillment="received", assetid="25"))
    ledger.execute(PURCHASE.update().where(PURCHASE.c.id == 6).values(
        fulfillment="closed", pending_receipt=False, archived_at=200))
    ledger.execute(EVENT.insert().values(purchase_id=5, kind="sale_recorded", message="sold"))
    assert check_continuation(ledger, **PIN) == EXPECTED
    ledger.execute(RUN.update().values(spent_minor=29, count=1))
    reject(ledger)


def test_exact_limit_including_transition_before_finish(ledger):
    ledger.execute(RUN.update().values(budget_minor=30))
    pin = {**PIN, "budget_minor": 30}
    for completed in (False, True):
        ledger.execute(RUN.update().values(completed=completed))
        result = check_continuation(ledger, **pin)
        assert result == {**EXPECTED, "remaining_minor": 0, "completed": completed}
        assert result["completed"] is completed
    ledger.execute(RUN.update().values(budget_minor=29))
    reject(ledger, budget_minor=29)


def test_original_full_budget_cannot_be_restored_even_by_matching_pins(ledger):
    ledger.execute(RUN.update().values(budget_minor=22_500))
    reject(ledger, budget_minor=22_500)


def test_early_completion_is_not_reopened_by_unspent_balance(ledger):
    ledger.execute(RUN.update().values(completed=True))
    assert check_continuation(ledger, **PIN) == {**EXPECTED, "completed": True}


def test_matching_total_does_not_mask_swapped_prices(ledger):
    ledger.execute(PURCHASE.update().where(PURCHASE.c.id == 5).values(price=0.01))
    ledger.execute(PURCHASE.update().where(PURCHASE.c.id == 6).values(price=0.29))
    reject(ledger)


@pytest.mark.parametrize("changes", [
    dict(owner=""), dict(owner=" fixture-owner"), dict(run_id=""), dict(run_id="A" * 31),
    dict(run_id="g" * 32), dict(run_id="c" * 32), dict(budget_minor=21_000.0),
    dict(budget_minor=True), dict(budget_minor=22_500), dict(legacy_count=2.0),
    dict(legacy_count=True), dict(legacy_count=1), dict(legacy_max_id=4), dict(legacy_max_id=3.0),
    dict(legacy_cost_minor=123), dict(legacy_cost_minor=232.0),
])
def test_pins_are_exact(ledger, changes):
    reject(ledger, **changes)


def test_bad_run_id_even_when_pinned_and_no_new_purchases(ledger):
    bad = "not-hex-" * 4
    ledger.execute(EVENT.delete().where(EVENT.c.purchase_id > 3))
    ledger.execute(PURCHASE.delete().where(PURCHASE.c.id > 3))
    ledger.execute(RUN.update().values(run_id=bad, spent_minor=0, count=0))
    reject(ledger, run_id=bad)


def test_extra_run_is_not_hidden_by_id_filter(ledger):
    ledger.execute(RUN.insert().values(id=2, run_id="b" * 32, account_id=PIN["owner"], started_at=100,
                                       budget_minor=21_000, spent_minor=0, count=0))
    reject(ledger)


@pytest.mark.parametrize("changes", [
    dict(id=2), dict(account_id="other"), dict(run_id="b" * 32), dict(budget_minor=22_500),
    dict(spent_minor=-1), dict(spent_minor=31), dict(count=3), dict(count=-1),
    dict(started_at=0), dict(started_at=126), dict(started_at=float("inf")),
])
def test_invalid_run(ledger, changes):
    ledger.execute(RUN.update().values(**changes))
    reject(ledger)


def test_invalid_sqlite_boolean_is_not_truthy_completion(ledger):
    ledger.execute(text("UPDATE buyrun SET completed = 2"))
    reject(ledger)


@pytest.mark.parametrize("pid, changes", [
    (1, dict(account_id="other")), (3, dict(account_id="")), (3, dict(run_id=PIN["run_id"])),
    (3, dict(price=1.08)), (3, dict(price=1.091)), (3, dict(id=2)),
    (3, dict(buff_order_id="bill-5")), (3, dict(bill_order_id=" bill-6 ")),
    (3, dict(buff_sell_order_id="sale-6")), (5, dict(account_id="other")),
    (5, dict(run_id=None)), (5, dict(run_id="d" * 32)), (5, dict(platform="OTHER")),
    (5, dict(app_id=570)), (5, dict(goods_id=0)), (5, dict(batch_id="batch")),
    (5, dict(bill_order_id="other")), (5, dict(fulfillment="identity_conflict")),
    (5, dict(fulfillment="unexpected")), (5, dict(pending_receipt=False)), (5, dict(assetid="25")),
    (5, dict(price=0.291)), (5, dict(price=float("inf"))), (5, dict(price=-0.29)),
    (5, dict(name="different")), (5, dict(at=129)),
])
def test_invalid_or_conflicting_purchase(ledger, pid, changes):
    ledger.execute(PURCHASE.update().where(PURCHASE.c.id == pid).values(**changes))
    reject(ledger)


@pytest.mark.parametrize("column,key,other", [
    ("buff_order_id", "order_id", "bill-6"), ("buff_sell_order_id", "buff_sell_order_id", "sale-6"),
])
@pytest.mark.parametrize("value", ["", "0", " bad ", "x/y", None, "duplicate"])
def test_order_identity_even_if_event_agrees(ledger, column, key, other, value):
    value = other if value == "duplicate" else value
    ledger.execute(PURCHASE.update().where(PURCHASE.c.id == 5).values({column: value}))
    change_details(ledger, 5, **{key: value})
    reject(ledger)


def test_asset_claim_cannot_collide_with_archived_purchase(ledger):
    ledger.execute(PURCHASE.update().where(PURCHASE.c.id.in_([3, 5])).values(assetid="25"))
    ledger.execute(PURCHASE.update().where(PURCHASE.c.id == 5).values(
        fulfillment="received", pending_receipt=False))
    reject(ledger)


@pytest.mark.parametrize("asset", [None, "", "0", "025", "asset-name", "１２"])
def test_received_needs_an_unambiguous_steam_asset(ledger, asset):
    ledger.execute(PURCHASE.update().where(PURCHASE.c.id == 5).values(
        fulfillment="received", pending_receipt=False, assetid=asset))
    reject(ledger)


@pytest.mark.parametrize("changes", [
    dict(kind="received"), dict(source="legacy"), dict(precision="estimated"),
    dict(dedupe_key=None), dict(dedupe_key="purchase:55"), dict(occurred_at=None),
    dict(occurred_at=126), dict(recorded_at=124), dict(details="[]"), dict(details="invalid"),
])
def test_invalid_original_event(ledger, changes):
    ledger.execute(EVENT.update().where(EVENT.c.purchase_id == 5).values(**changes))
    reject(ledger)


@pytest.mark.parametrize("changes", [
    dict(buff_pay_method=50), dict(buff_pay_method=6), dict(buff_pay_method="49"),
    dict(buff_pay_method=49.0), dict(buff_pay_method=None), dict(run_id="d" * 32),
    dict(order_id="other"), dict(buff_sell_order_id="other"), dict(cost_minor=2),
    dict(cost_minor=True), dict(cost_minor=1.0), dict(name="other"), dict(quantity=2),
])
def test_exact_debit_event_including_channel_and_types(ledger, changes):
    change_details(ledger, 6, **changes)
    reject(ledger)


def test_missing_channel_and_duplicate_key_cannot_pass_as_49(ledger):
    where = EVENT.c.purchase_id == 5
    details = json.loads(ledger.scalar(select(EVENT.c.details).where(where)))
    details.pop("buff_pay_method")
    ledger.execute(EVENT.update().where(where).values(details=json.dumps(details)))
    reject(ledger)
    duplicate = '{"buff_pay_method":6,"buff_pay_method":49,' + json.dumps(details)[1:]
    ledger.execute(EVENT.update().where(where).values(details=duplicate))
    reject(ledger)


@pytest.mark.parametrize("extra_pid", [5, 99])
def test_duplicate_or_orphan_original(ledger, extra_pid):
    ledger.execute(EVENT.insert().values(purchase_id=extra_pid, kind="purchased", message="extra"))
    reject(ledger)


def test_matching_aggregate_does_not_hide_missing_per_item_proof(ledger):
    ledger.execute(EVENT.delete().where(EVENT.c.purchase_id == 5))
    ledger.execute(EVENT.insert().values(purchase_id=6, kind="purchased", message="extra"))
    reject(ledger)


def test_postgresql_psycopg_dialect_and_native_types_without_server(ledger):
    # Compile for the deployment dialect; execute the relational logic in memory.
    pg = Mock(closed=False, invalidated=False, dialect=psycopg.dialect())
    overrides = {}

    def execute(statement, params):
        assert isinstance(statement, TextClause)
        sql = str(statement.compile(dialect=pg.dialect))
        assert all("public." + name in sql for name in ("buyrun", "purchase", "tradeevent"))
        rows = []
        for row in ledger.execute(text(statement.text.replace("public.", "main.")), params).mappings():
            item = dict(row)
            item["completed"] = bool(item["completed"])
            item["pending_receipt"] = bool(item["pending_receipt"])
            item["price"] = Decimal(str(item["price"]))
            item.update(overrides)
            rows.append(item)
        return Mock(mappings=lambda: rows)

    pg.execute.side_effect = execute
    assert check_continuation(pg, **PIN) == EXPECTED
    for forbidden in (dict(completed=1), dict(completed="false"), dict(spent_minor=30.0),
                      dict(pending_receipt=1), dict(started_at=Decimal("NaN")),
                      dict(price=Decimal("NaN")), dict(price=Decimal("0.291"))):
        overrides.clear()
        overrides.update(forbidden)
        reject(pg)
