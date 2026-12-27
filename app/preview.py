"""Static, synthetic workspace. Export with: python -B -m app.preview > preview.html

This module never imports the business application. The same standalone HTML
can be served from the isolated, loopback-only preview ASGI entry point.
"""
from __future__ import annotations

import base64
from functools import lru_cache
import hashlib
import os
from pathlib import Path
import re
import sys


_WEB = Path(__file__).resolve().parents[1] / "web"
_ASSET = re.compile(
    r'<script src="/(js/[\w.-]+\.js)(?:\?[^"]*)?"></script>'
    r'|<link rel="stylesheet" href="/(css/[\w.-]+\.css)(?:\?[^"]*)?"\s*/?>'
)
_CSP = (
    "default-src 'none'; connect-src 'none'; img-src data:; "
    "style-src 'unsafe-inline'; object-src 'none'; base-uri 'none'; "
    "form-action 'none'; worker-src 'none'; script-src "
)


def _read(name: str) -> str:
    path = _WEB / name
    if path.resolve() != path or not path.is_relative_to(_WEB) or not path.is_file():
        raise ValueError("Unsafe or missing preview asset")
    return path.read_text(encoding="utf-8")


@lru_cache(maxsize=1)
def preview_document() -> tuple[str, str]:
    """Inline only the production shell's static assets; never copy a web tree."""
    hashes = []

    def script(name: str) -> str:
        code = _read(name)
        if "</script" in code.lower():
            raise ValueError("Unsafe inline script")
        digest = base64.b64encode(hashlib.sha256(code.encode()).digest()).decode()
        hashes.append(f"'sha256-{digest}'")
        return f"<script>{code}</script>"

    def style(name: str) -> str:
        css = _read(name)
        if "</style" in css.lower():
            raise ValueError("Unsafe inline style")
        return f'<style data-source="{name}">{css}</style>'

    # The mock transport and storage must run before even the theme script.
    setup = script("offline/preview.js")
    document = _ASSET.sub(lambda m: script(m[1]) if m[1] else style(m[2]), _read("index.html"))
    if '<script src=' in document or '<link rel="stylesheet"' in document or len(hashes) < 2:
        raise ValueError("Cannot bundle workspace dependencies")
    csp = _CSP + " ".join(hashes)
    head = (
        f'<meta http-equiv="Content-Security-Policy" content="{csp}">'
        '<title>离线预览 · SkinPilot · 饰航</title>' + setup
    )
    # Match the title element, not the brand. Insert JS literally, including backslashes.
    document = re.sub(r"<title>[^<]*</title>", lambda _: head, document, count=1)
    document = document.replace("</head>", style("offline/preview.css") + "</head>", 1)
    document = document.replace("<body>", '<body>' + _read("offline/bar.html"), 1)
    if not (0 < document.find(head) < document.find("<script>") < document.find("<body>")):
        raise ValueError("Missing preview restrictions")
    return document, csp


def create_preview_app():
    """Dedicated ASGI factory: missing environment on restart still means preview."""
    if "app.operation_mode" not in sys.modules:
        os.environ.setdefault("AETHERSWAP_OPERATION_MODE", "preview")
    from app.operation_mode import is_preview

    if not is_preview():
        raise RuntimeError("不能在业务进程中挂载离线预览")
    from fastapi import FastAPI, Request
    from fastapi.responses import HTMLResponse, JSONResponse

    from app.api_auth import is_loopback_client

    site = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    html, policy = preview_document()
    mode = {"ok": True, "read_only": True, "operation_mode": "preview",
            "reason": "离线预览仅展示示例数据，禁止交易和保存"}
    headers = {
        "Content-Security-Policy": policy + "; frame-ancestors 'none'",
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
    }

    @site.middleware("http")
    async def preview_only(request: Request, call_next):
        if request.method != "GET":
            return JSONResponse({"ok": False, "code": "PREVIEW_READ_ONLY", "error": mode["reason"]},
                                status_code=403, headers=headers)
        if (not request.client or not is_loopback_client(request.client.host)
                or any(h in request.headers for h in ("forwarded", "x-forwarded-for", "x-real-ip"))):
            return JSONResponse({"ok": False, "error": "仅允许本机预览"}, status_code=403, headers=headers)
        response = await call_next(request)
        response.headers.update(headers)
        return response

    @site.get("/")
    async def index():
        return HTMLResponse(html)

    @site.get("/api/status")
    @site.get("/api/runtime")
    async def status():
        return {**mode, "pipeline_active": False, "status": "preview"}

    @site.get("/api/tasks")
    async def tasks():
        return {**mode, "tasks": [], "active": 0}

    return site


if __name__ == "__main__":
    sys.stdout.buffer.write(preview_document()[0].encode("utf-8"))
