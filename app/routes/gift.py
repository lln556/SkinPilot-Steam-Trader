"""Gift routes – Steam 自动赠礼 API."""
import threading
import time
import json
from uuid import UUID
from typing import Literal
from sqlalchemy.exc import IntegrityError
from sqlmodel import select
from app.database import GiftIntent, get_session
from typing import Optional
from fastapi import APIRouter
from pydantic import BaseModel, Field
from app.config_loader import get_steam_credentials
from app import gift_engine
from app.accounts import get_current_account, update_account
from app.services.account_region import _region_from_settlement_currency
from app.services.steam_auth import steam_id_from_cookie_str
from app.services.trading_coordination import market_mutation
router = APIRouter()


def _get_cookies_raw() -> str:
    """从凭证配置中获取完整 cookies 字符串。"""
    creds = get_steam_credentials()
    return creds.get("cookies", "")
def _get_steam_id() -> str:
    """从凭证配置中获取 steam_id。"""
    creds = get_steam_credentials()
    return creds.get("steam_id", "")
def _check_cookies(cookies_raw: str) -> Optional[dict]:
    """检查 cookies 中是否包含必要的登录字段，不满足时返回错误 dict。"""
    if not cookies_raw:
        return {"ok": False, "error": "Steam 凭证未配置，请先登录 Steam"}
    lower = cookies_raw.lower()
    if "steamloginsecure=" not in lower:
        return {"ok": False, "error": "Steam 凭证未配置，请先登录 Steam"}
    cur = get_current_account()
    if cur:
        expected_steam_id = str(cur.get("steam_id") or "").strip()
        saved_steam_id = str((get_steam_credentials() or {}).get("steam_id") or "").strip()
        cookie_steam_id = steam_id_from_cookie_str(cookies_raw)
        actual_steam_id = cookie_steam_id or saved_steam_id
        if expected_steam_id and actual_steam_id and expected_steam_id != actual_steam_id:
            return {
                "ok": False,
                "error": "当前账号与已保存的 Steam Cookie 不一致，请在账号管理中重新验证当前账号，或重新登录 Steam 后再使用赠礼。",
            }
    return None
def _sync_wallet_info_to_current_account(info: dict) -> None:
    cur = get_current_account()
    if not cur:
        return
    currency_code = (info.get("currency_code") or "").strip().upper()
    if not currency_code:
        return
    checked_at = time.time()
    update_account(
        cur["id"],
        region_code=_region_from_settlement_currency(
            currency_code,
            info.get("country_code") or info.get("wallet_country") or "",
        ),
        currency_code=currency_code,
        region_check_ok=True,
        region_check_error="",
        region_checked_at=checked_at,
        currency_checked_at=checked_at,
        wallet_currency_id=info.get("currency_id"),
    )
@router.get("/api/gift/friends")
def api_get_friends():
    cookies_raw = _get_cookies_raw()
    err = _check_cookies(cookies_raw)
    if err:
        return err
    steam_id = _get_steam_id()
    if not steam_id:
        return {"ok": False, "error": "Steam steam_id 未配置"}
    try:
        friends = gift_engine.get_friend_list(cookies_raw, steam_id)
        return {"ok": True, "friends": friends, "count": len(friends)}
    except Exception as e:
        return {"ok": False, "error": str(e)}
class EditionsBody(BaseModel):
    store_url: str
@router.post("/api/gift/editions")
def api_get_editions(body: EditionsBody):
    cookies_raw = _get_cookies_raw()
    err = _check_cookies(cookies_raw)
    if err:
        return err
    app_id = gift_engine.extract_appid_from_url(body.store_url)
    if not app_id:
        return {"ok": False, "error": "无法从链接中解析 App ID"}
    try:
        editions, game_title, og_image = gift_engine.get_all_available_editions(app_id, cookies_raw)
        return {"ok": True, "app_id": app_id, "title": game_title, "image": og_image, "editions": editions}
    except Exception as e:
        return {"ok": False, "error": str(e)}


class GiftBody(BaseModel):
    intent_id: UUID
    previous_task_id: UUID | None = None
    account_id: str = Field(pattern=r"^[0-9]{17}$")
    friend_steamid: str = Field(pattern=r"^[0-9]{17}$")
    item_id: str = Field(pattern=r"^[1-9][0-9]{0,9}$")
    item_type: Literal["subid", "bundleid"]


def _current_sender():
    return str((get_current_account() or {}).get("steam_id") or "")


def _latest(session, owner):
    return session.exec(select(GiftIntent).where(
        GiftIntent.account_id == owner).order_by(GiftIntent.id.desc()).limit(1)).first()


