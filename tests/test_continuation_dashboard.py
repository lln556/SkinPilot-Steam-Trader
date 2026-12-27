"""Exercise the real dashboard with synthetic heartbeats and no browser or API."""
import json
from pathlib import Path
import subprocess

import pytest


DASHBOARD = Path(__file__).resolve().parents[1] / "web/js/dashboard.js"
BUY = dict(phase="scanning", reason="none", budget_minor=21000, spent_minor=125, count=1,
           remaining_minor=20875, candidates=50, checked=17, passed=2, next_scan_at=0,
           max_discount=.78, max_final_cost_ratio=.8, retry_interval=900, ttl_ms=12500)
SELL = dict(phase="running", market_at=100, market_ok=True, owned=5, eligible=2, submitted=1,
            confirmed=1, sale_blocked=False, watch=dict(state="filtered", started_at=101,
            candidates=600, checked=500, passed=450, max_discount=.65, retry_interval=99))
STATUS = dict(operation_mode="console", read_only=True, status="stopped", pipeline_active=False,
              managed=SELL, continuation=BUY)
RENDER = r"""
const fs = require("node:fs"), vm = require("node:vm");
const nodes = {}, timer = {};
function el(id) {
  return nodes[id] ??= {
    textContent: "", dataset: {}, classList: {toggle(){}, add(){}, remove(){}},
    querySelector: s => el(id + s), closest: () => ({previousElementSibling: el(id + "-label")}),
    get nextElementSibling() { return el(id + "-label"); },
    replaceChildren(){ this.textContent = ""; }, append(){}
  };
}
const dashboard = vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8") + "\nDashboard", {
  el, window: {}, savedPolicy: {target_balance: 500, strategy_name: "默认设置"},
  settingsRevision: "rev", savedForm: {}, document: {createElement: () => ({})},
  setTimeout(fn, ms) { timer.fn = fn; timer.ms = ms; return 1; },
  clearTimeout() { timer.fn = null; }
});
const views = JSON.parse(fs.readFileSync(0, "utf8")).map(status => {
  if (status === "offline") dashboard.connection(false);
  else if (status === "expire") timer.fn?.();
  else {
    dashboard.renderStatus(status);
    dashboard.renderRun(status);
  }
  return {
    ...Object.fromEntries(Object.entries(nodes).map(([id,n]) => [id,n.textContent])),
    start: dashboard.canStart(), stop: !el("btn-stop").disabled,
    round: !el("btn-new-round").hidden, meterHidden: !!el("run-meter").hidden,
    meter: el("run-meter").value, timeout: timer.ms,
  };
});
console.log(JSON.stringify(views));
"""


def render(*states):
    result = subprocess.run(["node", "-e", RENDER, str(DASHBOARD)], input=json.dumps(states),
                            text=True, capture_output=True, check=True, timeout=10)
    return json.loads(result.stdout)


def test_buy_uses_full_screening_and_bound_remaining_not_sale_watch_or_saved_budget():
    [view] = render(STATUS)
    assert not any(view[k] for k in ("start", "stop", "round", "meterHidden"))
    assert "买入" in view["task-stage"] and "扫描" in view["task-stage"]
    assert "卖出" in view["release-noticespan"] and "运行中" in view["release-noticespan"]
    assert "已提交上架 1 件" in view["task-hint"] and "不代表在售或成交" in view["task-hint"]
    assert view["status-text"] == "只读" and "第2套" in view["run-strategy"]
    assert "900" in view["run-schedule"] and "扫描" in view["run-schedule-label"]
    assert view["run-spent"] == "¥1.25" and view["run-budget"] == "/ ¥210.00"
    assert view["run-count"] == "1 笔" and "剩余 ¥208.75" in view["run-remaining"]
    assert view["meter"] == pytest.approx(12500 / 21000)
    assert [view["scan-" + k] for k in ("candidates", "checked", "passed")] == ["50", "17", "2"]
    assert view["scan-passed-label"] == "通过筛选"
    assert "78%" in view["scan-reasons"] and "80%" in view["scan-reasons"]
    assert "不代表" in view["scan-summary-hint"] and "扣款" in view["scan-summary-hint"]
    for old in ("初筛", "买入关闭", "交易已暂停", "旧轮", "已扣款", "支付成功", "默认设置"):
        assert old not in str(view)


