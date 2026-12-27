"""A deployment check must not attach the business app, even accidentally."""
import pytest

from test_preview_mode import isolated


# The integration check uses real PG; here reject any dependency on a running DB,
# credentials or the business modules before a route can be registered.
STUB = """
import types
reader = types.ModuleType("app.readonly_ledger")
values = dict(purchases=4, archived=1, pending_receipt=2, cost_minor=855,
              settlements=1, proceeds_minor=201, run_count=0, gift_intents=0)
calls = []
def read_summary():
    calls.append(True)
    return dict(values)
reader.read_summary = read_summary
sys.modules[reader.__name__] = reader
"""


def test_readonly_serves_only_local_aggregate_and_uses_new_snapshot_on_each_read():
    isolated(STUB + """
from app import api
from fastapi.testclient import TestClient
from app.operation_mode import is_readonly
assert is_readonly() and not calls
for _ in range(2):
    with TestClient(api.app, base_url="http://127.0.0.1:28472", client=("127.0.0.1", 8654)) as c:
        assert calls
        before = len(calls)
        for path in ("/api/pipeline/start", "/api/accounts", "/api/config", "/api/log",
                     "/api/inventory", "/api/trading", "/api/gift", "/openapi.json", "/docs",
                     "/api/auth/buff/session", "/api/tasks/x", "/js/main.js"):
            assert c.get(path).status_code == 404
        for method in ("POST", "HEAD", "OPTIONS", "PATCH", "PUT", "DELETE", "TRACE"):
            for path in ("/", "/api/status", "/api/pipeline/start", "/api/system/shutdown"):
                assert c.request(method, path).status_code == 403
        for header in ("forwarded", "x-forwarded-for", "x-real-ip", "x-forwarded-host"):
            assert c.get("/api/status", headers={header: "127.0.0.1"}).status_code == 403
        for headers in ({"Host":"not-local.example"}, {"Sec-Fetch-Site":"cross-site"},
                        {"Host":"127.0.0.1.evil.com"}, {"Origin":"https://not-local.example"}):
            assert c.get("/", headers=headers).status_code == 403
        assert c.get("/api/tasks").json() == {"active":0,"tasks":[]}
        assert len(calls) == before
        page = c.get("/")
        assert page.status_code == 200 and "只读" in page.text and "8.55" in page.text
        assert "no-store" in page.headers["cache-control"]
        assert "default-src 'none'" in page.headers["content-security-policy"]
        assert "<script" not in page.text and "https://" not in page.text
        st = c.get("/api/status").json()
        assert st["ledger"] == values and st["operation_mode"] == "readonly"
        assert st["read_only"] and not st["pipeline_active"] and st["tasks_active"] == 0
        assert "ledger" not in c.get("/api/runtime").json()
        values["cost_minor"] += 1
        assert c.get("/api/status").json()["ledger"]["cost_minor"] == 856
        values["cost_minor"] -= 1
        values["extra"] = "RAW-SENSITIVE"
        for path in ("/api/status", "/", "/api/runtime"):
            r = c.get(path)
            assert r.status_code == 503 and "RAW-SENSITIVE" not in r.text
        values.pop("extra")
        values["archived"] = True
        assert c.get("/").status_code == 503
        values["archived"] = 1
with TestClient(api.app, base_url="http://127.0.0.1", client=("10.0.0.1", 8012)) as c:
    before = len(calls)
    assert c.get("/api/status").status_code == 403 and len(calls) == before
for m in ("app.database", "app.bootstrap", "app.routes", "app.services.workers", "app.state",
          "app.config_loader", "app.services.task_queue", "app.pipeline", "buff.buyer", "app.preview"):
    assert m not in sys.modules, m
""", "readonly")


