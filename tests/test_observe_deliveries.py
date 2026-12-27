import copy
from unittest.mock import Mock
import json

import httpx
import pytest

from tests.test_delivery_observation import fixture, NOW, ACCOUNT
from buff import buyer as buff
from utils.http_client import Client


def service():
    from scripts import observe_deliveries
    return observe_deliveries


def test_only_reads_bound_history_and_keeps_duplicates(monkeypatch):
    obs = service()
    db, orders = fixture()
    page_one = [*orders, *[dict(orders[0], id=f"other{i}") for i in range(29)]]
    replies = [
        dict(code="OK", data={"user_info": {"steamid": ACCOUNT}}),
        *[dict(code="OK", data={"items": rows, "total_page": 2,
                               "goods_infos": {"34457": {"market_hash_name": "Challengers"}}}) for rows in (page_one, orders)],
    ]
    calls = []
    def request(self, method, url, **kw):
        assert self.trust_env is False and not self.follow_redirects and kw["verify"] is True
        assert method == "GET" and not kw.get("follow_redirects")
        calls.append(url)
        return httpx.Response(200, request=httpx.Request(method, url), json=replies.pop(0))
    monkeypatch.setattr(Client, "request", request)
    policy = buff.BuffRequestPolicy(min_interval=0, persist=False)
    orders = obs.read_buff({"cookies":"session=test", "user_agent":"agent"}, ACCOUNT, policy)
    assert calls == [buff.API_USER_INFO, buff.API_HISTORY, buff.API_HISTORY]
    assert len(orders) == 31 and not obs.discover(db, orders, ACCOUNT, NOW)


@pytest.mark.parametrize("verb,url", [("POST", buff.API_HISTORY), ("GET", buff.API_BUY),
    ("GET", buff.API_BUY_PREVIEW), ("GET", buff.API_SELL_ORDER), ("GET", buff.API_HISTORY+"?x=1")])
def test_reject_out_of_scope_without_egress(monkeypatch, verb, url):
    obs = service()
    request = Mock()
    monkeypatch.setattr(Client, "request", request)
    with obs.BuffReads() as client, pytest.raises(ValueError):
        client.request(verb, url, verify=True)
    request.assert_not_called()


@pytest.mark.parametrize("code,body,headers", [
    (200, {"code":"FAIL","msg":"captcha"}, {}),
    (429, {}, {"Retry-After":"600"}),
    (302, {}, {"Location":"https://invalid.test"}),
    (200, {"code":"OK","data":{"user_info":{"steamid":"different"}}}, {}),
    (401, {}, {}),
])
def test_identity_failure_stops_after_first_read(monkeypatch, code, body, headers):
    obs = service()
    request = Mock(return_value=httpx.Response(code, headers=headers, json=body,
                   request=httpx.Request("GET", buff.API_USER_INFO)))
    monkeypatch.setattr(Client, "request", request)
    policy = buff.BuffRequestPolicy(min_interval=0, persist=False)
    with pytest.raises((ValueError, buff.BuffRequestBlocked, buff.BuffAuthExpired)):
        obs.read_buff({"cookies":"session=test","user_agent":"agent"}, ACCOUNT, policy)
    assert request.call_count == 1
    if code in (302,429) or body.get("code")=="FAIL":
        with pytest.raises(buff.BuffRequestBlocked):
            obs.read_buff({"cookies":"session=test","user_agent":"agent"}, ACCOUNT, policy)
        assert request.call_count == 1


@pytest.mark.parametrize("target", ["https://example.com/tradehistory/",
    "https://steamcommunity.com/login", "http://steamcommunity.com/my/tradehistory/",
    "https://steamcommunity.com/profiles/123/tradehistory/",
    "https://steamcommunity.com/id/example/tradehistory/?continue=1"])
def test_steam_rejects_redirect_before_forwarding_anything(monkeypatch, target):
    obs = service()
    get = Mock(return_value=httpx.Response(302,headers={"location":target},
                                          request=httpx.Request("GET",obs.steam._COMMUNITY)))
    monkeypatch.setattr(httpx.Client,"get",get)
    with obs.SteamReads("sessionid=example",ACCOUNT,verify=True) as session, pytest.raises(ValueError):
        session.get(obs.steam._COMMUNITY,params=None,timeout=15)
    assert get.call_count == 1


