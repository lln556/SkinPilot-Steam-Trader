"""Release-mode checks run with no platform, filesystem writes or database."""
import pytest
from test_preview_mode import isolated

AUTH = {"AETHERSWAP_AUTH_PASS": "local-demo-pass", "AETHERSWAP_AUTH_USER": "operator"}


def console(script, **env):
    isolated(script, "console", extra_env={**AUTH, **env})


def test_console_mode_rejects_business_bootstrap_and_default_database():
    console("""
from app.operation_mode import is_console, is_business, require_business, PreviewBlocked
assert is_console() and not is_business()
from app.bootstrap import bootstrap_business_data
from app.services.task_queue import TaskQueue
from app.database import get_engine, init_db
os.environ["AETHERSWAP_OPERATION_MODE"] = "business"
for run in (require_business, bootstrap_business_data, init_db, lambda: TaskQueue().submit(lambda: 0)):
    try: run()
    except PreviewBlocked: pass
    else: raise AssertionError("business operation started")
try: get_engine()
except RuntimeError: pass
else: raise AssertionError("unverified connection accepted")
assert "app.services.workers" not in sys.modules
""")


@pytest.mark.parametrize("key", ["DATABASE_URL", "AETHERSWAP_DATABASE_URL", "PGHOST", "PGOPTIONS"])
def test_console_refuses_unexpected_db_settings(key):
    console("""
try: import app.operation_mode
except RuntimeError: pass
else: raise AssertionError("accepted a conflicting database setting")
""", **{key: "postgresql://wrong"})


def test_console_requires_authentication_at_startup():
    console("""
from app.console import create_console
try: create_console()
except RuntimeError: pass
else: raise AssertionError("opened console without credentials")
""", AETHERSWAP_AUTH_PASS="")


def test_console_routes_auth_and_write_isolation():
    console("""
from fastapi.testclient import TestClient
from app import console
from app.routes import transactions
from app.services import buy_run
from app import accounts
checks = []
console.check_connection = lambda: checks.append(1)
buy_run.current_run = lambda: {"requires_authorization": True, "history_count": 37, "history_total_minor": 201}
accounts.get_current_account = lambda: {"steam_id":"user1", "display_name":"Test"}
transactions.api_transactions = lambda enrich_current_price: {"market_read":enrich_current_price}
server = console.create_console()
assert "app.api" not in sys.modules and "app.services.workers" not in sys.modules
with TestClient(server, base_url="http://localhost") as c:
    assert checks
    assert c.get("/api/runtime").json()["operation_mode"] == "console"
    for path in ("/", "/api/status", "/api/trading", "/api/tasks", "/api/config", "/js/dashboard.js"):
        assert c.get(path).status_code == 401
        assert c.get(path, auth=("operator","other")).status_code == 401
    c.auth=("operator","local-demo-pass")
    page=c.get("/")
    assert page.status_code==200 and 'id="workspace"' in page.text and 'id="release-notice"' in page.text
    assert 'no-store' in page.headers['cache-control']
    assert c.get("/js/dashboard.js").status_code==200
    assert c.get("/api/tasks").json()=={"active":0,"tasks":[]}
    status=c.get("/api/status").json()
    assert status["read_only"] and status["status"]=="stopped" and not status["pipeline_active"]
    assert status["buy_run"]["history_count"]==37 and "remaining_minor" not in status["buy_run"]
    assert c.get("/api/transactions?enrich_current_price=1").json()=={"market_read":False,"current_account_id":"user1"}
    for path in ("/api/steam_guard", "/api/export_full", "/api/gift/friends", "/api/inventory?refresh=1",
                 "/api/market-prices", "/api/unknown", "/api/pipeline/start", "/api/pending_payment",
                 "/api/auth/buff/session/check","/api/log/export", "/api/auth/buff/session/import"):
        assert c.get(path).status_code in (403,404,423), path
        for verb in ("POST","PUT","PATCH","DELETE","HEAD","OPTIONS"):
            assert c.request(verb,path).status_code in (403,405,423), path
    for path in ("/api/config","/api/transaction","/api/strategies","/api/pipeline/start","/api/trading/policy",
                 "/api/system/shutdown","/api/purchases/reconcile_receipts","/api/gift/send","/api/strategies/simulate/"):
        r=c.post(path,json={})
        assert r.status_code==423 and r.json()['code']=='TRADING_PAUSED',path
    assert c.post("/api/strategies/simulate",headers={"sec-fetch-site":"cross-site"},json={}).status_code==403
    assert c.get("/api/strategy-decisions/1/copy").status_code==404
    for path in ("/docs","/openapi.json","/config/credentials.json","/offline/preview.js"):
        assert c.get(path).status_code==404, path
    def broken(): raise ValueError("PRIVATE")
    console.check_connection=broken
    r=c.get("/api/runtime")
    assert r.status_code==503 and "PRIVATE" not in r.text
""")


def test_console_decisions_use_nonlocking_retention_filter():
    console("""
from app import decision_records as dr
from sqlalchemy.dialects import postgresql
from sqlmodel import select
class Fake:
    def exec(self, query):
        sql=str(query.compile(dialect=postgresql.dialect()))
        assert sql.startswith("SELECT ") and "FOR UPDATE" not in sql
        assert "created_at >" in sql and "LIMIT" in sql
        return self
    def first(self): return "row"
fake=Fake()
dr._cleanup(fake, 123)
assert dr._require(fake,"abc")=="row"
""")


def test_console_network_guard_checks_interfaces_not_sysfs_control_files():
    console("""
import socket
from app import console_db as db
from pathlib import Path
orig = Path.iterdir
def entries(p):
    if p == Path("/sys/class/net"):
        return iter((p/"bonding_masters", p/"lo"))
    return orig(p)
Path.iterdir = entries
socket.if_nameindex = lambda: [(1,"lo")]
assert db._isolated()
socket.if_nameindex = lambda: [(1,"lo"),(2,"eth0")]
assert not db._isolated()
""")


def test_console_shows_legacy_decision_without_recalculating_or_unlocking():
    console("""
from fastapi.testclient import TestClient
from app import console
from app.routes import strategies
from app.decision_versions import rules_version
console.check_connection = lambda: None
record = {"schema_version":1,"kind":"buy","rules_version":"older","result":{"status":"reject"}}
strategies.api_decision_detail = lambda record_id: {"ok": True, "record": dict(record)}
with TestClient(console.create_console(), base_url="http://localhost") as c:
    c.auth=("operator","local-demo-pass")
    def get(): return c.get("/api/strategy-decisions/example").json()["record"]
    assert get()["preview_block"] and get()["result"] == record["result"]
    record["rules_version"] = rules_version("buy")
    assert not get().get("preview_block")
""")
