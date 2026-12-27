"""Synthetic history pages; never create a client, load cookies or make a request."""
from copy import deepcopy
import time
from unittest.mock import Mock, call

import pytest

from buff.buyer import API_HISTORY, BuffBuyer
from buff.continuation_history import require_clear_history
from buff.request_policy import (
    BuffAuthExpired, BuffRateLimited, BuffRequestBlocked, BuffRiskControlTriggered,
    BuffVerificationRequired, BuffWriteResultUnknown,
)


OWNER = "1" * 17
SINCE = 1700000000.5
NOW = int(SINCE) + 10000
LOCAL = {"goods_id": 7, "price": 1.09, "archived": False}


@pytest.fixture(autouse=True)
def fixed_time(monkeypatch):
    monkeypatch.setattr(time, "time", lambda: NOW)


def order(oid="bill", **changes):
    # Projected history, not the single-bill status or the payment preview.
    return dict({
        "id": oid, "buyer_steamid": OWNER, "game": "csgo", "appid": 730, "goods_id": 7,
        "asset_info": {"goods_id": 7, "appid": 730, "contextid": 2}, "sell_order_id": None,
        "created_at": NOW - 100, "buyer_pay_time": NOW - 90, "pay_expire_timeout": -1,
        "state": "SUCCESS", "state_text": "购买成功", "error_text": None,
        "pay_method": 50, "pay_method_text": "支付宝支付", "pay_channel_fee": "0",
        "price": "1.09", "real_price": "1.09", "price_with_pay_fee": None,
        "sell_price": "1.09", "list_page_price": "1.09",
    }, **changes)


def old(i, **changes):
    return dict({"id": f"old-{i}", "buyer_steamid": OWNER, "state": "SUCCESS",
                 "created_at": 1000, "buyer_pay_time": 1010}, **changes)


def redacted(i=0, **changes):
    return dict(order(f"early-{i}", buyer_steamid="", progress=109,
                      created_at=int(SINCE) - 10, buyer_pay_time=int(SINCE)), **changes)


def pages(rows):
    return [{"code": "OK", "msg": None, "data": {
        "items": rows[offset:offset + 30], "total_page": (len(rows) + 29) // 30,
        "page_num": offset // 30 + 1, "page_size": 30, "total_count": len(rows),
        "goods_infos": {"7": {"market_hash_name": "Challengers"}},
    }} for offset in range(0, len(rows), 30)]


def client(*responses):
    buyer = object.__new__(BuffBuyer)
    buyer.steam_id = OWNER
    buyer._make_request = Mock(side_effect=responses)
    buyer.verify_session = Mock(side_effect=AssertionError)
    buyer.check_wait_pay_orders = Mock(side_effect=AssertionError)
    return buyer


def check(buyer, **options):
    args = dict(owner=OWNER, since=SINCE, expected_orders={"bill": dict(LOCAL)})
    return require_clear_history(buyer, **{**args, **options})


def test_eight_pages_reconcile_only_the_reviewed_window_once_without_writes():
    rows = [order(f"paid-{i}", price=p, real_price=p, sell_price=p, list_page_price=p)
            for i, p in enumerate(["1.50"] * 8 + ["1.91"])]
    rows.append(order("closed", state="FAIL", state_text="购买失败-已退款", error_text="报价超时"))
    expected = {r["id"]: dict(LOCAL, price=float(r["price"]), archived=r["state"] == "FAIL") for r in rows}
    rows.extend(old(i, pay_method=6, pay_expire_timeout=-1) for i in range(180))
    rows.extend(old(i, state="FAIL", pay_expire_timeout=-1) for i in range(180, 205))
    rows.extend(redacted(i) for i in range(7))
    responses = pages(rows)
    original = deepcopy((responses, expected))
    buyer = client(*responses)
    assert check(buyer, expected_orders=expected) is None
    assert (responses, expected) == original
    assert buyer._make_request.call_args_list == [
        call("GET", API_HISTORY, params={"game": "csgo", "page_num": str(i), "page_size": "30"},
             headers={"Referer": "https://buff.163.com/market/buy_order/history?game=csgo"})
        for i in range(1, 9)
    ]
    buyer.check_wait_pay_orders.assert_not_called()
    buyer.verify_session.assert_not_called()


@pytest.mark.parametrize("key", [
    "buyer_steamid", "created_at", "buyer_pay_time", "state", "progress",
    "pay_expire_timeout", "id", "game", "appid", "goods_id",
])
def test_redacted_history_requires_explicit_fields(key):
    row = redacted()
    del row[key]
    with pytest.raises(ValueError):
        check(client(*pages([order(), row])))