def test_safe_error_leaves_no_new_report(tmp_path,monkeypatch):
    obs = service()
    monkeypatch.setattr(obs,"collect",Mock(side_effect=ValueError("private")))
    out=tmp_path/"delivery.json"
    out.write_text("old")
    with pytest.raises(ValueError):
        obs.publish(tmp_path,tmp_path,out)
    assert out.read_text()=="old"


def test_success_only_publishes_projection(tmp_path,monkeypatch):
    obs=service()
    snap={"items":[{"id":7,"transferred_at":1010,"settles_at":25000}],"checked_at":NOW}
    monkeypatch.setattr(obs,"collect",Mock(return_value=snap))
    out=tmp_path/"delivery.json"
    obs.publish(tmp_path,tmp_path,out)
    assert json.loads(out.read_text())==snap
    assert out.stat().st_mode & 0o077==0


def test_console_does_not_change_business_mode(monkeypatch):
    from app.routes import trading
    monkeypatch.setattr(trading,"trading_overview",lambda *a:{"items":[]})
    assert trading.overview(query="") == {"items":[]}


def test_optional_console_observations(monkeypatch):
    from app.routes import trading
    from app import operation_mode
    from app.services import delivery_observation as delivery
    snapshot={"checked_at":NOW,"items":[{"id":7,"transferred_at":1010,"settles_at":25000}]}
    monkeypatch.setattr(operation_mode,"is_console",lambda:True)
    monkeypatch.setattr(delivery,"read_console_snapshot",lambda:copy.deepcopy(snapshot))
    monkeypatch.setattr(trading,"trading_overview",lambda *a:{"items":[{"id":7,"state":"pending_receipt"}]})
    response=trading.overview(query="")
    assert response["delivery_observation"] == snapshot
    assert response["items"] == [{"id":7,"state":"pending_receipt"}]


@pytest.mark.parametrize("issue", ["pending","rollback","switched","changed","unresolved","cooldown","runs"])
def test_no_new_snapshot_after_conflict_or_drift(monkeypatch,tmp_path,issue):
    obs=service()
    for name in ("buff_checkout_guard.json.lock","buff_buyer_offers.lock"):
        (tmp_path/name).touch()
    ledger, orders=fixture()
    cfg={"accounts":{"current_id":"a","accounts":[{"id":"a","steam_id":ACCOUNT}]},
         "credentials":{"steam":{"cookies":"test","steam_id":ACCOUNT},"buff":{}},
         "buff_checkout_guard":{"stage":"resolved","unresolved":issue=="unresolved"},
         "buff_session_status":{"status":"valid","observed_auth_flags":{}},
         "buff_request_policy":{"accounts":{"a":{}} if issue=="cooldown" else {}},
         "buff_buyer_offers":{},"app_config":{"buff":{"game":"csgo"}}}
    if issue=="pending":orders[0]["state"]="PAYING"
    if issue=="runs":ledger["runs"]=1
    monkeypatch.setattr(obs.guard,"_journal_is_valid",lambda x:True)
    monkeypatch.setattr(obs.steam,"_session_token",lambda *x:"test")
    monkeypatch.setattr(obs.steam,"_jwt_subject",lambda x:ACCOUNT)
    monkeypatch.setattr(obs.time,"sleep",lambda x:None)
    monkeypatch.setattr(obs,"configuration",Mock(side_effect=[
        cfg,cfg,{} if issue=="switched" else cfg]))
    monkeypatch.setattr(obs,"read_ledger",Mock(side_effect=[ledger,{} if issue=="changed" else ledger]))
    monkeypatch.setattr(obs,"read_buff",Mock(return_value=orders))
    monkeypatch.setattr(obs.steam,"read_transfer_history",
        Mock(return_value={} if issue=="rollback" else {"101":dict(
            transferred_at=1020,settles_at=1200,classid="123")}))
    out=tmp_path/"new.json"
    with pytest.raises(ValueError):
        obs.publish(tmp_path,tmp_path,out)
    if issue in ("unresolved","cooldown"):
        obs.read_buff.assert_not_called()
    if issue in ("pending","runs","unresolved","cooldown"):
        obs.steam.read_transfer_history.assert_not_called()
    assert not out.exists()
