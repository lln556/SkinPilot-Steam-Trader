"""Read-only cross-check of previously recorded CS2 bills, never a payment grant."""
import re
import time

from utils.money import buy_amount_minor

from .buyer import API_HISTORY, _history_page_count
from .order_identity import matches_cs2_order, valid_order_id
from .request_policy import BuffAuthExpired, BuffRequestBlocked, BuffWriteResultUnknown


_PAGE_SIZE = 30
_MAX_PAGES = 15
_FULFILLING = {"PAYING", "TO_DELIVER", "DELIVERING", "RECEIVING"}
_CLOSED = {"FAIL", "REFUNDED", "CANCELLED", "CANCELED", "CLOSED"}
_PENDING = re.compile(
    r"(待|请|去|需要?|正在)(买家|买方|你|您)?(付款|支付)|(付款|支付)中|"
    r"(WAIT(ING)?|PENDING)[ _-]?(FOR[ _-]?)?PAY", re.I,
)
_NOT_PAID = re.compile(r"未(付款|支付)|(付款|支付|购买)失败|退款")


def _require(ok, reason="BUFF 历史订单异常"):
    if not ok:
        raise ValueError(reason)


def _minor(value, *, allow_zero=False):
    _require(type(value) in (int, float, str)
             and re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?", str(value)), "BUFF 订单金额异常")
    try:
        return buy_amount_minor(value, allow_zero=allow_zero)
    except ValueError:
        raise ValueError("BUFF 订单金额异常") from None


def _expected(orders, owner):
    _require(type(orders) is dict and 0 < len(orders) <= _MAX_PAGES * _PAGE_SIZE, "本地订单异常")
    result = {}
    for oid, row in orders.items():
        _require(valid_order_id(oid) and type(row) is dict
                 and row.get("account_id", owner) == owner and row.get("buff_order_id", oid) == oid
                 and type(row.get("goods_id")) is int and row["goods_id"] > 0
                 and type(row.get("price")) in (int, float)
                 and type(row.get("archived")) is bool, "本地订单异常")
        proof = None
        if any(k in row for k in ("actual_method", "paid_at", "listing")):
            _require(type(row.get("actual_method")) is int and row["actual_method"] in (49, 50)
                     and type(row.get("paid_at")) is int and row["paid_at"] > 0
                     and valid_order_id(row.get("listing")), "本地支付凭证异常")
            proof = (row["actual_method"], row["paid_at"], row["listing"])
        result[oid] = (row["goods_id"], _minor(row["price"]), row["archived"], proof)
    return result


def _read_page(buyer, page):
    try:
        response = buyer._make_request(
            "GET", API_HISTORY,
            params={"game": "csgo", "page_num": str(page), "page_size": str(_PAGE_SIZE)},
            headers={"Referer": "https://buff.163.com/market/buy_order/history?game=csgo"},
        )
    except (BuffRequestBlocked, BuffWriteResultUnknown):
        raise  # Preserve the original cooldown, verification or unknown-result signal.
    except BuffAuthExpired:
        raise ValueError("BUFF 登录失效") from None
    except Exception:
        raise ValueError("BUFF 历史读取失败") from None
    _require(type(response) is dict and response.get("code") == "OK"
             and all(response.get(k) in (None, "") for k in ("error", "msg", "message"))
             and type(response.get("data")) is dict, "BUFF 历史响应异常")
    return response["data"]


def _history(buyer, owner):
    pages = total = None
    for page in range(1, _MAX_PAGES + 1):
        _require(getattr(buyer, "steam_id", None) == owner, "BUFF 绑定不符")
        data = _read_page(buyer, page)
        _require(getattr(buyer, "steam_id", None) == owner, "BUFF 绑定不符")
        pages = _history_page_count(data, pages)
        items = data.get("items")
        _require("total_page" in data and pages and page <= pages <= _MAX_PAGES
                 and str(data.get("page_num", page)) == str(page)
                 and str(data.get("page_size", _PAGE_SIZE)) == str(_PAGE_SIZE)
                 and ("has_more" not in data or data["has_more"] is (page < pages))
                 and type(items) is list and 0 < len(items) <= _PAGE_SIZE
                 and (page == pages or len(items) == _PAGE_SIZE), "BUFF 历史分页异常")
        if "total_count" in data:
            raw = str(data["total_count"])
            _require(re.fullmatch(r"[1-9][0-9]{0,2}", raw)
                     and (total is None or int(raw) == total)
                     and (int(raw) - 1) // _PAGE_SIZE + 1 == pages, "BUFF 历史条数异常")
            total = int(raw)
        if page == pages and total is not None:
            _require((page - 1) * _PAGE_SIZE + len(items) == total, "BUFF 历史缺页")
        yield from items
        if page == pages:
            return
    raise ValueError("BUFF 历史超出核验范围")


def _verify_paid(row, cost, channel):
    # The history channel is not the preview selector. A null gross total
    # or listing link is never settlement evidence for a new checkout.
    _require(type(row.get("pay_method")) is int and row["pay_method"] == channel
             and row.get("pay_method_text") == "支付宝支付", "BUFF 历史渠道不符")
    _require(_minor(row.get("real_price")) == cost
             and _minor(row.get("pay_channel_fee"), allow_zero=True) == 0, "BUFF 实付金额不符")
    for key in ("sell_price", "list_page_price", "price_with_pay_fee"):
        if key in row and not (key == "price_with_pay_fee" and row[key] is None):
            _require(_minor(row[key]) == cost, "BUFF 实付金额不符")


def _check_redacted_success(row, owner):
    _require(row["state"] == "SUCCESS" and type(row.get("progress")) is int and row["progress"] == 109
             and row.get("pay_expire_timeout") == -1
             and not re.search(r"待|中$|未知|不明|取消|关闭|失败", row.get("state_text", "")),
             "BUFF 待付或状态不明")
    _require(row.get("game") == "csgo" and type(row.get("appid")) is int and row["appid"] == 730
             and type(row.get("goods_id")) is int and row["goods_id"] > 0
             and row.get("batch_id") in (None, "") and row.get("buyer_cookie_invalid", False) is False,
             "BUFF 原单不符")

    # Even an alias equal to owner contradicts a redacted recipient. Check
    # the remaining CS2/bill aliases without filling in a recipient.
    asset = row.get("asset_info", {})
    _require(type(asset) is dict and "buyer_steamid" not in asset
             and all(part.get("buyer_steam_id", "") == "" for part in (row, asset)),
             "BUFF 历史归属不符")
    identity = row.copy()
    del identity["buyer_steamid"]
    _require(matches_cs2_order(identity, row["id"], owner), "BUFF 历史归属不符")


def _check_order(row, expected, since, now, owner):
    state, text = row.get("state"), row.get("state_text", "")
    error = row.get("error_text")
    created, paid = row.get("created_at"), row.get("buyer_pay_time")
    _require(type(state) is str and (error is None or type(error) is str))
    closed = state in _CLOSED
    _require((closed or state == "SUCCESS" or state in _FULFILLING)
             and type(text) is str and not _PENDING.search(text)
             and not _PENDING.search(error or "")
             and (closed or not error and not _NOT_PAID.search(text)), "BUFF 待付或状态不明")
    if state == "PAYING" or "pay_expire_timeout" in row:
        timeout = row.get("pay_expire_timeout")
        _require(type(timeout) is int and timeout == -1, "BUFF 待付或状态不明")
    _require(type(created) is int and 0 < created <= now and type(paid) is int
             and (paid == 0 or created <= paid <= now), "BUFF 付款时间异常")
    if not paid:
        _require(closed and state != "REFUNDED" and text != "购买失败-已退款", "BUFF 未核实付款")
    elif closed:
        _require(state in ("FAIL", "REFUNDED"), "BUFF 付款状态冲突")

    if row.get("buyer_steamid") == "":
        _require(expected is None and created < since and 0 < paid < since, "BUFF 历史边界不符")
        _check_redacted_success(row, owner)
        return

    _require(row.get("buyer_steamid") == owner and matches_cs2_order(row, row["id"], owner),
             "BUFF 历史归属不符")
    if created < since:
        # A pre-cut creation cannot hide a later debit. Earlier settled bills
        # need not be in this local window or have used its payment channel.
        _require(expected is None and paid < since and state not in _FULFILLING, "BUFF 历史边界不符")
        return

    _require(expected is not None, "BUFF 存在账外订单")
    goods, cost, archived, proof = expected
    if proof:
        _require(paid == proof[1] and row.get("sell_order_id", "") in (proof[2], None)
                 and row.get("pay_expire_timeout") == -1, "新单实付凭证冲突")
    _require(row.get("game") == "csgo" and row.get("appid") == 730
             and type(row.get("goods_id")) is int and row["goods_id"] == goods
             and row.get("buyer_cookie_invalid", False) is False
             and row.get("batch_id") in (None, "") and closed == archived
             and _minor(row.get("price")) == cost, "BUFF 原单不符")
    if paid:
        _verify_paid(row, cost, proof[0] if proof else 50)


def require_clear_history(buyer, *, owner, expected_orders, since) -> None:
    """Check a caller-verified buyer under its existing activity lock. No retries.

    Only the specified window is reconciled to local purchases. Every page,
    including earlier terminal orders, must be free of unresolved payments.
    """
    now = time.time()
    _require(type(owner) is str and re.fullmatch(r"[1-9][0-9]{16}", owner)
             and type(since) in (int, float) and 0 < since <= now, "BUFF 核验参数异常")
    expected = _expected(expected_orders, owner)
    seen = set()
    for row in _history(buyer, owner):
        _require(type(row) is dict and valid_order_id(row.get("id")), "BUFF 订单标识异常")
        oid = row["id"]
        _require(oid not in seen, "BUFF 历史订单重复")
        _check_order(row, expected.get(oid), since, now, owner)
        seen.add(oid)
    _require(expected.keys() <= seen and expected == _expected(expected_orders, owner), "BUFF 原单缺失或变化")
