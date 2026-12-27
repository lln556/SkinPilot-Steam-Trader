"""Browser acceptance tests for strategy tickets 04, 14, 15, and 17.

All API calls are served from isolated in-memory fixtures backed by the real
strategy_engine / decision_buy / decision_preview logic. No live config,
network, or trading side effects occur.
"""
from __future__ import annotations

import copy
import json
import mimetypes
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import pytest

from app import decision_buy, decision_preview, decision_records, strategy_engine as se
from app.config_schema import DEFAULTS
from utils.money import MAX_FINAL_COST_RATIO


WEB = Path(__file__).resolve().parents[1] / "web"


@pytest.fixture(scope="module")
def browser():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as driver:
        chrome = Path("/usr/bin/google-chrome")
        try:
            inst = driver.chromium.launch(headless=True)
        except Exception:
            if not chrome.exists():
                raise
            inst = driver.chromium.launch(headless=True, executable_path=str(chrome))
        yield inst
        inst.close()


def _json(route, payload, status=200):
    route.fulfill(
        status=status,
        content_type="application/json",
        body=json.dumps(payload, ensure_ascii=False),
    )


def _open_strategy_page(browser, handlers, *, width=1440, height=1000):
    context = browser.new_context(viewport={"width": width, "height": height})
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda err: errors.append(str(err)))

    def route_request(route):
        req = route.request
        url = urlparse(req.url)
        if url.hostname != "aetherswap.test":
            route.fulfill(status=200, body="")
            return
        if url.path.startswith("/api/"):
            reply = handlers(req.method, url.path, req.post_data_json)
            if reply is not None:
                _json(route, reply)
                return
            _json(route, {"ok": True})
            return
        rel = "index.html" if url.path in ("", "/") else url.path.lstrip("/")
        target = (WEB / rel).resolve()
        if not target.is_file() or WEB not in target.parents:
            route.fulfill(status=404, body="")
            return
        if target.suffix == ".js":
            if target.name in {"utils.js", "strategies.js", "decision-preview.js", "price-comparison.js"}:
                route.fulfill(status=200, path=str(target), content_type="application/javascript")
                return
            route.fulfill(status=200, content_type="application/javascript", body="")
            return
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        route.fulfill(status=200, path=str(target), content_type=ctype)

    page.route("**/*", route_request)
    page.goto("http://aetherswap.test/", wait_until="domcontentloaded")
    page.evaluate(
        """() => {
          document.querySelectorAll('.panel').forEach((p) => p.classList.remove('active'));
          document.getElementById('panel-strategies').classList.add('active');
        }"""
    )
    return context, page, errors


def _strategy_backend(monkeypatch, tmp_path, *, target_balance=500, exclude_keywords=None, fail_save=False):
    cfg = copy.deepcopy(DEFAULTS)
    cfg["pipeline"]["target_balance"] = target_balance
    cfg["pipeline"]["exclude_keywords"] = list(exclude_keywords if exclude_keywords is not None else ["印花"])
    monkeypatch.setattr(se, "STRATEGY_STORE_PATH", tmp_path / "strategies.json")
    monkeypatch.setattr(se, "USER_MODULE_STORE_PATH", tmp_path / "modules.json")
    monkeypatch.setattr(se, "load_app_config_validated", lambda: copy.deepcopy(cfg))

    def fake_save(data):
        cfg.clear()
        cfg.update(copy.deepcopy(data))

    monkeypatch.setattr(se, "save_app_config_validated", fake_save)
    state = {
        "cfg": cfg,
        "requests": [],
        "fail_save": fail_save,
        "runtime": {
            "pipeline_active": True,
            "buy": {
                "strategy_id": "system.buy.default",
                "max_discount": cfg["pipeline"]["max_discount"],
                "target_balance": float(cfg["pipeline"]["target_balance"]),
                "applied_at": 1700000000,
                "pending": False,
            },
        },
    }

    def handle(method, path, body):
        state["requests"].append({"method": method, "path": path, "body": body})
        if path == "/api/strategies" and method == "GET":
            return {"ok": True, **se.get_strategy_payload(), "runtime": state["runtime"]}
        if path == "/api/strategies/runtime" and method == "GET":
            return state["runtime"]
        if path == "/api/strategies" and method == "POST":
            if state["fail_save"]:
                return {"ok": False, "error": "模拟保存失败"}
            try:
                saved = se.save_strategy((body or {}).get("strategy") or {})
                return {"ok": True, "strategy": saved}
            except se.StrategyError as exc:
                return {"ok": False, "error": str(exc)}
        if path.startswith("/api/strategies/") and path.endswith("/activate") and method == "POST":
            sid = path.split("/")[3]
            try:
                return se.activate_strategy(sid, risk_confirmed=bool((body or {}).get("risk_confirmed")))
            except se.StrategyError as exc:
                return {"ok": False, "error": str(exc)}
        return None

    return state, handle


