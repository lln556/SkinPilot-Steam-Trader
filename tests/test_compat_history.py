"""Offline single-bill history: a null total is evidence to hold, never to settle."""

from copy import deepcopy
from unittest.mock import Mock

import httpx
import pytest

from buff import order_identity
from buff.buyer import API_HISTORY, BuffBuyer
from buff.request_policy import BuffAuthExpired, BuffRateLimited, BuffVerificationRequired
from test_buff_request_policy import FakeResponse, FakeSession, STEAM_ID, no_wait_policy


# real-autopay-20261227: projected field shapes only; synthetic IDs, name and epoch.
ROW = dict(id="bill", buyer_steamid=STEAM_ID, game="csgo", appid=730, goods_id=34457,
           price="2.15", price_with_pay_fee=None, pay_channel_fee="0", sell_order_id=None,
           state="SUCCESS", created_at=1700000000, buyer_pay_time=1700000009, pay_method=50,
           asset_info=dict(goods_id=34457, appid=730))
UNKNOWN = dict(paid=False, order_id="bill", state="UNKNOWN")
CONFLICT = dict(UNKNOWN, identity_conflict=True)
REVIEW = dict(CONFLICT, review_code="CHARGE_UNVERIFIED")


def page(*rows, pages=1):
    return FakeResponse({"code": "OK", "data": {
        "items": list(rows), "total_page": pages,
        "goods_infos": {"34457": {"market_hash_name": "Challengers"}},
    }})


def lookup(*responses, price="2.15"):
    session = FakeSession(*responses)
    buyer = BuffBuyer("", steam_id=STEAM_ID, pay_method=49, session=session, request_policy=no_wait_policy())
    try:
        return buyer.get_order_payment("csgo", "bill", 34457, price)
    finally:
        assert [(method, url, args["params"]["page_num"]) for method, url, args in session.calls] == [
            ("GET", API_HISTORY, str(i)) for i in range(1, len(responses) + 1)
        ]


def test_null_total_precedes_null_sale_without_claiming_paid_or_translating_channel():
    proof = lookup(page(ROW))
    assert proof == dict(REVIEW, pay_method=50)
    assert proof["review_code"] == order_identity.CHARGE_UNVERIFIED
    assert order_identity.CHARGE_UNVERIFIED in order_identity.REVIEW_CODES
    assert not order_identity.matches_channel(proof, 49)


def test_matching_sale_alone_cannot_verify_the_total_or_hide_the_channel():
    proof = lookup(page(dict(ROW, sell_order_id=123)))
    assert proof == dict(REVIEW, sell_order_id="123", pay_method=50)


def test_charge_diagnostic_is_not_a_relaxed_match_or_a_mutation():
    row = deepcopy(ROW)
    assert order_identity.charge_unverified(row, "2.15")
    assert row == ROW
    assert not order_identity.matches_charge(row, "2.15")
    assert not order_identity.matches_charge(row, "2.15", require_price=False)
    for invalid in (None, [], {}, {"price_with_pay_fee": None}, {"price": "2.15"},
                    dict(row, price=None), dict(row, price="2.16"), dict(row, pay_channel_fee=None),
                    dict(row, pay_channel_fee="0.01"), dict(row, price_with_pay_fee=""),
                    dict(row, price_with_pay_fee=0), dict(row, price_with_pay_fee="2.15")):
        assert not order_identity.charge_unverified(invalid, "2.15")
    assert not order_identity.charge_unverified(row, None)


@pytest.mark.parametrize("fields", [
    {"state": "SUCCESS", "pay_expire_timeout": None}, {"state": "PAYING", "buyer_pay_time": 0},
    {"state": "CLOSED", "buyer_pay_time": 0}, {"state": "REFUNDED"},
    {"state": "FAIL", "state_text": "购买失败-已退款"},
])
def test_null_total_keeps_explicit_sale_but_no_terminal_flags(fields):
    row = dict(ROW, sell_order_id="sale", pay_method="49", **fields)
    assert lookup(page(row)) == dict(REVIEW, sell_order_id="sale", pay_method="49")


@pytest.mark.parametrize("channel", ["50", 6, None, False, 49.0, "049", "bad", {}, 10**9])
def test_channel_echo_uses_the_existing_safe_projection(channel):
    expected = channel if channel in ("50", 6) else None
    assert lookup(page(dict(ROW, pay_method=channel))) == dict(REVIEW, pay_method=expected)


def test_omissions_are_not_nulls_or_defaults():
    row = {k: v for k, v in ROW.items() if k not in ("pay_method", "pay_channel_fee", "sell_order_id")}
    assert lookup(page(row)) == REVIEW
    del row["price_with_pay_fee"]
    assert lookup(page(dict(row, sell_order_id=None)))["review_code"] == "SELL_LINK_UNVERIFIED"
    proof = lookup(page(row))
    assert proof["paid"] and proof["market_hash_name"] == "Challengers"
    assert not {"price_with_pay_fee", "pay_channel_fee", "pay_method", "sell_order_id"} & proof.keys()


