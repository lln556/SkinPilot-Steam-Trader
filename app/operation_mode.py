"""Process-start policy. No config files, credentials or database required."""

import os


class PreviewBlocked(RuntimeError):
    """A business-only operation was attempted from a restricted process."""


def _startup_mode() -> str:
    # Older installations have no setting. An explicit blank/unknown value is
    # never permission to start the real application.
    mode = os.environ.get("AETHERSWAP_OPERATION_MODE", "business").strip().lower()
    if mode not in {"business", "preview", "readonly", "console"}:
        raise RuntimeError("AETHERSWAP_OPERATION_MODE must be 'preview', 'readonly', 'console' or 'business'")
    if mode == "console" and any(k.startswith(("PG", "DATABASE_", "AETHERSWAP_DATABASE_"))
                                 for k in os.environ):
        raise RuntimeError("Console requires its dedicated, restricted PostgreSQL connection")
    # Keep a missing/partially replaced launch environment from silently
    # reaching the legacy business bootstrap during a read-only deployment.
    if mode != "readonly" and any(k.startswith("AETHERSWAP_READONLY_") for k in os.environ):
        raise RuntimeError("Read-only settings require AETHERSWAP_OPERATION_MODE=readonly")
    if mode == "readonly" and any(k in os.environ for k in ("DATABASE_URL", "AETHERSWAP_DATABASE_URL")):
        raise RuntimeError("Read-only observation must not inherit the business database URL")
    # The legacy runtime parser treats unknown spellings as automatic launch.
    # Do not let a mistyped preview alias reach that fallback.
    for key in ("AETHERSWAP_MODE", "AETHERSWAP_RUNTIME"):
        value = os.environ.get(key, "auto").strip().lower()
        if value == "preview":
            if mode in {"readonly", "console"}:
                raise RuntimeError("Conflicting read-only and preview modes")
            mode = "preview"
        elif value not in {"auto", "desktop", "server", "headless", "service", "gui", "webview"}:
            raise RuntimeError(f"Invalid {key}; refusing to start the business application")
    return mode


_MODE = _startup_mode()


def is_preview() -> bool:
    return _MODE == "preview"


def is_readonly() -> bool:
    return _MODE == "readonly"


def is_console() -> bool:
    return _MODE == "console"


def is_business() -> bool:
    return _MODE == "business"


def require_business() -> None:
    if is_readonly() or is_console():
        raise PreviewBlocked("只读核验禁止业务写入、后台任务和交易平台请求")
    if not is_business():
        raise PreviewBlocked("离线预览不连接业务数据或交易平台")
