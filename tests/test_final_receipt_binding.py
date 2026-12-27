"""Local-only changes between receipt discovery, reservation and application."""

from unittest.mock import Mock

import pytest

from app import receive_flow
from app.services import receipt_reconciliation as receipt
from app.services import workers
from tests.test_buff_buyer_offer import STEAM_ID, order
from tests.test_receipt_ownership import OTHER, env, incoming, pending  # noqa: F401


def bind(purchase, history):
    purchase.update(buff_sell_order_id="sale", buff_pay_method=49)
    history.update(sell_order_id="sale", pay_method="49")


@pytest.mark.parametrize("local, remote, allowed", [
    ({}, {}, True),  # No original channel on a legacy purchase.
    ({"buff_sell_order_id": "sale"}, {"pay_method": 50}, True),
    ({"buff_pay_method": 49}, {"pay_method": 49}, False),
    ({"buff_pay_method": 49}, {"sell_order_id": "sale", "pay_method": 49}, False),
    ({"buff_pay_method": 49, "buff_sell_order_id": None}, {"sell_order_id": "sale", "pay_method": 49}, False),
    ({"buff_pay_method": 49, "buff_sell_order_id": ""}, {"sell_order_id": "sale", "pay_method": 49}, False),
])
def test_history_cannot_supply_missing_original_links(local, remote, allowed):
    assert bool(receipt.owned_orders([pending(**local)], [order(**remote)], STEAM_ID)) is allowed


@pytest.mark.parametrize("change", [
    "no sale", "no channel", "null sale", "null channel", "other sale", "other channel", "unchanged",
])
def test_channelled_steam_accept_requires_both_echoes_before_any_probe(incoming, change):
    x = incoming
    row = x.history[0]
    bind(x.rows[1], row)
    if change != "unchanged":
        mode, field = change.split()
        key = "sell_order_id" if field == "sale" else "pay_method"
        if mode == "no":
            row.pop(key)
        else:
            row[key] = None if mode == "null" else "50"
    expected = int(change == "unchanged")
    assert x.run() == expected
    assert x.accepted.call_count == x.steam_get.call_count == x.buyer.verify_session.call_count == expected
    assert x.buyer.get_purchase_history_orders.call_count == 1 + expected


@pytest.mark.parametrize("change", [
    {"id": "other"}, {"buyer_pay_time": 101}, {"state": "SUCCESS"}, {"error_text": "closed"},
    {"pay_method": 50}, {"sell_order_id": None}, {"price": "2.11"}, {"buyer_steamid": OTHER},
    {"has_sent_offer": False}, {"tradeofferid": "501"},
])
def test_steam_verification_cannot_detach_offer_from_paid_history(incoming, change):
    x = incoming
    bind(x.rows[1], x.history[0])
    x.buyer.get_purchase_history_orders.side_effect = lambda *_: x.history
    x.buyer.verify_session.side_effect = lambda *_: x.history[0].update(change) or True
    assert x.run() == 0
    x.accepted.assert_not_called()
    assert not x.updates and not receipt.has_accept_claim(["bill-1"], "500")


@pytest.mark.parametrize("change", [
    {"account_id": OTHER}, {"price": 2.11}, {"buff_order_id": "other"}, {"pending_receipt": False},
    {"buff_sell_order_id": "other"}, {"buff_pay_method": 6}, {"buff_pay_method": 49.0},
])
def test_steam_post_rechecks_the_ledger_after_durable_claim(monkeypatch, incoming, change):
    x = incoming
    bind(x.rows[1], x.history[0])
    original = dict(x.rows[1])
    claim = receive_flow._claim_accept

    def reserve(*args):
        result = claim(*args)
        x.rows[1].update(change)
        return result

    monkeypatch.setattr(receive_flow, "_claim_accept", reserve)
    assert x.run() == 0
    assert receipt.has_accept_claim(["bill-1"], "500")
    x.rows[1].update(original)
    assert x.run() == 0
    x.accepted.assert_not_called()
    assert not x.updates
    x.buyer.verify_session.assert_called_once()


