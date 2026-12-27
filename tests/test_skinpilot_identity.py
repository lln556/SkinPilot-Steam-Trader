"""Public identity and upgrade compatibility. No live application or network."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BRAND = "SkinPilot · 饰航"
REPO = "SkinPilot-Steam-Trader"


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def test_workspace_identity():
    html = read("web/index.html")
    assert f"<title>{BRAND}</title>" in html
    assert 'class="brand-name">SkinPilot' in html
    assert '<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,' in html
    assert "制作者：" not in html
    assert "AetherSwap" not in html and "TradeLoop" not in html
    assert f'title="{BRAND}"' in read("app/api.py")
    assert f'webview.create_window("{BRAND}"' in read("app/main.py")


def test_public_clone_examples_and_notice():
    readme = read("README.md")
    assert readme.startswith(f"# {BRAND}\n")
    command = f"git clone https://github.com/OWNER/{REPO}.git\ncd {REPO}"
    assert readme.count(command) == 2
    assert "(docs/NOTICE.md)" in readme
    assert "VexedWilosn/AetherSwap" in read("docs/NOTICE.md")


def test_extension_rebrand_preserves_protocol():
    manifest = json.loads(read("extensions/buff-session/manifest.json"))
    assert manifest["name"] == manifest["action"]["default_title"] == f"{BRAND}｜BUFF 会话导入"
    for name in ("web/js/buff-session.js", "extensions/buff-session/content-script.js"):
        text = read(name)
        for key in ("aetherswap-buff-page", "aetherswap-buff-extension", "X-AetherSwap-Intent"):
            assert key in text
    assert 'Basic realm="AetherSwap"' in read("app/api.py")
