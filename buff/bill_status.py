"""One read of a BUFF CS2 single bill, never a purchase or payment action."""

import re

from utils.money import buy_amount_minor
from .order_identity import matches_cs2_order, valid_order_id


_BILL_INFO = "https://buff.163.com/api/market/bill_order/batch/info"
_ZFT_PAGE = 49
_ZFT_APP = 50
_FULFILMENT_STATES = ("PAYING", "TO_DELIVER", "DELIVERING", "TO_RECEIVE", "RECEIVING", "SUCCESS")


def _valid_owner(owner):
    return isinstance(owner, str) and re.fullmatch(r"[1-9][0-9]{16}", owner) is not None


def _same_bill(row, order_id, owner):
    return (isinstance(row, dict) and row.get("id") == order_id
            and _valid_owner(owner)
            and row.get("buyer_steamid") == owner and matches_cs2_order(row, order_id, owner))


def read_bill(buyer, order_id, *, expected_name=None) -> dict:
    """Return the unmodified single detail or {}. Let transport and policy errors propagate."""
    owner = getattr(buyer, "steam_id", None)
    if not valid_order_id(order_id) or not _valid_owner(owner):
        return {}
    if expected_name is not None and (not isinstance(expected_name, str) or not expected_name.strip()):
        return {}
    reply = buyer._make_request("GET", _BILL_INFO, params={"bill_orders": order_id})
    if (not isinstance(reply, dict) or reply.get("code") != "OK"
            or reply.get("status_code", 200) != 200 or getattr(buyer, "steam_id", None) != owner):
        return {}
    data = reply.get("data")
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or len(items) != 1:
        return {}
    row = items[0]
    if not _same_bill(row, order_id, owner):
        return {}
    if expected_name is not None:
        goods_id, infos = row.get("goods_id"), data.get("goods_infos")
        if type(goods_id) is not int or goods_id <= 0 or not isinstance(infos, dict):
            return {}
        info = infos.get(str(goods_id))
        if not isinstance(info, dict) or info.get("market_hash_name") != expected_name:
            return {}
    for part in (reply, data, row):
        if (part.get("success", True) is not True or part.get("code", "OK") != "OK"
                or part.get("error") not in (None, "") or part.get("error_text") not in (None, "")
                or any(part.get(key, order_id) != order_id for key in
                       ("id", "order_id", "buff_order_id", "bill_order_id"))):
            return {}
    for part in (reply, data):
        if (any(str(part.get(k, 1)) != "1" for k in ("total_count", "total_page", "page_num"))
                or any(k in part and part[k] != row.get(k) for k in
                       ("buyer_steamid", "sell_order_id", "seller_id", "goods_id", "pay_method"))):
            return {}
    return row


def _identity_matches(row, order_id, sell_order_id, goods_id, owner, seller_id, asset_id):
    if (not _same_bill(row, order_id, owner)
            or not valid_order_id(sell_order_id) or row.get("sell_order_id") != sell_order_id
            or not valid_order_id(seller_id) or row.get("seller_id") != seller_id
            or type(goods_id) is not int or goods_id <= 0
            or not isinstance(asset_id, str) or not re.fullmatch(r"[1-9][0-9]*", asset_id)):
        return False
    asset = row.get("asset_info", {})
    if (row.get("game") != "csgo" or asset.get("assetid") != asset_id
            or str(asset.get("contextid")) != "2"):
        return False
    for part in (row, asset):
        if (part.get("appid") != 730 or type(part.get("goods_id")) is not int
                or part["goods_id"] != goods_id or part.get("seller_id", seller_id) != seller_id
                or part.get("buyer_steam_id", owner) != owner
                or any(part.get(k, asset_id) != asset_id for k in ("assetid", "asset_id"))
                or any(str(part.get(k, 1)) != "1" for k in ("num", "amount"))):
            return False
    return True


def _ordinary_alipay(row):
    # These are bill fields, not preview options or the account's current settings.
    return (type(row.get("mode")) is int and row["mode"] == 5
            and type(row.get("type")) is int and row["type"] == 1
            and type(row.get("swap_asset_count")) is int and row["swap_asset_count"] == 0
            and row.get("swap_asset_infos") in (None, []) and row.get("bundle_info") in (None, {})
            and row.get("batch_id") in (None, "")
            and all(row.get(k) is False for k in
                    ("is_remote", "has_bargain", "buyer_cookie_invalid", "seller_cookie_invalid"))
            and type(row.get("pay_method")) is int and row["pay_method"] in (_ZFT_PAGE, _ZFT_APP)
            and row.get("pay_method_text") == "支付宝支付"
            and row.get("supported_pay_channels") == ["alipay"]
            and row.get("currency", "CNY") == "CNY"
            and ("passback_params" not in row or row["passback_params"] == "{}")
            and all(k in row and row[k] is None for k in ("coupon_info", "coupon_infos"))
            and row.get("used_cdkey_id") in (None, "") and row.get("coupon_id") in (None, ""))


