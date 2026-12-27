"""Full workspace in Chromium. Only local static files and synthetic API replies."""
from __future__ import annotations

import re
from itertools import count
from pathlib import Path
from urllib.parse import urlsplit

import pytest


pw = pytest.importorskip("playwright.sync_api")
expect = pw.expect
WEB = Path(__file__).resolve().parents[1] / "web"
ORIGIN = "https://workspace.invalid"
ACCOUNT = "111111"
RUN = {
    "account_id": ACCOUNT, "run_id": "round-17", "history_revision": "ledger-17", "budget_minor": 50000,
    "spent_minor": 12600, "remaining_minor": 37400, "count": 3, "completed": False,
}


@pytest.fixture(scope="module")
def browser():
    with pw.sync_playwright() as driver:
        try:
            browser = driver.chromium.launch(args=[
                "--disable-background-networking", "--disable-component-update",
                "--host-resolver-rules=MAP * ~NOTFOUND",
            ])
        except pw.Error as exc:
            if "Executable doesn't exist" in str(exc):
                pytest.skip("Playwright Chromium is not installed")
            raise
        yield browser
        browser.close()


@pytest.fixture
def workspace(browser, request):
    errors = []

    def open_workspace(*, mobile=False, config_error=False, settlements=(), ui_scale="1.0",
                       runtime_mode="server", dpr=1, editable=False, operations=False, **status):
        context = browser.new_context(
            viewport={"width": 390, "height": 844} if mobile else {"width": 1440, "height": 900},
            is_mobile=mobile, has_touch=mobile, device_scale_factor=dpr, service_workers="block", offline=True,
            locale="zh-CN", timezone_id="America/Los_Angeles",
        )
        request.addfinalizer(context.close)
        reads, writes = [], []
        state = {
            "status": "idle", "pipeline_active": False, "account_id": ACCOUNT,
            "account_name": "示例账号 A", "buff_no_cookie": False, **status,
        }
        revisions = count(17)
        settings = {
            "revision": f"rev-{next(revisions)}",
            "buy_policy": {"strategy_name": "稳健买入", "target_balance": 500, "max_discount": 0.78},
            "config": {
                "iflow": {"type": "swap", "platforms": "BUFF", "sort_by": "sell", "steam_min_volume_24h": 200},
                "buff": {"pay_method": "wechat"},
                "pipeline": {"target_balance": 500, "start_time_limit_enabled": True,
                             "start_time_hour": 8, "end_time_hour": 22},
                "system": {"timezone": "Asia/Shanghai", "timezone_offset_minutes": 480, "ui_scale": ui_scale},
                "notify": {"pushplus_token": "••••••••"},
                "inventory": {"refresh_seconds": 600},
            },
        }
        replies = {
            "/api/runtime": {"runtime": {"mode": runtime_mode, "can_launch_headful_browser": False}},
            "/api/config": settings,
            "/api/status": state,
            "/api/stats": {"holding_cost": 126, "holding_count": 3},
            "/api/accounts": {"current_id": "a", "accounts": [
                {"id": "a", "display_name": "示例账号 A", "steam_id": ACCOUNT},
            ]},
            "/api/auth/buff/session": {"ok": True, "session": {"status": "valid"}},
            "/api/proxy/config": {"proxy_pool": {"proxies": []}},
            "/api/trading": {
                "summary": {"today_bought": 0, "today_sold": 0, "active": 0, "repricing": 0,
                            "pending_confirmation": 0, "attention": 0, "today_cost_minor": 0},
                "policy": {"enabled": False}, "items": [], "total": 0,
                "settlements": settlements, "settlements_total": len(settlements),
            },
            "/api/transactions": {"transactions": [], "resell_ratio": 0.85},
            "/api/market-prices": {"prices": {}},
            "/api/strategies": {"strategies": [], "modules": [], "templates": []},
            "/api/strategies/runtime": {"pipeline_active": False},
            "/api/inventory": {"items": [], "source": "live"},
            "/api/gift/current": {"ok": True, "account_id": "76561198000000001", "task": None},
            "/api/gift/balance": {"ok": True, "balance_display": "¥100", "balance_raw": 10000, "currency_id": 23},
            "/api/gift/friends": {"ok": True, "friends": [{"name": "好友", "steamid": "76561198000000002"}]},
        }

        def intercept(route):
            req = route.request
            path = urlsplit(req.url).path
            if not req.url.startswith(ORIGIN + "/"):
                errors.append(f"Off-origin request: {req.url}")
                return route.abort()
            if path == "/":
                if state.get("operation_mode") == "console":
                    html = (WEB / "index.html").read_text(encoding="utf-8")
                    return route.fulfill(content_type="text/html", body=html.replace(
                        '<html lang="zh-CN">', '<html lang="zh-CN" data-console' +
                        (' data-settings-editable' if editable else '') +
                        (' data-operations' if operations else '') + '>'))
                return route.fulfill(path=WEB / "index.html")
            if re.fullmatch(r"/(css|js|vendor)/[\w.-]+\.(css|js)", path):
                return route.fulfill(path=WEB / path[1:])
            if not path.startswith("/api/"):
                return route.abort()
            if req.method == "GET":
                reads.append(path)
                if path == "/api/config" and config_error:
                    return route.fulfill(status=503, json={"error": "配置暂不可用"})
                if path in replies:
                    return route.fulfill(json=replies[path])
            else:
                body = req.post_data_json
                writes.append((req.method, path, body))
                if req.method == "POST" and path == "/api/config":
                    for section, patch in body["config"].items():
                        settings["config"].setdefault(section, {}).update(patch)
                    settings["revision"] = f"rev-{next(revisions)}"
                    return route.fulfill(json={
                        "ok": True, "config": settings["config"], "revision": settings["revision"],
                    })
                if path == "/api/gift/editions":
                    return route.fulfill(json={"ok": True, "editions": [
                        {"name": "示例", "price": "¥10", "type": "subid", "id": "55"}]})
                if path == "/api/gift/send":
                    task = {"id": body["intent_id"], "status": "running", "progress": []}
                    replies["/api/gift/current"]["task"] = task
                    replies["/api/gift/task/" + task["id"]] = {"ok": True, "task": task}
                    return route.fulfill(json={"ok": True, "task_id": task["id"]})
                if req.method == "POST" and path == "/api/pipeline/start":
                    state.update(status="running", pipeline_active=True, step="STABILITY_CHECK")
                    return route.fulfill(json={"ok": True})
                if req.method == "POST" and path == "/api/pipeline/stop":
                    state.update(status="stopped", pipeline_active=False, step="")
                    return route.fulfill(json={"ok": True})
            errors.append(f"Unexpected request: {req.method} {path}")
            route.fulfill(status=404, json={"error": "Unexpected request"})

        context.route("**/*", intercept)
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_default_timeout(5000)
        page.clock.install()
        page.goto(ORIGIN + "/")
        expect(page.locator("#stat-holding-cost")).to_have_text("126.00")
        return page, reads, writes

    yield open_workspace
    assert errors == []