def test_readonly_startup_and_recheck_fail_closed_on_role_or_database_error():
    isolated(STUB + """
from app.readonly import create_readonly_app
from fastapi.testclient import TestClient
def broken():
    raise ValueError("RAW-SENSITIVE")
reader.read_summary = broken
site = create_readonly_app()
try:
    with TestClient(site, base_url="http://127.0.0.1", client=("127.0.0.1", 81)):
        raise AssertionError("started despite bad database")
except RuntimeError as e:
    assert "RAW-SENSITIVE" not in str(e) and e.__suppress_context__
reader.read_summary = read_summary
with TestClient(site, base_url="http://127.0.0.1", client=("127.0.0.1", 81)) as c:
    assert c.get("/api/status").status_code == 200
    reader.read_summary = broken
    r = c.get("/api/status")
    assert r.status_code == 503 and "RAW-SENSITIVE" not in r.text and "ledger" not in r.json()
""", "readonly")


def test_readonly_never_unlocks_or_starts_business_and_runs_without_a_browser():
    isolated(STUB + """
from app import main, api
from app.bootstrap import bootstrap_business_data
from app.operation_mode import is_readonly, require_business, PreviewBlocked
from importlib import import_module
os.environ["AETHERSWAP_OPERATION_MODE"] = "business"
assert is_readonly()
for action in (require_business, bootstrap_business_data, api._start_background_workers,
               api._stop_background_workers, lambda: import_module("app.routes"),
               lambda: import_module("app.services.workers")):
    try:
        action()
    except PreviewBlocked:
        continue
    raise AssertionError("business entrypoint allowed")
assert not api._bg_started and "app.database" not in sys.modules
main._ensure_disclaimer = lambda: sys.exit(13)
captured = []
main.uvicorn.run = lambda *a, **kw: captured.append(kw)
main.main()
assert len(captured)==1 and captured[0]["host"]=="127.0.0.1" and captured[0]["proxy_headers"] is False
""", "readonly", extra_env={"AETHERSWAP_HOST": "0.0.0.0"})


@pytest.mark.parametrize("mode", ["business", "preview", "unset"])
def test_readonly_entrypoint_cannot_downgrade_on_restart(mode):
    isolated("""
if os.environ.get("AETHERSWAP_OPERATION_MODE") == "unset":
    os.environ.pop("AETHERSWAP_OPERATION_MODE")
try:
    from app.readonly import create_readonly_app
    create_readonly_app()
except RuntimeError:
    pass
else:
    raise AssertionError("dedicated entrypoint did not fail closed")
assert "app.database" not in sys.modules
""", mode)


@pytest.mark.parametrize("mode,extra", [
    ("business", {"AETHERSWAP_READONLY_DB": "drill"}),
    ("unset", {"AETHERSWAP_READONLY_USER": "viewer"}),
    ("readonly", {"AETHERSWAP_RUNTIME": "preview"}),
    ("readonly", {"AETHERSWAP_DATABASE_URL": "secret"}),
    ("readonly", {"DATABASE_URL": "secret"}),
])
def test_ambiguous_startup_never_reaches_db_or_workers(mode, extra):
    isolated("""
if os.environ.get("AETHERSWAP_OPERATION_MODE") == "unset":
    os.environ.pop("AETHERSWAP_OPERATION_MODE")
try:
    from app import api
except RuntimeError as exc:
    assert "secret" not in str(exc)
else:
    raise AssertionError("ambiguous mode accepted")
assert "app.database" not in sys.modules and "app.services.workers" not in sys.modules
""", mode, extra_env=extra)


def test_readonly_requires_configured_credentials_even_for_local_html_and_health():
    isolated(STUB + """
import base64
from app.readonly import create_readonly_app
from fastapi.testclient import TestClient
site = create_readonly_app()
with TestClient(site, base_url="http://127.0.0.1", client=("127.0.0.1", 81)) as c:
    def auth(value):
        return {"Authorization": "Basic " + base64.b64encode(value.encode()).decode()}
    for path in ("/", "/api/status", "/api/runtime", "/api/tasks"):
        before = len(calls)
        for header in ({}, auth("operator:bad"), auth("不可用:pass"), auth("operator:未知")):
            response = c.get(path, headers=header)
            assert response.status_code == 401 and "ledger" not in response.text
        assert len(calls) == before
        assert c.get(path, headers=auth("operator:fixture")).status_code == 200
""", "readonly", extra_env={"AETHERSWAP_AUTH_USER": "operator", "AETHERSWAP_AUTH_PASS": "fixture"})
