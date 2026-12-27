"""Synthetic single-item previews only. No account, transport or order creation."""
from unittest.mock import Mock

import pytest

from app.services.buff_client import BuffClient
from buff.buyer import AUTOPAY_DISABLED, AUTOPAY_UNVERIFIED, BuffBuyer
from buff.payment_capability import assess_payment


BASE = {"value": 49, "btn_clickable": True, "pay_fee_rate": 0}
AUTHORIZED = {**BASE, "free_password": True}
PRIVATE = "https://example.invalid/order/private?token=do-not-copy"


def prepare(preview, *, buyer=None):
    if buyer is None:
        buyer = object.__new__(BuffBuyer)
        buyer.pay_method = 49
    buyer.preview_buy = Mock(return_value=preview)
    client = object.__new__(BuffClient)
    client._pay_method_id = 49
    client._run = lambda operation: operation(buyer)
    args = ("csgo", 1, "synthetic-offer", "10.00")
    result = client.prepare_single_buy(*args)
    buyer.preview_buy.assert_called_once_with(*args)
    return result


@pytest.mark.parametrize("options", [
    [AUTHORIZED, {"value": 49.0, "free_password": False}],
    [{"value": "049", "free_password": False}, AUTHORIZED],
    [AUTHORIZED, {"value": " 49", "free_password": False}],
    [AUTHORIZED, None],
    [AUTHORIZED, {"free_password": False}],
    [{**AUTHORIZED, "error": PRIVATE}],
    [{**AUTHORIZED, "enough": False}],
])
def test_conflicting_or_malformed_preview_never_passes_preflight(options):
    result = prepare({"code": "OK", "data": {"pay_methods": options}})
    assert result["success"] is False
    assert result["created"] is False and result["code"] == "PAY_METHOD_UNAVAILABLE"
    assert result["payment_capability"]["eligible"] is False
    assert PRIVATE not in str(result)


def test_free_pay_only_neither_authorizes_nor_proves_disabled():
    data = {
        "free_password": True,
        "pay_methods": [
            {**AUTHORIZED, "value": 59},
            {**BASE, "free_pay": True, "selected": True, "name": PRIVATE},
            {**AUTHORIZED, "value": 50, "name": "Alipay"},
            {**AUTHORIZED, "value": 51, "pay_fee_rate": 1},
        ],
    }
    result = prepare({"code": "OK", "data": data})
    assert result == {
        "success": False, "created": False, "code": "PAY_METHOD_UNAVAILABLE",
        "msg": AUTOPAY_UNVERIFIED,
        "payment_capability": {
            "reason": "free_pay_only", "eligible": False,
            "free_pay": True, "free_password": "missing",
        },
    }


@pytest.mark.parametrize(("preview", "code", "reason"), [
    (None, "PREVIEW_INVALID", "preview_invalid"),
    ({"code": "OK", "data": []}, "PREVIEW_INVALID", "preview_invalid"),
    ({"code": "REJECTED", "msg": PRIVATE, "data": {"pay_methods": [AUTHORIZED]}},
     "REJECTED", "preview_rejected"),
])
def test_invalid_or_rejected_preview_never_claims_a_channel(preview, code, reason):
    result = prepare(preview)
    assert result["success"] is False and result["created"] is False
    assert result["code"] == code
    assert result["payment_capability"] == {"reason": reason, "eligible": False}
    assert PRIVATE not in str(result)


def test_success_reuses_the_exact_preview_and_does_not_cache_permission():
    buyer = object.__new__(BuffBuyer)
    buyer.pay_method = 49
    preview = {"code": "OK", "data": {"pay_methods": [AUTHORIZED.copy()]}}
    result = prepare(preview, buyer=buyer)
    assert result == {"success": True, "created": False, "preview": preview}
    assert result["preview"] is preview
    preview["data"]["pay_methods"][0]["error"] = PRIVATE
    assert prepare(preview, buyer=buyer)["success"] is False


def test_buyer_override_can_veto_but_never_grant_permission():
    buyer = Mock(spec=BuffBuyer)
    buyer.pay_method = 49
    buyer._preview_payment_error.return_value = "buyer rejected"
    assert not prepare({"code": "OK", "data": {"pay_methods": [AUTHORIZED]}}, buyer=buyer)["success"]
    buyer._preview_payment_error.assert_called_once()
    buyer._preview_payment_error.return_value = ""
    assert not prepare({"code": "OK", "data": {"pay_methods": [BASE]}}, buyer=buyer)["success"]


@pytest.mark.parametrize(("patch", "reason"), [
    ({}, "free_password_missing"),
    ({"free_pay": True}, "free_pay_only"),
    ({"free_pay": True, "free_password": False}, "free_password_disabled"),
    ({"free_password": "false"}, "free_password_disabled"),
    ({"free_password": None}, "free_password_invalid"),
    ({"free_password": 1}, "free_password_invalid"),
    ({"free_password": 0}, "free_password_invalid"),
    ({"free_password": "TRUE"}, "free_password_invalid"),
    ({"free_password": [PRIVATE], "free_pay": PRIVATE}, "free_password_invalid"),
])
def test_only_explicit_denial_reports_disabled(patch, reason):
    result = assess_payment({"pay_methods": [{**BASE, **patch}]}, 49)
    assert result.reason == reason
    assert result.error == (AUTOPAY_DISABLED if reason == "free_password_disabled" else AUTOPAY_UNVERIFIED)
    assert result.public()["reason"] == reason and not result.public()["eligible"]
    assert PRIVATE not in str(result.public())