@pytest.mark.parametrize("mobile", [False, True], ids=["desktop", "390px"])
def test_five_primary_destinations_are_directly_reachable(workspace, mobile):
    page, _, _ = workspace(mobile=mobile)
    nav = page.get_by_role("navigation", name="主导航")
    buttons = nav.get_by_role("button")
    expect(buttons).to_have_text(["任务", "交易", "资产", "策略", "设置"])
    for button in buttons.all():
        expect(button).to_be_in_viewport(ratio=1)
    for name, title, action in [
        ("交易", "交易中心", "核实 Steam 状态"),
        ("资产", "资产管理", "多选"),
        ("策略", "策略中心", "新建策略"),
        ("设置", "设置", "保存更改"),
        ("任务", "任务总览", "启动任务"),
    ]:
        button = nav.get_by_role("button", name=name, exact=True)
        if mobile:
            button.tap()
        else:
            button.click()
        expect(nav.locator('[aria-current="page"]')).to_have_text(name)
        expect(page.get_by_role("heading", level=1, name=title, exact=True)).to_be_visible()
        expect(page.get_by_role("button", name=action, exact=True)).to_be_visible()


def test_running_task_can_be_stopped_without_scrolling_on_390px(workspace):
    page, _, writes = workspace(
        mobile=True, status="running", pipeline_active=True, step="STABILITY_CHECK",
        buy_run=RUN, progress_total=28, progress_done=23,
        progress_item="(24/28) AK-47 | Slate (Field-Tested)",
    )
    stop = page.get_by_role("button", name="停止运行")
    expect(stop).to_be_in_viewport(ratio=1)
    expect(stop).to_be_enabled()
    stop.tap()
    expect(page.get_by_role("button", name="继续本轮")).to_be_enabled()
    expect(page.locator("#run-remaining")).to_contain_text("374.00")
    assert writes == [("POST", "/api/pipeline/stop", None)]


def test_home_polls_status_without_payment_or_inventory_requests(workspace):
    page, reads, writes = workspace()
    polls = reads.count("/api/status")
    with page.expect_response(ORIGIN + "/api/stats"):
        page.clock.fast_forward(601_000)  # Cross the configured inventory refresh interval.
    assert reads.count("/api/status") > polls
    assert not [path for path in reads if "pay" in path or "checkout" in path]
    assert "/api/inventory" not in reads
    assert writes == []

    page.get_by_role("button", name="资产", exact=True).click()
    page.get_by_role("button", name="Steam 库存", exact=True).click()
    expect(page.get_by_text("实时库存", exact=True)).to_be_visible()
    assert reads.count("/api/inventory") == 1


def test_failed_settings_read_blocks_save_and_start(workspace):
    page, _, writes = workspace(config_error=True)
    expect(page.get_by_role("alert")).to_contain_text("未能读取配置")
    expect(page.get_by_role("button", name="启动任务")).to_be_disabled()
    page.get_by_role("button", name="设置", exact=True).click()
    expect(page.get_by_text("读取失败", exact=False)).to_be_visible()
    expect(page.get_by_role("button", name="保存更改")).to_be_disabled()
    assert writes == []


