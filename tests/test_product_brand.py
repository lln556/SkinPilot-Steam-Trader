"""Offline checks for product labels; never start the application."""
from pathlib import Path
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
BRAND = "SkinPilot · 饰航"


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


class ProductBrandTests(unittest.TestCase):
    def test_workspace(self):
        html = read("web/index.html")
        self.assertEqual(html.count(f"<title>{BRAND}</title>"), 1)
        self.assertIn('class="brand-name">SkinPilot', html)
        self.assertNotRegex(html, r"AetherSwap|sidebar-credit|制作者：|github\.com/")
        dashboard = read("web/js/dashboard.js")
        self.assertRegex(dashboard, r"document\.title\s*=.*SkinPilot · 饰航")

    def test_error_export_uses_product_name_not_upstream(self):
        script = read("web/js/utils.js")
        self.assertIn("skinpilot-error", script)
        self.assertNotIn("aetherswap-error", script)
        self.assertNotIn("tradeloop-error", script)

    def test_desktop_and_api_titles(self):
        self.assertIn(f'webview.create_window("{BRAND}"', read("app/main.py"))
        self.assertIn(f'title="{BRAND}"', read("app/api.py"))

    def test_preview_injection_is_independent_of_the_workspace_title(self):
        from app import preview

        original_read = preview._read

        def renamed(path):
            text = original_read(path)
            if path == "index.html":
                return text.replace(f"<title>{BRAND}</title>", "<title>测试工作台</title>")
            return text

        with patch.object(preview, "_read", renamed):
            document, policy = preview.preview_document.__wrapped__()
        self.assertIn(f"<title>离线预览 · {BRAND}</title>", document)
        first_script = document.index("<script>")
        self.assertLess(document.index(policy), first_script)
        self.assertIn("connect-src 'none'", policy)
        self.assertTrue(document.startswith("<script>" + original_read("offline/preview.js"), first_script))

    def test_guides_and_attribution(self):
        readme = read("README.md")
        self.assertTrue(readme.startswith(f"# {BRAND}\n"))
        self.assertIn("(docs/NOTICE.md)", readme)
        self.assertIn("AetherSwap", read("docs/NOTICE.md"))
        self.assertNotRegex(readme, r"github\.com/(?!OWNER/SkinPilot-Steam-Trader\.git)|加好友|99% 无人工干预")
        for name in ("buff-extension", "strategy-guide", "strategy-preview", "trading-lifecycle"):
            with self.subTest(name=name):
                self.assertIn(BRAND, read(f"docs/{name}.md").splitlines()[0])

    def test_compatibility_identifiers(self):
        session = read("web/js/buff-session.js")
        for marker in ("aetherswap-buff-page", "aetherswap-buff-extension", "X-AetherSwap-Intent"):
            self.assertIn(marker, session)
        self.assertIn("aetherswap_onboard_skip", read("web/js/settings.js"))
        for path in ("app/api.py", "app/console.py", "app/readonly.py"):
            self.assertIn('Basic realm="AetherSwap"', read(path))


if __name__ == "__main__":
    unittest.main()
