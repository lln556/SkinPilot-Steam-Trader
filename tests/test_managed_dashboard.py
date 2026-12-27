"""Managed console status, using only the offline workspace and synthetic heartbeats."""
import pytest

from tests.test_workspace_ui import browser, expect, workspace  # noqa: F401


WATCH = dict(state="filtered", started_at=1700000004, candidates=100, checked=52, passed=7,
             retry_interval=900, max_discount=.78, max_final_cost_ratio=.8)
MANAGED = dict(phase="running", market_at=1700000000, market_ok=True, owned=32, eligible=0,
               submitted=0, sale_blocked=False, watch=WATCH)
CONSOLE = dict(operation_mode="console", read_only=True, status="stopped", step="RELEASE_PAUSED",
               buy_run=dict(requires_authorization=True, history_count=10, history_total_minor=1500,
                            history_archived_count=1))


def refresh(page, **fields):
    page.route("**/api/status", lambda route: route.fulfill(json={**CONSOLE, **fields}))
    page.evaluate("refreshStatus()")


@pytest.mark.parametrize("mobile", [False, True])
def test_managed_is_not_a_buy_pipeline(workspace, mobile):
    page, reads, writes = workspace(
        mobile=mobile, **CONSOLE, managed=MANAGED, scan_summary=WATCH,
        buy_policy=dict(strategy_name="示例初筛", target_balance=500, pending=True))
    notice = page.locator("#release-notice")
    assert "只读" in notice.locator("strong").inner_text()
    for word in ("独立", "存量资产管理", "行情初筛", "买入", "自动调价", "关闭"):
        assert word in notice.locator("span").inner_text()
    assert "运行中" in page.locator("#task-stage").inner_text()
    assert "暂无可上架" in page.locator("#task-hint").inner_text()
    assert "已停止" not in page.locator("#status-text").text_content()
    expect(page.locator("#run-remaining")).to_have_text("旧轮剩余额度未知")
    expect(page.locator("#run-spent")).to_have_text("¥15.00")
    expect(page.locator("#run-strategy")).to_have_text("示例初筛")
    expect(page.locator("#run-schedule")).to_contain_text("900")
    expect(page.locator(".scan-metrics span")).to_have_text(["行情去重数", "基础筛选数", "符合入场比例数"])
    expect(page.locator(".scan-metrics strong")).to_have_text(["100", "52", "7"])
    assert "不代表成交" in page.locator("#scan-summary-hint").inner_text()
    assert "78%" in page.locator(".scan-card").inner_text()
    assert "80%（初筛未核验）" in page.locator(".scan-card").inner_text()
    assert "行情策略" in page.locator(".execution-context").inner_text()
    assert "买入策略" not in page.locator(".execution-context").inner_text()
    for selector in ("#btn-start", "#btn-stop", "#btn-new-round"):
        expect(page.locator(selector)).to_be_hidden()
    assert not page.evaluate("Dashboard.canStart()")
    assert page.evaluate("['#release-notice','#panel-auto','.scan-card'].every(s => {"
                         "const n=document.querySelector(s); return n.scrollWidth<=n.clientWidth+1; })")
    page.locator('.nav-menu [data-tab="strategies"]').click()
    assert "交易已暂停" not in page.locator(".strategy-hero p").inner_text()
    assert "/api/auth/buff/session" not in reads and not writes


@pytest.mark.parametrize("mobile", [False, True])
def test_managed_health_uses_only_last_market_check_and_preserves_watch(workspace, mobile):
    page, reads, writes = workspace(mobile=mobile, **CONSOLE, managed=MANAGED)
    steam = page.locator("#health-steam")
    buff = page.locator("#health-buff")
    note = page.locator("#health-session-note")
    assert steam.inner_text() == "上次市场核验通过"
    assert buff.inner_text() == "未持续核验"
    at = page.evaluate("Dashboard.managedTime(Dashboard.lastStatus.managed.market_at)")
    assert at in note.inner_text() and "不代表当前登录有效" in note.inner_text()
    scan = page.locator(".scan-card")
    original = scan.inner_text()
    assert "本轮行情初筛完成" in original and "扫描暂停" not in original
    for fields, expected in [({"market_ok": False}, "上次市场核验未通过"),
                             ({"market_ok": "true"}, "待核实"), ({"market_at": 0}, "待核实")]:
        refresh(page, managed={**MANAGED, **fields})
        page.evaluate("Dashboard.renderRun(Dashboard.lastStatus)")
        assert steam.inner_text() == expected
        assert buff.inner_text() == "未持续核验"
        assert scan.inner_text() == original
        if expected == "待核实":
            assert at not in note.inner_text()
    assert "/api/auth/buff/session" not in reads and not writes