def test_settings_save_only_edits_with_revision_and_keep_task_timezone(workspace):
    page, _, writes = workspace()
    page.get_by_role("button", name="设置", exact=True).click()
    start_hour = page.get_by_label("开始时间（几点）")
    end_hour = page.get_by_label("结束时间（几点）")
    expect(start_hour).to_have_value("8")
    expect(end_hour).to_have_value("22")
    expect(page.locator("#cfg-timezone-display")).to_contain_text("Asia/Shanghai")

    start_hour.fill("9")
    end_hour.fill("21")
    end_hour.fill("22")  # Reverting a field must remove it from the patch.
    page.get_by_role("button", name="保存更改").click()
    expect(page.get_by_text("设置已保存", exact=True)).to_be_visible()
    assert writes == [
        ("POST", "/api/config", {"revision": "rev-17", "config": {"pipeline": {"start_time_hour": 9}}}),
    ]
    expect(start_hour).to_have_value("9")
    expect(page.locator("#cfg-timezone-display")).to_contain_text("Asia/Shanghai")

    page.get_by_label("自动付款渠道").select_option("alipay")
    with page.expect_response(lambda r: r.url == ORIGIN + "/api/config" and r.request.method == "POST"):
        page.get_by_role("button", name="保存更改").click()
    expect(page.get_by_role("button", name="保存更改")).to_be_enabled()
    assert writes[1:] == [
        ("POST", "/api/config", {"revision": "rev-18", "config": {"buff": {"pay_method": "alipay"}}}),
    ]


@pytest.mark.parametrize("run_id, label", [("", "启动任务"), ("round-17", "继续本轮")])
def test_start_sends_only_authorization_without_saving_settings(workspace, run_id, label):
    page, _, writes = workspace(
        status="stopped" if run_id else "idle", buy_run=RUN if run_id else None,
    )
    page.get_by_role("button", name=label).click()
    expect(page.get_by_role("button", name="停止运行")).to_be_enabled()
    assert writes == [
        ("POST", "/api/pipeline/start", {
            "revision": "rev-17", "account_id": "111111",
            "expected_run_id": run_id, "new_round": False,
        }),
    ]


def test_resetting_a_partly_spent_budget_requires_explicit_confirmation(workspace):
    page, _, writes = workspace(status="stopped", buy_run=RUN)
    new_round = page.get_by_role("button", name="开启新一轮")
    new_round.click()
    dialog = page.get_by_role("dialog", name="确认重新授权预算？")
    expect(dialog).to_contain_text("¥126.00")
    expect(dialog).to_contain_text("示例账号 A")
    expect(dialog).to_contain_text("¥500.00")
    dialog.get_by_role("button", name="取消").click()
    expect(page.get_by_role("button", name="继续本轮")).to_be_enabled()
    expect(page.locator("#run-remaining")).to_contain_text("374.00")
    assert writes == []

    new_round.click()
    dialog.get_by_role("button", name="开启并运行").click()
    expect(page.get_by_role("button", name="停止运行")).to_be_enabled()
    assert writes == [
        ("POST", "/api/pipeline/start", {
            "revision": "rev-17", "account_id": "111111",
            "expected_run_id": "round-17", "new_round": True,
            "expected_history_revision": "ledger-17", "confirmed_budget_minor": 50000,
        }),
    ]


def test_start_does_not_save_or_discard_unsaved_edits(workspace):
    page, _, writes = workspace()
    page.get_by_role("button", name="设置", exact=True).click()
    hour = page.get_by_label("开始时间（几点）")
    hour.fill("11")
    page.get_by_role("button", name="任务", exact=True).click()
    page.get_by_role("button", name="启动任务").click()
    expect(page.get_by_text("设置尚未保存", exact=True)).to_be_visible()
    expect(hour).to_be_visible()
    expect(hour).to_have_value("11")
    assert writes == []


@pytest.mark.parametrize("auto_check", [True, False], ids=["pending-order", "unknown-write"])
def test_unresolved_checkout_blocks_resume_and_new_budget(workspace, auto_check):
    page, reads, writes = workspace(
        status="error", step="CHECKOUT_PENDING", buy_run=RUN,
        checkout={
            "kind": "single", "quantity": 1, "price": 49, "auto_check": auto_check,
            "stage": "order_created_pending" if auto_check else "intent_prepared",
            "order_tail": "172934" if auto_check else "",
        },
    )
    with page.expect_response(ORIGIN + "/api/stats"):
        page.clock.fast_forward(3_000)
    if auto_check:
        expect(page.get_by_role("heading", name=re.compile("核对原订单.*172934"))).to_be_visible()
        expect(page.get_by_text("确认前不会创建新订单", exact=False)).to_be_visible()
    else:
        expect(page.get_by_text("禁止重复下单", exact=False)).to_be_visible()
    expect(page.get_by_role("button", name="继续本轮")).to_be_disabled()
    expect(page.get_by_role("button", name="开启新一轮")).not_to_be_visible()
    expect(page.get_by_role("button", name=re.compile("已完成支付|^放弃$|放弃支付"))).not_to_be_visible()
    assert not [path for path in reads if "pay" in path or "checkout" in path]
    assert writes == []

