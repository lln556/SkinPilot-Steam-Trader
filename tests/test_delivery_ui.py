"""Exercise delivery observations with the existing, offline-only workspace harness."""
import pytest
from tests.test_workspace_ui import workspace, browser, expect  # noqa: F401


@pytest.mark.parametrize("mobile", [False, True])
def test_transfer_summary_and_filter_are_read_only_and_clear_on_refresh(workspace, mobile):
    page, _, writes = workspace(mobile=mobile, operation_mode="console", read_only=True,
                                status="stopped", step="RELEASE_PAUSED")
    stamp = int(page.evaluate("Date.now()/1000"))
    data = {"summary": {"today_bought":0,"today_cost_minor":0,"today_sold":0,"active":0,
                        "repricing":0,"pending_confirmation":0,"attention":0},
            "policy":{"enabled":False}, "settlements":[], "settlements_total":0,
            "items":[dict(id=i, name="Challengers", state="pending_receipt", purchased_at=stamp-500,
                          cost_minor=215, listing_count=0) for i in range(1, 4)], "total":3,
            "delivery_observation": {"checked_at":stamp-5, "items":[
                {"id":1,"transferred_at":stamp-400,"settles_at":stamp+600},
                {"id":2,"transferred_at":stamp-300,"settles_at":stamp-60}]}}
    page.route("**/api/trading?*", lambda route:route.fulfill(json=data))
    page.locator(".nav-menu [data-tab=purchase-history]").click()
    summary=page.locator("#delivery-summary")
    expect(summary).to_contain_text("已转入 2 件",timeout=1500)
    expect(summary).to_contain_text("保护期内 1 件")
    expect(summary).to_contain_text("待匹配资产 1 件")
    expect(summary).to_contain_text("北京时间")
    rows=page.locator("#trading-body tr")
    expect(rows.nth(0)).to_contain_text("保护至")
    expect(rows.nth(1)).to_contain_text("待匹配资产")
    expect(rows.nth(2)).not_to_contain_text("已转入")
    assert summary.evaluate("n=>n.scrollWidth <= n.clientWidth + 1")
    if not mobile:
        # A split-screen window should still show the start of the first item.
        for width, height in [(853, 850), (1280, 672), (1707, 850)]:
            page.set_viewport_size({"width": width, "height": height})
            first = rows.first.bounding_box()
            assert first["y"] + min(first["height"], 70) <= height
    page.locator("#delivery-filter").click()
    expect(page.locator("#trading-status")).to_have_value("pending_receipt")
    data.pop("delivery_observation")
    page.evaluate("refreshTrading()")
    expect(summary).to_be_hidden()
    expect(rows.nth(0)).not_to_contain_text("保护至")
    assert not writes
