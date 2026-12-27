"""The one-way buy report is an observation, not a credential or permission."""
import json
from pathlib import Path

import pytest

from test_preview_mode import isolated


OWNER = "private-buyer"
STATE = dict(run_id="b7" * 16, phase="scanning", reason="none", budget_minor=21000,
             spent_minor=125, count=1, candidates=50, checked=17, passed=2, next_scan_at=0,
             max_discount=.78, max_final_cost_ratio=.8, retry_interval=900)
RUN = dict(account_id=OWNER, run_id=STATE["run_id"], budget_minor=21000, spent_minor=125,
           remaining_minor=20875, count=1, completed=False, history_revision="private-revision")
STALE = {"phase": "stale"}


def test_bridge_is_standalone():
    isolated("""
from app.services import continuation_status
assert not any(name in sys.modules for name in (
    'app.managed', 'app.pipeline', 'app.services.workers', 'app.services.buy_run',
    'app.services.trading_worker', 'app.database', 'app.config_loader', 'buff.buyer'))
""", mode="console")


def test_freshness_and_redaction(tmp_path):
    from app.services.continuation_status import REPORT, publish, project

    assert REPORT == Path("/run/aether-observation/buy/status.json")
    path = tmp_path / "buy" / "status.json"
    assert project(OWNER, RUN, path=path, now=100) is None
    publish(OWNER, STATE, path=path, now=100)
    expected = {k: v for k, v in STATE.items() if k != "run_id"}
    assert project(OWNER, RUN, path=path, now=105) == dict(expected, remaining_minor=20875, ttl_ms=85000)
    assert project(OWNER, RUN, path=path, now=190)["phase"] == "scanning"
    for at in (99, 190.1, 200):
        assert project(OWNER, RUN, path=path, now=at) == STALE
    for marker in (OWNER, RUN["run_id"], "private-revision"):
        assert marker not in path.read_text()


def test_bind_to_one_current_ledger_snapshot(tmp_path):
    from app.services.continuation_status import project, publish

    path = tmp_path / "status"
    publish(OWNER, STATE, path=path, now=10)
    for owner in ("", None, "other"):
        assert project(owner, dict(RUN, account_id=owner), path=path, now=11) == STALE
    for change in (dict(run_id="a" * 32), dict(account_id="other"), dict(completed=True),
                   dict(budget_minor=40000), dict(spent_minor=126), dict(count=2),
                   dict(remaining_minor=0), dict(count=True), dict(spent_minor=125.0),
                   dict(requires_authorization=True)):
        assert project(OWNER, {**RUN, **change}, path=path, now=11) == STALE
    for run in (None, {}, {"requires_authorization": True, "history_count": 1}):
        assert project(OWNER, run, path=path, now=11) == STALE


def test_exhaustion_never_projects_a_new_order(tmp_path):
    from app.services.continuation_status import project, publish

    path = tmp_path / "status"
    run = dict(RUN, spent_minor=21000, remaining_minor=0)
    for phase in ("ordering", "scanning", "completed", "stopped", "blocked"):
        publish(OWNER, dict(STATE, phase=phase, spent_minor=21000), path=path, now=10)
        view = project(OWNER, run, path=path, now=11)
        if phase in ("ordering", "scanning"):
            assert view == STALE
        else:
            assert view["phase"] == phase and view["remaining_minor"] == 0
            assert project(OWNER, dict(run, completed=True), path=path, now=11) == view


def test_strict_schema_at_both_boundaries(tmp_path):
    from app.services.continuation_status import project, publish

    path = tmp_path / "status"
    publish(OWNER, STATE, path=path, now=10)
    saved = json.loads(path.read_text())
    invalid = [
        dict(phase="running"), dict(reason="private"), dict(token="private"),
        dict(budget_minor=0), dict(budget_minor=2**53), dict(spent_minor=21001),
        dict(spent_minor=-1), dict(count=True), dict(count=0), dict(checked=51),
        dict(passed=18), dict(candidates=2**53), dict(next_scan_at=-1), dict(retry_interval=0),
        dict(max_discount=False), dict(max_final_cost_ratio=float("nan")), dict(max_discount=1.01),
    ]
    for change in invalid + [dict(run_id="A" * 32), dict(run_id="0" * 31), dict(run_id=None)]:
        with pytest.raises(ValueError):
            publish(OWNER, {**STATE, **change}, path=path, now=11)
    with pytest.raises(ValueError):
        publish("", STATE, path=path, now=11)
    assert json.loads(path.read_text()) == saved
    for change in invalid + [dict(heartbeat=True), dict(owner=OWNER), dict(run_id=STATE["run_id"])]:
        path.write_text(json.dumps({**saved, **change}))
        assert project(OWNER, RUN, path=path, now=11) == STALE
    for raw in (b"null", b"{", b"\xff", b" " * 4097 + json.dumps(saved).encode()):
        path.write_bytes(raw)
        assert project(OWNER, RUN, path=path, now=11) == STALE
    path.write_text('{"phase":"stopped",' + json.dumps(saved)[1:])
    assert project(OWNER, RUN, path=path, now=11) == STALE
    path.write_text(json.dumps(saved))
    link = tmp_path / "link"
    link.symlink_to(path)
    assert project(OWNER, RUN, path=link, now=11) == STALE
    assert project(OWNER, RUN, path=tmp_path, now=11) == STALE


def test_console_keeps_sale_separate_and_never_sends_the_ledger_keys(monkeypatch, tmp_path):
    from app import accounts, console
    from app.services import buy_run, continuation_status, managed_status

    path = tmp_path / "status"
    project = continuation_status.project
    ledger = RUN.copy()
    managed = dict(phase="running", watch=dict(max_discount=.6))
    monkeypatch.setattr(accounts, "get_current_account", lambda: dict(steam_id=OWNER, username="private-user"))
    monkeypatch.setattr(buy_run, "current_run", lambda: ledger)
    monkeypatch.setattr(managed_status, "project", lambda owner: managed)
    monkeypatch.setattr(continuation_status, "project",
                        lambda owner, run: project(owner, run, path=path, now=105))
    continuation_status.publish(OWNER, STATE, path=path, now=101)
    for change, expected in (({}, "scanning"), ({"count": 2}, "stale"),
                             ({"account_id": "private-other"}, "stale")):
        ledger.update(change)
        status = console._status()
        assert status["managed"] == managed and status["continuation"]["phase"] == expected
        assert status["read_only"] and not status["pipeline_active"] and not status["trading_enabled"]
        assert status["status"] == "stopped" and status["tasks_active"] == 0
        assert status["buy_run"] is None and status["buy_policy"] is None and "scan_summary" not in status
        raw = json.dumps(status)
        for marker in ("private-", "run_id", "account_id", STATE["run_id"], "history_revision"):
            assert marker not in raw
    path.unlink()
    legacy = console._status()
    assert "continuation" not in legacy and legacy["scan_summary"] == managed["watch"]
    assert legacy["step"] == "MANAGED_ASSETS" and "仅初筛" in legacy["buy_policy"]["strategy_name"]
    assert STATE["run_id"] not in json.dumps(legacy) and "private-other" not in json.dumps(legacy)
    monkeypatch.setattr(managed_status, "project", lambda owner: None)
    ledger.clear()
    ledger.update(requires_authorization=True, history_revision="private-revision", history_count=10)
    paused = console._status()
    assert paused["step"] == "RELEASE_PAUSED" and "continuation" not in paused and "managed" not in paused
    assert paused["buy_run"] == {"requires_authorization": True, "history_count": 10}
    assert "private-" not in json.dumps(paused)