def test_ticket_04_and_15_ui_zero_budget_draft_preservation_and_keyword_clear(browser, monkeypatch, tmp_path):
    state, handle = _strategy_backend(monkeypatch, tmp_path, target_balance=500, exclude_keywords=["印花"])
    ctx, page, errors = _open_strategy_page(browser, handle)
    try:
        page.evaluate("loadStrategies(true)")
        page.locator("#strategy-overview-budget").wait_for(state="visible")
        assert "¥500.00" in page.locator("#strategy-overview-budget").inner_text()

        # Ticket 04: change budget 500 -> 0 and save
        budget_input = page.locator('#strategy-policy-summary [data-param-key="target_balance"]')
        budget_input.fill("0")
        assert "¥0.00" in page.locator("#strategy-overview-budget").inner_text()
        assert "禁止新买入" in page.locator("#strategy-live-overview").inner_text()
        page.locator("#strategy-btn-save").click()
        page.wait_for_function("() => !strategiesState.saving && !strategyHasUnsavedChanges()")
        assert state["cfg"]["pipeline"]["target_balance"] == 0.0
        assert page.locator('#strategy-policy-summary [data-param-key="target_balance"]').input_value() == "0"

        # Empty input must be rejected and must NOT overwrite saved budget
        budget_input.fill("")
        page.locator("#strategy-btn-save").click()
        assert state["cfg"]["pipeline"]["target_balance"] == 0.0
        assert page.locator("#strategy-btn-discard-draft").is_visible()

        # Restore via explicit discard button
        page.locator("#strategy-btn-discard-draft").click()
        assert page.locator('#strategy-policy-summary [data-param-key="target_balance"]').input_value() == "0"

        # Ticket 15 (keyword clear): clear the last keyword "印花", confirm dirty, cancel restores "印花", then clear + save persists []
        page.get_by_role("button", name="排除指定名称：说明与参数").click()
        kw_area = page.locator('#strategy-steps [data-param-key="exclude_keywords"]')
        assert kw_area.input_value() == "印花"
        kw_area.fill("")
        assert page.evaluate("strategyHasUnsavedChanges()") is True
        assert page.locator("#strategy-btn-discard-draft").is_visible()
        page.locator("#strategy-btn-discard-draft").click()
        assert page.locator('#strategy-steps [data-param-key="exclude_keywords"]').input_value() == "印花"

        page.locator('#strategy-steps [data-param-key="exclude_keywords"]').fill("")
        page.locator("#strategy-btn-save").click()
        page.wait_for_function("() => !strategiesState.saving && !strategyHasUnsavedChanges()")
        assert state["cfg"]["pipeline"]["exclude_keywords"] == []
        assert page.locator('#strategy-steps [data-param-key="exclude_keywords"]').input_value() == ""

        # Ticket 15 (draft preservation): create local buy draft, click buy tab repeatedly, switch sell->buy, refresh, fail save
        page.locator("#strategy-btn-new").click()
        page.locator(".strategy-create-name").fill("本地购入草稿")
        page.get_by_role("button", name="创建草稿").click()
        assert page.locator("#strategy-editor-name").inner_text() == "本地购入草稿"

        # Repeated click on active buy tab must NOT reset draft
        page.locator('[data-strategy-view="buy"]').click()
        page.locator('[data-strategy-view="buy"]').click()
        assert page.locator("#strategy-editor-name").inner_text() == "本地购入草稿"

        # Switch to sell and back to buy preserves draft
        page.locator('[data-strategy-view="sell"]').click()
        page.locator('[data-strategy-view="buy"]').click()
        assert page.locator("#strategy-editor-name").inner_text() == "本地购入草稿"

        # Refresh data preserves draft
        page.locator("#strategy-btn-refresh").click()
        page.wait_for_timeout(150)
        assert page.locator("#strategy-editor-name").inner_text() == "本地购入草稿"

        # Save failure preserves draft
        state["fail_save"] = True
        page.locator("#strategy-btn-save").click()
        page.wait_for_function("() => !strategiesState.saving")
        assert page.locator("#strategy-editor-name").inner_text() == "本地购入草稿"
        assert page.evaluate("strategiesState.draft?.name") == "本地购入草稿"
    finally:
        ctx.close()
        assert errors == []


