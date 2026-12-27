"""Contradictions must not turn a BUFF reply into a receipt or another write."""
from unittest.mock import Mock

import pytest

from app import pipeline_steps as steps
from app.services import buff_checkout_guard as guard
from buff import BuffWriteResultUnknown
from buff.buyer import BuffBuyer
from test_buff_automatic_payment import AutoClient, history_item, isolated, lookup  # noqa: F401
from test_buff_buyer_offer import client, order, send
from test_buff_purchase_flow_safety import _checkout_args, _item
from test_buff_request_policy import FakeResponse, FakeSession, STEAM_ID, checkout_responses, no_wait_policy


@pytest.mark.parametrize("change", [
    {"sell_order_id": "different"}, {"goods_id": 2}, {"id": " bill-1 "}, {"order_id": "another"},
    {"pay_channel_fee": "0.02"}, {"price_with_pay_fee": "10.01"}, {"price": None},
    {"pay_method": 50}, {"price": "1_0.0"}, {"sell_order_id": None},
    {"price": "11.00"}, {"buyer_steamid": "another"}, {"quantity": 2},
    {"asset_info": {"goods_id": 2}}, {"asset_info": {"sell_order_id": "different"}},
])
def test_created_reply_with_conflicting_reference_is_unknown_and_never_retried(change):
    response = {"code": "OK", "data": {"id": "bill-1", **change}}
    session = FakeSession(*checkout_responses(FakeResponse(response)))
    buyer = BuffBuyer("session=s; csrf_token=c", session=session, request_policy=no_wait_policy())
    created = []
    with pytest.raises(BuffWriteResultUnknown) as exc:
        buyer.create_order("csgo", 1, "sell-order", "10.00", on_created=created.append)
    assert not created
    assert [c[0] for c in session.calls] == ["GET", "GET", "POST"]
    if "id" not in change:
        assert exc.value.order_id == "bill-1"


@pytest.mark.parametrize("state", ["SUCCESS", "TO_DELIVER", "REFUNDED", "CLOSED"])
def test_explicit_null_seller_is_a_distinct_blocked_result(state):
    fields = {"sell_order_id": None, "state": state, "pay_method": 50}
    proof = lookup(history_item(**fields))
    assert not proof["paid"] and not proof.get("closed")
    assert proof["identity_conflict"] and proof["review_code"] == "SELL_LINK_UNVERIFIED"
    other = lookup(history_item(**fields, buyer_steamid="different"))
    assert other["identity_conflict"] and "review_code" not in other


@pytest.mark.parametrize("asset", [{"sell_order_id": "other"}, {"goods_id": 999}])
def test_nested_disagreement_blocks_history_and_final_offer(monkeypatch, tmp_path, asset):
    from buff import buyer_offer

    monkeypatch.setattr(buyer_offer, "_JOURNAL_PATH", tmp_path / "offers.json")
    proof = lookup(history_item(sell_order_id="s1", asset_info=asset))
    assert not proof["paid"] and proof["identity_conflict"]
    buyer, calls = client(monkeypatch, orders=[order(sell_order_id="s1", asset_info=asset)])
    assert not send(buyer, sell_order_id="s1")["submitted"]
    assert not calls and not buyer_offer._JOURNAL_PATH.exists()


def test_null_seller_remains_a_single_pending_checkout_without_payment_prompt(isolated):
    from app.routes.status import api_status

    buyer = AutoClient()
    proof = lookup(history_item(sell_order_id=None, pay_method=50, state="TO_DELIVER"))
    buyer.get_order_payment = Mock(return_value=proof)
    args, prompts, purchases = _checkout_args()
    with pytest.raises(steps.PurchaseOrderCreatedPending, match="卖单号"):
        steps.lock_and_confirm_payment(buyer, _item([{"id": "sell", "price": "10.00"}]), isolated, **args)
    assert buyer.lock_calls == buyer.get_order_payment.call_count == 1
    assert not prompts and not purchases and not buyer.shipping_calls
    saved = guard.get_unresolved_checkout()
    assert saved["review_code"] == "SELL_LINK_UNVERIFIED" and saved["stage"] == "order_created_pending"
    status = api_status()["checkout"]
    assert status["review_code"] == "SELL_LINK_UNVERIFIED" and status["auto_check"]
    assert "order_id" not in status and "sell_order_id" not in status
    guard.update_checkout(expected_intent_id=saved["intent_id"], review_code="private fixture")
    assert "private fixture" not in str(api_status()["checkout"])


