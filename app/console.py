"""Serve the real workspace during a protected release, without business startup."""
from contextlib import asynccontextmanager
from pathlib import Path
import json
import re
import socket
import time

from fastapi import FastAPI, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse

from app.api_auth import basic_header_matches, credentials_from_env
from app.console_db import check_connection
from app.operation_mode import is_console

_HEADERS = {
    "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
    "Cross-Origin-Resource-Policy": "same-origin",
}
_PAUSED = {"ok": False, "code": "TRADING_PAUSED",
           "error": "工作台只读。可查账及预演策略，不能保存或向平台发送请求。"}
_MODE = {"operation_mode": "console", "read_only": True, "pipeline_active": False,
         "tasks_active": 0, "trading_enabled": False}
OPERATIONS = Path("/run/skinpilot-operations")
SETTINGS_DIR = Path("/run/skinpilot-settings")
_SIMULATE = "/api/strategies/simulate"


def _legacy_run(owner, run):
    """Only the totals needed by the original read-only dashboard, never a launch ticket."""
    if not run:
        return None
    if run.get("requires_authorization"):
        fields = ("requires_authorization", "history_count", "history_archived_count", "history_total_minor")
    elif owner and run.get("account_id") == owner:
        fields = ("budget_minor", "spent_minor", "remaining_minor", "count", "completed")
    else:
        return None
    return {key: run[key] for key in fields if key in run}


def _status():
    from app import accounts
    from app.services import continuation_status, managed_status
    from app.services.buy_run import current_run

    account = accounts.get_current_account() or {}
    owner = account.get("steam_id")
    run = current_run()
    managed = managed_status.project(owner)
    buy = continuation_status.project(owner, run)
    status = {**_MODE, "status": "stopped", "step": "RELEASE_PAUSED",
              "buy_run": None, "buy_policy": None}
    # The two independent publishers confer no local task or trading authority.
    if managed is not None:
        status.update(step="MANAGED_ASSETS", managed=managed)
    if buy is not None:
        # Even a stale report must not fall back to a sale watch or an unrelated ledger.
        status.update(step="MANAGED_BUY", continuation=buy)
        return status
    status.update(buy_run=_legacy_run(owner, run), account_name="当前账号" if owner else "",
                  account_region={key: account.get(key) for key in
                                  ("currency_code", "region_code", "region_check_ok")})
    if managed and managed.get("phase") == "running" and managed.get("watch"):
        status["scan_summary"] = managed["watch"]
        status["buy_policy"] = {"strategy_name": "上次运行策略 · 仅初筛",
                                "max_discount": managed["watch"]["max_discount"]}
    return status


def _control_state():
    try:
        info = json.loads((OPERATIONS / "control.json").read_bytes())
        if 0 <= time.time() - info["at"] <= 35:
            return info
    except (ValueError, OSError, TypeError, KeyError):
        pass
    return {}


def _submit(action, ticket):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(28)
        client.connect(str(OPERATIONS / "control.sock"))
        client.sendall(f"{action} {ticket}\n".encode("ascii"))
        with client.makefile("rb") as stream:
            return json.loads(stream.readline(128)).get("ok") is True


