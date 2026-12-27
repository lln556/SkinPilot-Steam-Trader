"""Single BUFF checkout and final buyer-offer read, using synthetic replies only."""
from copy import deepcopy
from unittest.mock import Mock

import pytest

from buff import BuffWriteResultUnknown, buyer, buyer_offer
from test_buff_buyer_offer import client, order, send
from test_buff_request_policy import FakeResponse, FakeSession, STEAM_ID, no_wait_policy


REQUEST = ("csgo", 123, "891", "10.00")
OTHER = "76561198000000002"


def preview(**echo):
    method = dict(value=49, btn_clickable=True, free_password=True, pay_fee_rate=0)
    return {"code": "OK", "data": dict(pay_methods=[method], **echo)}


def checkout(*replies):
    session = FakeSession(*replies)
    return buyer.BuffBuyer("csrf_token=fixture", steam_id=STEAM_ID,
                           session=session, request_policy=no_wait_policy())


@pytest.mark.parametrize("echo", [
    {"goods_id": 124}, {"goods_id": True}, {"goods_id": " 123"},
    {"sell_order_id": "other"}, {"sell_order_id": None}, {"sell_order_id": 891.0},
    {"sell_order_id": "891", "buff_sell_order_id": "other"},
    {"steamid": OTHER}, {"steam_id": OTHER}, {"buyer_steam_id": OTHER},
    {"steamid": STEAM_ID, "buyer_steamid": OTHER}, {"buyer_steamid": int(STEAM_ID)},
    {"steamid": None}, {"game": "dota2"}, {"appid": 570}, {"app_id": "570"},
    {"platform": "OTHER"}, {"quantity": 2}, {"quantity": True}, {"num": "2"},
    {"asset_info": None}, {"asset_info": []}, {"asset_info": {"appid": 570}},
    {"asset_info": {"app_id": 570}}, {"asset_info": {"contextid": "16"}},
    {"asset_info": {"buyer_steamid": OTHER}}, {"asset_info": {"amount": 2}},
    {"goods_id": 123, "asset_info": {"goods_id": "124"}},
    {"sell_order_id": 891, "asset_info": {"sell_order_id": None}},
])
def test_conflicting_prepared_preview_never_reaches_post(echo):
    prepared = preview(**echo)
    adapter = checkout(FakeResponse({"code": "OK", "data": {"id": "unexpected"}}))
    result = adapter.create_order(*REQUEST, preview=prepared)
    assert not adapter.session.calls
    assert result["created"] is False and result["success"] is False
    assert not buyer.preview_matches_request(prepared["data"], *REQUEST[:3], STEAM_ID)


@pytest.mark.parametrize("echo", [
    {}, {"id": "not-a-sale", "value": "not-a-buyer", "name": "Challengers"},
    {"asset_info": {"id": "asset-id", "goods_id": 123, "appid": "730", "amount": "1",
                    "contextid": 2, "sell_order_id": 891}},
    dict(goods_id="123", sell_order_id=891, buff_sell_order_id="891", game="csgo",
         appid=730, app_id="730", steamid=STEAM_ID, buyer_steamid=STEAM_ID,
         platform="BUFF", quantity="1", num=1),
])
def test_optional_echoes_do_not_replace_the_request_or_payment_evidence(echo):
    prepared = preview(**echo)
    prepared["data"]["pay_methods"][0]["id"] = "unrelated"
    original = deepcopy(prepared)
    assert buyer.preview_matches_request(prepared["data"], *REQUEST[:3], STEAM_ID)
    assert prepared == original
    adapter = checkout(FakeResponse(prepared), FakeResponse({"code": "OK", "data": {"id": "bill"}}))
    assert adapter.create_order(*REQUEST)["order_id"] == "bill"
    assert [c[0] for c in adapter.session.calls] == ["GET", "POST"]


def test_only_an_echo_needs_a_bound_account_for_comparison():
    assert buyer.preview_matches_request({}, *REQUEST[:3], None)
    assert not buyer.preview_matches_request({"steamid": STEAM_ID}, *REQUEST[:3], None)
    assert not buyer.preview_matches_request([], *REQUEST[:3], STEAM_ID)


@pytest.mark.parametrize("reply", [
    {"code": "OK", "data": {"id": "bill", "steamid": OTHER}},
    {"code": "OK", "data": {"id": "bill", "num": 2}},
    {"code": "OK", "data": {"id": "bill", "created": False}},
    {"code": "OK", "data": {"id": "bill", "code": "BUY_CANCELLED"}},
    {"code": "OK", "success": False, "data": {"id": "bill"}},
    {"code": "OK", "order_id": "other", "data": {"id": "bill"}},
    {"code": "OK", "sell_order_id": "other", "data": {"id": "bill"}},
    {"code": "FAIL", "data": {"id": "bill"}},
    {"code": "Login Required", "created": True},
    {"code": "BUY_CANCELLED", "data": {"id": "bill"}},
    {"code": " buy_cancelled "},
    {"code": "Login Required", "order_id": "orphan"},
    {"code": "Login Required", "id": "not-a-trusted-bill"},
    {"code": " login required "},
])
def test_wire_conflict_is_not_a_local_cancellation_or_a_receipt(reply):
    adapter = checkout(FakeResponse(reply))
    created = []
    with pytest.raises(BuffWriteResultUnknown) as exc:
        adapter.create_order(*REQUEST, preview=preview(), on_created=created.append)
    assert not created and [c[0] for c in adapter.session.calls] == ["POST"]
    assert getattr(exc.value, "order_id", None) == reply.get("data", {}).get("id")


def test_http_error_cannot_confirm_a_success_body():
    adapter = checkout(FakeResponse({"code": "OK", "data": {"id": "bill"}}, status_code=409))
    created = []
    with pytest.raises(BuffWriteResultUnknown) as exc:
        adapter.create_order(*REQUEST, preview=preview(), on_created=created.append)
    assert not created and exc.value.order_id == "bill"
    assert [c[0] for c in adapter.session.calls] == ["POST"]


@pytest.mark.parametrize(("channel", "sale", "echo", "allowed"), [
    (49, "s1", {"sell_order_id": "s1"}, False),
    (49, "s1", {"sell_order_id": "s1", "pay_method": None}, False),
    (49, "s1", {"sell_order_id": "s1", "pay_method": 50}, False),
    (49, "s1", {"pay_method": 49}, False),
    (49, "s1", {"sell_order_id": "other", "pay_method": 49}, False),
    (49, "", {"sell_order_id": "s1", "pay_method": 49}, False),
    (49, "", {"pay_method": 49}, False),
    (49, "s1", {"sell_order_id": "s1", "pay_method": "49"}, True),
    (6, "s1", {"sell_order_id": "s1", "pay_method": 6}, True),
    (None, "s1", {"sell_order_id": "s1"}, True),
    (None, "", {}, True),
])
def test_final_offer_read_cannot_downgrade_known_binding(monkeypatch, channel, sale, echo, allowed):
    encrypt = Mock(return_value="fixture")
    claim = Mock(return_value=True)
    monkeypatch.setattr(buyer_offer, "encrypt_buyer_info", encrypt)
    monkeypatch.setattr(buyer_offer, "claim_buyer_offer", claim)
    monkeypatch.setattr(buyer_offer, "finish_buyer_offer", Mock())
    adapter, calls = client(monkeypatch, orders=[order(**echo)])
    result = send(adapter, sell_order_id=sale, pay_method=channel)
    assert result["submitted"] is allowed
    assert len(calls) == claim.call_count == encrypt.call_count == int(allowed)
