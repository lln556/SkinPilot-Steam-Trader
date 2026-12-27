"""Advisory comparison only, using the original in-memory legacy fixture."""
import json
from dataclasses import replace

import pytest

from tests.test_legacy_handoff import NOW, change, evidence, h, ledger  # noqa: F401


def _edit_original(conn, pid, **fields):
    details = json.loads(conn.exec_driver_sql(
        "SELECT details FROM tradeevent WHERE purchase_id=? AND kind='purchased'", (pid,)
    ).scalar_one())
    conn.exec_driver_sql(
        "UPDATE tradeevent SET details=? WHERE purchase_id=? AND kind='purchased'",
        (json.dumps({**details, **fields}), pid),
    )


@pytest.mark.parametrize("pid,fields", [
    (2, {"buff_pay_method": 49, "run_id": "new-round", "buff_sell_order_id": "sell-2"}),
    (3, {"buff_pay_method": 6, "run_id": None, "buff_sell_order_id": "sell-3"}),
    (1, {"buff_pay_method": 49, "run_id": None, "buff_sell_order_id": "other"}),
    (1, {"buff_pay_method": None}),
    (2, {"buff_sell_order_id": "sell-2"}),
    (3, {"run_id": None}),
])
def test_new_or_partial_receipt_is_not_a_legacy_original(h, ledger, evidence, pid, fields):
    # Even the opening prefix and an archived refund must have unmixed provenance.
    read = lambda: evidence
    reviewed = h.pin(ledger, read)
    assert isinstance(reviewed, h.Pin)
    _edit_original(ledger, pid, **fields)
    assert h.pin(ledger, read) is h.Verdict.MIGRATED
    assert h.precheck(ledger, read, expected=reviewed) is h.Verdict.MIGRATED


def test_matching_blank_item_is_not_an_original_receipt(h, ledger, evidence):
    ledger.exec_driver_sql("UPDATE purchase SET name=' ' WHERE id=2")
    _edit_original(ledger, 2, name=" ")
    assert h.pin(ledger, lambda: evidence) is h.Verdict.EVENTS


def test_global_event_slot_is_not_a_purchase_link(h, ledger, evidence):
    ledger.exec_driver_sql("UPDATE purchase SET id=0 WHERE id=1")
    ledger.exec_driver_sql("UPDATE tradeevent SET purchase_id=0, dedupe_key='purchase:0' WHERE purchase_id=1")
    assert h.pin(ledger, lambda: evidence) is h.Verdict.EVENTS


def test_corrupt_text_price_is_not_a_numeric_charge(h, ledger, evidence):
    # SQLite can retain this as TEXT; Decimal alone would silently ignore '_'.
    ledger.exec_driver_sql("UPDATE purchase SET price='2_7.62' WHERE id=2")
    assert h.pin(ledger, lambda: evidence) is h.Verdict.AMOUNT


def test_non_json_constant_cannot_hide_in_a_receipt_extension(h, ledger, evidence):
    _edit_original(ledger, 2, metadata={"amount": float("nan")})
    assert h.pin(ledger, lambda: evidence) is h.Verdict.EVENTS


def test_duplicate_original_event_id_on_incomplete_restore(h, ledger, evidence):
    # A damaged table may have all the expected columns but no PK constraint.
    ledger.exec_driver_sql("ALTER TABLE tradeevent RENAME TO previous")
    ledger.exec_driver_sql("CREATE TABLE tradeevent AS SELECT * FROM previous")
    ledger.exec_driver_sql("UPDATE tradeevent SET id='same' WHERE purchase_id IN (1, 3)")
    assert h.pin(ledger, lambda: evidence) is h.Verdict.EVENTS


def test_temporary_copy_cannot_hide_a_lost_original(h, ledger, evidence):
    reviewed = h.pin(ledger, lambda: evidence)
    ledger.exec_driver_sql("CREATE TEMP TABLE TradeEvent AS SELECT * FROM main.tradeevent")
    ledger.exec_driver_sql("DELETE FROM main.tradeevent WHERE purchase_id=2")
    assert h.precheck(ledger, lambda: evidence, expected=reviewed) is h.Verdict.EVENTS