def test_prepared_preview_cannot_skip_final_channel_review():
    buyer = object.__new__(BuffBuyer)
    buyer.pay_method, buyer.steam_id = 49, STEAM_ID
    buyer._make_request = Mock(return_value={"code": "OK", "data": {"id": "should-not-exist"}})
    base = {"value": 49, "btn_clickable": True, "pay_fee_rate": 0, "free_password": True}
    preview = {"code": "OK", "data": {"pay_methods": [base, {"value": "049", "free_password": False}]}}
    result = buyer.create_order("csgo", 1, "sell-order", "10.00", preview=preview)
    assert result["created"] is False and result["code"] == "PAY_METHOD_UNAVAILABLE"
    buyer._make_request.assert_not_called()


@pytest.mark.parametrize("extra", [{"pay_channel_fee": "0.01"}, {"price_with_pay_fee": "12"},
                                    {"price": "10e0"}, {"pay_channel_fee": False}])
def test_unexpected_charge_cannot_be_marked_paid(extra):
    proof = lookup(history_item(**extra))
    assert proof.get("identity_conflict") and not proof["paid"]


def test_matching_create_echo_is_journalled_once():
    detail = dict(id="bill-1", order_id="bill-1", pay_method="49", buyer_steamid=STEAM_ID,
                  sell_order_id="sell-order", price="10.00", goods_id=1, price_with_pay_fee=10,
                  pay_channel_fee="0.00", asset_info={"goods_id": "1", "sell_order_id": "sell-order"})
    session = FakeSession(*checkout_responses(FakeResponse({"code": "OK", "data": detail})))
    buyer = BuffBuyer("session=s; csrf_token=c", session=session, request_policy=no_wait_policy())
    created = []
    result = buyer.create_order("csgo", 1, "sell-order", "10.00", on_created=created.append)
    assert result["success"] and created == ["bill-1"]


def test_returned_method_is_available_for_original_intent_not_inferred():
    assert lookup(history_item(pay_method=50))["pay_method"] == 50
    assert "pay_method" not in lookup(history_item())


@pytest.mark.parametrize("returned", [50, "50", 6, True, 49.0, None, " 49"])
def test_other_payment_channel_cannot_authorize_fulfillment(isolated, returned):
    buyer = AutoClient()
    proof = dict(order_id="bill-auto", sell_order_id="sell", buyer_steamid=buyer.verified_steam_id,
                 goods_id=_item([])["goods_id"], price="10.00", paid=True, pay_method=returned)
    buyer.get_order_payment = Mock(return_value=proof)
    args, prompts, purchases = _checkout_args()
    with pytest.raises(steps.PurchaseOrderCreatedPending, match="渠道"):
        steps.lock_and_confirm_payment(buyer, _item([{"id": "sell", "price": "10.00"}]), isolated, **args)
    saved = guard.get_unresolved_checkout()
    assert saved["pay_method"] == 49 and saved["stage"] == "identity_conflict"
    assert not prompts and not purchases and not buyer.shipping_calls
    assert buyer.lock_calls == buyer.get_order_payment.call_count == 1


