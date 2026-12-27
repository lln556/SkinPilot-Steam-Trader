"""Only the exact checkout can be paid, refunded or released. Synthetic evidence only."""
from unittest.mock import Mock

import pytest

from app import database, pipeline_steps as steps
from app.services import buff_checkout_guard as guard, buff_reconciliation as recovery
from app.services.buff_client import BuffClient
from buff.buyer import BuffBuyer
from test_buff_automatic_payment import AutoClient, isolated  # noqa: F401
from test_buff_purchase_flow_safety import _checkout_args, _item
from test_payment_ownership import PAID, STEAM_ID, history, purchase  # noqa: F401
from test_unattended_run import ledger  # noqa: F401


def prepare(**fields):
    buyer = object.__new__(BuffBuyer)
    buyer.pay_method, buyer.steam_id = 49, STEAM_ID
    methods = [dict(value=m, btn_clickable=True, pay_fee_rate=0, free_password=True) for m in (49, 6)]
    preview = {"code": "OK", "data": dict(pay_methods=methods, **fields)}
    buyer.preview_buy = Mock(return_value=preview)
    buyer.create_order = Mock(return_value={"created": True})
    client = object.__new__(BuffClient)
    client._pay_method_id = 49
    client._run = lambda action: action(buyer)
    return client, buyer


@pytest.mark.parametrize("fields", [
    {"sell_order_id": "private-id"}, {"goods_id": 99}, {"quantity": 2}, {"game": "dota2"},
    {"buyer_steamid": "private-id"}, {"asset_info": {"appid": 570}},
])
def test_wrong_preview_fails_before_intent_and_does_not_publish_external_fields(fields):
    client, buyer = prepare(**fields)
    result = client.prepare_single_buy("csgo", 123, "sell", "10")
    assert not result["success"] and not result["created"] and "preview" not in result
    assert result["payment_capability"] == {"eligible": False, "reason": "preview_mismatch"}
    assert "private-id" not in str(result)
    buyer.preview_buy.assert_called_once()
    buyer.create_order.assert_not_called()


@pytest.mark.parametrize("when", ["before_preview", "before_create"])
def test_configured_channel_cannot_change_between_client_and_buyer(when):
    client, buyer = prepare()
    if when == "before_preview":
        buyer.pay_method = 6
    prepared = client.prepare_single_buy("csgo", 123, "sell", "10")
    if when == "before_create":
        assert prepared["success"]
        buyer.pay_method = 6
        result = client.create_order("csgo", 123, "sell", "10", preview=prepared["preview"])
        assert not result["created"] and result["code"] == "BUY_CANCELLED"
    else:
        assert not prepared["success"] and not prepared["created"]
    buyer.create_order.assert_not_called()


@pytest.mark.parametrize("terminal", [dict(paid=True), dict(closed=True), dict(closed=True, refunded=True)])
@pytest.mark.parametrize("fields,code", [
    ({"sell_order_id": "sell"}, "PAY_CHANNEL_UNVERIFIED"),
    ({"pay_method": "49"}, "SELL_LINK_UNVERIFIED"),
    ({}, "SELL_LINK_UNVERIFIED"),
])
def test_new_order_missing_evidence_neither_spends_nor_unlocks(isolated, terminal, fields, code):
    from app.routes.status import api_status
    client = AutoClient()
    proof = dict(order_id="bill-auto", buyer_steamid=client.verified_steam_id, goods_id=123, price="10", **terminal, **fields)
    client.get_order_payment = Mock(return_value=proof)
    args, prompts, purchases = _checkout_args()
    with pytest.raises(steps.PurchaseOrderCreatedPending):
        steps.lock_and_confirm_payment(client, _item([{"id": "sell", "price": "10"}]), isolated, **args)
    gate = guard.get_unresolved_checkout()
    assert gate["stage"] == "order_created_pending" and gate["review_code"] == code
    assert api_status()["checkout"]["review_code"] == code and recovery.can_auto_check(gate)
    assert not prompts and not purchases and not client.shipping_calls
    assert client.lock_calls == client.get_order_payment.call_count == 1
    assert recovery.payment_matches(client, gate, dict(proof, sell_order_id="sell", pay_method=49), "csgo")


@pytest.mark.parametrize("channel", [6, 49])
def test_delayed_read_requires_both_echoes_in_one_row_even_after_restart(purchase, monkeypatch, channel):
    intent = purchase.pending(pay_method=channel)
    clock = [1700000000]
    from types import SimpleNamespace
    monkeypatch.setattr(recovery, "time", SimpleNamespace(time=lambda: clock[0]))
    from test_buff_request_policy import user_info_response
    purchase.session.responses.extend([
        history(dict(PAID, pay_method=channel)), user_info_response(),
        history(dict(PAID, sell_order_id="sell")), user_info_response(),
        history(dict(PAID, sell_order_id="sell", pay_method=str(channel), has_sent_offer=True)),
    ])
    for expected in ("SELL_LINK_UNVERIFIED", "PAY_CHANNEL_UNVERIFIED"):
        assert not recovery.reconcile_single_payment(intent)["ok"]
        held = guard.get_unresolved_checkout()
        assert held["review_code"] == expected and held["intent_id"] == intent
        assert not database.db_get_purchases() and not purchase.posts()
        calls = len(purchase.session.calls)
        assert not recovery.reconcile_single_payment(intent)["ok"]
        assert len(purchase.session.calls) == calls
        clock[0] += 61
    assert recovery.reconcile_single_payment(intent)["ok"]
    assert not guard.get_unresolved_checkout() and not purchase.posts()
    assert [row["buff_pay_method"] for row in database.db_get_purchases()] == [channel]


def test_legacy_order_does_not_acquire_a_channel_from_current_settings(purchase):
    assert purchase.check("delayed", PAID)["ok"]
    record, = database.db_get_purchases()
    assert "buff_pay_method" not in record
