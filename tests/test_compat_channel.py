"""Offline single-item preview projections; text and positive controls are synthetic."""
from unittest.mock import Mock

import pytest

from app.services.buff_client import BuffClient
from buff.buyer import BuffBuyer
from buff.payment_capability import AUTOPAY_DISABLED, AUTOPAY_UNVERIFIED, PaymentReason, assess_payment


PRIVATE = "untrusted channel message"
CHOICE = dict(value=49, free_pay=True, btn_clickable=True, enough=True, pay_fee_rate=0)


def preview_1817(**changes):
    channel = dict(CHOICE, selected=False, btn_clickable=False, error=PRIVATE,
                   price_with_pay_fee="2.17", real_price_without_discount="2.17")
    channel.update(changes)
    return dict(original_price="2.17", discounted_price="2.17", pay_methods=[
        dict(value=44, selected=True, free_pay=False), channel,
        dict(value=59, free_password=True, btn_clickable=False),
    ])


def checkout(data):
    buyer = object.__new__(BuffBuyer)
    buyer.pay_method, buyer.steam_id = 49, "fixture"
    buyer.preview_buy = Mock(return_value={"code": "OK", "data": data})
    buyer._make_request = Mock(side_effect=AssertionError("no transport allowed"))
    client = object.__new__(BuffClient)
    client._pay_method_id = 49
    client._run = lambda action: action(buyer)
    return client, buyer


@pytest.mark.parametrize("price, reason", [
    ("2.17", PaymentReason.NOT_CLICKABLE),
    ("2.18", PaymentReason.FREE_PAY_ONLY),
])
def test_one_preview_distinguishes_channel_block_from_unverified_waiver(price, reason):
    data = preview_1817() if price == "2.17" else {"pay_methods": [
        dict(value=59, free_password=True, btn_clickable=True, pay_fee_rate=0),
        dict(CHOICE, selected=True),
        dict(value=51, free_pay=True, btn_clickable=True, pay_fee_rate=1),
    ]}
    client, buyer = checkout(data)
    args = ("csgo", 34457, "synthetic-sale", price)
    result = client.prepare_single_buy(*args)
    assert result["success"] is result["created"] is False
    assert result["code"] == "PAY_METHOD_UNAVAILABLE"
    assert result["payment_capability"] == {
        "reason": reason.value, "eligible": False, "free_pay": True, "free_password": "missing",
    }
    assert PRIVATE not in str(result)
    assert not buyer.create_order(*args, preview=buyer.preview_buy.return_value)["created"]
    buyer.preview_buy.assert_called_once_with(*args)
    buyer._make_request.assert_not_called()


@pytest.mark.parametrize("patch, reason", [
    ({"btn_clickable": False, "error": PRIVATE}, PaymentReason.NOT_CLICKABLE),
    ({"btn_clickable": False, "btn_text": PRIVATE}, PaymentReason.NOT_CLICKABLE),
    ({"btn_clickable": 0}, PaymentReason.BUTTON_INVALID),
    ({"error": PRIVATE}, PaymentReason.CHANNEL_ERROR),
    ({"enough": False}, PaymentReason.INSUFFICIENT_FUNDS),
    ({"enough": None}, PaymentReason.AVAILABILITY_INVALID),
])
@pytest.mark.parametrize("flags", [{}, {"free_pay": True}])
def test_missing_waiver_never_masks_channel_failure_or_exposes_text(patch, reason, flags):
    selected = dict(value="49", btn_clickable=True, pay_fee_rate=0, **flags)
    selected.update(patch)
    fallback = dict(CHOICE, value=50, selected=True, free_password=True)
    data = {"pay_methods": [fallback, selected]}
    for result in (assess_payment(data, 49), assess_payment(data, 49, price="2.17")):
        assert result.reason is reason and not result.public()["eligible"]
        assert result.error == result.preflight_message
        assert result.error and result.error not in (AUTOPAY_DISABLED, AUTOPAY_UNVERIFIED)
        assert PRIVATE not in result.error + str(result.public())


@pytest.mark.parametrize("patch, reason", [
    ({"free_password": "false"}, PaymentReason.FREE_PASSWORD_DISABLED),
    ({"free_password": None}, PaymentReason.FREE_PASSWORD_INVALID),
    ({"free_password": 1}, PaymentReason.FREE_PASSWORD_INVALID),
    ({"sub_pay": True}, PaymentReason.EXTRA_AUTHORIZATION),
    ({"ejzb_auth": None}, PaymentReason.AUTHORIZATION_INVALID),
    ({"pay_fee_rate": None}, PaymentReason.FEE_INVALID),
    ({"pay_fee_rate": 1}, PaymentReason.FEE_NONZERO),
])
def test_clickability_cannot_override_a_veto(patch, reason):
    data = preview_1817(btn_clickable=True, error="", free_password=True)
    data["pay_methods"][1].update(patch)
    result = assess_payment(data, 49, price="2.17")
    assert result.reason is reason and result.error


@pytest.mark.parametrize("free_pay, flag", [(False, False), (None, "invalid"), ("true", "invalid"), (1, "invalid")])
def test_free_pay_is_diagnostic_only_and_null_error_still_means_no_error(free_pay, flag):
    data = preview_1817(btn_clickable=True, error=None, free_password=True, free_pay=free_pay)
    result = assess_payment(data, 49, price="2.17")
    assert result.reason is PaymentReason.ELIGIBLE and not result.error
    assert result.public()["free_pay"] == flag


@pytest.mark.parametrize("key", [
    "original_price", "discounted_price", "real_price_without_discount", "price_with_pay_fee",
])
@pytest.mark.parametrize("value", ["2.18", "2.16", None, False, "2.1701", "217e-2"])
def test_every_supplied_preview_amount_can_veto_even_with_explicit_waiver(key, value):
    data = preview_1817(btn_clickable=True, error="", free_password=True)
    part = data if key in data else data["pay_methods"][1]
    part[key] = value
    result = assess_payment(data, 49, price="2.17")
    assert result.reason is PaymentReason.FEE_INVALID and result.error
    assert not assess_payment(data, 49).public()["eligible"]


def test_preview_rechecked_locally_at_the_write_boundary():
    data = preview_1817(btn_clickable=True, error="", free_password="true")
    data["pay_methods"][0]["price_with_pay_fee"] = "2.99"  # different channel
    client, buyer = checkout(data)
    args = ("csgo", 34457, "synthetic-sale", "2.17")
    prepared = client.prepare_single_buy(*args)
    assert prepared["success"] and prepared["preview"] is buyer.preview_buy.return_value
    data["discounted_price"] = None
    result = buyer.create_order(*args, preview=prepared["preview"])
    assert not result["created"] and result["code"] == "PAY_METHOD_UNAVAILABLE"
    buyer.preview_buy.assert_called_once_with(*args)
    buyer._make_request.assert_not_called()


@pytest.mark.parametrize("quote", [None, "2.18"])
def test_matching_echoes_cannot_replace_a_null_or_different_quote(quote):
    data = preview_1817(btn_clickable=True, error="", free_password=True)
    assert assess_payment(data, 49).reason is PaymentReason.ELIGIBLE
    assert assess_payment(data, 49, price=quote).reason is PaymentReason.FEE_INVALID
