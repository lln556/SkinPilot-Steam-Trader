"""Offline checkout notices: run the real dashboard with only synthetic status data."""
import json
import subprocess
from pathlib import Path

import pytest


DASHBOARD = Path(__file__).resolve().parents[1] / "web/js/dashboard.js"
RENDER = r"""
const fs = require("node:fs"), vm = require("node:vm");
const status = JSON.parse(fs.readFileSync(0, "utf8"));
const nodes = {};
for (const id of ["task-stage", "task-hint", "task-blocker-text", "task-remedy", "btn-start", "btn-new-round"]) {
  nodes[id] = {classList: {toggle() {}}, querySelector() { return null; }};
}
const dashboard = vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8") + "\nDashboard", {
  el: id => nodes[id], window: {}, settingsRevision: "rev", savedPolicy: {target_balance: 10}, savedForm: {},
  formatTimeHHMM: date => date.toISOString().slice(11, 16),
});
dashboard.renderStatus(status);
dashboard.renderRun(status);
console.log(JSON.stringify({
  title: nodes["task-stage"].textContent, hint: nodes["task-hint"].textContent,
  reason: nodes["task-blocker-text"].textContent, remedy: nodes["task-remedy"].textContent,
  target: dashboard.actionTarget, startDisabled: nodes["btn-start"].disabled,
  roundHidden: nodes["btn-new-round"].hidden, roundDisabled: nodes["btn-new-round"].disabled,
}));
"""


def render(*, code="CHARGE_UNVERIFIED", auto=True, stage="order_created_pending",
           next_check=0, tail="123456", **status):
    data = {
        "status": "error", "account_id": "demo", "error": "private fixture",
        "buy_run": {"account_id": "demo", "run_id": "run", "history_revision": "rev",
                    "budget_minor": 1000, "spent_minor": 100, "remaining_minor": 900, "count": 1},
        "checkout": {"review_code": code, "stage": stage, "auto_check": auto, "next_check_at": next_check,
                     "price": "23.45", "order_tail": tail, "order_id": "private fixture",
                     "reason": "private fixture", "error": "private fixture"},
        **status,
    }
    result = subprocess.run(["node", "-e", RENDER, str(DASHBOARD)], input=json.dumps(data),
                            text=True, capture_output=True, check=True)
    view = json.loads(result.stdout)
    assert view["startDisabled"] and view["roundHidden"] and view["roundDisabled"]
    assert (view["remedy"], view["target"]) in {("查看日志", "debug"), ("检查连接", "buff")}
    for forbidden in ("private fixture", "23.45", "¥", "扫码", "确认付款", "重试", "未付", "待付", "已付"):
        assert forbidden not in result.stdout
    return view


def test_empty_history_total_is_not_a_payment_verdict():
    view = render()
    assert "核对原订单" in view["title"] and "123456" in view["title"]
    assert "含费总价为空" in view["hint"] and "无法核实实扣金额" in view["hint"]
    assert "自动复查原订单" in view["hint"] and "不会重复下单" in view["hint"]


@pytest.mark.parametrize("auto,notice", [(False, "复查已停止"), (None, "复查状态未知"), ("false", "复查状态未知")])
def test_inactive_review_does_not_promise_an_automatic_check(auto, notice):
    view = render(status="stopped", auto=auto)
    assert "交易已保护" in view["title"]
    assert "含费总价" in view["hint"] and notice in view["hint"]
    assert "自动复查" not in view["hint"] and "不会重复下单" in view["hint"]


@pytest.mark.parametrize("flag", ["buff_auth_expired", "buff_verification_required", "buff_no_cookie"])
def test_buff_access_block_takes_priority(flag):
    view = render(**{flag: True}, buff_verification_reason="private fixture")
    assert view["target"] == "buff" and "验证" in view["hint"]
    assert "含费总价" not in view["hint"] and "自动复查" not in view["hint"]


def test_blocked_requests_cannot_be_announced_as_automatic_checks():
    view = render(step="BUFF_REQUEST_BLOCKED")
    assert "请求已暂停" in view["hint"] and "自动复查" not in view["hint"]


def test_only_a_short_order_reference_can_be_shown():
    view = render(tail="private fixture")
    assert "尾号" not in view["title"]


def test_cooldown_keeps_earliest_check_time_without_claiming_an_active_check():
    view = render(step="BUFF_RATE_LIMITED", next_check=4102444800)
    assert "下次核对不早于 00:00" in view["reason"]
    assert "等待" in view["title"] and "正在" not in view["hint"]


def test_rate_limit_without_a_deadline_does_not_promise_a_check():
    view = render(step="BUFF_RATE_LIMITED")
    assert "冷却" in view["title"] and "自动复查" not in view["hint"]


def test_unknown_write_keeps_cooldown_but_not_a_scheduled_check():
    view = render(step="BUFF_COOLING_DOWN", stage="write_result_unknown", auto=False, next_check=4102444800)
    assert "写入结果尚未核实" in view["hint"]
    assert "冷却" in view["reason"] and "00:00" in view["reason"] and "下次" not in view["reason"]


@pytest.mark.parametrize("change", [
    {"stage": "write_result_unknown", "auto": False}, {"stage": "intent_prepared", "auto": False},
    {"stage": "shipping_reminder_unknown", "auto": False}, {"stage": "write_result_unknown"},
    {"step": "BUFF_WRITE_RESULT_UNKNOWN"}, {"step": "BUFF_POST_COMMIT_WRITE_UNKNOWN"},
])
def test_unknown_write_overrides_stale_review(change):
    view = render(**change)
    assert "写入结果尚未核实" in view["hint"] and "禁止重复下单" in view["hint"]
    assert "含费总价" not in view["hint"] and "自动复查" not in view["hint"]


@pytest.mark.parametrize("code,notice", [
    ("SELL_LINK_UNVERIFIED", "未提供可核验的卖单号"),
    ("PAY_CHANNEL_UNVERIFIED", "未提供可核验的支付渠道"),
    ("PAY_CHANNEL_CONFLICT", "支付渠道与原请求不符"),
    ("private fixture", "后台核实自动扣款"),
])
def test_other_review_codes_keep_their_own_safe_messages(code, notice):
    conflict = code == "PAY_CHANNEL_CONFLICT"
    view = render(code=code, stage="identity_conflict" if conflict else "order_created_pending", auto=not conflict)
    assert notice in view["hint"] and "含费总价" not in view["hint"]