@pytest.mark.parametrize("changes", [
    {"buyer_steamid": None}, {"buyer_steamid": " "}, {"buyer_steamid": 0},
    {"buyer_steamid": "2" * 17}, {"asset_info": {"buyer_steamid": OWNER}},
    {"asset_info": {"buyer_steamid": "2" * 17}}, {"buyer_steam_id": OWNER},
    {"asset_info": {"buyer_steam_id": OWNER}}, {"asset_info": {"buyer_steamid": None}},
    {"asset_info": []},
    {"created_at": int(SINCE) + 1}, {"buyer_pay_time": int(SINCE) + 1},
    {"buyer_pay_time": 0}, {"buyer_pay_time": int(SINCE) - 11},
    {"state": "FAIL"}, {"state": "REFUNDED"}, {"state": "TO_DELIVER"},
    {"state": "PAYING"}, {"state": "UNKNOWN"}, {"state_text": "等待你付款"},
    {"state_text": "未支付"}, {"state_text": "等待卖家发货"}, {"error_text": "待付款"},
    {"state_text": "发货中"}, {"state_text": "支付状态不明"},
    {"progress": 108}, {"progress": "109"}, {"progress": 109.0},
    {"pay_expire_timeout": 0}, {"pay_expire_timeout": -1.0},
    {"game": "dota2"}, {"appid": 570}, {"appid": 730.0}, {"goods_id": 0},
    {"batch_id": "batch"}, {"quantity": 2}, {"buyer_cookie_invalid": True},
    {"bill_order_id": "bill"}, {"asset_info": {"order_id": "bill"}},
    {"asset_info": {"appid": 570}}, {"asset_info": {"goods_id": 8}},
])
def test_only_unambiguous_completed_redacted_success_can_be_excluded(changes):
    with pytest.raises(ValueError):
        check(client(*pages([order(), redacted(**changes)])))


@pytest.mark.parametrize("rows, since", [
    ([order(), redacted()], int(SINCE)),  # paid exactly at the cut
    ([redacted(id="bill")], SINCE),
    ([order(buyer_steamid="", progress=109)], SINCE),
    ([order(), redacted(), redacted()], SINCE),
])
def test_redacted_order_must_precede_cut_and_never_match_local_or_duplicate(rows, since):
    with pytest.raises(ValueError):
        check(client(*pages(rows)), since=since)


def test_only_total_page_and_items_are_required_for_pagination():
    rows = [old(i) for i in range(30)] + [order()]
    buyer = client(*[{"code": "OK", "data": {"items": block, "total_page": "2"}}
                     for block in (rows[:30], rows[30:])])
    assert check(buyer) is None
    assert buyer._make_request.call_count == 2


def test_fifteen_pages_allowed_but_sixteen_stop_at_first_response():
    rows = [order(), *[old(i) for i in range(449)]]
    buyer = client(*pages(rows))
    assert check(buyer) is None and buyer._make_request.call_count == 15
    too_many = client(*pages([*rows, old(450)]))
    with pytest.raises(ValueError):
        check(too_many)
    assert too_many._make_request.call_count == 1


def test_previous_terminal_refunds_and_unpaid_failures_are_not_current_orders():
    rows = [order(), old(1, state="REFUNDED"), old(2, state="FAIL", buyer_pay_time=0),
            old(3, state="FAIL", state_text="购买失败-已退款", error_text="报价超时")]
    assert check(client(*pages(rows))) is None


@pytest.mark.parametrize("state", ["PAYING", "TO_DELIVER", "DELIVERING", "RECEIVING"])
def test_already_paid_awaiting_fulfillment_is_not_a_new_payment(state):
    row = order(state=state, state_text="等待你发起报价", price_with_pay_fee="1.090", pay_channel_fee="0.00")
    assert check(client(*pages([row]))) is None


def test_archived_unpaid_failure_is_only_closed_not_paid():
    row = order(state="FAIL", buyer_pay_time=0, state_text="购买失败", error_text="订单已取消")
    assert check(client(*pages([row])), expected_orders={"bill": dict(LOCAL, archived=True)}) is None
    with pytest.raises(ValueError):
        check(client(*pages([row])))