@pytest.mark.parametrize(("patch", "reason"), [
    ({"sub_pay": True}, "extra_authorization"),
    ({"ejzb_auth": True}, "extra_authorization"),
    ({"ejzb_auth": "false"}, "authorization_invalid"),
    ({"sub_pay": 0}, "authorization_invalid"),
    ({"sub_pay": None}, "authorization_invalid"),
    ({"pay_fee_rate": 0.01}, "fee_nonzero"),
    ({"pay_fee_rate": "1"}, "fee_nonzero"),
    ({"pay_fee_rate": False}, "fee_invalid"),
    ({"pay_fee_rate": "0e0"}, "fee_invalid"),
    ({"pay_fee_rate": " 0"}, "fee_invalid"),
    ({"pay_fee_rate": -0.0}, "fee_invalid"),
    ({"pay_fee_rate": float("nan")}, "fee_invalid"),
    ({"btn_clickable": 1}, "button_invalid"),
    ({"btn_clickable": False, "error": PRIVATE}, "not_clickable"),
    ({"error": PRIVATE}, "channel_error"),
    ({"error": {}}, "channel_error"),
    ({"enough": False}, "insufficient_funds"),
    ({"enough": 1}, "availability_invalid"),
])
def test_diagnostics_are_a_closed_projection(patch, reason):
    selected = {**AUTHORIZED, "btn_text": PRIVATE, "free_pay": True, **patch}
    result = assess_payment({"pay_methods": [selected], "order": PRIVATE}, 49)
    assert result.error and result.reason == reason
    assert result.public() == {
        "reason": reason, "eligible": False, "free_pay": True, "free_password": True,
    }


def test_missing_fee_is_not_zero():
    result = assess_payment({"pay_methods": [{"value": 49, "free_password": True, "btn_clickable": True}]}, 49)
    assert result.reason == "fee_missing" and "手续费" in result.error


@pytest.mark.parametrize(("methods", "reason"), [
    (None, "pay_methods_invalid"),
    ([], "channel_unsupported"),
    ([{**AUTHORIZED, "value": 50}, {**AUTHORIZED, "value": 51}], "channel_unsupported"),
    ([AUTHORIZED, {**BASE, "value": "49"}], "channel_duplicate"),
    ([AUTHORIZED, {**BASE, "value": 49.0}], "channel_invalid"),
    ([AUTHORIZED, True], "channel_invalid"),
])
def test_no_unique_canonical_channel_means_no_waiver(methods, reason):
    result = assess_payment({"pay_methods": methods}, 49)
    assert result.error
    assert result.public() == {"reason": reason, "eligible": False}


@pytest.mark.parametrize("method", [True, None, 49.0, "049", PRIVATE, []])
def test_malformed_configured_method_cannot_match_itself(method):
    result = assess_payment({"pay_methods": [{**AUTHORIZED, "value": method}]}, method)
    assert result.error and result.reason == "pay_method_invalid"
    assert PRIVATE not in str(result.public())


@pytest.mark.parametrize(("method", "value", "permission", "fee"), [
    (49, "49", "true", "0.00"), ("49", 49, True, 0.0), (6, "6", True, 0),
])
def test_valid_waiver_is_scoped_to_requested_method(method, value, permission, fee):
    choice = {**BASE, "value": value, "free_password": permission, "pay_fee_rate": fee,
              "sub_pay": False, "ejzb_auth": False, "enough": True}
    data = {"pay_methods": [{"value": 51, "free_password": False, "error": PRIVATE}, choice]}
    result = assess_payment(data, method)
    assert result.error == "" and result.reason == "eligible"
    assert result.public() == {
        "reason": "eligible", "eligible": True, "free_pay": "missing", "free_password": True,
    }


@pytest.mark.parametrize(("fields", "legacy_message"), [
    ({"error": "支付方式不可用", "btn_text": "请稍后再试"}, "支付方式不可用"),
    ({"btn_text": "请稍后再试"}, "请稍后再试"),
    ({}, "BUFF 购买预检显示当前支付方式不可用"),
])
def test_button_text_is_only_for_legacy_error_not_diagnostics(fields, legacy_message):
    data = {"pay_methods": [{**AUTHORIZED, "btn_clickable": False, **fields}]}
    result = assess_payment(data, 49)
    assert result.error == legacy_message
    assert legacy_message not in str(result.public())
    client_result = prepare({"code": "OK", "data": data})
    assert client_result["msg"] == "BUFF 购买预检显示当前支付方式不可用"


def test_untrusted_button_cannot_impersonate_an_explicit_denial():
    data = {"pay_methods": [{**AUTHORIZED, "btn_clickable": False, "error": AUTOPAY_DISABLED}]}
    result = prepare({"code": "OK", "data": data})
    assert result["msg"] != AUTOPAY_DISABLED
    assert result["payment_capability"]["reason"] == "not_clickable"


@pytest.mark.parametrize("code", [PRIVATE, "PAY_METHOD_UNAVAILABLE", "BUY_CANCELLED"])
def test_rejected_preflight_does_not_trust_external_diagnostic_or_reason(code):
    preview = {"code": code, "msg": AUTOPAY_DISABLED, "error": PRIVATE}
    buyer = object.__new__(BuffBuyer)
    buyer._make_request = Mock(side_effect=AssertionError("POST is not allowed"))
    for result in (prepare(preview), buyer.create_order("csgo", 1, "sell", "10.00", preview=preview)):
        assert result["code"] == "PREVIEW_REJECTED" and not result["created"]
        assert AUTOPAY_DISABLED not in str(result) and PRIVATE not in str(result)
    buyer._make_request.assert_not_called()