def test_ticket_17_mobile_first_screen_budget_jump_and_hard_net_cap(browser, monkeypatch, tmp_path):
    _, handle = _strategy_backend(monkeypatch, tmp_path, target_balance=500, exclude_keywords=["印花"])
    ctx, page, errors = _open_strategy_page(browser, handle, width=390, height=844)
    try:
        page.evaluate("loadStrategies(true)")
        page.locator("#strategy-overview-budget").wait_for(state="visible")

        metrics = page.evaluate(
            """() => {
              const budget = document.getElementById('strategy-overview-budget').getBoundingClientRect();
              const jump = document.getElementById('strategy-jump-budget').getBoundingClientRect();
              const overview = document.getElementById('strategy-live-overview').getBoundingClientRect();
              const panel = document.getElementById('panel-strategies');
              return {
                budgetBottom: budget.bottom,
                jumpBottom: jump.bottom,
                overviewTop: overview.top,
                scrollWidth: panel.scrollWidth,
                clientWidth: panel.clientWidth,
              };
            }"""
        )
        # Budget and jump button are visible inside the 844px mobile first screen, with no horizontal overflow
        assert metrics["budgetBottom"] < 844, metrics
        assert metrics["jumpBottom"] < 844, metrics
        assert metrics["scrollWidth"] <= metrics["clientWidth"] + 1, metrics

        snapshots = page.locator(".strategy-snapshots")
        if not snapshots.evaluate("node => node.open"):
            snapshots.locator("summary").click()
        overview_text = page.locator("#strategy-live-overview").inner_text()
        assert "草稿" in overview_text
        assert "已保存" in overview_text
        assert "本轮生效" in overview_text
        assert "80%" in overview_text
        assert "分开判定" in overview_text or "不可突破" in overview_text

        # Open walkthrough and verify separate gates
        page.locator(".strategy-walkthrough summary").click()
        walkthrough_text = page.locator(".strategy-walkthrough-list").inner_text()
        assert "入场估算" in walkthrough_text
        assert "净到账 80% 硬上限" in walkthrough_text
        assert "本次预算边界" in walkthrough_text

        # Jump-to-budget expands execute group and focuses target_balance input
        page.locator("#strategy-jump-budget").click()
        focused_key = page.evaluate("document.activeElement?.dataset?.paramKey")
        assert focused_key == "target_balance"

        # Rule groups exist for all 4 categories
        group_labels = page.locator(".strategy-step-group > summary > span:first-child").all_inner_texts()
        assert group_labels == ["筛选", "价格", "风控", "执行"]
    finally:
        ctx.close()
        assert errors == []


