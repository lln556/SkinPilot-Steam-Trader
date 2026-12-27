"""Local, aggregate-only deployment check. Never import the business app here."""
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import re

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse

from app.api_auth import basic_header_matches, credentials_from_env
from app.operation_mode import is_readonly

_FIELDS = frozenset(("purchases", "cost_minor", "archived", "pending_receipt",
                     "settlements", "proceeds_minor", "run_count", "gift_intents"))
_MODE = {"operation_mode": "readonly", "read_only": True, "pipeline_active": False,
         "tasks_active": 0, "reason": "仅核对账本汇总，不执行迁移、后台任务或交易"}
_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
                               "frame-ancestors 'none'; form-action 'none'",
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Resource-Policy": "same-origin",
}
_HOST = re.compile(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]{1,5})?", re.I)


def _snapshot():
    from app.readonly_ledger import read_summary

    summary = read_summary()
    if (type(summary) is not dict or summary.keys() != _FIELDS
            or any(type(n) is not int or not 0 <= n < 2**63 for n in summary.values())
            or summary["run_count"] > 1 or summary["archived"] > summary["purchases"]
            or summary["pending_receipt"] > summary["purchases"]):
        raise ValueError("Invalid observation")
    return summary


def _local(request):
    h = request.headers
    return (request.client is not None and request.client.host in ("127.0.0.1", "::1")
            and len(h.getlist("host")) == 1 and _HOST.fullmatch(h["host"])
            and not any(k in ("forwarded", "x-real-ip", "origin") or k.startswith("x-forwarded-") for k in h)
            and all(v in ("same-origin", "none") for v in h.getlist("sec-fetch-site")))


def _document(ledger, checked_at):
    def money(minor):
        return f"¥{minor // 100:,}.{minor % 100:02d}"

    rows = [("购买记录", ledger["purchases"]), ("其中已归档", ledger["archived"]),
            ("待收货", ledger["pending_receipt"]), ("结算记录", ledger["settlements"]),
            ("轮次记录", ledger["run_count"]), ("赠礼意图", ledger["gift_intents"])]
    entries = "".join(f"<div><dt>{label}</dt><dd>{value:,}</dd></div>" for label, value in rows)
    return f"""<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>只读核验 · SkinPilot · 饰航</title><style>
:root{{color-scheme:light dark;--bg:#f6f6ef;--ink:#172e2b;--sub:#526964;--line:#cad4c9;--spot:#00684f}}
@media(prefers-color-scheme:dark){{:root{{--bg:#101c1a;--ink:#ecf4f0;--sub:#adc0b9;--line:#364a44;--spot:#71deb7}}}}
body{{margin:0;background:var(--bg);color:var(--ink);font:16px/1.6 "PingFang SC","Microsoft YaHei",sans-serif}}
main{{max-width:46rem;margin:auto;padding:clamp(1rem,6vw,4rem) 5%}}
header,footer,dl div{{display:flex;justify-content:space-between;align-items:center;gap:.6rem;flex-wrap:wrap}}
header{{border-bottom:2px solid var(--ink);padding-bottom:1rem;font-weight:bold}}
header span,a{{color:var(--spot)}}h1{{font-size:clamp(1.65rem,5vw,2.4rem);margin:2rem 0 0}}
p,dt,footer{{color:var(--sub)}}p{{margin:0}}section{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,15rem),1fr));gap:1.25rem;margin:2rem 0}}
strong,dd,time{{font-family:ui-monospace,monospace;font-variant-numeric:tabular-nums}}
strong{{display:block;font-size:clamp(1.5rem,5vw,2.15rem);overflow-wrap:anywhere}}
dl div{{padding:.6rem 0;border-top:1px solid var(--line)}}dd{{margin:0;font-weight:bold}}
aside{{border-left:3px solid var(--spot);padding-left:.8rem;margin:2rem 0}}footer{{font-size:.85rem}}
a{{padding:.5rem 0;text-underline-offset:4px}}
</style><main><header>SkinPilot · 饰航 <span>只读核验</span></header>
<h1>账本快照</h1><p>此实例不启动后台任务，不下单，也不发送报价。</p>
<section><div>累计购入 · 含归档<strong>{money(ledger["cost_minor"])}</strong></div>
<div>已知人民币结算 · 含估算<strong>{money(ledger["proceeds_minor"])}</strong></div></section>
<dl>{entries}</dl><aside>汇总覆盖全部账号，不代表本轮余额。结算笔数含所有币种，金额不含外币和未知金额。轮次记录不等于运行中任务，切换前须独立核对原授权与在途订单。</aside>
<footer><time>{checked_at} UTC</time><a href="/">重新核验</a></footer></main></html>"""


def create_readonly_app():
    if not is_readonly():
        raise RuntimeError("专用核验入口必须显式使用 readonly 模式")

    @asynccontextmanager
    async def lifespan(_):
        try:
            await run_in_threadpool(_snapshot)
        except Exception:
            raise RuntimeError("只读账本或权限校验失败，拒绝启动") from None
        yield

    site = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    credentials = credentials_from_env()

    @site.middleware("http")
    async def guard(request: Request, call_next):
        if request.method != "GET" or not _local(request):
            return JSONResponse({"ok": False, "code": "READ_ONLY_LOCAL"}, status_code=403, headers=_HEADERS)
        if credentials and not basic_header_matches(request.headers.get("authorization"), credentials):
            return JSONResponse({"ok": False}, status_code=401,
                                headers={**_HEADERS, "WWW-Authenticate": 'Basic realm="AetherSwap"'})
        response = await call_next(request)
        response.headers.update(_HEADERS)
        return response

    @site.get("/api/tasks")
    def tasks():
        return {"active": 0, "tasks": []}

    @site.get("/")
    @site.get("/api/status")
    @site.get("/api/runtime")
    def status(request: Request):
        try:
            ledger = _snapshot()
        except Exception:
            return JSONResponse({**_MODE, "ok": False, "code": "LEDGER_UNAVAILABLE"}, status_code=503)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        if request.url.path == "/":
            return HTMLResponse(_document(ledger, now))
        payload = {**_MODE, "ok": True, "checked_at_utc": now}
        if request.url.path == "/api/status":
            payload["ledger"] = ledger
        return payload

    return site