@pytest.mark.parametrize("changes", [
    {"state": "UNKNOWN"}, {"state": "WAIT_PAY"}, {"state": "FAIL"}, {"state": "REFUNDED"},
    {"state": "PAYING", "pay_expire_timeout": 0}, {"state": "PAYING", "pay_expire_timeout": 90},
    {"state": "PAYING", "pay_expire_timeout": None}, {"state": "PAYING", "buyer_pay_time": 0},
    {"state": "PAYING", "state_text": "等待你付款"}, {"state": "TO_DELIVER", "buyer_pay_time": 0},
    {"state": "PAYING", "state_text": "未付款"}, {"state_text": "购买失败-已退款"},
    {"state": "TO_DELIVER", "state_text": "支付失败"},
    {"pay_expire_timeout": False}, {"state": []}, {"error_text": "private"},
    {"buyer_pay_time": False}, {"buyer_pay_time": "1000"}, {"buyer_pay_time": None},
    {"buyer_pay_time": 0}, {"buyer_pay_time": NOW + 1}, {"buyer_pay_time": NOW - 101},
    {"created_at": 0}, {"created_at": True}, {"created_at": float("nan")},
    {"created_at": int(SINCE)}, {"buyer_steamid": "private"}, {"buyer_steamid": int(OWNER)},
    {"game": "dota2"}, {"appid": 570}, {"goods_id": 8}, {"goods_id": True},
    {"quantity": 2}, {"bill_order_id": "other"}, {"id": " bill"}, {"id": None},
    {"asset_info": {"goods_id": 8}}, {"asset_info": {"buyer_steamid": "private"}},
    {"asset_info": {"amount": 2}}, {"asset_info": {"appid": 570}},
    {"price": "1.091"}, {"price": "1.090e0"}, {"real_price": "1.10"},
    {"real_price": None}, {"real_price": "1_0.9e-1"}, {"price_with_pay_fee": "1.11"},
    {"list_page_price": "2.00"}, {"sell_price": "2.00"},
    {"pay_channel_fee": "0.01"}, {"pay_channel_fee": False}, {"pay_channel_fee": None},
    {"pay_method": True}, {"pay_method": 6}, {"pay_method": 49}, {"pay_method": "50"},
    {"pay_method_text": "余额支付"}, {"buyer_cookie_invalid": True},
])
def test_unverified_or_conflicting_current_order_blocks(changes):
    with pytest.raises(ValueError) as exc:
        check(client(*pages([order(**changes)])))
    assert "private" not in str(exc.value) and OWNER not in str(exc.value)


@pytest.mark.parametrize("key", [
    "buyer_steamid", "buyer_pay_time", "created_at", "price", "real_price", "pay_channel_fee",
    "pay_method", "pay_method_text", "goods_id", "game", "id", "state", "pay_expire_timeout",
])
def test_missing_critical_fields_never_default_to_paid(key):
    row = order(state="PAYING", state_text="等待你发起报价")
    del row[key]
    with pytest.raises(ValueError):
        check(client(*pages([row])))


@pytest.mark.parametrize("row", [
    order(), order(state="TO_DELIVER"), order(state="REFUNDED", buyer_pay_time=0),
    order(state="FAIL", state_text="购买失败-已退款", buyer_pay_time=0),
    order(state="FAIL", state_text="购买失败-已退款", real_price="1.10"),
    order(state="FAIL", state_text="购买失败-已退款", pay_method=6),
])
def test_archive_cannot_hide_a_live_or_unverified_debit(row):
    with pytest.raises(ValueError):
        check(client(*pages([row])), expected_orders={"bill": dict(LOCAL, archived=True)})


@pytest.mark.parametrize("extra", [
    order("missing"), order("missing", state="PAYING"),
    order("missing", state="FAIL", state_text="购买失败-已退款"),
    old(1, buyer_pay_time=NOW - 1), old(1, state="PAYING", pay_expire_timeout=0),
    old(1, state="PAYING", pay_expire_timeout=-1), old(1, state="UNKNOWN"),
    old(1, state="FAIL", state_text="等待支付"), old(1, state="WAIT_PAY"),
    old(1, state="FAIL", error_text="待付款"),
    old(1, buyer_steamid="foreign"), old(1, buyer_pay_time=0),
    old(1, created_at=None), old(1, buyer_pay_time=True),
])
def test_check_every_page_for_extra_spend_or_unclear_earlier_payments(extra):
    buyer = client(*pages([order(), *[old(i) for i in range(2, 31)], extra]))
    with pytest.raises(ValueError):
        check(buyer)
    assert buyer._make_request.call_count == 2


@pytest.mark.parametrize("rows", [
    [old(0)], [order(), order()], [order(), old(0), old(0)], [order(), None],
    [order(), *[old(i) for i in range(29)], order()], [old(1, id="bill")],
])
def test_missing_duplicate_or_reused_bills_cannot_clear_history(rows):
    with pytest.raises(ValueError):
        check(client(*pages(rows)))


