"""Synthetic CS2 single-item previews. No transport, storage or real checkout."""

import hashlib
from copy import deepcopy

import pytest

import buff.alipay_preview as alipay
from buff.alipay_preview import alipay_preview
from buff.payment_capability import PaymentReason, assess_payment


REQUEST = dict(goods_id=17, sell_order_id="synthetic-sale", steam_id="1" * 17, price="2.10")


def preview():
    # The page default isn't necessarily the channel requested by the buyer.
    option = dict(
        value=49, name="支付宝支付", btn_text="确认付款", btn_clickable=True,
        selected=False, recommended=False, enough=True, free_pay=True,
        error=None, error_entry=None, switch_text=None, name_color_gray=False,
        balance=None, icon="alipay.png", pay_fee_rate=0, passback_params="{}",
        price_with_pay_fee="2.10", real_price_without_discount="2.10",
    )
    return dict(code="OK", msg=None, data=dict(
        original_price="2.10", discounted_price="2.10", used_cdkey_id=None,
        used_cdkey_name=None, payment_tips="", payment_tips_highlight="",
        pay_methods=[dict(value=59, selected=True, free_password=True), option,
                     dict(value=51, free_pay=True, pay_fee_rate=1)],
    ))


def reject(payload, **changes):
    with pytest.raises(ValueError) as exc:
        alipay_preview(payload, **{**REQUEST, **changes})
    assert exc.value.args == ("alipay_preview_invalid",)


@pytest.mark.parametrize("extra", [{}, {"free_password": True, "sub_pay": False, "ejzb_auth": False}])
def test_exact_option_only_returns_unchanged_passback_without_mutation(extra):
    payload = preview()
    data = payload["data"]
    option = data["pay_methods"][1]
    option.update(extra)
    option["passback_params"] = "".join(["{", "}"])
    before = deepcopy(payload)
    assert alipay_preview(payload, **REQUEST) is option["passback_params"]
    assert payload == before
    if not extra:
        assert assess_payment(data, 49, price="2.10").reason is PaymentReason.FREE_PAY_ONLY
    assert assess_payment(data, 6, price="2.10").reason is PaymentReason.CHANNEL_UNSUPPORTED


def test_consistent_optional_echoes_do_not_get_cached_or_replace_the_request():
    payload = preview()
    payload["data"].update(game="csgo", goods_id="17", sell_order_id="synthetic-sale",
                           asset_info=dict(appid=730, contextid="2", amount="1"),
                           buyer_steamid=REQUEST["steam_id"], price="2.1")
    payload["data"]["pay_methods"][1].update(pay_method=49, pay_channel_fee="0")
    assert alipay_preview(payload, **REQUEST) == "{}"
    reject(payload, sell_order_id="other")
    reject(payload, goods_id=18)
    reject(payload, steam_id="2" * 17)
    reject(payload, price="2.11")


@pytest.mark.parametrize("patch", [
    {"goods_id": True}, {"goods_id": 0}, {"sell_order_id": ""}, {"sell_order_id": " bad "},
    {"steam_id": ""}, {"steam_id": "0" * 17}, {"steam_id": 123}, {"price": None},
    {"price": True}, {"price": " 2.10"}, {"price": "2.1e0"}, {"price": "2.101"},
])
def test_invalid_local_identity_or_quote_even_without_echoes(patch):
    reject(preview(), **patch)


@pytest.mark.parametrize("bad", [None, [], {}, {"data": {}}, {"code": "OK", "data": []}])
def test_requires_full_preview(bad):
    reject(bad)


@pytest.mark.parametrize("bad", [None, {}, [], [None], [{"value": 50}]])
def test_requires_valid_options(bad):
    payload = preview()
    payload["data"]["pay_methods"] = bad
    reject(payload)


@pytest.mark.parametrize("value", [49, "49", "049", 49.0, True, None, " 49"])
def test_malformed_or_ambiguous_choice_is_not_ignored(value):
    payload = preview()
    payload["data"]["pay_methods"].append({"value": value})
    reject(payload)


