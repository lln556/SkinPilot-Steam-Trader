"""Offline only. Synthetic IDs/times; field shapes from the redacted single-bill sample."""

from copy import deepcopy
from unittest.mock import Mock

import httpx
import pytest

from buff.bill_status import classify_bill, read_bill
from buff.buyer import BuffBuyer
from buff.request_policy import BuffAuthExpired, BuffRateLimited, BuffVerificationRequired
from test_buff_request_policy import FakeResponse, FakeSession, STEAM_ID, no_wait_policy


URL = "https://buff.163.com/api/market/bill_order/batch/info"
NOW = 1_800_000_000
EXPECTED = dict(order_id="bill-1", sell_order_id="sale-1", goods_id=123, owner=STEAM_ID,
                price="2.15", created_after=NOW - 15, now=NOW, seller_id="seller", asset_id="12345")


def detail(**changes):
    row = dict(
        id="bill-1", sell_order_id="sale-1", buyer_steamid=STEAM_ID, seller_id="seller",
        game="csgo", appid=730, goods_id=123, mode=5, type=1, swap_asset_count=0,
        asset_info=dict(assetid="12345", appid=730, contextid=2, goods_id=123),
        is_remote=False, has_bargain=False, buyer_cookie_invalid=False, seller_cookie_invalid=False,
        coupon_info=None, coupon_infos=None, original_price=None, price="2.15", real_price="2.15",
        sell_price="2.15", list_page_price="2.15", pay_channel_fee="0", price_with_pay_fee=None,
        pay_method=50, pay_method_text="支付宝支付", supported_pay_channels=["alipay"],
        created_at=NOW - 10, buyer_pay_time=NOW - 2, pay_expire_timeout=-1,
        state="SUCCESS", progress=109, error_text=None, fail_confirm=None,
    )
    row.update(changes)
    return row


def unpaid(**changes):
    row = detail(pay_method=49, price_with_pay_fee="2.15", buyer_pay_time=0, state="PAYING",
                 progress=102, pay_expire_time=NOW + 60, pay_expire_timeout=60, has_sent_offer=False)
    row.update(changes)
    return row


def classify(row, **changes):
    return classify_bill(row, **{**EXPECTED, **changes})


def response(*rows):
    return {"code": "OK", "data": {"items": list(rows), "goods_infos": {
        "123": {"market_hash_name": "Challengers"}}, "user_infos": {}}}


def test_read_only_one_exact_bill_without_projection_or_mutation():
    row = detail()
    original = deepcopy(row)
    session = FakeSession(FakeResponse(response(row)))
    buyer = BuffBuyer("", steam_id=STEAM_ID, session=session, request_policy=no_wait_policy())
    result = read_bill(buyer, "bill-1", expected_name="Challengers")
    assert result == original
    assert classify(result) == "unknown"
    assert classify(result, cashier_confirmed=True) == "paid"
    assert result == row == original
    assert [(m, url, kw["params"]) for m, url, kw in session.calls] == [
        ("GET", URL, {"bill_orders": "bill-1"})]


@pytest.mark.parametrize("infos", [
    None, [], {}, {"123": None}, {"123": {}}, {"123": {"market_hash_name": None}},
    {"124": {"market_hash_name": "Challengers"}}, {123: {"market_hash_name": "Challengers"}},
    {"123": {"market_hash_name": "Challengers "}}, {"123": {"market_hash_name": "challengers"}},
])
def test_expected_name_must_match_the_specific_goods_info(infos):
    buyer = Mock(steam_id=STEAM_ID)
    reply = response(detail())
    reply["data"]["goods_infos"] = infos
    buyer._make_request.return_value = reply
    assert read_bill(buyer, "bill-1", expected_name="Challengers") == {}
    assert buyer._make_request.call_count == 1


def test_name_check_is_optional_but_cannot_be_satisfied_by_the_item_itself():
    buyer = Mock(steam_id=STEAM_ID)
    row = detail(market_hash_name="Challengers")
    buyer._make_request.return_value = {"code": "OK", "data": {"items": [row]}}
    assert read_bill(buyer, "bill-1") == row
    assert read_bill(buyer, "bill-1", expected_name="Challengers") == {}
    assert read_bill(buyer, "bill-1", expected_name="") == {}


