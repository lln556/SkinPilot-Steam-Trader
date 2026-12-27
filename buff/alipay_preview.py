"""Managed CS2 single-item Alipay preview only. No I/O or proof of payment."""

import hashlib
import re

from .order_identity import matches_channel, matches_charge, valid_order_id
from .payment_capability import _payment_terms_problem


_INVALID = "alipay_preview_invalid"
_SHIPPING_TIP = "购买后卖家将在12小时内完成发货。收货后切勿撤销报价，以免钱货两失。"

# Closed shapes: unrecognised confirmation, redirect or cashier fields must not
# silently acquire permission when BUFF changes the single-item flow.
_ECHOES = {
    "game", "platform", "goods_id", "sell_order_id", "buff_sell_order_id",
    "appid", "app_id", "contextid", "quantity", "num", "steamid", "steam_id",
    "buyer_steamid", "buyer_steam_id",
}
_COMMON = _ECHOES | {
    "asset_info", "price", "pay_method", "pay_channel_fee", "error", "msg", "message",
}
_ENVELOPE = _COMMON | {"created", "success"}
_DATA = _ENVELOPE | {
    "original_price", "discounted_price", "pay_methods", "price_with_pay_fee",
    "payment_tips", "payment_tips_highlight", "used_cdkey_id", "used_cdkey_name",
}
_OPTION = _COMMON | {
    "value", "name", "btn_text", "btn_clickable", "enough", "free_pay", "free_password",
    "price_with_pay_fee", "real_price_without_discount", "pay_fee_rate", "passback_params",
    "sub_pay", "ejzb_auth", "error_entry", "switch_text", "name_color_gray",
    "balance", "icon", "selected", "recommended",
}
_BILL_FIELDS = {"id", "order_id", "bill_order_id", "buff_order_id", "buy_order_id",
                "batch_id", "auto_pay", "paid", "buyer_pay_time"}
# An inert icon is not a payment page, a data URI or an action link.
_ICON = re.compile(
    r"(?:[a-zA-Z0-9_-]+|(?:(?:https:)?//[a-zA-Z0-9.-]+/|/?)"
    r"[a-zA-Z0-9_./-]+\.(?:png|webp|jpe?g|svg)(?:\?[a-zA-Z0-9_.=-]+)?)"
)
_ICON_SHA256 = "101e34d98a4016856c8a124fd199ed0995bd00dd458247c31ee0ce6aedaafe1c"


def _valid_icon(icon):
    if type(icon) is not str:
        return False
    if not icon or _ICON.fullmatch(icon):
        return True
    # Only the observed extensionless asset. Hash the exact URL, never fetch it.
    return (len(icon) == 72 and icon.isascii() and icon.startswith("https://")
            and "?" not in icon and "#" not in icon
            and hashlib.sha256(icon.encode("ascii")).hexdigest() == _ICON_SHA256)


def _quiet(row, *fields):
    return all(row.get(key) in (None, "") for key in ("error", "msg", "message", *fields))


def _alipay_option(methods):
    if type(methods) is not list:
        raise ValueError(_INVALID)
    selected = None
    for row in methods:
        # Malformed options may conceal a duplicate 49. Never use the page
        # default, another method's waiver, or an app/history channel alias.
        if type(row) is not dict or type(row.get("value")) is not int or row["value"] <= 0:
            raise ValueError(_INVALID)
        if row["value"] == 49:
            if selected is not None:
                raise ValueError(_INVALID)
            selected = row
    if selected is None or not selected.keys() <= _OPTION:
        raise ValueError(_INVALID)
    if (selected.get("name") != "支付宝支付" or selected.get("btn_text") != "确认付款"
            or any(selected.get(k) is not True for k in ("btn_clickable", "enough", "free_pay"))
            or selected.get("free_password", True) is not True
            or selected.get("name_color_gray", False) is not False
            or not _quiet(selected, "error_entry", "switch_text")
            or selected.get("balance") is not None
            or not _valid_icon(selected.get("icon", ""))
            or any(type(selected.get(k, False)) is not bool for k in ("selected", "recommended"))):
        raise ValueError(_INVALID)
    return selected


def alipay_preview(preview, *, goods_id, sell_order_id, steam_id, price) -> str:
    """Check one fresh GET result against its caller's quote, not a reusable grant.

    The caller must keep the response paired with that request: BUFF can omit
    identity echoes. Neither the passback nor free_pay proves auto_pay or payment.
    """
    # Import here so the buyer can also call this check at its write boundary.
    from .buyer import preview_is_uncommitted, preview_matches_request

    if (type(goods_id) is not int or not 0 < goods_id <= 2**53 - 1
            or type(sell_order_id) is not str or not valid_order_id(sell_order_id)
            or type(steam_id) is not str or not re.fullmatch(r"[1-9][0-9]{16}", steam_id)
            or not matches_charge({"price": price}, price)):
        raise ValueError(_INVALID)
    if (type(preview) is not dict or preview.get("code") != "OK"
            or not preview.keys() <= _ENVELOPE | {"code", "data"}
            or type(preview.get("data")) is not dict or not preview_is_uncommitted(preview)
            or not _quiet(preview)):
        raise ValueError(_INVALID)
    data = preview["data"]
    if (not data.keys() <= _DATA
            or not _quiet(data, "used_cdkey_id", "used_cdkey_name")
            or any(data.get(k) not in (None, "", _SHIPPING_TIP)
                   for k in ("payment_tips", "payment_tips_highlight"))):
        raise ValueError(_INVALID)

    option = _alipay_option(data.get("pay_methods"))
    # Identity and absence of an existing bill apply to the entire response;
    # availability, prices and payment terms belong to the requested row only.
    for row in (preview, data, *data["pay_methods"]):
        asset = row.get("asset_info", {})
        if (_BILL_FIELDS.intersection(row) or row.get("created", False) is not False
                or type(asset) is not dict or not asset.keys() <= _ECHOES | {"amount"}
                or not preview_matches_request(row, "csgo", goods_id, sell_order_id, steam_id)):
            raise ValueError(_INVALID)
    if (not all(matches_channel(row, 49) for row in (preview, data, option))
            or not matches_charge(preview, price, require_price=False)):
        raise ValueError(_INVALID)

    # Shared checks reject sub-pay, extra auth, non-zero/malformed rates and
    # every conflicting price. Here all four quote echoes are mandatory too.
    if (not {"original_price", "discounted_price"} <= data.keys()
            or not {"price_with_pay_fee", "real_price_without_discount"} <= option.keys()
            or _payment_terms_problem(data, option, price) is not None):
        raise ValueError(_INVALID)

    # Exact audited JSON spelling only. No parsing, trimming, re-encoding or
    # forwarding of arbitrary passback content.
    raw = option.get("passback_params")
    if type(raw) is not str or raw != "{}":
        raise ValueError(_INVALID)
    return raw