@pytest.mark.parametrize("change", [
    {"sell_order_id": "another"}, {"pay_method": 50}, {"price": "2.11"},
    {"pay_channel_fee": "1"}, {"buyer_pay_time": 101}, {"error_text": "closed"},
])
def test_task_projection_cannot_hide_an_order_conflict(incoming, change):
    x = incoming
    bind(x.rows[1], x.history[0])
    x.task["items_to_trade"][0].update(change)
    assert x.run() == 0
    x.accepted.assert_not_called()
    x.steam_get.assert_not_called()
    x.buyer.verify_session.assert_not_called()


def test_offer_expiring_during_verification_is_not_accepted(monkeypatch, incoming):
    x = incoming
    now = receipt.time.time()
    x.steam["expiration_time"] = int(now) + 5

    def verify(_game):
        monkeypatch.setattr(receipt.time, "time", lambda: now + 6)
        return True

    x.buyer.verify_session.side_effect = verify
    assert x.run() == 0
    x.accepted.assert_not_called()
    assert not receipt.has_accept_claim(["bill-1"], "500")


@pytest.mark.parametrize("change", [
    {"state": "CLOSED"}, {"error_text": "closed"}, {"buyer_send_offer_timeout": 0},
    {"pay_expire_timeout": 0}, {"buyer_pay_time": 0}, {"pay_method": None}, {"price": "2.12"},
    {"sell_order_id": "another"}, {"buyer_steamid": OTHER}, {"has_sent_offer": 0},
    "replace", "elapsed", "claimed", "unchanged",
])
def test_buyer_offer_checks_the_same_live_bill_at_handoff(monkeypatch, env, change):
    rows, *_ = env
    history = [order()]
    bind(rows[0], history[0])
    buyer = Mock(verified_steam_id=STEAM_ID)
    buyer.get_purchase_history_orders.return_value = history
    buyer.send_buyer_offer.return_value = {"submitted": True}
    marked = Mock(return_value=True)
    monkeypatch.setattr(receipt, "mark_missed_offer_started", marked)
    now = receipt.time.monotonic()

    def verify(_game):
        if change == "replace":
            history[:] = [dict(history[0], buyer_pay_time=history[0]["buyer_pay_time"] + 1)]
        elif change == "elapsed":
            monkeypatch.setattr(receipt.time, "monotonic", lambda: now + 241)
        elif change == "claimed":
            monkeypatch.setattr(receipt, "has_accept_claim", Mock(return_value=True))
        elif isinstance(change, dict):
            history[0].update(change)
        return True

    buyer.verify_session.side_effect = verify
    receipt.reconcile_receipts_once(buyer)
    buyer.verify_session.assert_called_once_with("csgo")
    buyer.get_purchase_history_orders.assert_called_once_with("csgo", ["bill-1"])
    assert buyer.send_buyer_offer.call_count == int(change == "unchanged")
    assert marked.call_count == int(change == "unchanged")
    if change == "unchanged":
        marked.assert_called_once_with(rows[0])
        assert buyer.send_buyer_offer.call_args.args[-2:] == ("sale", 49)


@pytest.mark.parametrize("change", [
    {"state": "REFUNDED"}, {"pay_method": 50}, {"sell_order_id": "other"}, {"buyer_pay_time": 105},
])
def test_steam_evidence_cannot_turn_a_changed_order_into_a_receipt_or_refund(incoming, change):
    x = incoming
    row = x.history[0]
    bind(x.rows[1], row)
    row["state"] = "SUCCESS"
    x.buyer.get_purchase_history_orders.side_effect = lambda *_: x.history
    x.evidence.side_effect = lambda *_: row.update(change) or {"mappings": [x.proof]}
    receipt.reconcile_receipts_once(x.buyer, lambda: (True, [x.item], ""))
    x.evidence.assert_called_once()
    receipt._archive_closed.assert_not_called()
    receipt.db_apply_receipt_reconciliation.assert_not_called()