@pytest.mark.parametrize("method", ["alipay_typo", 49, None, "", "50"])
def test_unknown_config_cannot_fall_back_to_alipay(isolated, method):
    buyer = AutoClient()
    isolated["buff"]["pay_method"] = method
    args, prompts, purchases = _checkout_args()
    result = steps.lock_and_confirm_payment(buyer, _item([{"id": "sell", "price": "10.00"}]), isolated, **args)
    assert result is steps.SKIP_VERIFICATION_FAILED
    assert not buyer.lock_calls and not prompts and not purchases and not guard.get_unresolved_checkout()


@pytest.mark.parametrize("code", ["BUY_CANCELLED", "Login Required"])
def test_wire_response_is_not_local_cancellation_or_definitive_no_write(code):
    response = {"code": code, "data": {"id": "bill-1"}}
    session = FakeSession(*checkout_responses(FakeResponse(response)))
    buyer = BuffBuyer("session=s; csrf_token=c", session=session, request_policy=no_wait_policy())
    with pytest.raises(BuffWriteResultUnknown) as exc:
        buyer.create_order("csgo", 1, "sell-order", "10.00")
    assert exc.value.order_id == "bill-1" and [c[0] for c in session.calls] == ["GET", "GET", "POST"]


def test_terminal_unknown_and_omitted_channels_cannot_hide_null_sell_or_changed_channel(isolated):
    from app.services import buff_reconciliation as recovery
    from app.routes.status import api_status

    buyer = AutoClient()
    row = history_item(sell_order_id=None, pay_method=50, state="SUCCESS", pay_expire_timeout=None)
    proof = lookup(row)
    assert proof["review_code"] == "SELL_LINK_UNVERIFIED" and proof["pay_method"] == 50
    buyer.get_order_payment = Mock(return_value=proof)
    args, _, purchases = _checkout_args()
    with pytest.raises(steps.PurchaseOrderCreatedPending, match="卖单号"):
        steps.lock_and_confirm_payment(buyer, _item([{"id": "sell", "price": "10.00"}]), isolated, **args)
    saved = guard.get_unresolved_checkout()
    assert saved["review_code"] == "SELL_LINK_UNVERIFIED"
    guard.update_checkout(expected_intent_id=saved["intent_id"], require_channel_echo=False)
    saved = guard.get_unresolved_checkout()
    assert saved["require_channel_echo"] is True
    later = dict(order_id="bill-auto", sell_order_id="sell", buyer_steamid=buyer.verified_steam_id,
                 goods_id=123, price="10.00", paid=True)
    assert not recovery.payment_matches(buyer, saved, later, "csgo")
    assert recovery.payment_matches(buyer, saved, dict(later, pay_method=49), "csgo")
    assert not recovery.payment_matches(buyer, saved, dict(later, pay_method=50), "csgo")
    assert "渠道" in recovery.hold_unconfirmed_payment(saved, dict(later, pay_method=50))
    assert api_status()["checkout"]["review_code"] == "PAY_CHANNEL_CONFLICT"
    assert not purchases and not buyer.shipping_calls


def test_numeric_sell_and_matching_asset_echo_are_not_post_conflicts():
    response = {"code": "OK", "data": {"id": "bill-1", "asset_info": {"goods_id": 1}}}
    session = FakeSession(*checkout_responses(FakeResponse(response)))
    buyer = BuffBuyer("session=s; csrf_token=c", session=session, request_policy=no_wait_policy())
    assert buyer.create_order("csgo", 1, 123, "10.00")["success"]
    import json
    assert json.loads(session.calls[-1][2]["data"])["sell_order_id"] == "123"


@pytest.mark.parametrize("where", ["channel", "body"])
@pytest.mark.parametrize("patch", [{"pay_channel_fee": "0.01"}, {"price_with_pay_fee": "10.01"},
                                   {"price": "11"}, {"pay_channel_fee": False}])