def test_buyer_must_not_change_during_the_read():
    buyer = Mock(steam_id=STEAM_ID)

    def changed(*args, **kwargs):
        buyer.steam_id = "7" * 17
        return response(detail(buyer_steamid=buyer.steam_id))

    buyer._make_request.side_effect = changed
    assert read_bill(buyer, "bill-1") == {}
    assert buyer._make_request.call_count == 1


@pytest.mark.parametrize("oid", [None, True, 1, "", "0", " bill-1", "bill-1 ", "bill-1,bill-2",
                                 "bill-1&x=1", "bill-1/2", "a" * 201])
def test_bad_id_never_sends(oid):
    buyer = Mock()
    assert read_bill(buyer, oid) == {}
    buyer._make_request.assert_not_called()


@pytest.mark.parametrize("reply", [
    None, [], {}, {"code": "OK", "data": None}, {"code": "OK", "data": {"items": {}}},
    dict(response(detail()), code="FAIL"), dict(response(detail()), success=False),
    dict(response(detail()), error="failed"), dict(response(detail()), bill_order_id="other"),
    {"code": "OK", "data": {"items": [detail()], "total_count": 2}},
    response(), response(None), response({}), response(detail(), detail()),
    response(detail(), detail(id="other")), response(detail(id="other")), response(detail(id=" bill-1")),
    response(detail(order_id="other")), response(detail(asset_info={"bill_order_id": "other"})),
    response(detail(buyer_steamid="other")), response(detail(buff_sell_order_id="other")),
])
def test_read_rejects_ambiguous_or_contradictory_replies(reply):
    buyer = Mock(steam_id=STEAM_ID)
    buyer._make_request.return_value = reply
    assert read_bill(buyer, "bill-1") == {}
    buyer._make_request.assert_called_once_with("GET", URL, params={"bill_orders": "bill-1"})


@pytest.mark.parametrize("reply,exc", [
    (FakeResponse(None, status_code=429), BuffRateLimited),
    (FakeResponse(None, status_code=401), BuffAuthExpired),
    (FakeResponse({"code": "CAPTCHA"}), BuffVerificationRequired),
    (FakeResponse(None, status_code=302, headers={"Location": "/other"}), BuffVerificationRequired),
    (httpx.ReadTimeout("offline"), httpx.ReadTimeout),
])
def test_read_preserves_policy_exceptions_without_retry(reply, exc):
    session = FakeSession(reply)
    buyer = BuffBuyer("", steam_id=STEAM_ID, session=session, request_policy=no_wait_policy())
    with pytest.raises(exc):
        read_bill(buyer, "bill-1")
    assert len(session.calls) == 1


@pytest.mark.parametrize("channel,total,confirmed,expected", [
    (49, "2.15", False, "paid"), (49, "2.15", True, "paid"),
    (49, None, False, "unknown"), (49, None, True, "paid"),
    (50, "2.15", False, "unknown"), (50, "2.15", True, "paid"),
    (50, None, False, "unknown"), (50, None, True, "paid"),
    (51, "2.15", True, "unknown"), (52, None, True, "unknown"), (6, None, True, "unknown"),
    (True, None, True, "unknown"), (49.0, None, True, "unknown"), (None, None, True, "unknown"),
    (50, None, "true", "unknown"), (50, None, 1, "unknown"), (50, None, None, "unknown"),
])
def test_no_inferred_cashier_permission(channel, total, confirmed, expected):
    row = detail(pay_method=channel, price_with_pay_fee=total, free_pay=True, auto_pay=True)
    assert classify(row, cashier_confirmed=confirmed) == expected