@pytest.mark.parametrize("index", [0, 1])
def test_second_read_cannot_replace_typed_payment_with_its_wire_value(h, ledger, evidence, index):
    reviewed = h.pin(ledger, lambda: evidence)
    orders = list(evidence.cut.orders)
    orders[index] = replace(orders[index], state=orders[index].state.value)
    unverified = change(evidence, "cut", orders=tuple(orders))
    assert h.pin(ledger, lambda: unverified) is h.Verdict.ORDERS
    reads = iter((evidence, unverified))
    assert h.precheck(ledger, lambda: next(reads), expected=reviewed) is h.Verdict.ORDERS


def test_one_id_is_not_both_original_grant_and_explicit_handoff(h, ledger, evidence):
    same_id = change(evidence, "cut", handoff_id=evidence.grant.grant_id)
    assert h.pin(ledger, lambda: same_id) is h.Verdict.MISSING_HANDOFF


@pytest.mark.parametrize("claims,reason", [
    ((("original-authorization", "transfer-a"),), "REPLAY"),
    ((("old-transfer", "transfer-a"),), "REPLAY"),
    ((("original-authorization", "old-grant"),), "REPLAY"),
    ((("old", "old"),), "JOURNAL"),
    ((("old-transfer", "old-grant"), ("old-grant", "another")), "JOURNAL"),
])
def test_swapping_claim_columns_cannot_recycle_an_id(h, ledger, evidence, claims, reason):
    reviewed = h.pin(ledger, lambda: evidence)
    conflict = change(evidence, "live", claims=claims)
    assert h.pin(ledger, lambda: conflict) is h.Verdict[reason]
    reads = iter((evidence, conflict))
    assert h.precheck(ledger, lambda: next(reads), expected=reviewed) is h.Verdict[reason]


def _add_event(conn, recorded_at, occurred_at=None):
    conn.exec_driver_sql(
        "INSERT INTO tradeevent (id, purchase_id, kind, message, recorded_at, occurred_at, "
        "precision, source, details) VALUES ('follow-up', 2, 'record_updated', 'synthetic', "
        "?, ?, 'exact', 'application', '{}')", (recorded_at, occurred_at),
    )


@pytest.mark.parametrize("recorded,occurred", [(NOW - 1, None), (NOW - 3, NOW - 1)])
def test_post_freeze_activity_invalidates_even_the_first_pin(h, ledger, evidence, recorded, occurred):
    _add_event(ledger, recorded, occurred)
    assert h.pin(ledger, lambda: evidence) is h.Verdict.STALE


def test_followup_recorded_before_it_happened_is_not_a_clean_cut(h, ledger, evidence):
    _add_event(ledger, NOW - 4, NOW - 3)
    assert h.pin(ledger, lambda: evidence) is h.Verdict.STALE


def test_purchase_key_still_requires_an_original_even_under_a_different_kind(h, ledger, evidence):
    _add_event(ledger, NOW - 3)
    ledger.exec_driver_sql("UPDATE tradeevent SET dedupe_key='purchase:999' WHERE id='follow-up'")
    assert h.pin(ledger, lambda: evidence) is h.Verdict.EVENTS


def test_other_events_are_pinned_but_never_counted_as_original_debits(h, ledger, evidence):
    _add_event(ledger, NOW - 3)
    # A later note is neither an original channel nor another purchase.
    ledger.exec_driver_sql("UPDATE tradeevent SET details=? WHERE id='follow-up'",
                           (json.dumps({"buff_pay_method": 49}),))
    sample = change(evidence, "live", claims=(("earlier-transfer", "earlier-grant"),))
    read = lambda: sample
    reviewed = h.pin(ledger, read)
    assert isinstance(reviewed, h.Pin)
    assert h.precheck(ledger, read, expected=reviewed) is h.Verdict.MATCHED_NOT_AUTHORIZED
    ledger.exec_driver_sql("UPDATE tradeevent SET details='{\"edited\":true}' WHERE id='follow-up'")
    assert h.precheck(ledger, read, expected=reviewed) is h.Verdict.DRIFT


def test_same_transaction_change_during_final_read_is_not_a_stable_snapshot(h, ledger, evidence):
    reviewed = h.pin(ledger, lambda: evidence)

    def observations():
        yield evidence
        # Same SQLite transaction, same evidence, different ledger since the SELECT.
        ledger.exec_driver_sql("UPDATE purchase SET assetid='changed' WHERE id=1")
        yield evidence

    reads = observations()
    assert h.precheck(ledger, lambda: next(reads), expected=reviewed) is h.Verdict.DRIFT