def _task(row):
    if not row:
        return None
    progress = json.loads(row.progress)
    status = row.status
    if status == "running" and time.time() - row.updated_at > 180:
        status = "unknown"
        progress.append({"done": True, "ok": False, "msg": "任务中断，原交易待核，不会重试"})
    return {"id": row.intent_id, "status": status, "transaction_id": row.transaction_id,
            "progress": progress, "result": progress[-1] if progress and status != "running" else None}


def _save_step(row_id, step=None, *, transaction_id=None):
    with get_session() as session:
        row = session.get(GiftIntent, row_id)
        if row.status != "running":
            raise RuntimeError("赠礼已结束")
        if transaction_id is not None:
            row.transaction_id = transaction_id
        if step is not None:
            row.progress = json.dumps((json.loads(row.progress) + [step])[-10:], ensure_ascii=False)
            if step.get("done"):
                row.status = "unknown" if step.get("unknown") else ("done" if step.get("ok") else "error")
        row.updated_at = time.time()
        session.commit()


def _send_once(row_id, body, cookies):
    try:
        for step in gift_engine.run_gift_flow(
            cookies_raw=cookies, friend_steamid=body.friend_steamid, item_id=body.item_id,
            item_type=body.item_type, on_initialized=lambda tx: _save_step(row_id, transaction_id=tx),
        ):
            _save_step(row_id, step)
            if step.get("done"):
                return
    except Exception:
        pass
    _save_step(row_id, {"ok": False, "done": True, "unknown": True, "msg": "赠礼结果待核，不会自动重试"})


def _existing(session, owner, body):
    same = session.exec(select(GiftIntent).where(GiftIntent.intent_id == str(body.intent_id))).first()
    if same:
        if any(getattr(same, k) != getattr(body, k) for k in ("account_id", "friend_steamid", "item_id", "item_type")):
            return {"ok": False, "error": "赠礼请求与原交易不一致"}
        return {"ok": True, "task_id": same.intent_id}
    last = _latest(session, owner)
    if last and last.status in ("running", "unknown"):
        return {"ok": False, "task_id": last.intent_id, "error": "已存在未完成的赠礼，请查看原交易"}
    if (last.intent_id if last else "") != str(body.previous_task_id or ""):
        return {"ok": False, "error": "赠礼记录已变化，请重新查看最近一笔赠礼"}
    return None


@router.post("/api/gift/send")
@market_mutation
def api_gift_send(body: GiftBody):
    from app.pipeline import is_shutdown_pending
    if is_shutdown_pending():
        return {"ok": False, "error": "服务正在关闭，未提交赠礼"}
    owner = _current_sender()
    creds = get_steam_credentials()
    cookies = creds.get("cookies") or ""
    if (not owner or owner != body.account_id or owner != str(creds.get("steam_id"))
            or owner != steam_id_from_cookie_str(cookies)):
        return {"ok": False, "error": "当前账号与 Steam 登录不一致，请重新验证后再赠礼"}
    if owner == body.friend_steamid or not 0 < gift_engine._steamid64_to_accountid(body.friend_steamid) <= 0xffffffff:
        return {"ok": False, "error": "受赠人账号无效"}
    with get_session() as session:
        existing = _existing(session, owner, body)
        if existing:
            return existing
        row = GiftIntent(
            account_id=owner, intent_id=str(body.intent_id),
            predecessor=f"{owner}:{body.previous_task_id or ''}",
            friend_steamid=body.friend_steamid, item_id=body.item_id, item_type=body.item_type,
            updated_at=time.time(),
        )
        session.add(row)
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            return _existing(session, owner, body) or {"ok": False, "error": "赠礼记录冲突，请刷新"}
        row_id = row.id
    threading.Thread(target=_send_once, args=(row_id, body, cookies), daemon=True).start()
    return {"ok": True, "task_id": str(body.intent_id)}


@router.get("/api/gift/current")
def api_gift_current():
    owner = _current_sender()
    with get_session() as session:
        return {"ok": bool(owner), "account_id": owner, "task": _task(_latest(session, owner))}


@router.get("/api/gift/task/{task_id}")
def api_gift_task(task_id: str):
    with get_session() as session:
        row = session.exec(select(GiftIntent).where(
            GiftIntent.intent_id == task_id, GiftIntent.account_id == _current_sender())).first()
        if not row:
            return {"ok": False, "error": "当前账号下没有这笔赠礼"}
        return {"ok": True, "task": _task(row)}


@router.get("/api/gift/balance")
def api_gift_balance():
    cookies_raw = _get_cookies_raw()
    err = _check_cookies(cookies_raw)
    if err:
        return err
    try:
        info = gift_engine.get_wallet_balance(cookies_raw)
        _sync_wallet_info_to_current_account(info)
        return {"ok": True, **info}
    except Exception as e:
        return {"ok": False, "error": str(e)}
