import json
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Deque, List, Optional
from app.database import (
    db_append_purchase,
    db_append_sale,
    db_clear_transactions,
    db_delete_purchase,
    db_delete_purchase_by_id,
    db_delete_sale,
    db_delete_sale_by_id,
    db_get_purchases,
    db_get_sales,
    db_replace_transactions,
    db_update_purchase,
    db_update_purchase_by_id,
    db_update_sale,
    db_update_sale_by_id,
)
_LOG_MAXLEN = 500
class State:
    _lock: threading.Lock
    _status: str
    _step: str
    _log: Deque[dict]
    _log_seq: int
    _stop_requested: bool
    _plan: List[Any]
    _inventory: List[Any]
    _buff_auth_expired: bool
    _steam_auth_expired: bool
    _buff_verification_required: bool
    _buff_verification_reason: str
    _progress_total: int
    _progress_done: int
    _progress_item: str
    _next_progress_item: str
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._status = "idle"
        self._step = ""
        self._log = deque(maxlen=_LOG_MAXLEN)
        self._log_seq = 0
        self._stop_requested = False
        self._stop_revision = 0
        self._plan = []
        self._inventory = []
        self._inventory_cache = {}
        self._inventory_epoch = 0
        self._inventory_sell_event_key = None
        self._buff_auth_expired = False
        self._steam_auth_expired = False
        self._buff_verification_required = False
        self._buff_verification_reason = ""
        self._progress_total = 0
        self._progress_done = 0
        self._progress_item = ""
        self._next_progress_item = ""
        self._retry_at = 0
        self._scan_started_at = None
        self._scan_candidates = 0
        self._scan_results = {}
        self._payment_notice = ""

    def begin_scan(self) -> None:
        with self._lock:
            self._scan_started_at = time.time()
            self._scan_candidates = 0
            self._scan_results = {}
            self._payment_notice = ""

    def record_payment_notice(self, notice: str) -> None:
        # This is a rejected candidate, not a pending order or a scan outcome.
        with self._lock:
            self._payment_notice = notice

    def set_scan_candidates(self, count: int) -> None:
        with self._lock:
            self._scan_candidates = count

    def record_scan_result(self, key: str, outcome: str) -> None:
        with self._lock:
            if self._scan_started_at is not None:
                self._scan_results[key] = outcome

    def append_purchase(self, p: dict) -> None:
        db_append_purchase(p)
    def get_purchases(self) -> list:
        return db_get_purchases()
    def append_sale(self, s: dict) -> None:
        db_append_sale(s)
    def get_sales(self) -> list:
        return db_get_sales()
    def clear_transactions(self) -> None:
        db_clear_transactions()
    def replace_transactions(self, purchases: List[dict], sales: List[dict]) -> None:
        db_replace_transactions(purchases, sales)
    def delete_purchase(self, idx: int) -> bool:
        return db_delete_purchase(idx)
    def delete_sale(self, idx: int) -> bool:
        return db_delete_sale(idx)
    def delete_sale_by_id(self, db_id: int) -> bool:
        return db_delete_sale_by_id(db_id)
    def update_sale_by_id(self, db_id: int, data: dict) -> bool:
        return db_update_sale_by_id(db_id, data)
    def update_purchase(self, idx: int, data: dict) -> bool:
        return db_update_purchase(idx, data)
    def update_purchase_by_id(self, db_id: int, data: dict) -> bool:
        return db_update_purchase_by_id(db_id, data)
    def delete_purchase_by_id(self, db_id: int) -> bool:
        return db_delete_purchase_by_id(db_id)
    def update_sale(self, idx: int, data: dict) -> bool:
        return db_update_sale(idx, data)
    def set_status(self, s: str, step: str = "", progress_total: int = 0, progress_done: int = 0, progress_item: str = "", next_progress_item: str = "", retry_at: float = 0) -> None:
        with self._lock:
            self._status = s
            self._step = step
            if progress_total >= 0:
                self._progress_total = progress_total
            if progress_done >= 0:
                self._progress_done = progress_done
            if progress_item is not None:
                self._progress_item = progress_item or ""
            self._next_progress_item = next_progress_item or ""
            self._retry_at = retry_at
    def get_status(self) -> dict:
        with self._lock:
            pct = (100 * self._progress_done / self._progress_total) if self._progress_total else 0
            return {
                "status": self._status,
                "step": self._step,
                "buff_auth_expired": self._buff_auth_expired,
                "steam_auth_expired": self._steam_auth_expired,
                "buff_verification_required": self._buff_verification_required,
                "buff_verification_reason": self._buff_verification_reason,
                "progress_total": self._progress_total,
                "progress_done": self._progress_done,
                "progress_pct": round(pct, 1),
                "progress_item": self._progress_item,
                "next_progress_item": self._next_progress_item,
                "retry_at": self._retry_at,
                "scan_summary": {
                    "started_at": self._scan_started_at,
                    "candidates": self._scan_candidates,
                    "payment_notice": self._payment_notice,
                    "checked": len(self._scan_results),
                    "passed": sum(v == "passed" for v in self._scan_results.values()),
                    "reasons": {
                        reason: sum(v == reason for v in self._scan_results.values())
                        for reason in set(self._scan_results.values()) - {"passed"}
                    },
                },
            }
    def is_steam_background_allowed(self) -> bool:
        # pipeline在跑但处于等待类步骤时，后台任务可以插队跑
        _idle_steps = {"", "WAITING_RETRY", "TIME_LIMIT_WAIT", "NETWORK_OFFLINE", "STEAM_COOLDOWN", "CHECKOUT_PENDING"}
        with self._lock:
            return self._status != "running" or self._step in _idle_steps
    def set_buff_auth_expired(self, value: bool) -> None:
        with self._lock:
            self._buff_auth_expired = value
            if value:
                self._buff_verification_required = False
                self._buff_verification_reason = ""
    def set_steam_auth_expired(self, value: bool) -> None:
        with self._lock:
            self._steam_auth_expired = value
    def set_buff_verification_required(self, value: bool, reason: str = "") -> None:
        with self._lock:
            self._buff_verification_required = value
            self._buff_verification_reason = reason if value else ""
            if value:
                self._buff_auth_expired = False
    def resolve_buff_login_error(self) -> None:
        """Dismiss only the stopped task's login error, keeping its scan history."""
        with self._lock:
            if (self._status == "error" and self._step in {"BUFF_VERIFICATION_REQUIRED", "BUFF_AUTH_EXPIRED"}
                    and not self._buff_auth_expired and not self._buff_verification_required):
                self._status, self._step = "idle", ""
                self._progress_total = self._progress_done = 0
                self._progress_item = self._next_progress_item = ""
    def log(self, msg: str, level: str = "info", category: str = "", flow_id: str = "") -> None:
        with self._lock:
            self._log_seq += 1
            self._log.append({
                "id": self._log_seq,
                "t": time.time(),
                "level": level,
                "msg": msg,
                "category": category or "",
                "flow_id": flow_id or "",
            })
    def get_log(self, since_idx: int = 0) -> list:
        with self._lock:
            out = list(self._log)
            if since_idx > 0:
                out = [e for e in out if e.get("id", 0) > since_idx]
            return out
    def request_stop(self) -> None:
        with self._lock:
            self._stop_requested = True
            self._stop_revision += 1

    def stop_revision(self) -> int:
        with self._lock:
            return self._stop_revision

    def clear_previous_stop(self, expected_revision: int) -> bool:
        """Only an authorized start may consume a stop that predates it."""
        with self._lock:
            if self._stop_revision != expected_revision:
                return False
            self._stop_requested = False
            return True

    def clear_stop(self) -> None:
        with self._lock:
            self._stop_requested = False
    def is_stop_requested(self) -> bool:
        with self._lock:
            return self._stop_requested
    def set_plan(self, plan: list) -> None:
        with self._lock:
            self._plan = list(plan)
    def get_plan(self) -> list:
        with self._lock:
            return list(self._plan)
    def get_inventory_context(self, app_id: int = 730) -> dict:
        acc, cred = _read_inventory_identity_inputs()
        with self._lock:
            epoch = self._inventory_epoch
        return _build_inventory_context(acc, cred, app_id=app_id, epoch=epoch)
    def invalidate_inventory_cache(self) -> int:
        with self._lock:
            self._inventory_epoch += 1
            self._inventory_cache.clear()
            self._inventory = []
            self._inventory_sell_event_key = None
            return self._inventory_epoch
    def set_inventory(
        self,
        items: list,
        *,
        app_id: int = 730,
        context: Optional[dict] = None,
        source: str = "live",
        updated_at: Optional[float] = None,
    ) -> bool:
        target_app_id = int(context["app_id"]) if context and "app_id" in context else int(app_id)
        acc, cred = _read_inventory_identity_inputs()
        items_copy = list(items)
        ts = float(updated_at) if updated_at is not None else time.time()
        fingerprint = _inventory_items_fingerprint(items_copy)
        with self._lock:
            current = _build_inventory_context(acc, cred, app_id=target_app_id, epoch=self._inventory_epoch)
            if current["mismatch"]:
                return False
            if context is not None and context.get("cache_key") != current["cache_key"]:
                return False
            self._inventory_cache[current["cache_key"]] = {
                "items": items_copy,
                "updated_at": ts,
                "source": str(source or "live"),
                "fingerprint": fingerprint,
                "account_id": current["account_id"],
                "steam_id": current["steam_id"],
                "app_id": current["app_id"],
                "session_version": current["session_version"],
            }
            if target_app_id == 730:
                self._inventory = list(items_copy)
            return True
    def get_inventory_snapshot(self, app_id: int = 730) -> dict:
        acc, cred = _read_inventory_identity_inputs()
        with self._lock:
            current = _build_inventory_context(acc, cred, app_id=app_id, epoch=self._inventory_epoch)
            entry = None if current["mismatch"] else self._inventory_cache.get(current["cache_key"])
            if entry is None:
                return {
                    "items": [],
                    "updated_at": None,
                    "source": "cache",
                    "has_snapshot": False,
                    "fingerprint": "",
                    "account_id": current["account_id"],
                    "steam_id": current["steam_id"],
                    "app_id": current["app_id"],
                    "session_version": current["session_version"],
                    "mismatch": current["mismatch"],
                }
            return {
                "items": list(entry["items"]),
                "updated_at": entry["updated_at"],
                "source": "cache",
                "has_snapshot": True,
                "fingerprint": entry["fingerprint"],
                "account_id": entry["account_id"],
                "steam_id": entry["steam_id"],
                "app_id": entry["app_id"],
                "session_version": entry["session_version"],
                "mismatch": False,
            }
    def get_inventory(self, app_id: int = 730) -> list:
        return self.get_inventory_snapshot(app_id=app_id)["items"]
    def claim_inventory_sell_event(self, event_key: tuple) -> bool:
        with self._lock:
            if self._inventory_sell_event_key == event_key:
                return False
            self._inventory_sell_event_key = event_key
            return True
    def clear_log(self) -> None:
        with self._lock:
            self._log.clear()
    def replace_log(self, lines: list) -> None:
        with self._lock:
            self._log.clear()
            for e in lines:
                if isinstance(e, dict) and ("msg" in e or "level" in e):
                    self._log.append({
                        "id": e.get("id", 0),
                        "t": e.get("t", time.time()),
                        "level": e.get("level", "info"),
                        "msg": e.get("msg", ""),
                        "category": e.get("category", ""),
                        "flow_id": e.get("flow_id", ""),
                    })
            if self._log:
                self._log_seq = max(e.get("id", 0) for e in self._log)