@pytest.mark.parametrize("patch", [
    {"price": None}, {"price": "2.16"}, {"price": "2.1501"}, {"price": "2.15e0"},
    {"pay_channel_fee": None}, {"pay_channel_fee": False}, {"pay_channel_fee": "0.01"},
    {"price_with_pay_fee": ""}, {"price_with_pay_fee": False}, {"price_with_pay_fee": 0},
    {"price_with_pay_fee": "2.16"}, {"price_with_pay_fee": "NaN"}, {"price_with_pay_fee": []},
    {"buyer_steamid": "other"}, {"goods_id": 1}, {"order_id": "another"}, {"quantity": 2},
    {"asset_info": {"appid": 570}}, {"asset_info": {"goods_id": 1}}, {"sell_order_id": "bad/id"},
    {"sell_order_id": "sale", "asset_info": {"sell_order_id": "another"}},
    {"buff_sell_order_id": "sale", "asset_info": {"buff_sell_order_id": "another"}},
])
def test_contradictions_are_not_missing_evidence(patch):
    assert lookup(page(dict(ROW, **patch))) == CONFLICT


@pytest.mark.parametrize("total,fee", [("2.150", "0.00"), (2.15, 0), (2, 0.0)])
@pytest.mark.parametrize("state,flag", [("SUCCESS", "paid"), ("CLOSED", "closed"), ("REFUNDED", "refunded")])
def test_verified_totals_and_fees_are_echoed_verbatim(total, fee, state, flag):
    row = dict(ROW, price=str(total), price_with_pay_fee=total, pay_channel_fee=fee,
               sell_order_id="sale", pay_method=49, state=state)
    if state == "CLOSED":
        row["buyer_pay_time"] = 0
    proof = lookup(page(row), price=str(total))
    assert proof[flag] is True
    for key in ("price_with_pay_fee", "pay_channel_fee"):
        assert key in proof and proof[key] == row[key] and type(proof[key]) is type(row[key])


@pytest.mark.parametrize("omitted", ["price_with_pay_fee", "pay_channel_fee"])
def test_only_supplied_amounts_can_be_echoed(omitted):
    row = dict(ROW, price_with_pay_fee="2.15", sell_order_id="sale", pay_method=49)
    del row[omitted]
    proof = lookup(page(row))
    assert proof["paid"]
    for key in ("price_with_pay_fee", "pay_channel_fee"):
        assert (key in proof) == (key in row)


COMPLETE = dict(ROW, sell_order_id="sale", pay_method=49, price_with_pay_fee="2.15")


def test_null_veto_stops_paginating_before_a_later_page_can_erase_it():
    other = dict(ROW, id="other")
    assert lookup(page(other, pages=80), page(ROW, pages=80)) == dict(REVIEW, pay_method=50)


def test_same_or_later_page_collision_never_supplies_paid_evidence():
    assert lookup(page(ROW, COMPLETE)) == CONFLICT
    assert lookup(page(COMPLETE, pages=2), page(ROW, pages=2)) == CONFLICT
    assert lookup(page(COMPLETE, pages=2), page(COMPLETE, pages=2)) == CONFLICT


@pytest.mark.parametrize("last", [
    page(pages=1), page(pages=False), FakeResponse({"code": "FAIL"}),
    FakeResponse({"code": "OK", "data": {"items": None, "total_page": 2}}),
])
def test_bad_pagination_or_broken_page_discards_partial_payment(last):
    assert lookup(page(COMPLETE, pages=2), last) == UNKNOWN


def test_non_object_response_on_later_page_discards_partial_payment():
    buyer = object.__new__(BuffBuyer)
    buyer.steam_id = STEAM_ID
    buyer._make_request = Mock(side_effect=[page(COMPLETE, pages=2).json(), None])
    assert buyer.get_order_payment("csgo", "bill", 34457, "2.15") == UNKNOWN
    assert buyer._make_request.call_count == 2


@pytest.mark.parametrize("last,error", [
    (FakeResponse(None, status_code=429), BuffRateLimited),
    (FakeResponse(None, status_code=401), BuffAuthExpired),
    (FakeResponse({"code": "CAPTCHA"}), BuffVerificationRequired),
    (FakeResponse(None, status_code=302, headers={"Location": "/unexpected"}), BuffVerificationRequired),
    (httpx.ReadTimeout("timeout"), httpx.ReadTimeout),
])
def test_later_history_failure_is_not_hidden_or_retried(last, error):
    with pytest.raises(error):
        lookup(page(COMPLETE, pages=2), last)