def create_console():
    operations = OPERATIONS.is_dir()
    editable = SETTINGS_DIR.is_dir()
    credentials = credentials_from_env()
    if not is_console() or not credentials:
        raise RuntimeError("Console mode and authentication are required")

    @asynccontextmanager
    async def lifespan(_):
        try:
            await run_in_threadpool(check_connection)
        except Exception:
            raise RuntimeError("Console database or permissions failed validation") from None
        yield

    site = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None,
                   redirect_slashes=False)

    @site.middleware("http")
    async def guard(request: Request, call_next):
        path = request.url.path
        if (path != "/api/runtime" or request.method != "GET") and not basic_header_matches(
            request.headers.get("authorization"), credentials
        ):
            return JSONResponse({"ok": False}, status_code=401,
                                headers={**_HEADERS, "WWW-Authenticate": 'Basic realm="AetherSwap"'})
        if request.method != "GET":
            settings_write = editable and path == "/api/config"
            control = operations and path == "/api/managed/action"
            if request.method != "POST" or not (settings_write or control or path == _SIMULATE):
                return JSONResponse(_PAUSED, status_code=423, headers=_HEADERS)
            origin = request.headers.get("origin")
            if (settings_write or control) and (not origin or request.headers.get("x-workspace-action") != ("task" if control else "settings")
                                   or request.headers.get("content-type", "").split(";")[0] != "application/json"):
                return JSONResponse({"ok": False}, status_code=403, headers=_HEADERS)
            if (request.headers.get("sec-fetch-site", "same-origin") not in {"same-origin", "none"}
                    or origin and origin.rstrip("/") != f"{request.url.scheme}://{request.url.netloc}"):
                return JSONResponse({"ok": False}, status_code=403, headers=_HEADERS)
        try:
            response = await call_next(request)
        except Exception:
            return JSONResponse({"ok": False, "error": "只读数据暂不可用，请稍后刷新"},
                                status_code=503, headers=_HEADERS)
        response.headers.update(_HEADERS)
        return response

    @site.get("/api/runtime")
    def runtime():
        check_connection()
        return {"ok": True, **_MODE, "runtime": {"mode": "server", "read_only": True,
                                               "can_launch_headful_browser": False}}

    @site.get("/api/tasks")
    def tasks():
        return {"active": 0, "tasks": []}

    # Never include an entire business router: even GETs may contact a platform.
    from app.routes import accounts, config, proxy, static, status, strategies, trading, transactions

    @site.get("/api/transactions")
    def ledger():
        from app.accounts import get_current_account
        data = transactions.api_transactions(enrich_current_price=False)
        data["current_account_id"] = (get_current_account() or {}).get("steam_id") or ""
        return data

    @site.get("/api/strategy-decisions/{record_id}")
    def decision(record_id: str):
        from app.decision_preview import _supported
        from app.decision_records import DecisionError
        data = strategies.api_decision_detail(record_id)
        if data.get("ok"):
            try:
                _supported(data["record"])
            except DecisionError as exc:
                data["record"]["preview_block"] = str(exc)
        return data

    @site.get("/api/trading/items/{purchase_id}")
    def timeline(purchase_id: int):
        return trading.detail(purchase_id, raw=False)

    if editable:
        from app.workspace_settings import snapshot

        @site.get("/api/config")
        def defaults(response: Response):
            result, response.status_code = snapshot(SETTINGS_DIR, config.api_get_config(response))
            return result

        @site.post("/api/config")
        async def update_defaults(request: Request):
            raw = bytearray()
            async for chunk in request.stream():
                raw.extend(chunk)
                if len(raw) > 8192:
                    return JSONResponse({"ok": False}, status_code=413)
            try:
                body = json.loads(raw)
                if not isinstance(body, dict):
                    raise ValueError()
            except (ValueError, RecursionError):
                return JSONResponse({"ok": False}, status_code=400)
            base = await run_in_threadpool(config.api_get_config, Response())
            result, code = await run_in_threadpool(snapshot, SETTINGS_DIR, base, body)
            return JSONResponse(result, status_code=code)
    else:
        site.get("/api/config")(config.api_get_config)

    if operations:
        from app.managed_events import history

        @site.get("/api/log")
        def events(q: str = "", level: str = "all", before: int = 0, since: int = 0, after: int = 0):
            return history(OPERATIONS / "events.db", q=q, level=level, before=before,
                           since=since, after=after)

        @site.post("/api/managed/action")
        def control_task(body: dict):
            action, ticket = body.get("action"), body.get("token")
            if (set(body) != {"action", "token"} or action not in ("stop", "resume")
                    or not isinstance(ticket, str) or not re.fullmatch("[a-f0-9]{48}", ticket)):
                return JSONResponse({"ok": False}, status_code=400)
            state = _control_state()
            if state.get("action") != action or state.get("token") != ticket or not _submit(action, ticket):
                return JSONResponse({"ok": False, "error": "操作未确认，请刷新检查任务和订单状态，不要重复提交。"}, status_code=409)
            return {"ok": True}

        @site.get("/api/status")
        def observed_status():
            return {**_status(), "operator": _control_state()}
    else:
        site.get("/api/log")(status.api_log)
        site.get("/api/status")(_status)

    for path, handler in (
        ("accounts", accounts.api_list_accounts),
        ("proxy/config", proxy.api_get_proxy_config),
        ("purchases", transactions.api_purchases), ("stats", transactions.api_stats),
        ("trading", trading.overview), ("strategies", strategies.api_strategies),
        ("strategies/runtime", strategies.api_strategy_runtime),
        ("strategies/{strategy_id}/export", strategies.api_export_strategy),
        ("strategy-decisions", strategies.api_decision_list),
    ):
        site.get(f"/api/{path}")(handler)
    site.post(_SIMULATE)(strategies.api_simulate_strategy)

    template = (static.WEB_DIR / "index.html").read_text(encoding="utf-8")
    marker = '<html lang="zh-CN">'
    if template.count(marker) != 1:
        raise RuntimeError("Unrecognized console template")
    flags = " data-settings-editable" if editable else ""
    if operations:
        flags += " data-operations"
    page = template.replace(marker, f'<html lang="zh-CN" data-console{flags}>')

    @site.get("/")
    @site.get("/index.html")
    def index():
        return HTMLResponse(page, headers={"Content-Security-Policy": static._HTML_CSP})

    @site.get("/{folder}/{name}")
    def asset(folder: str, name: str):
        path = Path(name)
        if folder in ("css", "js", "vendor") and path.suffix in (".js", ".css"):
            asset_path = static._safe_web_file(f"{folder}/{name}")
            if asset_path:
                return static._web_file_response(asset_path)
        return JSONResponse({"ok": False}, status_code=404)

    return site
