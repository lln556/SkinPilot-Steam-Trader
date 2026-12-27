"""History-only dashboard, with the workspace's offline Chromium fixture."""
import pytest

from test_workspace_ui import ACCOUNT, RUN, browser, expect, workspace  # noqa: F401


HISTORY = {
    "state": "history_only", "run_id": "", "requires_authorization": True,
    "history_count": 3, "history_archived_count": 1, "history_total_minor": 2050,
    "history_revision": "old-records",
}


def test_legacy_is_stopped_and_history_is_not_a_remaining_budget(workspace):
    page, _, writes = workspace(status="stopped", mobile=True, buy_run=HISTORY)
    expect(page.locator("#btn-start")).to_be_hidden()
    expect(page.locator("#task-stage")).to_contain_text("已停买")
    expect(page.locator("#task-hint")).to_contain_text("不能续跑")
    expect(page.locator("#task-hint")).to_contain_text("当前设置")
    expect(page.locator(".budget-card")).to_contain_text("全部账号")
    expect(page.locator("#budget-title")).to_contain_text("账面")
    expect(page.locator("#run-spent")).to_have_text("¥20.50")
    expect(page.locator("#run-count")).to_contain_text("3 笔")
    expect(page.locator(".budget-card")).to_contain_text("归档 1 笔")
    expect(page.locator("#run-remaining")).to_contain_text("未知")
    expect(page.locator("#run-meter")).to_be_hidden()
    assert "500.00" not in page.locator(".budget-card").inner_text()
    page.get_by_role("button", name="核对历史").click()
    expect(page.locator("#page-title-display")).to_have_text("交易中心")
    assert writes == []


def test_legacy_requires_typing_the_exact_new_budget_separately(workspace):
    page, _, writes = workspace(status="stopped", buy_run=HISTORY)
    page.evaluate("savedPolicy.target_balance = 225.00")
    button = page.get_by_role("button", name="单独授权新一轮")
    button.click()
    dialog = page.get_by_role("dialog")
    for detail in ["¥20.50", "全部账号", "不抵扣", "重复买入", "示例账号 A", ACCOUNT, "稳健买入", "¥225.00"]:
        expect(dialog).to_contain_text(detail)
    field = dialog.get_by_role("textbox")
    expect(field).to_have_value("")
    confirm = dialog.get_by_role("button", name="授权并启动")
    expect(confirm).to_be_disabled()
    field.fill("225.001")
    expect(confirm).to_be_disabled()
    field.fill("500")
    expect(confirm).to_be_disabled()
    field.fill("225.00")
    expect(confirm).to_be_enabled()
    dialog.get_by_role("button", name="取消").click()
    expect(button).to_be_enabled()
    assert not writes

    button.click()
    expect(field).to_have_value("")
    field.fill("225.00")
    confirm.click()
    expect(page.locator("#btn-stop")).to_be_enabled()
    assert writes == [("POST", "/api/pipeline/start", {
        "revision": "rev-17", "account_id": ACCOUNT, "new_round": True, "expected_run_id": "",
        "expected_history_revision": "old-records", "confirmed_budget_minor": 22500,
    })]


@pytest.mark.parametrize("change", [
    "Dashboard.lastStatus.buy_run.history_revision = 'another-order'",
    "Dashboard.lastStatus.account_id = 'other'",
    "settingsRevision = 'another-version'",
    "Dashboard.lastStatus.checkout = {stage: 'payment_pending'}",
])
def test_new_round_dialog_cannot_follow_changed_state_silently(workspace, change):
    page, _, writes = workspace(buy_run=HISTORY)
    page.locator("#btn-new-round").click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_role("textbox").fill("500")
    page.evaluate(change)
    dialog.get_by_role("button", name="授权并启动").click()
    expect(dialog).to_have_count(0)
    expect(page.locator("#toast-host")).to_contain_text("重新授权")
    assert not writes


def test_history_without_amount_or_snapshot_is_not_a_zero_or_a_start(workspace):
    page, _, writes = workspace(buy_run={**HISTORY, "history_total_minor": None, "history_revision": ""})
    expect(page.locator("#run-spent")).to_have_text("金额待核")
    expect(page.locator("#btn-start")).to_be_hidden()
    expect(page.locator("#btn-new-round")).to_be_disabled()
    assert not writes


def test_completed_budget_is_not_available_and_reset_confirms_cents(workspace):
    page, _, writes = workspace(status="stopped", buy_run={**RUN, "completed": True, "history_revision": "done"})
    expect(page.locator("#btn-start")).to_be_hidden()
    expect(page.locator("#budget-title")).to_have_text("上轮已购")
    assert "可用" not in page.locator("#run-remaining").inner_text()
    page.get_by_role("button", name="开启新一轮").click()
    page.get_by_role("button", name="开启并运行").click()
    expect(page.locator("#btn-stop")).to_be_enabled()
    assert writes[0][2]["confirmed_budget_minor"] == 50000
    assert writes[0][2]["expected_history_revision"] == "done"


def test_legacy_status_does_not_claim_a_live_worker_has_stopped(workspace):
    page, _, writes = workspace(status="running", pipeline_active=True, buy_run=HISTORY)
    expect(page.locator("#btn-stop")).to_be_enabled()
    expect(page.locator("#btn-start")).to_be_hidden()
    expect(page.locator("#btn-new-round")).to_be_hidden()
    expect(page.locator("#task-stage")).not_to_contain_text("已停买", timeout=1000)
    expect(page.locator("#run-remaining")).to_contain_text("未知")
    assert not writes


def test_unknown_seller_link_explains_why_the_original_order_is_held(workspace):
    page, _, writes = workspace(status="error", buy_run=RUN, mobile=True, checkout={
        "stage": "order_created_pending", "auto_check": True, "order_tail": "984321",
        "review_code": "SELL_LINK_UNVERIFIED",
    })
    expect(page.locator("#task-hint")).to_contain_text("卖单号")
    expect(page.locator("#task-hint")).to_contain_text("不会重复下单")
    expect(page.locator("#btn-start")).to_be_disabled()
    expect(page.locator("#btn-new-round")).to_be_hidden()
    assert writes == []


def test_channel_conflict_replaces_the_seller_prompt_and_never_restarts(workspace):
    page, _, writes = workspace(status="error", buy_run=RUN, mobile=True, checkout={
        "stage": "identity_conflict", "auto_check": False, "review_code": "PAY_CHANNEL_CONFLICT",
    })
    expect(page.locator("#task-hint")).to_contain_text("支付渠道")
    expect(page.locator("#task-hint")).not_to_contain_text("卖单号")
    expect(page.locator("#btn-start")).to_be_disabled()
    assert not writes


def test_missing_payment_channel_waits_instead_of_claiming_a_conflict(workspace):
    page, _, writes = workspace(status="error", buy_run=RUN, mobile=True, checkout={
        "stage": "order_created_pending", "auto_check": True,
        "review_code": "PAY_CHANNEL_UNVERIFIED",
    })
    expect(page.locator("#task-hint")).to_contain_text("未提供可核验的支付渠道")
    expect(page.locator("#task-hint")).to_contain_text("不会重复下单")
    expect(page.locator("#btn-start")).to_be_disabled()
    expect(page.locator("#btn-new-round")).to_be_hidden()
    assert not writes