@pytest.mark.parametrize("state,progress", [
    ("SUCCESS", 109), ("TO_DELIVER", 109), ("TO_DELIVER", 305), ("TO_DELIVER", 309),
    ("PAYING", 305), ("PAYING", 309), ("DELIVERING", 305), ("RECEIVING", 309),
])
def test_fulfilment_needs_actual_positive_payment(state, progress):
    row = detail(state=state, progress=progress, passback_params="{}")
    assert classify(row, cashier_confirmed=True) == "paid"
    assert classify(dict(row, buyer_pay_time=0), cashier_confirmed=True) == "unknown"
    assert classify(dict(row, pay_expire_timeout=60), cashier_confirmed=True) == "unknown"


@pytest.mark.parametrize("state", ["SUCCESS", "TO_DELIVER", "PAYING"])
@pytest.mark.parametrize("progress", [102, 105, 106, 0, None, False, "309"])
def test_expiry_abnormal_or_invalid_progress_never_confirms_payment(state, progress):
    assert classify(detail(state=state, progress=progress), cashier_confirmed=True) == "unknown"


@pytest.mark.parametrize("state", ["REFUNDED", "FAIL", "CLOSED", "CANCELLED", "UNKNOWN", None])
@pytest.mark.parametrize("progress", [305, 309])
def test_progress_does_not_override_negative_or_unknown_state(state, progress):
    assert classify(detail(state=state, progress=progress), cashier_confirmed=True) == "unknown"


@pytest.mark.parametrize("field", [
    "id", "sell_order_id", "seller_id", "buyer_steamid", "goods_id", "game", "appid", "asset_info",
    "mode", "type", "swap_asset_count", "is_remote", "has_bargain", "buyer_cookie_invalid",
    "seller_cookie_invalid", "coupon_info", "coupon_infos", "pay_method", "pay_method_text",
    "supported_pay_channels", "price", "real_price", "sell_price", "list_page_price", "pay_channel_fee",
    "price_with_pay_fee", "buyer_pay_time", "created_at", "pay_expire_timeout", "state", "progress",
])
def test_absence_is_not_null_or_success(field):
    row = detail()
    del row[field]
    assert classify(row, cashier_confirmed=True) == "unknown"


@pytest.mark.parametrize("changes", [
    dict(order_id="another"), dict(sell_order_id="other"), dict(owner="other"), dict(seller_id="other"),
    dict(asset_id="0012345"), dict(goods_id=124), dict(goods_id=True),
    dict(price="2.16"), dict(price=True), dict(price="2.1501"), dict(created_after=NOW - 9),
    dict(created_after=0), dict(created_after=True), dict(created_after=float("nan")),
    dict(now=float("inf")), dict(now=NOW - 3),
])
def test_original_request_inputs_must_match(changes):
    assert classify(detail(), cashier_confirmed=True, **changes) == "unknown"


@pytest.mark.parametrize("field,value", [
    ("assetid", "999"), ("assetid", None), ("goods_id", 124), ("goods_id", None),
    ("appid", 570), ("appid", None), ("contextid", 16), ("contextid", None),
    ("amount", 2), ("quantity", 2), ("seller_id", "other"), ("sell_order_id", "other"),
    ("buyer_steamid", "other"), ("order_id", "other"),
])
def test_seller_asset_is_required_and_cannot_contradict_the_bill(field, value):
    row = detail()
    row["asset_info"][field] = value
    assert classify(row, cashier_confirmed=True) == "unknown"
    if field in ("assetid", "goods_id", "appid", "contextid"):
        del row["asset_info"][field]
        assert classify(row, cashier_confirmed=True) == "unknown"


@pytest.mark.parametrize("key", ["price", "real_price", "sell_price", "list_page_price", "price_with_pay_fee"])
@pytest.mark.parametrize("bad", [False, 0, "", "2.16", "2.14", "2.151", "2.15e0", " 2.15", "NaN", []])
def test_bad_price_is_a_veto_even_after_cashier(key, bad):
    assert classify(detail(**{key: bad}), cashier_confirmed=True) == "unknown"