def test_ticket_14_preview_ui_recalculates_budget_and_separates_change_lists(browser, monkeypatch):
    evaluated_at = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    rows = [
        [(evaluated_at - timedelta(days=day)).strftime("%b %d %Y %H: +0"), 15.0 + (0.1 if day % 2 else -0.1), "20"]
        for day in range(29, 0, -1)
    ] + [
        [(evaluated_at - timedelta(hours=hour)).strftime("%b %d %Y %H: +0"), 15.0, "10"]
        for hour in range(12, 0, -1)
    ]
    strategy = se.get_strategy("system.buy.default")
    for step in strategy["steps"]:
        if step["module_id"] == "guard.target_balance":
            step["params"] = {"target_balance": 100.0}
        elif step["module_id"] == "guard.max_discount":
            step["params"] = {"max_discount": 0.90}
        elif step["module_id"] == "buy.basic_candidate_filter":
            step["params"] = {"steam_min_volume_24h": 50}
    cfg = copy.deepcopy(DEFAULTS)
    cfg["pipeline"]["target_balance"] = 100.0
    cfg["pipeline"]["max_discount"] = 0.90
    cfg["iflow"]["steam_min_volume_24h"] = 50
    cfg = se.apply_strategy_to_config(cfg, "buy", strategy_override=strategy)
    snap, modules = decision_records.snapshot_strategy(cfg, "buy")
    inputs = {
        "item": {"name": "Preview Budget Skin", "market_hash_name": "Preview Budget Skin", "goods_id": 888, "min_price": 10.0, "daily_volume": 200, "ratio": 0.76},
        "candidate": {"rank": 1, "source_total": 50, "name_cn": "预演预算饰品", "has_buff_link": True},
        "market": {
            "steam": {"available": True, "smart_price": 15.0, "sell_orders": [{"price": 15.0, "quantity": 5}], "currency": "CNY"},
            "buff": {"available": True, "lowest_price": 10.0, "count_at_lowest": 20, "orders": [{"price": 10.0, "quantity": 20}]},
            "history": {"available": True, "currency": "CNY", "rows": rows},
        },
        "account": {"target_balance": 100.0, "accumulated_spend": 0.0, "held_same_name": 0},
        "valuation": {"usd_to_cny": 7.2},
        "policy": {"price_tolerance": 0.5, "huge_profit_offset": 0.05, "max_final_cost_ratio": MAX_FINAL_COST_RATIO},
    }
    original_eval = decision_buy.evaluate(copy.deepcopy(inputs), copy.deepcopy(snap), evaluated_at, modules=modules)
    assert original_eval["status"] == "pass"
    record = {
        "id": "rec-ui-budget",
        "kind": "buy",
        "item": inputs["item"],
        "schema_version": decision_records.SCHEMA_VERSION,
        "rules_version": __import__("app.decision_versions", fromlist=["rules_version"]).rules_version("buy"),
        "strategy": snap,
        "modules": modules,
        "inputs": inputs,
        "evaluated_at": evaluated_at.timestamp(),
        "result": original_eval,
    }
    monkeypatch.setattr(decision_preview, "get_record", lambda rid: copy.deepcopy(record))

    def handle(method, path, body):
        if path == "/api/strategies" and method == "GET":
            return {"ok": True, "strategies": [], "modules": [], "active": {"buy": "", "sell": ""}, "limits": {"buy": 22, "sell": 14}}
        if path == "/api/strategy-decisions" and method == "GET":
            return {
                "ok": True,
                "items": [{"id": record["id"], "kind": "buy", "item": record["item"], "evaluated_at": record["evaluated_at"], "strategy": {"id": snap["id"], "name": snap["name"]}, "result": {"status": original_eval["status"]}}],
                "total": 1, "page": 1, "page_size": 20, "retention": {"days": 7, "max_records": 10000},
            }
        if path == f"/api/strategy-decisions/{record['id']}" and method == "GET":
            return {"ok": True, "record": copy.deepcopy(record), "versions": [], "refresh": None}
        if path == "/api/strategies/simulate" and method == "POST":
            return decision_preview.compare(body or {})
        return None

    ctx, page, errors = _open_strategy_page(browser, handle)
    try:
        page.locator('[data-strategy-view="preview"]').click()
        page.locator(f'.decision-record[data-record-id="{record["id"]}"]').click()
        page.locator("#decision-detail").wait_for(state="visible")

        # Non-simulatable compat parameter is explicitly marked and disabled
        assert page.locator('[data-non-simulatable-key="ma_deviation_ceil"] input').is_disabled()
        assert "不可模拟" in page.locator('[data-non-simulatable-key="ma_deviation_ceil"]').inner_text()

        # Change temporary budget from 100 to 5 -> preview becomes wait with 0 buyable qty
        budget_field = page.locator('input[data-preview-param-key="target_balance"]')
        assert budget_field.input_value() == "100"
        budget_field.fill("5")
        page.locator("#decision-simulate").click()
        page.locator('[data-section="outcome-changes"]').wait_for(state="visible")

        param_section = page.locator('[data-section="param-changes"]').inner_text()
        outcome_section = page.locator('[data-section="outcome-changes"]').inner_text()
        assert "参数已变化" in param_section
        assert "原参数 100" in param_section and "临时参数 5" in param_section
        assert "结论已变化" in outcome_section
        assert "通过" in outcome_section and "等待" in outcome_section
        assert "预算 ¥5" in outcome_section and "可买 0 件" in outcome_section
    finally:
        ctx.close()
        assert errors == []
