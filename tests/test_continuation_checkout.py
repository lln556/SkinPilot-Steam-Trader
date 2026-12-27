"""Managed single checkout. No real network or account state."""
from copy import deepcopy
import json
import time

import httpx
import pytest

from app.services import buff_checkout_guard as guard
from buff.buyer import API_BUY, BuffBuyer, BuffWriteResultUnknown
from test_buff_request_policy import FakeResponse, FakeSession, STEAM_ID, no_wait_policy
from test_alipay_preview import preview
from test_bill_status import detail, unpaid

CASHIER = "https://buff.163.com/api/market/bill_order/page_pay"
BILL = "https://buff.163.com/api/market/bill_order/batch/info"
ORDER = "bill-1"
RUN = dict(run_id="9"*32, account_id=STEAM_ID)
ASSET = dict(appid=730, contextid=2, goods_id=123, assetid="12345", has_tradable_cooldown=False)
LISTING = dict(id="sale-1", price="2.15", user_id="seller", goods_id=123, appid=730,
               mode=5, game="csgo", state=1, asset_info=ASSET, supported_pay_channels=["alipay"])


def client(*items):
    return BuffBuyer("session=s; csrf_token=c", steam_id=STEAM_ID,
                     session=FakeSession(*items), request_policy=no_wait_policy())


@pytest.mark.parametrize("error", [
    httpx.ReadTimeout("timeout"),
    FakeResponse({"code":"OK","data":{"auto_pay":True}},status_code=409),
    FakeResponse({"code":"OK"},status_code=302,headers={"Location":"/captcha"}),
    FakeResponse({"code":"OK"},status_code=429),
    FakeResponse({"code":"OK","data":{"auto_pay":True}},status_code=500),
    FakeResponse({"code":"Login Required"}),
    FakeResponse({"code":"Need captcha"}),
    FakeResponse(None,raw_text="not-json"),
])
def test_cashier_get_is_write_and_not_retried(error):
    buyer = client(error)
    with pytest.raises(BuffWriteResultUnknown):
        buyer._make_request("GET", CASHIER, params={"bill_order_id":ORDER})
    assert len(buyer.session.calls) == 1


@pytest.fixture
def directory(monkeypatch, tmp_path):
    monkeypatch.setattr(guard, "_GUARD_PATH", tmp_path/"guard")
    return tmp_path


def quote():
    return json.loads(json.dumps(preview()).replace("2.10","2.15"))


def ok(**data):
    return FakeResponse(dict(code="OK", data=data))


def replies():
    now = int(time.time())
    return [ok(id=ORDER, state="PAYING",pay_expire_timeout=90),
            ok(goods_infos={"123":{"market_hash_name":"Challengers"}},items=[unpaid(created_at=now, pay_expire_time=now+90,pay_expire_timeout=90)]),
            ok(auto_pay=True,buff_pay_channel="alipay"),
            ok(goods_infos={"123":{"market_hash_name":"Challengers"}},items=[detail(created_at=now,buyer_pay_time=now,has_sent_offer=True)])]


def execute(buyer, *, allowed=lambda: True, recorded=None, listing=None, current=None, prepared=None):
    from app.services.continuation_checkout import settle
    with guard.buff_activity_guard():
        return settle(buyer, run=RUN, identity=dict(credential_generation=1,credential_fingerprint="c"*64),
                      listing=listing or deepcopy(LISTING), refreshed=current or deepcopy(LISTING),
                      name="Challengers", preview=prepared or quote(), market_price=3.25,
                      can_create=allowed, verify=allowed, on_phase=lambda *_: None,
                      record=(recorded if recorded is not None else []).append,
                      offer=lambda *_: pytest.fail("already sent"))


def test_checkout_exactly_one_create_one_cashier_then_verify_and_record(directory):
    buyer=client(*replies())
    records=[]
    assert execute(buyer,recorded=records)==2.15
    assert len(records)==1 and records[0]["price"]==2.15 and records[0]["buff_pay_method"]==49
    assert records[0]["buff_sell_order_id"]=="sale-1" and records[0]["buff_order_id"]==ORDER
    assert not guard.get_unresolved_checkout()
    assert [(m,u) for m,u,k in buyer.session.calls]==[("POST",API_BUY),("GET",BILL),("GET",CASHIER),("GET",BILL)]
    body=json.loads(buyer.session.calls[0][2]["data"])
    assert body["passback_params"]=="{}" and body["pay_method"]==49
    assert buyer.session.calls[2][2]["params"]["bill_order_id"]==ORDER


