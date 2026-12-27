"""Offline integration boundaries: no running job, credentials, or network."""
from copy import deepcopy
import json
import time
from unittest.mock import Mock

import pytest

from app.services import buff_checkout_guard as guard, continuation_checkout as checkout
from buff import buyer as api
from test_continuation_checkout import STEAM_ID, RUN, LISTING, replies, quote
from test_buff_request_policy import FakeSession, FakeResponse, no_wait_policy

pytestmark = pytest.mark.usefixtures("reviewed_terms")


@pytest.fixture
def worker(tmp_path, monkeypatch):
    from app import managed_buy as mod
    monkeypatch.setattr(mod, "CONFIG", tmp_path)
    monkeypatch.setattr(guard, "_GUARD_PATH", tmp_path/"guard.json")
    return mod


def settings():
    return dict(buff=dict(game="csgo",pay_method="alipay",auto_send_buyer_offer=True),
                pipeline=dict(target_balance=225.00,max_discount=.75,max_final_cost_ratio=.80,
                              start_time_limit_enabled=False,retry_interval_seconds=900))


PLAN=dict(strategy_id="fixture.strategy",entry=.75,final=.80,
          continuation=dict(run_id=RUN["run_id"],budget_minor=21000))
ROUND=dict(**RUN,budget_minor=21000,spent_minor=123,count=1,remaining_minor=20877,completed=False)


def test_uses_original_strategy_and_only_difference(worker, monkeypatch):
    original = settings()
    get = Mock(return_value=original)
    monkeypatch.setattr(worker,"_watch_config", get)
    out = worker.effective(PLAN,ROUND)
    get.assert_called_once_with(PLAN["strategy_id"])
    assert out["pipeline"]["target_balance"]==210.00 and out["_buy_run"]==ROUND
    assert original==settings()


@pytest.mark.parametrize("bad", [dict(target_balance=500),dict(max_discount=.79),
    dict(max_final_cost_ratio=.81),dict(retry_interval_seconds=300),dict(start_time_limit_enabled=True)])
def test_policy_drift_never_falls_back(worker, monkeypatch, bad):
    cfg = settings()
    cfg["pipeline"].update(bad)
    monkeypatch.setattr(worker,"_watch_config",lambda _:cfg)
    with pytest.raises(RuntimeError):
        worker.effective(PLAN,ROUND)


@pytest.mark.parametrize("changes", [dict(budget_minor=50000),dict(completed=True),
    dict(run_id="c"*32),dict(remaining_minor=21000),dict(spent_minor=-1),dict(remaining_minor=0)])
def test_cannot_reopen_or_replenish(worker, monkeypatch,changes):
    monkeypatch.setattr(worker,"_watch_config",lambda _:settings())
    with pytest.raises(RuntimeError):
        worker.effective(PLAN,{**ROUND,**changes})


def test_closed_transport_only_runs_guarded_methods(worker):
    session=worker.BuffTransport()
    assert session.verify is True and not session.trust_env and not session.follow_redirects
    for method,url,kw in [
        ("POST",api.API_BATCH_CREATE,{}),("GET",api.API_BUY,{}),("GET","https://example.invalid/",{}),
        ("GET",api.API_HISTORY,dict(follow_redirects=True)),("POST",api.API_BUY,dict(allow_redirects=True)),
        ("GET",api.API_ALIPAY_CASHIER,dict(verify=False))]:
        with pytest.raises(RuntimeError):
            session.request(method,url,**kw)
    session.close()


def test_managed_preview_rechecks_history_and_receipt(worker, monkeypatch):
    called=[]
    c=worker.SingleClient(STEAM_ID,dict(cookies="session=s; csrf_token=c",user_agent="ua",generation=1),
                          lambda:called.append("checked"))
    assert c._buyer.request_policy.min_interval >= 2.65
    c._buyer.session.close()
    c._buyer.request_policy=no_wait_policy()
    c._buyer.session=FakeSession(FakeResponse(dict(code="OK",data={"user_info":{"steamid":STEAM_ID}})),
                                FakeResponse(quote()), *replies())
    c._buyer.session.cookies.set('csrf_token','c',domain='buff.163.com',secure=True)
    assert c.verify_session("csgo")
    ready=c.prepare_single_buy("csgo",123,"sale-1","2.15")
    assert ready["success"] and called==["checked"]
    result=[]
    receipt=c.checkout(run=RUN,listing=LISTING,refreshed=LISTING,name="Challengers",
                  preview=ready["preview"],market_price=3.25,can_create=lambda:True,verify=lambda:True,
                  on_phase=lambda *_:None,record=result.append,offer=lambda *_:pytest.fail())
    assert receipt==2.15 and len(result)==1 and result[0]["actual_method"]==50
    assert not guard.get_unresolved_checkout()
    with pytest.raises(RuntimeError):
        c.checkout(run=RUN,preview=ready["preview"])


def test_other_account_cannot_preview(worker):
    c = worker.SingleClient(STEAM_ID,dict(cookies="session=s; csrf_token=c",user_agent="ua",generation=1),lambda:None)
    try:
        with pytest.raises(RuntimeError):
            c.prepare_single_buy("csgo",123,"sale-1","2.15")
    finally:
        c.close()


def test_restricted_history_does_not_call_preview(worker,monkeypatch):
    def rejected():
        raise ValueError("unmatched history")
    c=worker.SingleClient(STEAM_ID,dict(cookies="session=s; csrf_token=c",user_agent="ua",generation=1),rejected)
    c._steam_id=c._buyer.steam_id=STEAM_ID
    mock=Mock()
    monkeypatch.setattr(c._buyer,"preview_buy",mock)
    try:
        with pytest.raises(ValueError,match="history"):
            c.prepare_single_buy("csgo",123,"sale-1","2.15")
        mock.assert_not_called()
    finally:
        c.close()


def test_offer_requires_exact_fresh_bill_and_own_account(worker,monkeypatch):
    from test_bill_status import detail
    from test_buff_buyer_offer import COOKIE
    p=dict(**RUN,buff_order_id="bill-1",price=2.15,buff_sell_order_id="sale-1",goods_id=123)
    row=detail(state="TO_DELIVER",state_text="等待你发起报价",has_sent_offer=False,
               is_seller_asked_to_send_offer=False,buyer_send_offer_timeout=200)
    sender=Mock()
    sender._submit_buyer_offer.return_value={"submitted":True}
    done=Mock()
    monkeypatch.setattr(worker,"mark_offer_started",done)
    monkeypatch.setattr(worker,"buyer_offer_available",lambda cfg:True)
    monkeypatch.setattr(worker,"get_steam_credentials",lambda:dict(steam_id=STEAM_ID,cookies=COOKIE.replace("76561198000000001",STEAM_ID)))
    for change in (dict(id="other"),dict(buyer_steamid="1"*17),dict(state="FAIL"),dict(buyer_send_offer_timeout=0)):
        assert not worker.finish_offer(sender,settings(),p,{**row,**change},lambda:True)
    assert not worker.finish_offer(sender,settings(),p,row,lambda:False)
    assert not sender._submit_buyer_offer.called and not sender.ask_seller_to_send.called
    assert worker.finish_offer(sender,settings(),p,row,lambda:True)
    done.assert_called_once_with("bill-1",RUN["run_id"])
    assert sender._submit_buyer_offer.call_count==1


def test_process_lock_refuses_lost_pg_session_before_reconnection(worker):
    conn=Mock(invalidated=True, closed=False)
    with pytest.raises(RuntimeError):
        worker.ledger(conn,STEAM_ID,{})
    assert not conn.execute.called and not conn.exec_driver_sql.called