@pytest.mark.parametrize("patch", [
    {"sell_order_id": None}, {"buff_sell_order_id": "other"}, {"bill_order_id": "other"},
    {"asset_info": None}, {"buyer_steam_id": "other"}, {"seller_id": None}, {"assetid": "other"},
    {"quantity": 2}, {"num": 2}, {"platform": "other"}, {"app_id": 570}, {"game": "dota2"},
    {"type": True}, {"mode": 4}, {"swap_asset_count": False}, {"swap_asset_count": 1},
    {"swap_asset_infos": [{}]}, {"bundle_info": {"items": [1]}}, {"batch_id": "batch"},
    {"is_remote": True}, {"has_bargain": True}, {"buyer_cookie_invalid": True},
    {"seller_cookie_invalid": True}, {"coupon_info": {}}, {"coupon_infos": [{"id": 1}]},
    {"original_price": "3.00"}, {"pay_channel_fee": "0.01"}, {"pay_channel_fee": False},
    {"pay_channel_fee": None}, {"pay_channel_fee": "-0"}, {"pay_method_text": "支付宝"},
    {"supported_pay_channels": ["alipay", "wechat"]}, {"passback_params": {"key": 1}},
    {"passback_params": '{"key":1}'}, {"passback_params": "{} "}, {"passback_params": {}},
    {"error_text": "error"}, {"fail_confirm": True}, {"refunded": True}, {"refund_time": NOW},
    {"closed": True}, {"state_text": "购买失败-已退款"}, {"state_text": "等待付款"},
    {"state": "REFUNDED"}, {"state": "CLOSED"}, {"state": "FAIL"}, {"state": "PAYING"},
    {"code": "FAIL"}, {"is_refund": True}, {"refund_amount": "2.15"}, {"currency": "USD"},
    {"pay_fee_rate": "0.5"}, {"auto_pay": False}, {"identity_conflict": True},
    {"progress": True}, {"created_at": True}, {"created_at": NOW - 20},
    {"buyer_pay_time": False}, {"buyer_pay_time": NOW + 1}, {"buyer_pay_time": NOW - 11},
    {"buyer_pay_time": float("inf")}, {"paid": False},
])
def test_contradictions_cannot_be_repaired_by_cashier_confirmation(patch):
    assert classify(detail(**patch), cashier_confirmed=True) == "unknown"


def test_payable_is_never_payment_or_permission_to_replay():
    row = unpaid()
    assert row["progress"] == 102
    assert classify(row) == "payable"
    assert classify(row, cashier_confirmed=True) == "unknown"
    assert classify(dict(row, price_with_pay_fee=None)) == "unknown"
    assert classify(dict(row, pay_method=50)) == "unknown"


@pytest.mark.parametrize("key", ["progress", "buyer_pay_time", "pay_expire_timeout", "pay_expire_time"])
def test_no_payable_without_positive_unpaid_evidence(key):
    row = unpaid()
    del row[key]
    assert classify(row) == "unknown"


@pytest.mark.parametrize("patch", [
    {"buyer_pay_time": None}, {"buyer_pay_time": False}, {"buyer_pay_time": "0"},
    {"buyer_pay_time": NOW - 1}, {"pay_expire_timeout": 0}, {"pay_expire_timeout": -1},
    {"pay_expire_timeout": True}, {"pay_expire_time": NOW}, {"pay_expire_time": None},
    {"pay_expire_time": True}, {"pay_expire_time": NOW - 1}, {"pay_expire_timeout": 5000},
    {"state": "SUCCESS"}, {"progress": 305}, {"progress": 309}, {"progress": None},
    {"progress": 105}, {"progress": 106}, {"progress": 102.0}, {"auto_pay": True},
    {"progress": 109}, {"paid": True}, {"has_sent_offer": True}, {"tradeofferid": "offer"},
    {"is_seller_asked_to_send_offer": True}, {"state_text": "等待你发起报价"},
    {"state_text": "已退款"}, {"pay_channel_fee": None}, {"sell_order_id": None},
    {"seller_id": "other"}, {"coupon_info": {"id": 1}}, {"list_page_price": "2.16"},
])
def test_uncertain_order_is_not_payable(patch):
    assert classify(unpaid(**patch)) == "unknown"


@pytest.mark.parametrize("row", [None, [], {}, False, {"state": []}, detail(state=[])])
def test_malformed_data_fails_closed(row):
    assert classify(row, cashier_confirmed=True) == "unknown"