@pytest.mark.parametrize("position,failed",[
    (0,httpx.ReadTimeout("timeout")), (0,ok(id=ORDER,state="PAYING",pay_expire_timeout=0)),
    (0,ok(id=ORDER,state="PAYING",pay_expire_timeout=90,pay_method=51)),
    (0,ok(id=ORDER,state="PAYING",pay_expire_timeout=90,price="20")),
    (1,ok(items=[])), (1,ok(items=[unpaid(sell_order_id="wrong")])),
    (2,httpx.ReadTimeout("timeout")), (2,ok(auto_pay=True,buff_pay_channel="wechatpay")),
    (2,ok(auto_pay=1,buff_pay_channel="alipay")), (2,ok(auto_pay=True,bill_order_id="other")),
    (2,ok(auto_pay=True,buff_pay_channel="alipay",price="2.16")),
    (2,ok(auto_pay=True,buff_pay_channel="alipay",url="https://example.invalid")),
    (2,ok(auto_pay=False,buff_pay_channel="alipay",elements={"url":"private"})),
    (3,ok(items=[detail(pay_method=51)])),(3,ok(items=[detail(price="2.16")])),
    (3,ok(items=[detail(id="other")])), (3,ok(items=[])),
])
def test_uncertain_never_replays_or_records(directory,position,failed):
    responses=replies()
    responses[position]=failed
    buyer=client(*responses)
    records=[]
    with pytest.raises((RuntimeError,ValueError,BuffWriteResultUnknown)):
        execute(buyer,recorded=records)
    assert not records and guard.get_unresolved_checkout()
    assert len(buyer.session.calls)==position+1
    if position>0:
        assert guard.get_unresolved_checkout()["order_id"]==ORDER
    assert "private" not in guard._GUARD_PATH.read_text()
    with pytest.raises(RuntimeError):
        execute(buyer,recorded=records)
    assert len(buyer.session.calls)==position+1


@pytest.mark.parametrize("changes",[
    {"user_id":"other"}, {"asset_info":dict(ASSET,assetid="2")}, {"price":"2.16"},
    {"appid":570},{"goods_id":456}, {"asset_info":dict(ASSET,has_tradable_cooldown=True)},
])
def test_changed_listing_no_write(directory,changes):
    buyer=client()
    with pytest.raises(ValueError):
        execute(buyer,current={**LISTING,**changes})
    assert buyer.session.calls==[] and not guard.get_unresolved_checkout()


def test_stop_before_send(directory):
    buyer=client()
    with pytest.raises((RuntimeError,ValueError)):
        execute(buyer,allowed=lambda:False)
    assert buyer.session.calls==[] and not guard.get_unresolved_checkout()


def test_ttl_lost_in_request_slot_closes_only_unsent_create(directory):
    buyer = client()
    attempts = iter([True, True, True, False])
    from app.services.continuation_checkout import NotSent
    with pytest.raises(NotSent):
        execute(buyer, allowed=lambda: next(attempts))
    assert not buyer.session.calls and not guard.get_unresolved_checkout()


@pytest.mark.parametrize("bad", [
    dict(redirect_uri="x"), dict(qr="x"), dict(buf_confirm=True),
    dict(verify_url="x"), dict(need_password=True), dict(captcha_required=True),
    dict(confirmation={"action":True}), dict(pay_method=51), dict(is_auto_pay=False),
    dict(data={"need_password": True}), dict(code="Requires action"),
])
def test_cashier_extra_action_is_never_a_receipt(directory,bad):
    buyer = client(*replies()[:2],ok(auto_pay=True,buff_pay_channel="alipay",**bad),*replies()[3:])
    from app.services.continuation_checkout import Unresolved
    with pytest.raises(Unresolved,match="cashier"):
        execute(buyer)
    assert len(buyer.session.calls)==3 and guard.get_unresolved_checkout()["stage"]=="managed_debit_pending"


def test_protocol_diagnostic_never_discloses_raw_values():
    from app.services.continuation_checkout import shape
    raw=dict(id="personal",price="1.11",buyer_steamid=STEAM_ID,auto_pay=True,pay_method=50,
             url="secret",state="PAYING",progress=102,token="cookie",other="name")
    report=shape(raw)
    assert report["auto_pay"] and report["state"]=="PAYING" and report["pay_method"]==50
    assert not any(x in json.dumps(report) for x in ("personal",STEAM_ID,"cookie","secret","1.11","name"))


@pytest.mark.parametrize("bad", [dict(qrcode="x"),dict(need_password=True),dict(redirect_url="x"),
                                   dict(need_verify=True),dict(need_captcha=True),dict(auto_pay=True)])
def test_create_requiring_interaction_cannot_dispatch_cashier(directory,bad):
    from app.services.continuation_checkout import Unresolved
    buyer=client(ok(id=ORDER,state="PAYING",pay_expire_timeout=90,**bad),*replies()[1:])
    with pytest.raises(Unresolved):
        execute(buyer)
    assert len(buyer.session.calls)==1 and guard.get_unresolved_checkout()
