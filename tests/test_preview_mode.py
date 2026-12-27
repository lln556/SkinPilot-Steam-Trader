"""Preview startup must have no dependency on the live backend, even on restart."""
import os
from pathlib import Path
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]


def isolated(program, mode="preview", *, extra_env=None):
    result = subprocess.run(
        [sys.executable, "-IB", "-c", """
import sys, os
sys.path.insert(0, os.getcwd())
def tripwire(event, args):
    if event in ("socket.connect", "socket.getaddrinfo", "sqlite3.connect", "subprocess.Popen"):
        raise AssertionError(event)
    if event == 'open' and args[2] & (os.O_CREAT | os.O_RDWR | os.O_WRONLY | os.O_TRUNC):
        raise AssertionError("unexpected filesystem write")
sys.addaudithook(tripwire)
""" + program],
        cwd=ROOT, timeout=15, capture_output=True, text=True,
        env={**os.environ, "AETHERSWAP_OPERATION_MODE": mode, **(extra_env or {})},
    )
    assert result.returncode == 0, result.stderr


def test_preview_blocks_business_even_after_environment_changes():
    isolated("""
from app.operation_mode import require_business, PreviewBlocked, is_preview
assert is_preview()
os.environ["AETHERSWAP_OPERATION_MODE"] = "business"
try:
    require_business()
except PreviewBlocked:
    pass
else:
    raise AssertionError("preview was unlocked")
""")


@pytest.mark.parametrize("bad", ["", "preveiw", "on", "0"])
def test_invalid_operation_mode_fails_before_db_import(bad):
    isolated("""
try:
    import app.api
except RuntimeError as error:
    assert "AETHERSWAP_OPERATION_MODE" in str(error)
else:
    raise AssertionError("invalid mode should fail closed")
assert "app.database" not in sys.modules
""", bad)


def test_preview_is_an_independent_read_only_app():
    isolated("""
from fastapi.testclient import TestClient
from app.api import app
for _ in range(2):
    with TestClient(app) as client:
        root = client.get("/")
        assert root.status_code == 200 and "离线预览" in root.text
        assert "connect-src 'none'" in root.headers["content-security-policy"]
        assert "no-store" in root.headers["cache-control"]
        for path in ("/api/runtime", "/api/status"):
            data = client.get(path).json()
            assert data["operation_mode"] == "preview" and data["read_only"] is True
        assert client.get("/api/tasks").json()["active"] == 0
        for path in ("/api/inventory", "/api/config", "/api/trading", "/api/log",
                     "/api/auth/buff/session", "/api/accounts", "/api/tasks/x", "/openapi.json",
                     "/config/credentials.json", "/js/main.js"):
            assert client.get(path).status_code >= 400
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            for path in ("/api/pipeline/start", "/api/pipeline/stop", "/api/gift", "/api/config",
                         "/api/system/shutdown", "/api/trading/policy", "/api/runtime", "/"):
                result = client.request(method, path)
                assert result.status_code == 403 and result.json()["code"] == "PREVIEW_READ_ONLY"
for module in ("app.database", "app.routes", "app.services.workers", "app.state",
               "app.config_loader", "app.services.task_queue", "app.pipeline", "buff.buyer"):
    assert module not in sys.modules, module
""", extra_env={"AETHERSWAP_DATABASE_URL": "invalid://must-not-be-opened"})


def test_preview_main_skips_disclaimer_and_forces_local_binding():
    isolated("""
from app import main
main._ensure_disclaimer = lambda: sys.exit(14)
captured = []
main.uvicorn.run = lambda *args, **kw: captured.append(kw)
main.main()
assert len(captured) == 1 and captured[0]["host"] == "127.0.0.1"
""", extra_env={"AETHERSWAP_MODE": "server", "AETHERSWAP_HOST": "0.0.0.0"})


def test_preview_factory_stays_disconnected_on_fresh_process_without_env():
    isolated("""
for key in ("AETHERSWAP_OPERATION_MODE", "AETHERSWAP_MODE", "AETHERSWAP_RUNTIME"):
    os.environ.pop(key, None)
from app.preview import create_preview_app
from fastapi.testclient import TestClient
site = create_preview_app()
from app.operation_mode import is_preview
assert is_preview()
with TestClient(site) as client:
    assert client.get("/api/tasks").json()["active"] == 0
    for header in ("forwarded", "x-forwarded-for", "x-real-ip"):
        assert client.get("/", headers={header: "198.51.100.1"}).status_code == 403
assert "app.database" not in sys.modules and "app.routes" not in sys.modules
""")


@pytest.mark.parametrize("explicit", [False, True])
def test_never_mix_preview_factory_with_a_business_process(explicit):
    isolated(("" if explicit else 'os.environ.pop("AETHERSWAP_OPERATION_MODE")\n') + """
before = os.environ.get("AETHERSWAP_OPERATION_MODE")
from app.preview import create_preview_app
from app.operation_mode import is_preview
assert not is_preview()
try:
    create_preview_app()
except RuntimeError:
    pass
else:
    raise AssertionError("a business process cannot host the offline preview")
assert not is_preview()
assert os.environ.get("AETHERSWAP_OPERATION_MODE") == before
""", "business")


def test_preview_cannot_attach_routes_workers_or_migrations():
    isolated("""
from app import api
from app.bootstrap import bootstrap_business_data
from app.operation_mode import PreviewBlocked
from importlib import import_module
for action in (bootstrap_business_data, api._start_background_workers, api._stop_background_workers,
               lambda: import_module('app.routes'), lambda: import_module('app.services.workers')):
    try:
        action()
    except PreviewBlocked:
        continue
    raise AssertionError("business entry point was not blocked")
assert not api._bg_started
assert "app.database" not in sys.modules
""")


def test_preview_blocks_journal_lock_and_steam_send_before_side_effects():
    isolated("""
from app.operation_mode import PreviewBlocked
from app.services.buff_checkout_guard import begin_checkout, get_unresolved_checkout, update_checkout
from app.steam_confirm import SteamConfirmer
from app.receive_flow import accept_steam_trade_offer
for action in (lambda: begin_checkout("single", 1), get_unresolved_checkout,
               lambda: update_checkout(stage="changed"),
               lambda: accept_steam_trade_offer("42", {}),
               lambda: SteamConfirmer("sample", "device", "demo", {}).accept_all([{}])):
    try:
        action()
    except PreviewBlocked:
        continue
    raise AssertionError("preview should fail before accessing any credentials or journals")
""")


@pytest.mark.parametrize("key", ["AETHERSWAP_MODE", "AETHERSWAP_RUNTIME"])
def test_misspelled_legacy_preview_alias_cannot_fall_back_to_business(key):
    isolated(f"""
os.environ.pop("AETHERSWAP_OPERATION_MODE")
try:
    from app.operation_mode import is_preview
except RuntimeError as error:
    assert "{key}" in str(error)
else:
    raise AssertionError("misspelled preview alias fell through to the business mode")
""", extra_env={key: "preveiw"})
