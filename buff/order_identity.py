"""Consistency checks for optional BUFF single-order evidence. No I/O."""

import re

from utils.money import buy_amount_minor

SELL_LINK_UNVERIFIED = "SELL_LINK_UNVERIFIED"
PAY_CHANNEL_CONFLICT = "PAY_CHANNEL_CONFLICT"
PAY_CHANNEL_UNVERIFIED = "PAY_CHANNEL_UNVERIFIED"
CHARGE_UNVERIFIED = "CHARGE_UNVERIFIED"
REVIEW_CODES = (SELL_LINK_UNVERIFIED, PAY_CHANNEL_CONFLICT, PAY_CHANNEL_UNVERIFIED, CHARGE_UNVERIFIED)


def matches_channel(row, requested, *, require_echo=False):
    """A channel returned on a known purchase must match its original request."""
    if type(requested) is not int or requested not in (6, 49):
        return False
    if "pay_method" not in row:
        return not require_echo
    actual = row["pay_method"]
    return type(actual) in (int, str) and str(actual) == str(requested)


def matches_charge(row, expected, *, require_price=True):
    """An echoed total or fee may veto a single purchase, never authorize it."""
    return _charge_status(row, expected, require_price=require_price) == "matched"


def charge_unverified(row, expected) -> bool:
    """Only an explicit null total with matching base and no fee conflict. Never authorizes."""
    return isinstance(row, dict) and _charge_status(row, expected, require_price=True) == "null"


def _charge_status(row, expected, *, require_price) -> str:
    if require_price and "price" not in row:
        return "conflict"
    try:
        cost = buy_amount_minor(expected)
        status = "matched"
        for key in ("price", "price_with_pay_fee", "pay_channel_fee"):
            if key not in row:
                continue
            value = row[key]
            if key == "price_with_pay_fee" and value is None:
                # An invalid fee still vetoes this diagnosis.
                status = "null"
                continue
            if (type(value) not in (str, int, float)
                    or not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?", str(value))
                    or buy_amount_minor(value, allow_zero=True) != (0 if key == "pay_channel_fee" else cost)):
                return "conflict"
        return status
    except ValueError:
        return "conflict"


def valid_order_id(value) -> bool:
    return (isinstance(value, str) and value != "0"
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,199}", value) is not None)


def sell_link_status(row, expected=None) -> str:
    """Classify a history row without inferring the sale from another field.

    Only genuine absence qualifies for legacy handling. An explicit null is
    inconclusive, not permission to skip checking other supplied evidence.
    """
    return _sell_link_status(row, expected, "sell_order_id")


def _sell_link_status(row, expected, primary):
    if not isinstance(row, dict) or (expected is not None and not valid_order_id(expected)):
        return "conflict"
    asset = row.get("asset_info", {})
    if not isinstance(asset, dict):
        return "conflict"
    if "goods_id" in asset:
        goods = row.get("goods_id")
        if (type(goods) not in (str, int) or type(asset["goods_id"]) not in (str, int)
                or not re.fullmatch(r"[1-9][0-9]*", str(goods)) or str(asset["goods_id"]) != str(goods)):
            return "conflict"

    reference = expected
    for part in (row, asset):
        for key in ("sell_order_id", "buff_sell_order_id"):
            if key not in part:
                continue
            value = part[key]
            if part is row and key == primary and value is None:
                continue
            if (primary not in row or type(value) not in (str, int) or not valid_order_id(str(value))
                    or reference is not None and str(value) != reference):
                return "conflict"
            reference = str(value)
    if primary not in row:
        return "missing"
    return "null" if row[primary] is None else "matched"


def matches_cs2_order(row, oid, steam_id, *, recorded=False) -> bool:
    """Reject contradictions; the caller still has to require its primary ID and buyer."""
    if (not isinstance(row, dict) or not valid_order_id(oid)
            or not isinstance(steam_id, str) or not steam_id or steam_id != steam_id.strip()):
        return False
    # Validate before projection drops asset fields. Only a local purchase
    # stores the primary listing ID under buff_sell_order_id.
    primary = "buff_sell_order_id" if recorded else "sell_order_id"
    if _sell_link_status(row, None, primary) == "conflict":
        return False
    asset = row.get("asset_info", {})
    if (str(asset.get("contextid", 2)) != "2"
            or str(asset.get("amount", 1)) != "1"):
        return False
    for part in (row, asset):
        if (part.get("game", "csgo") != "csgo" or part.get("platform", "BUFF") != "BUFF"
                or str(part.get("quantity", 1)) != "1" or part.get("buyer_steamid", steam_id) != steam_id
                or any(str(part.get(k, 730)) != "730" for k in ("appid", "app_id"))):
            return False
        for key in ("order_id", "buff_order_id", "bill_order_id"):
            value = part.get(key, oid)
            if type(value) not in (str, int) or str(value) != oid:
                return False
    return True