@pytest.mark.parametrize("key", [
    "name", "value", "btn_clickable", "btn_text", "enough", "free_pay", "pay_fee_rate",
    "passback_params", "price_with_pay_fee", "real_price_without_discount",
])
def test_no_positive_field_can_be_borrowed_from_another_channel(key):
    payload = preview()
    methods = payload["data"]["pay_methods"]
    methods[0] = dict(methods[1], value=50)
    del methods[1][key]
    reject(payload)


@pytest.mark.parametrize("patch", [
    {"value": 50}, {"value": 51}, {"value": 6}, {"value": 49.0},
    {"name": "支付宝"}, {"name": "支付宝支付-花呗"}, {"name": "支付宝支付 "},
    {"btn_text": "开通免密并付款"}, {"btn_text": "确认付款并签约"},
    {"btn_text": "切换支付方式"}, {"icon": "https://example.invalid/authorize"},
    {"icon": "javascript:confirm()"}, {"free_password": "true"},
    {"btn_clickable": 1}, {"btn_clickable": False}, {"enough": 1}, {"enough": False},
    {"free_pay": "true"}, {"free_pay": 1}, {"free_pay": False, "free_password": True},
    {"free_password": False}, {"free_password": None}, {"free_password": 1},
    {"error": "synthetic-private"}, {"error_entry": {"url": "synthetic-private"}},
    {"switch_text": "换渠道"}, {"sub_pay": True}, {"ejzb_auth": None}, {"ejzb_auth": 0},
    {"need_confirm": True}, {"need_sign": True}, {"pay_url": "synthetic-private"},
    {"pay_method": 50}, {"pay_channel_fee": "0.01"}, {"pay_fee_rate": False},
    {"pay_fee_rate": None}, {"pay_fee_rate": "0e0"}, {"pay_fee_rate": 0.001},
    {"pay_fee_rate": float("nan")}, {"price_with_pay_fee": "2.101"},
    {"real_price_without_discount": "2.11"}, {"price": None}, {"fee": "1"},
])
def test_channel_contradictions(patch):
    payload = preview()
    payload["data"]["pay_methods"][1].update(patch)
    reject(payload)


@pytest.mark.parametrize("raw", [
    None, {}, [], "", " {} ", "{ }", "[]", "null", "{", '{"x":1}', '{"url":"synthetic-private"}',
    '{"x":1,"x":2}', "{" + " " * 8192 + "}", "https://example.invalid",
])
def test_only_exact_audited_empty_object_string_is_accepted(raw):
    payload = preview()
    payload["data"]["pay_methods"][1]["passback_params"] = raw
    reject(payload)


@pytest.mark.parametrize("key", ["original_price", "discounted_price"])
def test_both_preview_prices_required(key):
    payload = preview()
    del payload["data"][key]
    reject(payload)


@pytest.mark.parametrize("patch", [
    {"original_price": "2.11"}, {"discounted_price": "2.09"}, {"original_price": None},
    {"price_with_pay_fee": None}, {"pay_channel_fee": "1"}, {"pay_fee_rate": "0.1"},
    {"used_cdkey_id": "coupon"}, {"used_cdkey_name": "coupon"}, {"coupon_info": {}},
    {"payment_tips": "请先签约"}, {"payment_tips_highlight": "https://example.invalid"},
    {"payment_tips": "需要安全验证"}, {"auto_pay": True}, {"risk_control": True},
])
def test_no_discounts_prompts_or_cashier_results(patch):
    payload = preview()
    payload["data"].update(patch)
    reject(payload)


@pytest.mark.parametrize("where", ["root", "data", "option", "asset"])
@pytest.mark.parametrize("patch", [
    {"id": "bill"}, {"bill_order_id": None}, {"created": True}, {"order_id": "bill"},
    {"success": False}, {"msg": "captcha"}, {"error": "synthetic-private"},
    {"goods_id": 19}, {"steamid": "2" * 17}, {"buff_sell_order_id": "other"},
    {"platform": "other"}, {"game": "dota2"}, {"appid": 570}, {"quantity": 2},
])
def test_nested_identity_or_order_conflicts(where, patch):
    payload = preview()
    data = payload["data"]
    parts = dict(root=payload, data=data, option=data["pay_methods"][1], asset={})
    if where == "asset":
        data["asset_info"] = parts["asset"]
    parts[where].update(patch)
    reject(payload)