def test_phase_changes_dont_invent_payments_or_revive_a_missing_worker():
    phases = [("checking", "none", "核验"), ("waiting", "no_match", "等待"),
              ("ordering", "none", "下单"), ("reconciling", "pending", "对账"),
              ("blocked", "unknown", "受阻"), ("stopped", "none", "停止"),
              ("completed", "budget", "结束")]
    views = render(*(dict(STATUS, managed=None, continuation=dict(BUY, phase=p, reason=r,
                          next_scan_at=2000000000)) for p, r, _ in phases))
    for (_, _, label), view in zip(phases, views):
        assert label in view["task-stage"] and "卖出" in view["release-noticespan"]
        assert "运行中" not in view["release-noticespan"]
        assert "支付成功" not in str(view) and "已扣款" not in str(view)
        assert view["health-steam"] == "待核实"
    assert "下次扫描" in views[1]["task-hint"] and "2033" in views[1]["task-hint"]
    assert "待" in views[3]["task-hint"] and "结果未知" in views[4]["task-hint"]
    for view in views[-3:]:
        assert "下次扫描" not in str(view) and "扫描中" not in str(view)


def test_sale_block_and_buy_block_are_independent():
    sale, buy = render(
        dict(STATUS, managed=dict(SELL, sale_blocked=True)),
        dict(STATUS, managed=dict(SELL, phase="stopped"),
             continuation=dict(BUY, phase="blocked", reason="risk")))
    assert "上架受阻" in sale["release-noticespan"] and "扫描中" in sale["task-stage"]
    assert "已停止" in buy["release-noticespan"] and "受阻" in buy["task-stage"]
    assert "安全验证" in buy["health-buff"] and "已提交上架" not in buy["task-hint"]


def test_loss_of_authority_clears_all_buy_claims_but_not_fresh_sale_reports():
    fresh, expired, _, offline, stale, legacy = render(
        STATUS, "expire", STATUS, "offline", dict(STATUS, continuation={"phase": "stale"}),
        dict(STATUS, continuation=None, buy_policy={"strategy_name": "旧版初筛"}))
    assert fresh["timeout"] == BUY["ttl_ms"]
    for view in (expired, offline, stale):
        assert "待刷新" in view["task-stage"]
        assert view["meterHidden"] and "¥" not in str(view)
        assert view["scan-passed"] == "—" and not view["scan-reasons"]
        assert "扫描中" not in str(view) and "初筛" not in str(view)
    assert "上架" in stale["task-hint"] and "运行中" in stale["release-noticespan"]
    assert "运行中" not in offline["release-noticespan"] and offline["status-text"] == "连接中断"
    assert legacy["run-strategy"] == "旧版初筛" and legacy["scan-passed"] == "450"


def test_invalid_or_external_payloads_are_not_displayed():
    for view in render(*(dict(STATUS, managed={"phase": "stale"}, continuation={**BUY, **bad})
                         for bad in (dict(phase="private"), dict(reason="private"), dict(spent_minor=True),
                                     dict(remaining_minor=1), dict(checked=51), dict(ttl_ms=999999)))):
        assert "待刷新" in view["task-stage"] and "private" not in str(view)
        assert "运行中" not in str(view) and "¥" not in str(view)
    [business] = render(dict(STATUS, operation_mode="business", account_id="a", read_only=False))
    assert business["run-strategy"] == "默认设置" and business["start"]
    assert "210.00" not in str(business)


def test_network_delay_cannot_extend_a_heartbeat():
    # A status can arrive after its server-side TTL. No network or platform code is run.
    script = r"""
const fs = require("node:fs"), vm = require("node:vm");
const reply = fs.readFileSync(0, "utf8");
let now = 1000;
const read = vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8") + "\nfetchJson", {
  window: {}, document: {addEventListener() {}}, Date: {now: () => now},
  fetch: async () => ({ok: true, text: async () => { now += 13000; return reply; }})
});
read("/api/status").then(data => console.log(JSON.stringify(data)));
"""
    result = subprocess.run(["node", "-e", script, str(DASHBOARD.with_name("utils.js"))],
                            input=json.dumps(STATUS), text=True, capture_output=True, check=True, timeout=10)
    data = json.loads(result.stdout)
    assert data["continuation"] == {"phase": "stale"}
    assert data["managed"] == SELL
