"""Isolated tests for the non-buying existing-asset worker and its status bridge."""
import json
from unittest.mock import Mock

import pytest


@pytest.mark.parametrize("history_ok", [True, False])
def test_managed_reconciliation_cannot_confirm_or_reprice(monkeypatch, tmp_path, history_ok):
    from app import database, trading_ledger
    from app.services.trading_worker import run_trading_cycle
    from sqlmodel import create_engine
    engine = create_engine(f"sqlite:///{tmp_path/'worker.db'}")
    monkeypatch.setattr(database, "_engine", engine)
    database.init_db()
    monkeypatch.setattr("app.config_loader.get_steam_credentials",lambda: {"steam_id":"owner","cookies":"c"})
    monkeypatch.setattr("app.steam_listings.fetch_listing_snapshot",lambda _: (True,{"asset":{}},None))
    monkeypatch.setattr("app.steam_sale_history.fetch_sale_history",lambda *_: (history_ok, [],""))
    snap, settle = Mock(), Mock(return_value=0)
    monkeypatch.setattr(trading_ledger, "record_snapshot", snap)
    monkeypatch.setattr(trading_ledger, "record_settlements", settle)
    for name in ("listing_confirmation.sync_listing_confirmations", "repricing.plan_repricing", "repricing.resume_jobs"):
        monkeypatch.setattr("app.services."+name, lambda *_a, **_k: pytest.fail("external writes forbidden"))
    assert run_trading_cycle(reconcile_only=True)["ok"] is history_ok
    snap.assert_called_once()
    assert settle.call_count == int(history_ok)
    engine.dispose()


def test_read_status_is_owner_bound_redacted_and_expires(tmp_path):
    from app.services.managed_status import project, publish
    path = tmp_path / "status"
    watch = dict(started_at=99, candidates=10, checked=7, passed=4, state="filtered",
                 max_discount=.78, max_final_cost_ratio=.8, retry_interval=900)
    state = dict(phase="running", market_at=100, market_ok=True, owned=12, eligible=0,
                 submitted=0, sale_blocked=False, watch=watch)
    assert project("123", path=path, now=101) is None
    publish("123", state, path=path, now=101)
    assert project("123", path=path, now=103) == state
    assert project("456", path=path, now=103) == {"phase":"stale"}
    assert project("123", path=path, now=999) == {"phase":"stale"}
    assert project("123", path=path, now=88) == {"phase":"stale"}
    saved=json.loads(path.read_text())
    for change in ({"phase":"private"},{"owned":True},{"market_at":109},{"submitted":-1},
                   {"watch":{**watch,"token":"private"}},{"watch":{**watch,"checked":500}}):
        path.write_text(json.dumps({**saved,**change}))
        assert project("123", path=path, now=103) == {"phase":"stale"}
    path.write_text("null")
    assert project("123",path=path,now=103) == {"phase":"stale"}


def test_read_status_in_console_does_not_authorize_a_run(monkeypatch):
    from app import console
    from app.services import managed_status
    monkeypatch.setattr("app.accounts.get_current_account",lambda: {"steam_id":"owner"})
    monkeypatch.setattr("app.services.buy_run.current_run",lambda: {"requires_authorization":True})
    monkeypatch.setattr(managed_status,"project",lambda owner: {"phase":"running","watch":None})
    d = console._status()
    assert d["step"]=="MANAGED_ASSETS" and d["managed"]["phase"]=="running"
    assert not d["pipeline_active"] and not d["trading_enabled"] and d["read_only"]
    assert d["buy_run"]["requires_authorization"]


@pytest.mark.parametrize("market,stop,valid,expected",[
    (False,False,True,False), (True,True,True,False),
    (True,False,False,False), (True,False,True,True)])
def test_market_gate(monkeypatch, market,stop,valid,expected):
    from app import managed
    reconcile = Mock(return_value={"ok":market,"sold":0,"listings":0})
    submit = Mock(return_value=dict(ok=True,owned=1,eligible=0,submitted=0,blocked=False))
    monkeypatch.setattr("app.services.trading_worker.run_trading_cycle",reconcile)
    monkeypatch.setattr("app.sell_pipeline.run_managed_sale",submit)
    monkeypatch.setattr(managed, "is_shutting_down",lambda: stop)
    verify = Mock(return_value=valid)
    result = managed.assess_assets(verify)
    reconcile.assert_called_once_with(reconcile_only=True)
    assert submit.call_count==int(expected)
    assert result["sale_blocked"] is not expected


