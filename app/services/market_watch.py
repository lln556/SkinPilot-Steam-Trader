"""One SteamDT-only market observation. No trading run, persistence or scheduler."""
import time

from app.config_loader import load_app_config_validated
from app.pipeline_steps import filter_iflow_rows
from app.services.iflow_client import fetch_iflow_rows
from app.strategy_engine import (
    StrategyError, apply_strategy_to_config, list_strategies, validate_strategy,
)
from steamdt.routing import (
    CS2_APP_ID, parse_positive_float, parse_source_platforms,
    resolve_configured_execution_platform, resolve_configured_game,
)
from utils.money import MAX_FINAL_COST_RATIO
from utils.time import resolve_configured_timezone, timestamp_in_configured_timezone


def _watch_config(strategy_id: str) -> dict:
    if not isinstance(strategy_id, str) or not strategy_id or strategy_id.strip() != strategy_id:
        raise StrategyError("必须指定原买入策略")
    config = load_app_config_validated()
    matches = [s for s in list_strategies() if s.get("id") == strategy_id]
    if len(matches) != 1 or matches[0].get("strategy_type") != "buy":
        raise StrategyError("原买入策略不存在或不唯一")
    strategy = matches[0]
    steps = strategy.get("steps")
    if (not isinstance(steps, list) or any(
            not isinstance(step, dict) or not isinstance(step.get("enabled", True), bool)
            or not isinstance(step.get("params", {}), dict) for step in steps)
            or validate_strategy(strategy, for_activation=True)):
        raise StrategyError("原买入策略无效")
    # Hydration normally fills missing parameters from the saved config. That
    # could silently borrow the other strategy's entry limit for this scan.
    guard = next((step for step in steps if step["module_id"] == "guard.max_discount"), None)
    if not guard or not guard.get("enabled") or "max_discount" not in guard.get("params", {}):
        raise StrategyError("原买入策略缺少明确的入场成本率")
    # Pass the exact snapshot, not the saved active ID or a second lookup.
    selected = {**config.get("strategies", {}), "active_buy_strategy_id": strategy_id}
    cfg = apply_strategy_to_config({**config, "strategies": selected}, "buy", strategy_override=strategy)
    runtime = cfg.get("_strategy_runtime", {}).get("buy", {})
    if (runtime.get("active_strategy_id") != strategy_id
            or "guard.max_discount" not in runtime.get("enabled_modules", ())
            or cfg["pipeline"].get("max_discount") != float(guard["params"]["max_discount"])):
        raise StrategyError("未应用原买入策略及其入场成本率")

    platform, platform_error = resolve_configured_execution_platform(cfg)
    app_id, _, game_error = resolve_configured_game(cfg)
    source = cfg.get("steamdt") or cfg["iflow"]
    platforms = parse_source_platforms(source.get("platforms", source.get("platform_list")))
    if (platform_error or game_error or platform != "BUFF" or app_id != CS2_APP_ID
            or "BUFF" not in platforms or source.get("sort_by", "sell") not in ("buy", "sell")):
        raise ValueError("行情初筛仅支持 SteamDT 的 BUFF CS2 成本率")
    return cfg


def _in_window(cfg: dict, started_at: int) -> bool:
    pipe = cfg["pipeline"]
    enabled = pipe["start_time_limit_enabled"]
    if not isinstance(enabled, bool):
        raise ValueError("运行时段开关无效")
    if not enabled:
        return True
    start, end = pipe["start_time_hour"], pipe["end_time_hour"]
    if any(type(h) is not int or not 0 <= h <= 23 for h in (start, end)):
        raise ValueError("运行时段无效")
    zone, _ = resolve_configured_timezone(cfg.get("system"))
    hour = timestamp_in_configured_timezone(started_at, zone).hour
    # Same half-open hours as the buyer, including overnight and all-day windows.
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def scan_market(strategy_id: str) -> dict:
    """Count entry-cost candidates only; this is not a final cost or trade check."""
    started_at = int(time.time())
    cfg = _watch_config(strategy_id)
    pipe = cfg["pipeline"]
    retry = pipe["retry_interval_seconds"]
    discount = parse_positive_float(pipe.get("max_discount"))
    final_cap = parse_positive_float(pipe.get("max_final_cost_ratio"))
    if type(retry) is not int or retry <= 0:
        raise ValueError("行情重试间隔无效")
    if discount is None or discount > 1 or final_cap is None or final_cap > MAX_FINAL_COST_RATIO:
        raise ValueError("策略成本率无效")

    result = dict(state="waiting", started_at=started_at, candidates=0, checked=0, passed=0,
                  retry_interval=retry, max_discount=discount, max_final_cost_ratio=final_cap)
    if not _in_window(cfg, started_at):
        result["retry_interval"] = 60
        return result

    # fetch_iflow_rows already merges price bands, deduplicates and ranks globally.
    rows = fetch_iflow_rows(cfg)
    if not isinstance(rows, list):
        raise ValueError("SteamDT 行情格式无效")
    if not rows:
        result["state"] = "empty"
        return result

    checked = filter_iflow_rows(rows, cfg)
    # SteamDT ratios already include the fee factor. Zero is the missing-value
    # sentinel from filter_iflow_rows, not a free item.
    ratios = [v for item in checked if (v := parse_positive_float(item.get("ratio"))) is not None]
    if checked and not ratios:
        raise ValueError("SteamDT 未返回有效入场成本率")
    result.update(state="filtered", candidates=len(rows), checked=len(checked),
                  passed=sum(ratio < discount for ratio in ratios))
    return result