_instance: Optional[State] = None
_instance_lock = threading.Lock()
def get_state() -> State:
    global _instance
    with _instance_lock:
        if _instance is None:
            _instance = State()
        return _instance
def set_state(state: Optional[State]) -> None:
    global _instance
    with _instance_lock:
        _instance = state
def set_status(s: str, step: str = "", progress_total: int = 0, progress_done: int = 0, progress_item: str = "", next_progress_item: str = "", retry_at: float = 0) -> None:
    get_state().set_status(s, step=step, progress_total=progress_total, progress_done=progress_done, progress_item=progress_item, next_progress_item=next_progress_item, retry_at=retry_at)
def get_status() -> dict:
    return get_state().get_status()
def is_steam_background_allowed() -> bool:
    return get_state().is_steam_background_allowed()
def set_buff_auth_expired(value: bool) -> None:
    get_state().set_buff_auth_expired(value)
def set_steam_auth_expired(value: bool) -> None:
    get_state().set_steam_auth_expired(value)
def set_buff_verification_required(value: bool, reason: str = "") -> None:
    get_state().set_buff_verification_required(value, reason=reason)
def log(msg: str, level: str = "info", category: str = "", flow_id: str = "") -> None:
    get_state().log(msg, level, category, flow_id)
def get_log(since_idx: int = 0) -> list:
    return get_state().get_log(since_idx)