def test_lost_pg_session_stops_before_sale(monkeypatch):
    from app import managed
    monkeypatch.setattr(managed, "current_owner", lambda plan: "owner")
    conn = Mock()
    conn.execute.return_value.one.return_value = (True, 50, 600, 0)
    conn.invalidated = True
    with pytest.raises(RuntimeError):
        managed.check_ledger(conn, {"purchases": 50})
    conn.execute.assert_not_called()


def test_gate_forwarded_to_submit(monkeypatch):
    from app import managed
    monkeypatch.setattr("app.services.trading_worker.run_trading_cycle", lambda **kwargs: {"ok": True})
    submit = Mock(return_value=dict(owned=0,eligible=0,submitted=0,blocked=False))
    monkeypatch.setattr("app.sell_pipeline.run_managed_sale", submit)
    verify = Mock(return_value=True)
    managed.assess_assets(verify)
    submit.assert_called_once_with(verify=verify)


def test_recover_only_recent_observations_not_execution_authority(tmp_path):
    from app import managed
    from app.services.managed_status import publish
    path = tmp_path / "status"
    plan = dict(entry=.78, final=.8, market_interval=600)
    watch = dict(started_at=45, candidates=10, checked=7, passed=4, state="filtered",
                 max_discount=.78, max_final_cost_ratio=.8, retry_interval=900)
    state = {**managed.INITIAL, "phase": "stopped", "watch": watch, "market_at": 50,
             "market_ok": True, "owned": 12, "sale_blocked": False}
    publish("x", state, path=path, now=101)
    recovered, due = managed.restart_view("x", plan, 650, path=path, now=103)
    assert due == 945 and recovered["watch"] == watch
    assert recovered["market_at"] == 50 and recovered["phase"] == "checking"
    # A changed schedule, owner, strategy or stale report must not restore a market result.
    assert not managed.restart_view("x", plan, 658, path=path, now=103)[0]["market_at"]
    assert not managed.restart_view("y", plan, 650, path=path, now=103)[0]["market_at"]
    assert not managed.restart_view("x", {**plan, "entry":.65}, 650, path=path, now=103)[0]["watch"]
    assert not managed.restart_view("x", plan, 650, path=path, now=201)[0]["watch"]
    assert not managed.restart_view("x", plan, 650, path=path, now=1000)[0]["watch"]


@pytest.mark.parametrize("market_ok, enabled, blocked, should_list", [
    (False, True, False, False), (True, False, False, True),
    (True, True, True, False), (True, True, False, True),
])
def test_confirmation_is_a_separate_gate(monkeypatch, market_ok, enabled, blocked, should_list):
    from app import managed
    monkeypatch.setattr("app.services.trading_worker.run_trading_cycle", lambda **kwargs: {"ok":market_ok})
    sale = Mock(return_value=dict(owned=1,eligible=0,submitted=0,blocked=False))
    monkeypatch.setattr("app.sell_pipeline.run_managed_sale", sale)
    confirm = Mock(return_value=dict(confirmed=0 if blocked else 1, blocked=blocked))
    gate = Mock(return_value=True)
    result = managed.assess_assets(gate, confirmation=confirm if enabled else None)
    assert confirm.call_count == int(market_ok and enabled)
    assert sale.call_count == int(should_list)
    assert result["confirmation_blocked"] == (market_ok and enabled and blocked)
    assert result["confirmed"] == int(market_ok and enabled and not blocked)
    if confirm.called:
        confirm.assert_called_once_with(verify=gate)


def test_confirmation_projection_not_limited_by_new_listings(tmp_path):
    from app import managed
    from app.services.managed_status import publish, project
    path = tmp_path / "status"
    state = {**managed.INITIAL, "phase":"running", "market_at":100, "market_ok":True,
             "confirmed":1, "confirmation_blocked":False}
    publish("x",state,path=path,now=101)
    assert project("x",path=path,now=103) == state
    for change in ({"confirmed":True}, {"confirmed":-1}, {"confirmation_blocked":1}):
        with pytest.raises(ValueError):
            publish("x",{**state,**change},path=path,now=101)