@pytest.mark.parametrize("patch", [
    {"order_id": "bill"}, {"created": True}, {"auto_pay": True},
    {"goods_id": 99}, {"sell_order_id": "other"}, {"asset_info": {"appid": 570}},
])
def test_other_rows_cannot_hide_a_bill_or_conflicting_echo(patch):
    payload = preview()
    payload["data"]["pay_methods"][0].update(patch)
    reject(payload)


def test_other_rows_do_not_supply_or_veto_the_requested_payment_terms():
    payload = preview()
    payload["data"]["pay_methods"][0].update(
        error="other method disabled", free_password=False, price_with_pay_fee="3.00")
    assert alipay_preview(payload, **REQUEST) == "{}"


def test_non_ok_cannot_be_overridden_by_a_valid_channel():
    payload = preview()
    payload.update(code="REJECTED")
    reject(payload)


_SHIPPING_TIP = "购买后卖家将在12小时内完成发货。收货后切勿撤销报价，以免钱货两失。"


@pytest.mark.parametrize("tip", [None, "", _SHIPPING_TIP])
@pytest.mark.parametrize("highlight", [None, "", _SHIPPING_TIP])
def test_exact_shipping_tip_or_empty_per_field(tip, highlight):
    payload = preview()
    payload["data"].update(payment_tips=tip, payment_tips_highlight=highlight)
    assert alipay_preview(payload, **REQUEST) == "{}"


@pytest.mark.parametrize("key", ["payment_tips", "payment_tips_highlight"])
@pytest.mark.parametrize("bad", [
    _SHIPPING_TIP + "请先签约", _SHIPPING_TIP + " ", _SHIPPING_TIP.replace("12", "24"),
    "开通免密" + _SHIPPING_TIP, _SHIPPING_TIP + "\nhttps://example.invalid", [_SHIPPING_TIP],
])
def test_shipping_tip_is_not_a_prefix_or_an_override(key, bad):
    payload = preview()
    payload["data"].update(payment_tips=_SHIPPING_TIP, payment_tips_highlight=_SHIPPING_TIP)
    payload["data"][key] = bad
    reject(payload)


# Only the digest of the observed URL is available. Exercise real SHA-256
# with a test-only pin rather than storing or requesting the original icon.
_ICON_URL = "https://static.example.invalid/assets/".ljust(72, "a")


def test_extensionless_icon_requires_exact_url_digest(monkeypatch):
    payload = preview()
    option = payload["data"]["pay_methods"][1]
    option["icon"] = _ICON_URL
    reject(payload)
    assert alipay._ICON_SHA256 == "101e34d98a4016856c8a124fd199ed0995bd00dd458247c31ee0ce6aedaafe1c"
    monkeypatch.setattr(alipay, "_ICON_SHA256", hashlib.sha256(_ICON_URL.encode()).hexdigest())
    assert alipay_preview(payload, **REQUEST) is option["passback_params"]
    option["icon"] = _ICON_URL[:-1] + "b"
    reject(payload)
    option.update(icon=_ICON_URL, free_pay=False)
    reject(payload)


@pytest.mark.parametrize("icon", [
    _ICON_URL[:-1], _ICON_URL + "a", _ICON_URL.replace("https:", "http:") + "a",
    _ICON_URL[:-2] + "?a", _ICON_URL[:-2] + "#a",
])
def test_extensionless_icon_shape_is_checked_even_with_a_matching_pin(monkeypatch, icon):
    monkeypatch.setattr(alipay, "_ICON_SHA256", hashlib.sha256(icon.encode()).hexdigest())
    payload = preview()
    payload["data"]["pay_methods"][1]["icon"] = icon
    reject(payload)