def request_stop() -> None:
    get_state().request_stop()
def clear_stop() -> None:
    get_state().clear_stop()
def is_stop_requested() -> bool:
    return get_state().is_stop_requested()
def set_plan(plan: list) -> None:
    get_state().set_plan(plan)
def get_plan() -> list:
    return get_state().get_plan()
def append_purchase(p: dict) -> None:
    get_state().append_purchase(p)
def get_purchases() -> list:
    return get_state().get_purchases()
def append_sale(s: dict) -> None:
    get_state().append_sale(s)
def get_sales() -> list:
    return get_state().get_sales()
def clear_transactions() -> None:
    get_state().clear_transactions()
def replace_transactions(purchases: list, sales: list) -> None:
    get_state().replace_transactions(purchases, sales)
def delete_purchase(idx: int) -> bool:
    return get_state().delete_purchase(idx)
def delete_purchase_by_id(db_id: int) -> bool:
    return get_state().delete_purchase_by_id(db_id)
def delete_sale(idx: int) -> bool:
    return get_state().delete_sale(idx)
def delete_sale_by_id(db_id: int) -> bool:
    return get_state().delete_sale_by_id(db_id)
def update_purchase(idx: int, data: dict) -> bool:
    return get_state().update_purchase(idx, data)
def update_purchase_by_id(db_id: int, data: dict) -> bool:
    return get_state().update_purchase_by_id(db_id, data)