def test_gift_close_and_reload_only_reopen_the_original_transaction(workspace):
    page, reads, writes = workspace(mobile=True)
    def open_gift():
        page.locator('.nav-menu [data-tab="purchases"]').click()
        page.locator('.context-tabs [data-tab="gift"]').click()
    open_gift()
    page.locator("#btn-gift-fetch-friends").click()
    page.locator(".gift-friend-card").click()
    page.locator("#gift-store-url").fill("https://store.steampowered.com/app/100/")
    page.locator("#btn-gift-fetch-editions").click()
    page.locator("#btn-gift-send").click()
    page.get_by_role("button", name="取消", exact=True).focus()
    page.keyboard.press("Enter")
    assert not [w for w in writes if w[1] == "/api/gift/send"]
    page.locator("#btn-gift-send").click()
    page.get_by_role("button", name="确认赠送", exact=True).click()
    expect(page.locator("#gift-progress-title-text")).to_have_text("正在赠礼")
    page.locator("#btn-gift-progress-close").click()
    page.get_by_role("button", name="查看原交易").click()
    expect(page.locator("#gift-progress-panel")).to_be_visible()
    page.reload()
    open_gift()
    page.get_by_role("button", name="查看原交易").click()
    expect(page.locator("#gift-progress-panel")).to_be_visible()
    sent = [w[2] for w in writes if w[1] == "/api/gift/send"]
    assert len(sent) == 1
    assert reads.count("/api/gift/task/" + sent[0]["intent_id"]) >= 2


def test_first_theme_toggle_changes_rendered_theme(workspace):
    page, _, _ = workspace(mobile=True)
    root = page.locator("html")
    initial = root.get_attribute("data-theme")
    page.locator("#btn-mobile-theme").click()
    expect(root).not_to_have_attribute("data-theme", initial)


def test_enter_submits_only_the_single_line_prompt_outside_ime(workspace):
    page, _, writes = workspace()
    page.evaluate("""() => {
        window.answer = null;
        appPrompt('名称').then(value => window.answer = value);
    }""")
    field = page.get_by_role("dialog").get_by_role("textbox")
    field.fill("限额策略")
    field.dispatch_event("keydown", {"key": "Enter", "isComposing": True})
    expect(field).to_be_visible()
    field.press("Enter")
    expect(field).not_to_be_visible(timeout=1200)
    assert page.evaluate("window.answer") == "限额策略"
    assert not writes


def test_edit_started_during_refresh_keeps_its_original_revision(workspace):
    page, _, writes = workspace()
    page.get_by_role("button", name="设置", exact=True).click()
    page.evaluate("""() => {
        window.pendingRead = reloadCleanConfig();
        document.getElementById('cfg-start-time-hour').value = '10';
    }""")
    page.evaluate("window.pendingRead")
    expect(page.get_by_label("开始时间（几点）")).to_have_value("10")
    button = page.get_by_role("button", name="保存更改")
    expect(button).to_be_enabled(timeout=1200)
    button.click()
    expect(page.get_by_text("设置已保存", exact=True)).to_be_visible()
    assert writes == [("POST", "/api/config", {"revision": "rev-17", "config": {"pipeline": {"start_time_hour": 10}}})]


def test_theme_can_be_pinned_or_returned_to_system_without_saving_config(workspace):
    page, _, writes = workspace()
    page.get_by_role("button", name="设置", exact=True).click()
    theme = page.get_by_label("界面外观（仅此浏览器）")
    expect(theme).to_have_value("system", timeout=1200)
    theme.select_option("dark")
    page.emulate_media(color_scheme="light")
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    theme.select_option("system")
    expect(page.locator("html")).to_have_attribute("data-theme", "light")
    assert not writes


def test_wait_shows_actual_earliest_retry_instead_of_restarting_countdown(workspace):
    import time
    page, _, _ = workspace(status="running", pipeline_active=True, step="BUFF_RATE_LIMIT_WAIT",
                           progress_item="Retry in 120s", retry_at=time.time() + 120)
    item = page.locator("#task-current-item")
    expect(item).to_contain_text("不早于", timeout=1200)
    before = item.inner_text()
    with page.expect_response(ORIGIN + "/api/stats"):
        page.clock.fast_forward(10_000)
    expect(item).not_to_have_text(before)


def test_pending_checkout_points_to_platform_login_when_blocked(workspace):
    page, _, writes = workspace(status="error", buff_verification_required=True,
                                checkout={"auto_check": True, "order_tail": "1234"})
    expect(page.locator("#task-hint")).to_contain_text("验证", timeout=1200)
    expect(page.get_by_role("button", name="检查连接")).to_be_visible()
    assert not writes


def test_mobile_legacy_grant_rejects_exponents_and_enter_never_submits(workspace):
    page, _, writes = workspace(mobile=True, status="stopped", buy_run={
        "state": "history_only", "requires_authorization": True, "history_revision": "old-v1",
        "run_id": "", "history_total_minor": 2050, "history_count": 20, "history_archived_count": 1,
    })
    expect(page.locator("#btn-start")).to_be_disabled()
    new = page.locator("#btn-new-round")
    new.tap()
    dialog = page.get_by_role("dialog")
    for label in ("这不是续跑", "全部账号", "含归档 1 笔", "¥500.00", "重复买入"):
        expect(dialog).to_contain_text(label)
    field = dialog.get_by_role("textbox")
    grant = dialog.get_by_role("button", name="授权并启动")
    for invalid in ("", "225.00", "500.001", "5e2"):
        field.fill(invalid)
        expect(grant).to_be_disabled()
    field.fill("500.00")
    expect(grant).to_be_enabled()
    field.press("Enter")
    expect(dialog).to_be_visible()
    dialog.get_by_role("button", name="取消").tap()
    expect(new).to_be_enabled()
    assert not writes