def test_fee_or_price_echo_vetoes_before_intent_and_again_before_post(where, patch):
    from app.services.buff_client import BuffClient
    buyer = object.__new__(BuffBuyer)
    buyer.pay_method, buyer.steam_id = 49, STEAM_ID
    buyer._make_request = Mock(return_value={"code": "OK", "data": {"id": "not-expected"}})
    channel = {"value": 49, "btn_clickable": True, "pay_fee_rate": 0, "free_password": True}
    data = {"pay_methods": [channel]}
    (channel if where == "channel" else data).update(patch)
    preview = {"code": "OK", "data": data}
    buyer.preview_buy = Mock(return_value=preview)
    app_client = object.__new__(BuffClient)
    app_client._run = lambda action: action(buyer)
    result = app_client.prepare_single_buy("csgo", 1, "sell-order", "10.00")
    assert not result["success"] and not result["payment_capability"]["eligible"]
    assert not buyer.create_order("csgo", 1, "sell-order", "10.00", preview=preview)["created"]
    buyer._make_request.assert_not_called()


@pytest.mark.parametrize("channel", [6, "50", 49.0, None])
def test_observed_channel_contradiction_blocks_receipt_and_final_buyer_offer(monkeypatch, tmp_path, channel):
    from app.services import receipt_reconciliation as receipt
    from buff import buyer_offer
    from test_case_receipt_reconciliation import case
    p, row, _, _ = case()
    p["buff_sell_order_id"] = row["sell_order_id"] = "s1"
    assert not receipt.owned_orders([dict(p, buff_pay_method=49)], [dict(row, pay_method=channel)], "buyer")
    assert receipt.owned_orders([dict(p, buff_pay_method=49)], [dict(row, pay_method="49")], "buyer")
    assert not receipt.owned_orders([dict(p, buff_pay_method=None)], [row], "buyer")
    monkeypatch.setattr(buyer_offer, "_JOURNAL_PATH", tmp_path / "offers.json")
    buyer, calls = client(monkeypatch, orders=[order(sell_order_id="s1", pay_method=channel)])
    assert not send(buyer, sell_order_id="s1", pay_method=49)["submitted"]
    assert not calls and not buyer_offer._JOURNAL_PATH.exists()


@pytest.mark.parametrize("method", [None, True, 49.0, "49", 6, 49])
def test_original_purchase_channel_is_bound_to_the_original_intent(method):
    from app.services.buff_reconciliation import recorded_purchase_matches
    original = dict(account_id=STEAM_ID, run_id="run", goods_id=123, app_id=730, platform="BUFF", price=10)
    checkout = dict(original, order_id="order", sell_order_id="sell", pay_method=49)
    record = dict(original, buff_order_id="order", buff_sell_order_id="sell")
    assert recorded_purchase_matches(checkout, [record])
    assert recorded_purchase_matches(checkout, [dict(record, buff_pay_method=method)]) is (
        type(method) is int and method == 49)


def test_policy_change_after_preview_precedes_channel_validation():
    buyer = object.__new__(BuffBuyer)
    buyer.preview_buy = Mock(return_value={"code": "OK", "data": {}})
    buyer._make_request = Mock(side_effect=AssertionError("POST must not be invoked"))
    current = Mock(return_value=False)
    result = buyer.create_order("csgo", 1, "sell", "10.00", can_create=current)
    assert not result["created"] and result["code"] == "BUY_CANCELLED"
    current.assert_called_once_with()
    buyer._make_request.assert_not_called()


def test_missing_buyer_channel_is_not_a_permission_or_exception():
    buyer = object.__new__(BuffBuyer)
    buyer._make_request = Mock(side_effect=AssertionError("POST must not be invoked"))
    channel = {"value": 49, "btn_clickable": True, "pay_fee_rate": 0, "free_password": True}
    preview = {"code": "OK", "data": {"pay_methods": [channel]}}
    result = buyer.create_order("csgo", 1, "sell", "10.00", preview=preview)
    assert not result["created"] and result["code"] == "PAY_METHOD_UNAVAILABLE"
    buyer._make_request.assert_not_called()