def update_sale(idx: int, data: dict) -> bool:
    return get_state().update_sale(idx, data)
def update_sale_by_id(db_id: int, data: dict) -> bool:
    return get_state().update_sale_by_id(db_id, data)
def _cookie_steam_id(cookie_str: str) -> str:
    from urllib.parse import unquote

    for part in (cookie_str or "").split(";"):
        if "=" not in part:
            continue
        key, _, value = part.partition("=")
        if key.strip().lower() == "steamloginsecure":
            subject = unquote(value.strip()).split("||", 1)[0].strip()
            return subject if subject.isdigit() else ""
    return ""


def _get_steam_credentials_safe() -> dict:
    try:
        from app.config_loader import get_steam_credentials
        return get_steam_credentials() or {}
    except Exception:
        return {}


def _get_current_account_safe() -> dict:
    try:
        from app.accounts import get_current_account
        return get_current_account() or {}
    except Exception:
        return {}


def _read_inventory_identity_inputs() -> tuple:
    return _get_current_account_safe(), _get_steam_credentials_safe()


def _build_inventory_context(acc: dict, cred: dict, *, app_id: int = 730, epoch: int = 0) -> dict:
    import hashlib

    account_id = str((acc or {}).get("id") or "").strip()
    account_steam_id = str((acc or {}).get("steam_id") or "").strip()
    cookies = str((cred or {}).get("cookies") or (cred or {}).get("cookie") or "").strip()
    cred_steam_id = str((cred or {}).get("steam_id") or "").strip()
    cookie_steam_id = _cookie_steam_id(cookies)
    mismatch = False
    if cred_steam_id and cookie_steam_id and cred_steam_id != cookie_steam_id:
        mismatch = True
    if account_steam_id and cookie_steam_id and account_steam_id != cookie_steam_id:
        mismatch = True
    if account_steam_id and cred_steam_id and account_steam_id != cred_steam_id:
        mismatch = True
    steam_id = account_steam_id or cookie_steam_id or cred_steam_id
    if cookies or cred_steam_id:
        raw_session = f"{cred_steam_id}|{cookie_steam_id}|{cookies}".encode("utf-8")
        session_version = hashlib.sha256(raw_session).hexdigest()[:16]
    else:
        session_version = ""
    norm_app_id = int(app_id)
    norm_epoch = int(epoch)
    return {
        "account_id": account_id,
        "steam_id": steam_id,
        "app_id": norm_app_id,
        "session_version": session_version,
        "epoch": norm_epoch,
        "mismatch": mismatch,
        "cache_key": (account_id, steam_id, norm_app_id, session_version, norm_epoch),
    }


def _inventory_items_fingerprint(items: list) -> str:
    import hashlib

    rows = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        rows.append((
            str(it.get("assetid") or ""),
            int(it.get("appid") or 0),
            str(it.get("contextid") or ""),
            str(it.get("market_hash_name") or it.get("name") or ""),
            bool(it.get("can_sell")),
            bool(it.get("can_trade")),
            int(it.get("marketable") or 0),
            int(it.get("tradable") or 0),
            it.get("cooldown_at"),
        ))
    rows.sort()
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False).encode("utf-8")).hexdigest()[:24]


def get_inventory_context(app_id: int = 730) -> dict:
    return get_state().get_inventory_context(app_id=app_id)
def invalidate_inventory_cache() -> int:
    return get_state().invalidate_inventory_cache()
def set_inventory(
    items: list,
    *,
    app_id: int = 730,
    context: Optional[dict] = None,
    source: str = "live",
    updated_at: Optional[float] = None,
) -> bool:
    return get_state().set_inventory(
        items,
        app_id=app_id,
        context=context,
        source=source,
        updated_at=updated_at,
    )
def get_inventory_snapshot(app_id: int = 730) -> dict:
    return get_state().get_inventory_snapshot(app_id=app_id)
def get_inventory(app_id: int = 730) -> list:
    return get_state().get_inventory(app_id=app_id)
def claim_inventory_sell_event(event_key: tuple) -> bool:
    return get_state().claim_inventory_sell_event(event_key)
def clear_log() -> None:
    get_state().clear_log()
def replace_log(lines: list) -> None:
    get_state().replace_log(lines)