@pytest.mark.parametrize("patch", [
    {"total_page": None}, {"total_page": 0}, {"total_page": True}, {"total_page": 16},
    {"total_page": "01"}, {"page_num": 2}, {"page_num": True}, {"page_size": 10},
    {"items": []}, {"items": {}}, {"items": [old(i) for i in range(31)]},
    {"total_count": 2}, {"total_count": False}, {"has_more": True},
])
def test_unreliable_page_is_not_retried(patch):
    first = pages([order()])[0]
    first["data"].update(patch)
    buyer = client(first)
    with pytest.raises(ValueError):
        check(buyer)
    assert buyer._make_request.call_count == 1


@pytest.mark.parametrize("problem", ["missing-count", "short", "changed", "skipped", "truncated"])
def test_late_pagination_failures_invalidate_earlier_matches(problem):
    first, last = pages([order(), *[old(i) for i in range(31)]])
    if problem == "missing-count":
        del first["data"]["total_page"]
    elif problem == "short":
        first["data"]["items"].pop()
    elif problem == "changed":
        last["data"]["total_page"] = 3
    elif problem == "skipped":
        last["data"]["page_num"] = 3
    else:
        last["data"]["items"].pop()
    buyer = client(first, last)
    with pytest.raises(ValueError):
        check(buyer)
    assert buyer._make_request.call_count == (1 if problem in {"missing-count", "short"} else 2)


@pytest.mark.parametrize("failure", [
    None, {"code": "Login Required", "msg": "private"}, {"code": "OK", "data": []},
    {"code": "OK", "data": {"items": [order()]}, "error": "private"},
    BuffAuthExpired("private"), TimeoutError("private"), ValueError("private"),
])
def test_failure_is_redacted_and_stops_without_repeating_get(failure):
    first = pages([order(), *[old(i) for i in range(30)]])[0]
    buyer = client(first, failure)
    with pytest.raises(ValueError) as exc:
        check(buyer)
    assert "private" not in str(exc.value) and len(str(exc.value)) < 60
    assert buyer._make_request.call_count == 2


@pytest.mark.parametrize("failure", [
    BuffRateLimited(120), BuffRequestBlocked(), BuffRiskControlTriggered(),
    BuffVerificationRequired(), BuffWriteResultUnknown(),
])
def test_protective_exceptions_propagate_unchanged(failure):
    buyer = client(failure)
    with pytest.raises(type(failure)) as exc:
        check(buyer)
    assert exc.value is failure and buyer._make_request.call_count == 1


@pytest.mark.parametrize("options", [
    {"owner": ""}, {"owner": "2" * 17}, {"since": True}, {"since": 0}, {"since": float("nan")},
    {"since": float("inf")}, {"expected_orders": {}}, {"expected_orders": {" bill": LOCAL}},
    *[{"expected_orders": {"bill": dict(LOCAL, **patch)}} for patch in (
        {"price": 1.091}, {"price": True}, {"price": float("nan")}, {"price": "1.09"},
        {"goods_id": True}, {"goods_id": "7"}, {"archived": 0}, {"archived": None},
        {"account_id": "other"}, {"buff_order_id": "other"},
    )],
])
def test_invalid_input_stops_before_history_get(options):
    buyer = client()
    with pytest.raises(ValueError):
        check(buyer, **options)
    buyer._make_request.assert_not_called()


def test_binding_must_not_change_during_read():
    buyer = client()

    def changed(*args, **kwargs):
        buyer.steam_id = "2" * 17
        return pages([order()])[0]

    buyer._make_request.side_effect = changed
    with pytest.raises(ValueError):
        check(buyer)
    assert buyer._make_request.call_count == 1


def test_caller_order_change_during_read_is_rejected():
    expected = {"bill": dict(LOCAL)}
    buyer = client()

    def changed(*args, **kwargs):
        expected["bill"]["archived"] = True
        return pages([order()])[0]

    buyer._make_request.side_effect = changed
    with pytest.raises(ValueError):
        check(buyer, expected_orders=expected)


@pytest.mark.parametrize("channel", [49, 50])
def test_new_history_requires_exact_independent_cashier_proof(channel):
    proof = dict(LOCAL, actual_method=channel, paid_at=NOW-90, listing="sale")
    assert check(client(*pages([order(pay_method=channel)])), expected_orders={"bill":proof}) is None
    for changed in (dict(actual_method=99-channel), dict(paid_at=NOW-91), dict(actual_method=49.0),
                    dict(paid_at=0), dict(listing=""), dict(listing=None)):
        with pytest.raises(ValueError):
            check(client(*pages([order(pay_method=channel)])), expected_orders={"bill":{**proof,**changed}})
    with pytest.raises(ValueError):
        check(client(*pages([order(pay_method=channel, sell_order_id="other")])),expected_orders={"bill":proof})