def test_both_settlement_views_preserve_time_precision_in_a_different_browser_timezone(workspace):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    stamp = datetime(2026, 11, 20, 3, 43, 45, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
    dates = [
        dict(time_precision="exact", sold_at=stamp, sold_day="2026-11-19", sold_day_local="2026-11-20"),
        dict(time_precision="day", sold_day="2026-11-09", sold_day_local="2026-11-10"),
        dict(time_precision="day", sold_day="2026-11-02"),
        dict(time_precision="unknown"),
        dict(time_precision="exact", sold_at=None, sold_day="2026-11-19", sold_day_local="2026-11-20"),
        dict(time_precision="day", possible_local_days=["2026-11-02", "2026-11-03"]),
    ]
    rows = [dict(id=i, name="样例", cost_minor=120,
                 settlement=dict(proceeds_minor=154, currency="CNY", amount_source="steam_history",
                                 detected_at=stamp + 300, **date)) for i, date in enumerate(dates, 1)]
    page, _, writes = workspace(settlements=rows)
    page.locator(".nav-menu [data-tab=purchase-history]").click()
    page.select_option("#trading-view", "settlements")
    def content(body):
        cells = page.locator(body + " tr td:first-child")
        expect(cells).to_have_count(len(rows))
        return cells.evaluate_all("cells => cells.map(c => [c.firstChild.textContent, c.querySelector('small').textContent])")
    overview = content("#trading-body")
    page.locator("#context-tabs [data-tab=sales]").click()
    assert content("#trading-sales-body") == overview
    assert overview == [
        ["2026/11/20 03:43:45", "精确时间（北京时间）· Steam 标为 2026-11-19"],
        ["2026-11-10", "仅日期（北京时间）· Steam 标为 2026-11-09"],
        ["2026-11-02", "仅 Steam 太平洋日期 · 本地日期跨两天"],
        ["成交日期未知", "日期与时刻未知（不计入按日合计）"],
        ["2026-11-20", "仅日期（北京时间）· Steam 标为 2026-11-19"],
        ["2026-11-02 ~ 2026-11-03", "跨日待确认（北京时间可能为 2026-11-02 或 2026-11-03）"],
    ]
    assert not writes


@pytest.mark.parametrize("mobile", [False, True], ids=["desktop", "390px"])
def test_protected_console_reads_real_workspace_without_platform_or_save_controls(workspace, mobile):
    page, reads, writes = workspace(mobile=mobile, operation_mode="console", read_only=True,
        status="stopped", step="RELEASE_PAUSED", buy_run={"requires_authorization": True,
        "history_count": 37, "history_total_minor": 201, "history_archived_count": 2})
    expect(page.locator("#release-notice")).to_be_visible()
    expect(page.locator("#task-stage")).to_have_text("交易已暂停")
    expect(page.locator("#run-remaining")).to_have_text("旧轮剩余额度未知")
    expect(page.locator("#btn-start")).not_to_be_visible()
    expect(page.locator("#btn-new-round")).not_to_be_visible()
    expect(page.locator("#health-buff")).to_have_text("暂停检测")
    for tab in ("purchase-history", "purchases", "strategies", "settings", "auto"):
        page.locator(f'.nav-menu [data-tab="{tab}"]').click()
        expect(page.locator(f"#panel-{tab}")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        if tab == "purchases":
            expect(page.locator("#holdings-price-status")).to_contain_text("未同步")
        if tab == "settings":
            expect(page.locator("#cfg-min_price")).to_be_disabled()
            expect(page.locator("#btn-save-config")).not_to_be_visible()
    assert set(reads).isdisjoint(("/api/market-prices", "/api/auth/buff/session", "/api/inventory",
                                  "/api/gift/balance", "/api/steam_guard"))
    assert not writes


@pytest.mark.parametrize("mobile", [False, True], ids=["desktop", "390px"])
def test_console_historical_strategy_never_becomes_a_draft(workspace, mobile):
    page, _, writes = workspace(mobile=mobile, operation_mode="console", read_only=True,
                                status="stopped", step="RELEASE_PAUSED")
    # Stored positions differ from those used to normalize editable strategies.
    steps = [{"module_id": mid, "enabled": True, "params": params} for mid, params in [
        ("buy.steamdt_top_n", {"iflow_top_n": 60}), ("guard.max_discount", {"max_discount": .78}),
        ("buy.basic_candidate_filter", {}), ("buy.buff_realtime_price", {}),
        ("buy.steam_sell_depth", {}), ("guard.target_balance", {"target_balance": 500}),
        ("action.buff_lock_pay", {}),
    ]]
    item = {"id": "custom.buy.prior", "name": "旧策略", "strategy_type": "buy",
            "origin": "custom", "steps": steps}
    page.route(ORIGIN + "/api/strategies", lambda route: route.fulfill(json={
        "ok": True, "strategies": [item], "active": {"buy": item["id"]},
        "runtime": {"pipeline_active": False, "buy": None}, "templates": [],
        "modules": [{"id": "buy.steamdt_top_n", "name": "范围",
                     "params_schema": {"iflow_top_n": {"type": "number", "default": 50}}}],
    }))
    page.locator('.nav-menu [data-tab="strategies"]').click()
    expect(page.locator("#strategy-editor-name")).to_have_text("旧策略")
    for _ in range(2):
        assert page.evaluate("strategiesState.draft.steps") == steps
        assert not page.evaluate("strategyAnyUnsavedChanges()")
        expect(page.locator("#strategy-policy-summary")).to_contain_text("未运行")
        for selector in ("#strategy-btn-new", "#strategy-btn-add-step", "#strategy-jump-budget",
                         "#strategy-quick-save", ".strategy-step-delete", "#strategy-btn-copy"):
            expect(page.locator(selector).first).not_to_be_visible()
        expect(page.locator('#strategy-steps [data-param-key="iflow_top_n"]')).to_be_disabled()
        assert not page.locator("#strategy-workbench [data-param-key]:enabled").count()
        with page.expect_response(ORIGIN + "/api/strategies"):
            page.locator("#strategy-btn-refresh").click()
    page.locator('.nav-menu [data-tab="settings"]').click()
    expect(page.locator("#panel-settings")).to_be_visible()
    assert not writes


def assert_workspace_fills_viewport(page):
    # A shrunken flex shell still passes scrollWidth <= innerWidth.
    box = page.locator(".app-container").bounding_box()
    assert box == pytest.approx({"x": 0, "y": 0, **page.viewport_size}, abs=1)
    sidebar = page.locator(".sidebar").bounding_box()
    panel = page.locator(".panel.active").bounding_box()
    assert sidebar["y"] + sidebar["height"] == pytest.approx(box["height"], abs=1)
    panel_bottom = sidebar["y"] if page.viewport_size["width"] <= 768 else box["height"]
    assert panel["y"] + panel["height"] == pytest.approx(panel_bottom, abs=1)
    assert page.locator(".panel.active").evaluate("n => n.scrollWidth <= n.clientWidth + 1")


@pytest.mark.parametrize("width,height,dpr", [(1707, 850, 2.25), (2560, 1280, 1.5), (853, 850, 2.25)])
def test_web_console_ignores_saved_internal_scale(workspace, width, height, dpr):
    page, _, writes = workspace(ui_scale="0.7", dpr=dpr, operation_mode="console", read_only=True,
                                status="stopped", step="RELEASE_PAUSED")
    page.set_viewport_size({"width": width, "height": height})
    expect(page.locator("#cfg-ui_scale")).to_have_value("0.7")
    for tab in ("auto", "purchase-history", "purchases", "strategies", "settings"):
        page.locator(f'.nav-menu [data-tab="{tab}"]').click()
        assert_workspace_fills_viewport(page)
        expect(page.locator("html")).to_have_css("zoom", "1")
        if tab == "auto":
            run = page.locator(".run-layout").bounding_box()
            notice = page.locator("#release-notice").bounding_box()
            assert run["x"] == pytest.approx(notice["x"], abs=1)
            assert run["width"] == pytest.approx(notice["width"], abs=1)
            assert run["width"] <= 1920
        if tab == "purchase-history" and width >= 1280:
            filters = page.locator(".trading-filters").bounding_box()
            assert page.locator(".trading-search").bounding_box()["width"] < 0.55 * filters["width"]
    expect(page.locator("#cfg-ui_scale")).to_be_hidden()
    assert not writes


@pytest.mark.parametrize("mode", ["server", "desktop", None])
def test_normal_browser_stays_unscaled_after_resizing_and_config_reload(workspace, mode):
    page, _, writes = workspace(runtime_mode=mode, ui_scale="1.2")
    for width in (768, 769, 1366):
        page.set_viewport_size({"width": width, "height": 720})
        page.evaluate("loadConfig()")
        assert_workspace_fills_viewport(page)
        assert page.evaluate("getComputedStyle(document.documentElement).zoom") == "1"
    page.locator('.nav-menu [data-tab="settings"]').click()
    expect(page.locator("#cfg-ui_scale")).to_be_hidden()
    assert not page.evaluate("hasConfigChanges()")
    assert not writes


def test_embedded_scale_survives_late_bridge_and_keeps_bottom_reachable(workspace):
    page, _, writes = workspace(runtime_mode="desktop", ui_scale="0.7")
    page.evaluate("window.pywebview = {}; window.dispatchEvent(new Event('pywebviewready'))")
    page.locator('.nav-menu [data-tab="settings"]').click()
    scale = page.locator("#cfg-ui_scale")
    expect(scale).to_be_visible()
    expect(page.locator("html")).to_have_css("zoom", "0.7")
    assert_workspace_fills_viewport(page)
    scale.select_option("1.2")
    expect(page.locator("html")).to_have_css("zoom", "1.2")
    assert_workspace_fills_viewport(page)
    for width, expected in ((768, "1"), (1440, "1.2")):
        page.set_viewport_size({"width": width, "height": 800})
        expect(page.locator("html")).to_have_css("zoom", expected)
        assert_workspace_fills_viewport(page)
    assert not writes


def open_mobile_settings(workspace, width=390, **kwargs):
    page, _, writes = workspace(mobile=True, dpr=2, operation_mode="console", read_only=True,
                                status="stopped", step="MANAGED_BUY", **kwargs)
    page.set_viewport_size({"width": width, "height": 760})
    page.locator('.nav-menu [data-tab="settings"]').tap()
    return page, writes


def test_mobile_console_theme_is_a_browser_preference(workspace):
    page, writes = open_mobile_settings(workspace)
    theme = page.locator("#workspace-theme")
    assert theme.is_enabled()
    expect(theme).to_be_in_viewport(ratio=1)
    assert theme.bounding_box()["height"] >= 44
    theme.tap()
    expect(theme).to_be_focused()
    assert theme.evaluate('node => node.matches(":open")')
    page.keyboard.press("Escape")
    theme.select_option("dark")
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    expect(page.locator("#settings-state")).to_contain_text("只读")
    assert not page.evaluate("hasConfigChanges()")
    page.reload()
    expect(page.locator("#stat-holding-cost")).to_have_text("126.00")
    page.locator('.nav-menu [data-tab="settings"]').tap()
    expect(theme).to_have_value("dark")
    theme.select_option("light")
    expect(page.locator("html")).to_have_attribute("data-theme", "light")
    theme.select_option("system")
    assert page.evaluate("localStorage.getItem('color-scheme')") is None
    assert not writes


@pytest.mark.parametrize("width", [320, 390, 430])
def test_mobile_console_saved_choices_expand_without_editing(workspace, width):
    page, writes = open_mobile_settings(workspace, width)
    for key, label, saved, other in [
        ("sort_by", "排序方式", "最优寄售", "最优求购"),
        ("pay_method", "自动付款渠道", "微信", "支付宝"),
    ]:
        native = page.locator("#cfg-" + key)
        assert not native.is_visible(), "disabled select still presented as interactive"
        expect(native).to_be_disabled()
        details = page.locator("#cfg-" + key + "-choices")
        summary = details.locator("summary")
        expect(summary).to_contain_text(label)
        expect(summary).to_contain_text(saved)
        assert summary.bounding_box()["height"] >= 44
        summary.tap()
        expect(details.locator("ul")).to_be_visible()
        expect(details.locator("li")).to_have_count(2)
        expect(details.locator("li[aria-current=true]")).to_contain_text(saved)
        expect(details.locator("ul")).to_contain_text(other)
        summary.tap()
        expect(details.locator("ul")).not_to_be_visible()
    expect(page.locator("#use-browser-timezone")).to_be_hidden()
    expect(page.locator("#btn-save-config")).to_be_hidden()
    assert not page.locator("#panel-settings select:disabled:visible").count()
    assert page.locator("#panel-settings").evaluate("p => p.scrollWidth <= p.clientWidth + 1")
    page.locator('.nav-menu [data-tab="auto"]').tap()
    page.evaluate("loadConfig()")
    page.locator('.nav-menu [data-tab="settings"]').tap()
    expect(page.locator("#settings-state")).to_contain_text("只读")
    expect(page.locator("#panel-settings details")).to_have_count(2)
    assert not page.evaluate("hasConfigChanges()")
    assert not writes


def test_mobile_console_config_failure_keeps_local_theme_only(workspace):
    page, writes = open_mobile_settings(workspace, config_error=True)
    assert "读取失败" in page.locator("#settings-state").inner_text()
    expect(page.locator("#workspace-theme")).to_be_enabled()
    expect(page.locator("#cfg-pay_method")).to_be_hidden()
    assert "支付宝" not in page.locator("#panel-settings").inner_text()
    assert "微信" not in page.locator("#panel-settings").inner_text()
    assert not writes


def test_mobile_business_settings_keep_native_edit_and_save(workspace):
    page, _, writes = workspace(mobile=True)
    page.locator('.nav-menu [data-tab="settings"]').tap()
    page.locator("#panel-settings").get_by_label("排序方式", exact=True).select_option("buy")
    page.get_by_label("自动付款渠道", exact=True).select_option("alipay")
    page.locator("#workspace-theme").select_option("dark")
    expect(page.locator("#settings-state")).to_have_text("有未保存的更改")
    page.locator("#btn-save-config").tap()
    expect(page.get_by_text("设置已保存", exact=True)).to_be_visible()
    assert writes == [("POST", "/api/config", {"revision": "rev-17", "config": {
        "iflow": {"sort_by": "buy"}, "buff": {"pay_method": "alipay"}}})]


def test_console_disclosures_track_reloads_without_guessing_payment(workspace):
    page, _, writes = workspace(operation_mode="console", read_only=True, status="stopped")
    page.locator('.nav-menu [data-tab="settings"]').click()
    payment = page.locator("#cfg-pay_method-choices")
    payment.locator("summary").press("Enter")
    expect(payment.locator("ul")).to_be_visible()
    for value, expected in (("alipay", "支付宝"), (None, "未确认")):
        page.route(ORIGIN + "/api/config", lambda route: route.fulfill(json={
            "revision": "rev-20", "config": {"buff": {"pay_method": value}}
        }))
        page.evaluate("loadConfig()")
        expect(payment.locator("summary")).to_contain_text(expected)
        expect(payment.locator("li[aria-current]")).to_have_count(int(value is not None))
        expect(payment.locator("ul")).to_be_visible()
    payment.locator("summary").press("Space")
    expect(payment.locator("ul")).to_be_hidden()
    assert not writes


@pytest.mark.parametrize("console", [True, False], ids=["console", "business"])
def test_mobile_onboarding_only_when_account_setup_is_available(workspace, console):
    # The live read-only status omits account_id even with a managed buyer.
    mode = {"operation_mode": "console", "read_only": True, "step": "MANAGED_BUY"} if console else {}
    page, _, writes = workspace(mobile=True, account_id=None, **mode)
    wizard = page.locator("#onboard-wizard-overlay")
    if not console:
        expect(wizard).to_be_visible()
        page.locator("#wizard-btn-skip").tap()
    assert not wizard.is_visible()
    page.locator('.nav-menu [data-tab="settings"]').tap()
    expect(page.locator("#workspace-theme")).to_be_enabled()
    assert not writes


@pytest.mark.parametrize("width", [320,390,430])
def test_managed_editable_mobile_save(workspace,width):
    page,writes = open_mobile_settings(workspace, width, editable=True)
    for key,value in (("sort_by","buy"),("pay_method","alipay")):
        field=page.locator("#cfg-"+key)
        assert field.is_visible() and field.is_enabled()
        field.tap()
        assert field.evaluate('n=>n.matches(":open")')
        page.keyboard.press("Escape")
        field.select_option(value)
    page.locator("#cfg-min_price").fill("1.25")
    page.locator("#btn-save-config").tap()
    expect(page.get_by_text("设置已保存",exact=True)).to_be_visible()
    assert writes == [("POST","/api/config",{"revision":"rev-17","config":{
        "iflow":{"sort_by":"buy","min_price":1.25},"buff":{"pay_method":"alipay"}}})]
    page.reload()
    page.locator('.nav-menu [data-tab=settings]').tap()
    expect(page.locator("#cfg-sort_by")).to_have_value("buy")
    expect(page.locator("#cfg-pay_method")).to_have_value("alipay")
    expect(page.locator("#cfg-min_price")).to_have_value("1.25")
    expect(page.locator("#cfg-steam-shared-secret")).to_be_hidden()
    expect(page.locator("#btn-start")).to_be_hidden()


def test_managed_live_progress_expires(workspace):
    from test_continuation_dashboard import STATUS
    page,_,writes=workspace(mobile=True,**STATUS)
    expect(page.locator("#task-progress")).to_be_visible(timeout=1000)
    expect(page.locator("#task-progress-count")).to_contain_text("17 / 50")
    expect(page.locator("#task-progress-percent")).to_have_text("34%")
    page.clock.fast_forward(13000)
    expect(page.locator("#task-progress")).to_be_hidden()
    assert not writes


def test_managed_operator_and_log(workspace):
    from test_continuation_dashboard import STATUS
    info = dict(action='stop',token='a'*48,remaining_minor=20875,paused=False)
    page,_,writes = workspace(mobile=True, operations=True, editable=True, operator=info, **STATUS)
    page.route(ORIGIN + "/api/log?*",lambda route: route.fulfill(json={
        "lines":[dict(id=1, t=1700000000, level="info", msg="已检查 17 / 50 件")], "more":False}))
    action=page.locator('#operator-task')
    expect(action).to_be_enabled()
    action.tap()
    page.get_by_role('button',name='取消',exact=True).tap()
    assert not writes
    page.locator('#managed-tools [data-dashboard-tab=debug]').tap()
    expect(page.locator('#event-list')).to_contain_text('已检查 17 / 50 件')
    page.locator('#run-events [data-dashboard-tab=auto]').tap()
    page.evaluate('refreshStatus()')  # Drain the automatic tab refresh before injecting phase transitions.
    for phase in ('ordering','blocked','reconciling','stale'):
        page.evaluate('s=>{Dashboard.renderStatus(s);Dashboard.renderRun(s)}',
                      dict(STATUS,operator=info,continuation=dict(STATUS['continuation'],phase=phase)))
        expect(action).to_be_disabled()
    paused=dict(STATUS,operator=dict(info,paused=True,action="resume"),continuation={"phase":"stale"})
    page.evaluate('s=>{Dashboard.renderStatus(s);Dashboard.renderRun(s)}',paused)
    expect(action).to_have_text("继续本轮买入")
    requests=[]
    def accepted(route):
        requests.append(route.request.post_data_json)
        route.fulfill(json={'ok':True})
    page.route(ORIGIN+"/api/managed/action",accepted)
    action.tap()
    page.get_by_role('button',name='确认继续',exact=True).tap()
    expect(page.get_by_text('已提交继续请求，等待后台核验')).to_be_visible()
    assert requests==[{'action':'resume','token':'a'*48}]
    assert not writes
