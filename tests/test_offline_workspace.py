"""Exercise the distributable itself, with no backend, credentials or network."""
from pathlib import Path
import subprocess
import sys

import pytest

from app.preview import preview_document

pw = pytest.importorskip("playwright.sync_api")
expect = pw.expect


@pytest.fixture(scope="module")
def exported(tmp_path_factory):
    path = tmp_path_factory.mktemp("offline") / "preview.html"
    result = subprocess.run(
        [sys.executable, "-B", "-m", "app.preview"],
        cwd=Path(__file__).resolve().parents[1], check=True, capture_output=True,
        timeout=10, env={"AETHERSWAP_DATABASE_URL": "invalid://must-not-connect"},
    )
    assert result.stdout == preview_document()[0].encode()
    path.write_bytes(result.stdout)
    return path.as_uri()


@pytest.fixture(scope="module")
def chromium():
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


@pytest.mark.parametrize("width,theme", [(320, "dark"), (390, "light"), (1440, "light")])
def test_standalone_is_interactive_but_never_goes_online(exported, chromium, width, theme):
    context = chromium.new_context(
        viewport={"width": width, "height": 812}, color_scheme=theme, locale="zh-CN",
        is_mobile=width < 700, has_touch=width < 700, offline=True, service_workers="block",
    )
    errors = []
    context.on("request", lambda req: errors.append(req.url) if req.url != exported else None)
    page = context.new_page()
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    page.on("filechooser", lambda _: errors.append("file chooser opened"))
    page.set_default_timeout(3000)
    try:
        page.goto(exported)
        expect(page.locator("#preview-bar")).to_contain_text("仅示例")
        expect(page.locator("#task-stage")).to_have_text("检查价格稳定性")
        expect(page.locator("html")).to_have_attribute("data-theme", theme)
        page.locator("#btn-mobile-theme" if width < 700 else "#btn-theme").click()
        expect(page.locator("html")).not_to_have_attribute("data-theme", theme)
        page.locator("#btn-stop").click()
        expect(page.locator("#task-stage")).to_have_text("任务已停止")
        page.locator("#btn-start").click()
        expect(page.locator("#task-stage")).to_have_text("检查价格稳定性")
        page.select_option("#preview-scene", "preflight")
        expect(page.locator("#payment-notice")).to_contain_text("未能确认")
        expect(page.locator("#btn-stop")).to_be_enabled()
        page.select_option("#preview-scene", "checkout")
        expect(page.locator("#payment-notice")).not_to_be_visible()
        expect(page.locator("#task-stage")).to_contain_text("原订单")
        expect(page.locator("#btn-start")).to_be_disabled()
        page.select_option("#preview-scene", "legacy")
        expect(page.locator("#task-stage")).to_contain_text("已停买")
        expect(page.locator("#run-remaining")).to_contain_text("旧轮剩余额度未知")
        page.locator("#btn-new-round").click()
        expect(page.get_by_role("dialog")).to_contain_text("这不是续跑")
        page.keyboard.press("Escape")
        expect(page.locator("#btn-start")).to_be_disabled()
        page.select_option("#preview-scene", "scan")
        expect(page.locator("#task-stage")).to_have_text("检查价格稳定性")
        for tab in ("purchase-history", "purchases", "strategies", "settings", "auto"):
            page.locator(f".nav-menu [data-tab={tab}]").click()
            expect(page.locator("#panel-" + tab)).to_be_visible()
            assert page.evaluate("""() => [document.documentElement, document.querySelector('#preview-bar'),
                document.querySelector('.panel.active')].every(e => e.scrollWidth <= e.clientWidth + 1)"""), tab
            if tab == "purchase-history":
                page.locator("#trading-body [data-trading-detail]").first.click()
                expect(page.locator("#trading-detail")).to_be_visible()
                page.keyboard.press("Escape")
                page.locator("#context-tabs [data-tab=sales]").click()
                expect(page.locator("#trading-sales-body")).to_contain_text("北京时间")
            if tab == "settings":
                expect(page.locator("#cfg-steam-shared-secret")).to_be_disabled()
                page.locator("#btn-quit").click()
                expect(page.locator("#toast-host")).to_contain_text("离线预览")
        assert page.evaluate("""async () => {
            for (const url of ['/api/config', '/api/pipeline/start', 'https://outside.invalid/']) {
              const r = await fetch(url, {method:'POST'});
              if (r.status !== 403 || (await r.json()).code !== 'PREVIEW_READ_ONLY') return false;
            }
            return (await fetch('https://outside.invalid/api/status')).status === 403;
        }""")
        assert len(context.pages) == 1 and page.url == exported
        assert not errors
    finally:
        context.close()