@pytest.mark.parametrize("when", ["before archive", "after archive", "unchanged"])
def test_refund_rechecks_safety_on_both_sides_of_archive(monkeypatch, env, when):
    rows, *_ = env
    row = order(state="REFUNDED")
    bind(rows[0], row)
    buyer = Mock()
    buyer.get_purchase_history_orders.return_value = [row]

    def stop():
        monkeypatch.setattr(workers, "_buff_background_request_is_safe", lambda: False)

    if when == "before archive":
        def latest():
            stop()
            return rows

        buyer.get_purchase_history_orders.side_effect = lambda *_: (
            monkeypatch.setattr(receipt, "get_purchases", latest) or [row])
    elif when == "after archive":
        receipt._archive_closed.side_effect = lambda _: stop()
    receipt.reconcile_receipts_once(buyer)
    assert receipt._archive_closed.call_count == int(when != "before archive")
    assert receipt.db_apply_receipt_reconciliation.call_count == int(when == "unchanged")
    buyer.verify_session.assert_not_called()


@pytest.mark.parametrize("change", ["sale", "channel", "downgrade", "unchanged"])
def test_unknown_steam_result_cannot_settle_against_replaced_original_links(incoming, change):
    x = incoming
    purchase, row = x.rows[1], x.history[0]
    bind(purchase, row)
    x.accepted.return_value = None
    x.buyer.get_purchase_history_orders.side_effect = lambda *_: x.history
    assert x.run() == 0
    row["state"] = "SUCCESS"
    if change == "sale":
        purchase["buff_sell_order_id"] = row["sell_order_id"] = "another"
    elif change == "channel":
        purchase["buff_pay_method"] = row["pay_method"] = 6
    elif change == "downgrade":
        purchase.pop("buff_pay_method")
        row.pop("pay_method")
    result = receipt.reconcile_receipts_once(x.buyer, x.scan)
    assert result["received"] == int(change == "unchanged")
    assert receipt.db_apply_receipt_reconciliation.call_count == result["received"]
    x.accepted.assert_called_once()
    x.buyer.verify_session.assert_called_once()


@pytest.mark.parametrize("next_action", ["steam", "buyer", "receipt", "refund"])
def test_replacing_the_bill_cannot_detach_an_unknown_claim_from_its_purchase(incoming, next_action):
    x = incoming
    purchase, row = x.rows[1], x.history[0]
    x.accepted.return_value = None
    x.buyer.get_purchase_history_orders.side_effect = lambda *_: x.history
    assert x.run() == 0
    purchase["buff_order_id"] = row["id"] = "replacement"
    if next_action == "steam":
        x.task["tradeofferid"] = x.steam["tradeofferid"] = row["tradeofferid"] = "501"
        assert x.run() == 0
    else:
        if next_action == "buyer":
            x.history[:] = [order(id="replacement", _market_hash_name=purchase["name"])]
        else:
            row["state"] = "SUCCESS" if next_action == "receipt" else "REFUNDED"
        receipt.reconcile_receipts_once(x.buyer, x.scan)
    assert x.accepted.call_count == x.buyer.verify_session.call_count == 1
    x.buyer.send_buyer_offer.assert_not_called()
    receipt.db_apply_receipt_reconciliation.assert_not_called()
    receipt._archive_closed.assert_not_called()


@pytest.mark.parametrize("sale", ["first", "other"])
def test_legacy_claim_remembers_the_observed_sale_without_inventing_a_channel(incoming, sale):
    x = incoming
    x.history[0]["sell_order_id"] = "first"
    x.buyer.get_purchase_history_orders.side_effect = lambda *_: x.history
    x.accepted.return_value = None
    assert x.run() == 0
    x.history[0].update(state="SUCCESS", sell_order_id=sale)
    result = receipt.reconcile_receipts_once(x.buyer, x.scan)
    assert result["received"] == int(sale == "first")
    assert receipt.db_apply_receipt_reconciliation.call_count == result["received"]
    x.accepted.assert_called_once()


@pytest.mark.parametrize("action", ["receipt", "refund"])
def test_explicit_buff_account_conflict_blocks_passive_application_without_login(incoming, action):
    x = incoming
    x.history[0]["state"] = "SUCCESS" if action == "receipt" else "REFUNDED"
    x.buyer.verified_steam_id = OTHER
    receipt.reconcile_receipts_once(x.buyer, lambda: (True, [x.item], ""))
    receipt.db_apply_receipt_reconciliation.assert_not_called()
    receipt._archive_closed.assert_not_called()
    x.buyer.verify_session.assert_not_called()