def _minor(value, *, zero=False):
    if type(value) not in (int, str, float) or not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?", str(value)):
        raise ValueError("Invalid bill amount")
    return buy_amount_minor(value, allow_zero=zero)


def _amounts_match(row, price, confirmed):
    try:
        cost = _minor(price)
        if (any(_minor(row[k]) != cost for k in ("price", "real_price", "sell_price", "list_page_price"))
                or _minor(row["pay_channel_fee"], zero=True) != 0
                or any(_minor(row[k], zero=True) != 0 for k in ("pay_fee_rate", "refund_amount") if k in row)):
            return False
        for key in ("original_price", "discounted_price", "real_price_without_discount"):
            if row.get(key) is not None and _minor(row[key]) != cost:
                return False
        total = row["price_with_pay_fee"]  # A missing key is never the observed explicit null.
        return confirmed if total is None else _minor(total) == cost
    except (KeyError, ValueError):
        return False


def _uncontested(row):
    text = row.get("state_text", "")
    return (isinstance(text, str) and not re.search(
                r"退款|退回|取消|撤销|关闭|过期|超时|失败|异常|风控|验证|refund|cancel|closed|fail|expired", text, re.I)
            and row.get("error_text") in (None, "") and row.get("error") in (None, "")
            and row.get("fail_confirm") is None and row.get("success", True) is True
            and row.get("code", "OK") == "OK"
            and all(row.get(k, False) is False for k in
                    ("closed", "refunded", "is_refund", "is_refunded", "cancelled", "identity_conflict"))
            and row.get("refund_time") in (None, 0) and row.get("refund_status") in (None, ""))


def _epoch(value):
    return type(value) in (int, float) and 0 < value < 253402300800


def _payable(row, now):
    # This must be positive evidence of an unexpired payment window. Neither a
    # negative countdown nor a fulfilment progress code is an invitation to pay.
    expires = row.get("pay_expire_time")
    return (row["pay_method"] == _ZFT_PAGE and row.get("state") == "PAYING" and row["progress"] == 102
            and type(expires) is int and _epoch(expires) and expires > now
            and 0 < row["pay_expire_timeout"] <= expires - row["created_at"]
            and all(row.get(k, False) is False for k in
                    ("paid", "auto_pay", "has_sent_offer", "is_seller_asked_to_send_offer"))
            and row.get("tradeofferid") in (None, "") and row.get("transact_time") in (None, 0)
            and row.get("state_text", "") in ("", "待付款", "待支付", "等待付款", "等待支付", "等待你付款", "等待你支付"))


def classify_bill(row, *, order_id, sell_order_id, goods_id, owner, price, created_after, now,
                  seller_id, asset_id, cashier_confirmed=False) -> str:
    """Classify only a fresh detail for a pinned single ZFT_PAGE intent.

    The caller must bind created_after to the original send and cashier_confirmed
    to that bill's independent, literal auto_pay=True cashier result. A payable
    classification is not permission to pay, retry, or clear an unresolved write.
    """
    if (type(cashier_confirmed) is not bool
            or not _identity_matches(row, order_id, sell_order_id, goods_id, owner, seller_id, asset_id)
            or not _ordinary_alipay(row) or not _uncontested(row)
            or (row["pay_method"] == _ZFT_APP and not cashier_confirmed)
            or (cashier_confirmed and row.get("auto_pay", True) is not True)
            or not _amounts_match(row, price, cashier_confirmed)):
        return "unknown"

    created, paid = row.get("created_at"), row.get("buyer_pay_time")
    timeout = row.get("pay_expire_timeout")
    if (not _epoch(created_after) or not _epoch(now) or type(created) is not int
            or not created_after <= created <= now or type(paid) is not int or type(timeout) is not int):
        return "unknown"

    state, progress = row.get("state"), row.get("progress")
    if type(progress) is not int or progress <= 0 or progress in (105, 106):
        return "unknown"
    if paid == 0:
        return "payable" if not cashier_confirmed and _payable(row, now) else "unknown"

    if (not created <= paid <= now or timeout >= 0 or progress == 102
            or state not in _FULFILMENT_STATES or row.get("paid", True) is not True
            or re.search(r"未付|待付|待支|等待.*[付支]|unpaid", row.get("state_text", ""), re.I)):
        return "unknown"
    if state == "TO_DELIVER" or progress in (305, 309) or (state == "SUCCESS" and progress == 109):
        return "paid"
    return "unknown"
