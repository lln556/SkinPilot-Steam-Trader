from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, StrictBool, StrictInt

from steamdt.routing import (
    is_auto_execution_allowed, parse_source_platforms, resolve_configured_execution_platform,
    resolve_configured_game,
)
from app.accounts import get_current_account
from app.config_loader import _config_update_lock, config_revision, load_app_config_validated
from app.pipeline import get_pipeline_start_blocker, start_pipeline
from app.services.buy_run import check_run_authorization, current_run
from app.state import get_state, request_stop, set_status, log
from app.strategy_engine import apply_strategy_to_config

router = APIRouter()


class StartBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: str
    account_id: str
    expected_run_id: str = ""
    new_round: StrictBool = False
    confirmed_budget_minor: StrictInt | None = None
    expected_history_revision: str = ""


def _blocked(blocker):
    return {
        "ok": False,
        "code": blocker["code"],
        "error": blocker["message"],
        "reconciliation_required": blocker["code"] == "BUFF_RECONCILIATION_REQUIRED",
        "checkout": blocker.get("checkout") or {},
    }


@router.post("/api/pipeline/start")
def api_pipeline_start(body: StartBody):
    # A stop that arrives during config/history reads also supersedes this request.
    stop_revision = get_state().stop_revision()
    blocker = get_pipeline_start_blocker()
    if blocker:
        return _blocked(blocker)
    with _config_update_lock:
        if config_revision() != body.revision:
            return {"ok": False, "code": "STALE_CONFIG", "error": "设置或策略已变化，请刷新后确认生效值"}
        if not body.account_id or str((get_current_account() or {}).get("steam_id") or "") != body.account_id:
            return {"ok": False, "error": "当前 Steam 账号未核实或已切换，请刷新后再启动"}
        try:
            config = load_app_config_validated()
            effective = apply_strategy_to_config(config, "buy")
        except (OSError, ValueError):
            return {"ok": False, "error": "设置或策略不可读，未启动买入"}
        if config_revision() != body.revision:
            return {"ok": False, "code": "STALE_CONFIG", "error": "读取时设置发生变化，请重新确认"}
        platform, route_error = resolve_configured_execution_platform(effective)
        app_id, _, game_error = resolve_configured_game(effective)
        if (route_error or game_error or not is_auto_execution_allowed(platform, app_id, "single")
                or platform not in parse_source_platforms(effective.get("iflow", {}).get("platforms", "buff"))):
            return {"ok": False, "error": "自动交易仅支持 BUFF / CS2 单件，请检查游戏和行情来源"}
        authorization = {
            "account_id": body.account_id,
            "budget": effective.get("pipeline", {}).get("target_balance"),
            "expected_run_id": body.expected_run_id,
            "new_round": body.new_round,
            "confirmed_budget_minor": body.confirmed_budget_minor,
            "expected_history_revision": body.expected_history_revision,
        }
        try:
            check_run_authorization(current_run(), **authorization)
            authorization.update(revision=body.revision, expected_stop_revision=stop_revision)
            if start_pipeline(config, authorization=authorization):
                return {"ok": True}
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
    blocker = get_pipeline_start_blocker()
    if blocker:
        return _blocked(blocker)
    return {"ok": False, "already_running": True, "error": "任务正在运行或启动中，请勿重复启动"}


@router.get("/api/pipeline/buff_checkout_guard")
def api_buff_checkout_guard():
    blocker = get_pipeline_start_blocker()
    return {
        "reconciliation_required": blocker.get("code") == "BUFF_RECONCILIATION_REQUIRED",
        "checkout": blocker.get("checkout") or {},
    }


@router.post("/api/pipeline/stop")
def api_pipeline_stop():
    request_stop()
    log("停止新买入，已有订单继续核对", level="warn", category="system")
    set_status("stopped", "正在停止并清理...")
    return {"ok": True}