def test_listing_confirmation_is_not_a_sale_or_a_retry(workspace):
    page, reads, writes = workspace(**CONSOLE, managed={**MANAGED, "eligible": 3, "submitted": 2,
                                                       "confirmed": 1, "confirmation_blocked": True})
    hint = page.locator("#task-hint")
    text = hint.inner_text()
    assert "本轮匹配 32 件" in text and "持有 32 件" not in text
    assert "已提交上架 2 件" in text
    assert "Steam 已接受 1 件上架确认请求" in text and "不代表在售或成交" in text
    assert "上架确认待核实，不重试" in text
    for value in (0, -1, 1.5, True, "private-marker", 2**53):
        refresh(page, managed={**MANAGED, "confirmed": value, "confirmation_blocked": "true"})
        assert "上架确认" not in hint.inner_text() and "private-marker" not in hint.inner_text()
    refresh(page, managed={**MANAGED, "confirmation_blocked": True})
    assert "上架确认待核实，不重试" in hint.inner_text()
    assert "Steam 已接受" not in hint.inner_text()
    assert "/api/auth/buff/session" not in reads and not writes


def test_phase_changes_and_loss_of_heartbeat_clear_stale_claims(workspace):
    page, _, writes = workspace(**CONSOLE, managed=MANAGED)
    for phase, expected in [("checking", "核验"), ("blocked", "受阻"), ("stopped", "已停止"),
                            ("stale", "心跳"), ("private-marker", "待核实")]:
        refresh(page, managed={**MANAGED, "phase": phase}, scan_summary=WATCH)
        assert page.locator("#health-steam").inner_text() == "待核实"
        assert page.locator("#health-buff").inner_text() == "待核实"
        for selector in ("#release-notice", "#task-stage"):
            line = page.locator(selector).inner_text()
            assert expected in line and "运行中" not in line and "private-marker" not in line
            if phase != "stopped":
                assert "已停止" not in line
        expect(page.locator(".scan-metrics strong")).to_have_text(["—"] * 3)
    refresh(page, managed={**MANAGED, "confirmed": 2})
    assert "核验通过" in page.locator("#health-steam").inner_text()
    # A failed HTTP poll cannot tell us whether the independent process has lost its heartbeat.
    page.evaluate("Dashboard.connection(false); Dashboard.renderRun(Dashboard.lastStatus)")
    expect(page.locator("#status-text")).to_have_text("连接中断", timeout=500)
    assert page.locator("#health-steam").inner_text() == "待核实"
    assert page.locator("#health-buff").inner_text() == "待核实"
    assert "核验通过" not in page.locator(".session-card").inner_text()
    assert "Steam 已接受" not in page.locator("#task-hint").inner_text()
    assert "心跳失联" not in page.locator("#task-stage").inner_text()
    assert "待核实" in page.locator("#task-stage").inner_text()
    expect(page.locator(".scan-metrics strong")).to_have_text(["—"] * 3)
    assert "运行中" not in page.locator("#release-notice").inner_text()
    assert "运行中" not in page.locator("#task-stage").inner_text()
    refresh(page)
    expect(page.locator("#release-notice strong")).to_have_text("只读模式")
    expect(page.locator("#release-notice span")).to_contain_text("交易与后台同步已暂停")
    expect(page.locator("#task-stage")).to_have_text("交易已暂停")
    expect(page.locator("#health-buff")).to_have_text("暂停检测")
    expect(page.locator("#scan-started")).to_have_text("扫描暂停")
    expect(page.locator(".scan-metrics span")).to_have_text(["候选物品", "已完成检查", "通过筛选"])
    expect(page.locator("#run-strategy")).to_have_text("稳健买入")
    assert not writes


def test_market_listing_and_watch_are_independent_and_allowlisted(workspace):
    page, _, writes = workspace(**CONSOLE, managed={**MANAGED, "eligible": 3, "submitted": 2})
    hint = page.locator("#task-hint")
    assert "已提交" in hint.inner_text() and "2 件" in hint.inner_text() and "不代表成交" in hint.inner_text()
    refresh(page, managed={**MANAGED, "sale_blocked": True, "watch": {**WATCH, "state": "waiting"}})
    assert "上架受阻" in hint.inner_text()
    assert "等待" in page.locator(".scan-card").inner_text()
    refresh(page, managed={**MANAGED, "watch": {**WATCH, "state": "empty", "candidates": 0,
                                              "checked": 0, "passed": 0}})
    expect(page.locator(".scan-metrics strong")).to_have_text(["0"] * 3)
    for watch in (None, {**WATCH, "state": "error", "detail": "private-marker"},
                  {**WATCH, "candidates": "private-marker"}):
        refresh(page, managed={**MANAGED, "market_ok": False, "watch": watch, "error": "private-marker"},
                scan_summary={**WATCH, "reasons": {"extra": "private-marker"}},
                buy_policy={"strategy_id": "private-marker"}, buy_run=None)
        assert "未核实" in hint.inner_text() and "暂无可上架" not in hint.inner_text()
        expect(page.locator(".scan-metrics strong")).to_have_text(["—"] * 3)
        assert "private-marker" not in page.locator("#panel-auto").inner_text()
        assert "可用" not in page.locator("#run-remaining").inner_text()
    assert not writes


def test_non_console_ignores_managed_payload(workspace):
    page, _, writes = workspace(managed=MANAGED, scan_summary={**WATCH, "passed": 3})
    expect(page.locator("#scan-title")).to_have_text("筛选结果")
    expect(page.locator("#scan-passed")).to_have_text("3")
    expect(page.locator("#task-stage")).to_have_text("等待启动")
    expect(page.locator("#btn-start")).to_be_enabled()
    assert not writes
