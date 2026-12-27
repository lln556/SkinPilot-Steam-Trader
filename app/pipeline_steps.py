import math
import re
import inspect
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from app.services.iflow_client import fetch_iflow_rows as _fetch_iflow_rows
from steamdt.routing import (
    is_auto_execution_allowed, normalize_platform, parse_buff_goods_id,
    parse_source_platforms, resolve_configured_execution_platform,
    resolve_configured_game, resolve_row_game_identity,
    validate_row_execution_quote,
)
from app.services.buy_policy import POLICY_CHANGED
from app.decision_buy import compute_purchase_limit, steam_volume_24h, steam_volume_decision
from app.state import get_purchases, get_state, set_status
from app.strategy_engine import evaluate_strategy_runtime_modules, is_strategy_module_enabled
from app.services.steam_client import SteamClient
from app.services.analysis_client import StabilityAnalyzer
from app.services.buff_client import BuffBindingChanged, count_lowest_price_orders, first_order_at_price
from app.services.buff_checkout_guard import (
    begin_checkout,
    buff_activity_guard,
    get_unresolved_checkout,
    resolve_checkout,
    update_checkout,
)
from app.accounts import current_account_guard
from app.services.buff_auth import get_buff_auth_lock
from buff.buyer import preview_matches_request
from buff.order_identity import REVIEW_CODES, matches_charge, valid_order_id
from app.services.buff_reconciliation import (
    channel_conflict, hold_unconfirmed_payment, payment_checkout_ready, payment_matches,
    recorded_purchase_matches, verify_payment_buyer,
)
from app.services.buff_offer_support import (
    buyer_offer_available, filter_automatable_sellers, remember_app_only_seller,
    try_send_buyer_offer,
)
from app.notify import send_pushplus
from utils.delay import jittered_sleep
from utils.money import STEAM_FEE_FACTOR, final_cost_check


from buff.payment_capability import AUTOPAY_DISABLED, AUTOPAY_UNVERIFIED, PaymentReason, configured_channel
from buff import (
    BuffAuthExpired,
    BuffRateLimited,
    BuffRequestBlocked,
    BuffVerificationRequired,
    BuffWriteResultUnknown,
)

BUFF_ORDERS_CACHE_TTL_SECONDS = 3.0
TIME_WINDOW_CLOSED = object()
CURRENCY_QUANTUM = Decimal("0.01")


def _currency_amount(value: Any) -> Decimal:
    return Decimal(str(value)).quantize(
        CURRENCY_QUANTUM,
        rounding=ROUND_HALF_UP,
    )


def _affordable_quantity(
    target_balance: Any,
    accumulated: Any,
    unit_price: Any,
) -> int:
    price = _currency_amount(unit_price)
    if price <= 0:
        return 0
    remaining = _currency_amount(target_balance) - _currency_amount(accumulated)
    if remaining <= 0:
        return 0
    return max(0, int(remaining // price))


class _PurchaseAttemptStatus(Enum):
    POLICY_CHANGED = "policy_changed"
    SUCCESS = "success"
    CREATED_NOT_PAID = "created_not_paid"
    UNKNOWN_AFTER_SEND = "unknown_after_send"
    COOLING_DOWN = "cooling_down"
    RISK = "risk"
    TIME_WINDOW_CLOSED = "time_window_closed"
    TARGET_REACHED = "target_reached"
    SKIP_PAYMENT_UNAVAILABLE = "skip_payment_unavailable"
    SKIP_NO_FAILED = "skip_no_failed"
    SKIP_VERIFICATION_FAILED = "skip_verification_failed"
    FAILED = "failed"


class PurchaseFlowHalted(RuntimeError):
    """A checkout outcome that forbids any subsequent purchase write."""

    def __init__(
        self,
        message: str,
        *,
        order_id: str = "",
        batch_id: str = "",
    ) -> None:
        super().__init__(message)
        self.order_id = order_id
        self.batch_id = batch_id


class PurchaseWriteResultUnknown(PurchaseFlowHalted):
    pass


class PurchaseOrderCreatedPending(PurchaseFlowHalted):
    pass


class PurchaseCoolingDown(PurchaseFlowHalted):
    pass


def _mark_committed(
    exc: BaseException,
    amount: float,
    *,
    orders: int = 1,
) -> BaseException:
    """Attach durable-commit metadata to a terminal post-commit failure."""

    exc.committed_amount = max(0.0, float(amount or 0.0))
    exc.committed_orders = max(0, int(orders or 0))
    return exc


def _validate_unique_batch_matches(
    matches: Any,
    batch_id: str,
) -> List[Dict[str, Any]]:
    """Reject malformed/duplicate IDs before treating a batch as complete."""

    valid: List[Dict[str, Any]] = []
    seen_bill_ids = set()
    seen_sell_ids = set()
    invalid = not isinstance(matches, list)
    for match in matches if isinstance(matches, list) else []:
        if not isinstance(match, dict):
            invalid = True
            continue
        bill_id = str(match.get("bill_order_id") or "").strip()
        sell_id = str(match.get("id") or "").strip()
        if (
            not bill_id
            or bill_id == "0"
            or not sell_id
            or sell_id == "0"
            or bill_id in seen_bill_ids
            or sell_id in seen_sell_ids
        ):
            invalid = True
            continue
        seen_bill_ids.add(bill_id)
        seen_sell_ids.add(sell_id)
        normalized = dict(match)
        normalized["bill_order_id"] = bill_id
        normalized["id"] = sell_id
        valid.append(normalized)

    if invalid or len(valid) != len(matches):
        error = BuffWriteResultUnknown(
            "BUFF 批量核销结果包含空值或重复订单号，无法确认完整件数",
            method="POST",
        )
        error.partial_results = valid
        error.batch_id = str(batch_id)
        raise error
    return valid


@dataclass(frozen=True)
class _PurchaseAttempt:
    status: _PurchaseAttemptStatus
    amount: Optional[float] = None
    reason: str = ""
    order_id: str = ""
    batch_id: str = ""


def _checkout_credential_identity(buff_client: Any) -> Dict[str, Any]:
    getter = getattr(buff_client, "get_credential_identity", None)
    if callable(getter):
        try:
            value = getter()
            if isinstance(value, dict):
                return value
        except Exception:
            pass
    try:
        generation = int(getattr(buff_client, "_credential_generation", 0) or 0)
    except (TypeError, ValueError):
        generation = 0
    return {
        "credential_generation": generation,
        "credential_fingerprint": "",
    }


def _supports_keyword_argument(callable_obj: Any, name: str) -> bool:
    try:
        parameters = inspect.signature(callable_obj).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        parameter.name == name
        or parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters
    )


def _verify_checkout_session(buff_client: Any, game: str) -> None:
    """Fail before journaling or POST when the live BUFF session is invalid."""

    verify = getattr(buff_client, "verify_session", None)
    if not callable(verify):
        # Lightweight test doubles and legacy adapters do not expose the probe;
        # the production BuffClient always does.
        return
    if not bool(verify(game)):
        raise BuffAuthExpired(
            "BUFF 在线会话预检失败，未发送锁单请求"
        )


def _cache_buff_sell_orders(item: Dict[str, Any], orders: list) -> None:
    """Cache one coherent BUFF snapshot and record when it was fetched."""
    item["_buff_sell_orders"] = orders
    item["_buff_sell_orders_fetched_at"] = time.time()


def _buff_orders_cache_is_fresh(
    item: Dict[str, Any],
    ttl_seconds: float = BUFF_ORDERS_CACHE_TTL_SECONDS,
) -> bool:
    orders = item.get("_buff_sell_orders")
    fetched_at = item.get("_buff_sell_orders_fetched_at")
    if not orders or not isinstance(fetched_at, (int, float)):
        return False
    age = time.time() - float(fetched_at)
    return 0 <= age <= max(0.0, min(float(ttl_seconds), BUFF_ORDERS_CACHE_TTL_SECONDS))

def _fetch_steam_sell_data(
    market_hash_name: str,
    config: dict,
    app_id: int = 730,
    *,
    return_error: bool = False,
):
    from app.config_loader import get_steam_credentials
    from steam.session import create_market_session
    from steam.market_orders import get_sell_orders_cny, compute_smart_list_price
    name = (market_hash_name or "").strip()
    if not name:
        reason = "Steam 市场名为空"
        return (None, reason) if return_error else None
    cred = get_steam_credentials()
    cookies = cred.get("cookies", "")
    steam_id = cred.get("steam_id", "")
    if not cookies or not steam_id:
        missing = []
        if not cookies:
            missing.append("Cookie")
        if not steam_id:
            missing.append("steam_id")
        reason = "Steam 凭据缺失: " + "、".join(missing)
        return (None, reason) if return_error else None
    session = None
    try:
        session = create_market_session(cookies, steam_id)
        cfg = config.get("pipeline", {})
        wall_volume = int(cfg.get("sell_price_wall_volume", 20))
        max_ignore = int(cfg.get("sell_price_max_ignore_volume", 4))
        usd_to_cny_rate = float(cfg.get("usd_to_cny", 7.2))
        orders_result = get_sell_orders_cny(
            session,
            name,
            app_id=app_id,
            request_delay=1.0,
            return_error=True,
            usd_to_cny_rate=usd_to_cny_rate,
        )
        if isinstance(orders_result, tuple) and len(orders_result) == 2:
            result, reason = orders_result
        else:
            result, reason = orders_result, None
        if not result:
            return (None, reason or "Steam 卖单接口返回空数据") if return_error else None
        if not result.get("sell_orders"):
            return (None, reason or "Steam 返回空卖单图") if return_error else None
        orders = result["sell_orders"]
        price, _ = compute_smart_list_price(
            orders,
            wall_volume_threshold=wall_volume,
            max_ignore_volume=max_ignore,
            min_step=0,
            offset=0,
        )
        if price is None:
            reason = "Steam 卖单已获取，但无法计算智能参考价"
            return (None, reason) if return_error else None
        data = {"sell_orders": orders, "smart_price": price}
        return (data, None) if return_error else data
    except Exception as e:
        detail = str(e).strip()
        if len(detail) > 120:
            detail = detail[:117] + "..."
        reason = f"Steam 卖单获取异常: {type(e).__name__}" + (f" - {detail}" if detail else "")
        return (None, reason) if return_error else None
    finally:
        if session is not None:
            session.close()

def _check_buff_price(
    item,
    gid,
    plan_price,
    buff_client,
    config: dict,
    log_fn,
):
    # 拉取 Buff 实时最低价，和 iflow 价格对比确认没有跳动
    # 成功返回 (True, 最新价格)，失败返回 (False, None)
    # 注意：BuffAuthExpired 要直接往上抛，不能在这里吃掉
    buff_cfg = config.get("buff", {})
    game_buff = buff_cfg.get("game", "csgo")
    tolerance = float(buff_cfg.get("price_tolerance", 0.5))
    orders = buff_client.get_sell_orders(gid, game_buff)
    if not orders:
        if log_fn:
            reason = "接口返回 None，可能是网络/鉴权/风控问题" if orders is None else "Buff 当前无在售卖单"
            log_fn(f"[Buff]   → 预检未通过: 无法获取 Buff 卖单信息：{reason} (goods_id={gid})", "warn")
        return False, None
    item["_decision_buff_orders"] = orders
    lowest_price, _ = count_lowest_price_orders(orders)
    if lowest_price <= 0:
        if log_fn:
            log_fn(f"[Buff]   → 预检未通过: Buff 最低价无效 (goods_id={gid})", "warn")
        return False, None
    from app.decision_buy import buff_price_within_tolerance
    if not buff_price_within_tolerance(lowest_price, plan_price, tolerance):
        if log_fn:
            log_fn(f"[Buff]   → 预检未通过: Buff 最低价 {lowest_price:.2f} 较 iflow 参考价 {plan_price:.2f} 超出容忍 (差{lowest_price - plan_price:.2f})", "warn")
        return False, None
    item["_buff_lowest_price"] = lowest_price
    _cache_buff_sell_orders(item, orders)
    return True, lowest_price

def _adjust_ref_price_for_daily_high(
    market_hash_name: str,
    current_ref_price: float,
    config: dict,
    log_fn: Optional[Callable[[str, str], None]],
    app_id: int = 730,
    *,
    evidence=None,
    raw=None,
) -> float:
    from app.decision_buy import adjust_reference_price
    from utils.money import _load_exchange_rates
    name = (market_hash_name or "").strip()
    if not name or current_ref_price <= 0:
        return current_ref_price
    if raw is None:
        raw = SteamClient().fetch_history(name, app_id=app_id, return_currency=True)
    if not raw:
        return current_ref_price
    history = raw.get("history") if isinstance(raw, dict) else raw
    currency = raw.get("currency") if isinstance(raw, dict) else None
    rates = evidence.rates if evidence is not None else _load_exchange_rates()
    usd = rates.get("USD") or float((config.get("pipeline") or {}).get("usd_to_cny", 7.2))
    evaluated_at = datetime.fromtimestamp(evidence.evaluated_at, timezone.utc) if evidence is not None else datetime.now(timezone.utc)
    adjusted = adjust_reference_price(current_ref_price, history, currency=currency,
        evaluated_at=evaluated_at, valuation={"usd_to_cny": usd, "rates": rates})
    if log_fn and adjusted < current_ref_price:
        log_fn(f"[Buff]   → 日内高位降级参考价: {current_ref_price:.2f} -> {adjusted:.2f}", "info")
    return adjusted

def _compute_sell_pressure_from_orders(
    sell_orders: list,
    daily_volume: int,
    n_orders: int = 5,
) -> Optional[float]:
    from app.decision_buy import compute_sell_pressure
    return compute_sell_pressure(sell_orders, daily_volume, n_orders)

def _compute_sell_pressure(
    market_hash_name: str,
    daily_volume: int,
    config: dict,
    n_orders: int = 5,
    app_id: int = 730,
) -> Optional[float]:
    data = _fetch_steam_sell_data(market_hash_name, config, app_id)
    if not data or not data.get("sell_orders"):
        return None
    return _compute_sell_pressure_from_orders(data["sell_orders"], daily_volume, n_orders)


TARGET_REACHED = object()
SKIP_PAYMENT_UNAVAILABLE = object()
SKIP_NO_FAILED = object()
SKIP_VERIFICATION_FAILED = object()


def _parse_threshold(val) -> Optional[float]:
    if val is None:
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


def _goods_id_from_buff_url(url: str) -> int:
    return parse_buff_goods_id(url)


_RATIO_ATTR = {"sell": "sell_ratio", "buy": "buy_ratio"}


def _log_stability_rejection(
    report: dict,
    stability_cfg: dict,
    smart_price,
    log_fn,
) -> None:
    # 打印一行可读的拒绝原因，方便排查为什么这件东西被跳过
    if not log_fn:
        return
    msg = report.get("msg", "指标验证不通过")
    st = report.get("status", "")
    cv = report.get("cv", 0)
    r2 = report.get("r_squared", 0)
    avg = report.get("avg", 0)
    slope = report.get("slope", 0)
    pp = report.get("price_percentile")
    pp_str = f" 分位={pp:.2f}" if pp is not None else ""
    smart_str = f" 智能选价={smart_price:.2f}" if smart_price is not None else ""
    ma_str = f" EMA7={report.get('ma7',0):.2f} EMA30={report.get('ma30',0):.2f}"
    bb_upper = report.get("bb_upper")
    bb_str = f" BB+={bb_upper:.2f}" if bb_upper is not None else ""
    log_fn(f"[稳定性]   → 拒绝: {msg} status={st} cv={cv:.3f} R2={r2:.3f} 均价={avg:.2f} slope={slope:.4f}{ma_str}{bb_str}{smart_str}{pp_str}", "warn")


def filter_iflow_rows(
    rows: List[Any],
    config: dict,
    log_fn: Optional[Callable[[str, str], None]] = None,
) -> List[Dict[str, Any]]:
    from app.decision_buy import (
        candidate_basic_filter_decision,
        candidate_keyword_match,
        candidate_top_n_decision,
    )

    pipeline_cfg = config.get("pipeline", {})
    iflow_cfg = config.get("steamdt") or config.get("iflow", {})
    configured_platform, platform_err = resolve_configured_execution_platform(config)
    configured_app_id, configured_game, game_err = resolve_configured_game(config)
    if platform_err or game_err or not is_auto_execution_allowed(configured_platform, configured_app_id, "single"):
        if log_fn:
            reason = platform_err or game_err or (
                f"当前自动执行仅支持 BUFF CS2，已拦截执行组合 ({configured_platform or '未知'}/{configured_game or configured_app_id or '未知'})"
            )
            log_fn(f"[筛选] {reason}，本轮跳过全部 {len(rows)} 条候选", "warn")
        return []

    default_sources = parse_source_platforms(
        iflow_cfg.get("platforms", iflow_cfg.get("platform_list", "buff"))
    )
    exclude = pipeline_cfg.get("exclude_keywords", [])
    top_n = int(pipeline_cfg.get("iflow_top_n", 0) or 0)
    source_total = len(rows)
    sort_by = (iflow_cfg.get("sort_by") or "sell").strip()
    ratio_attr = _RATIO_ATTR.get(sort_by, "sell_ratio")
    steam_client = SteamClient()
    filtered = []
    skipped_keyword = 0
    skipped_price = 0
    skipped_no_buff = 0
    skipped_buff_missing = 0
    skipped_game = 0
    skipped_top_n = 0
    for rank, r in enumerate(rows, 1):
        top_status, _, _, _ = candidate_top_n_decision(rank, source_total, top_n)
        if top_status != "pass":
            skipped_top_n += 1
            continue
        raw_name = getattr(r, "name", None) or ""
        raw_name_cn = getattr(r, "name_cn", None) or ""
        keyword_status, _, _ = candidate_keyword_match(raw_name, raw_name_cn, exclude)
        if keyword_status != "pass":
            skipped_keyword += 1
            continue

        resolved_app_id, resolved_game, identity_source, game_reject = resolve_row_game_identity(
            r, configured_app_id, configured_game
        )
        if game_reject is not None or not is_auto_execution_allowed(configured_platform, resolved_app_id, "single"):
            skipped_game += 1
            continue

        price, platform_link, quotes, quote_reject = validate_row_execution_quote(r, configured_platform)
        if quote_reject is not None:
            if quote_reject == "buff_missing":
                skipped_buff_missing += 1
            elif quote_reject == "invalid_price":
                skipped_price += 1
            else:
                skipped_no_buff += 1
            continue

        gid = _goods_id_from_buff_url(platform_link)
        row_external_id = (getattr(r, "external_id", None) or "").strip()
        if row_external_id and gid > 0 and row_external_id != str(gid):
            skipped_no_buff += 1
            continue

        basic_status, _, _ = candidate_basic_filter_decision(
            {
                "name": raw_name,
                "min_price": price,
                "goods_id": gid,
            },
            {"has_buff_link": gid > 0},
        )
        if basic_status != "pass":
            if price <= 0:
                skipped_price += 1
            else:
                skipped_no_buff += 1
            continue
        try:
            ratio_val = float(getattr(r, ratio_attr, 0) or 0)
        except (ValueError, TypeError):
            ratio_val = 0
        if not math.isfinite(ratio_val):
            ratio_val = 0
        steam_link = (getattr(r, "steam_link", None) or "").strip()
        steam_market_name = steam_client.market_hash_name_from_listing_url(
            steam_link
        ) or raw_name
        try:
            vol = int(getattr(r, "volume", "0") or 0)
        except (ValueError, TypeError):
            vol = 0
        row_sources = getattr(r, "source_platforms", None)
        source_platforms = (
            [normalize_platform(p) for p in row_sources if normalize_platform(p)]
            if isinstance(row_sources, (list, tuple)) and row_sources
            else list(default_sources)
        )
        filtered.append({
            "name": raw_name,
            "min_price": price,
            "goods_id": gid,
            "platform": platform_link,
            "steam_market_name": steam_market_name,
            "steam_link": steam_link,
            "ratio": ratio_val,
            "steamdt_volume": vol,
            "app_id": resolved_app_id,
            "game": resolved_game,
            "execution_platform": configured_platform,
            "external_id": str(gid),
            "execution_link": platform_link,
            "source_platforms": source_platforms,
            "platform_quotes": quotes,
            "game_identity_source": identity_source,
            "_candidate_rank": rank,
            "_candidate_source_total": source_total,
            "_candidate_name_cn": raw_name_cn,
            "_candidate_has_buff_link": gid > 0,
        })
    if log_fn:
        parts = [f"排除关键词={skipped_keyword}", f"价格无效={skipped_price}"]
        if top_n > 0:
            parts.append(f"取前{top_n}条")
            if skipped_top_n:
                parts.append(f"超出上限={skipped_top_n}")
        if skipped_game:
            parts.append(f"游戏不符或未验证={skipped_game}")
        if skipped_buff_missing:
            parts.append(f"BUFF缺价={skipped_buff_missing}")
        parts.extend([f"非Buff链接={skipped_no_buff}", f"→ 通过 {len(filtered)} 条"])
        log_fn(f"[筛选] {' '.join(parts)}", "info")
    return filtered

def _check_sell_pressure_precheck(
    item,
    steam_sell_data,
    sell_pressure_threshold,
    pipeline_cfg,
    log_fn,
) -> bool:
    # 检查卖压是否过高
    if sell_pressure_threshold is not None and sell_pressure_threshold > 0:
        daily_vol = int(item.get("daily_volume", 0) or 0)
        sell_orders = steam_sell_data.get("sell_orders")
        n_sell_orders = int(pipeline_cfg.get("sell_pressure_orders_n", 5) or 5)
        if daily_vol > 0 and sell_orders:
            pressure = _compute_sell_pressure_from_orders(sell_orders, daily_vol, n_sell_orders)
            if pressure is not None and pressure > sell_pressure_threshold:
                if log_fn:
                    log_fn(f"[稳定性]   → 预检未通过: 卖压过高 前{n_sell_orders}档总量/日销={pressure:.2f} 阈值={sell_pressure_threshold}", "warn")
                return False
        elif daily_vol <= 0 and log_fn:
            log_fn("[稳定性]   → 卖压检查: 日销量为0，跳过", "info")
    return True

def _check_max_discount_precheck(
    item,
    gid,
    smart_price,
    est_ratio,
    ref_price_est,
    plan_price,
    max_discount,
    log_fn,
) -> bool:
    # 检查买入价占Steam参考价的比例是否低于max_discount，超了就不够利润
    if max_discount is not None:
        max_discount_float = float(max_discount)
        if smart_price is None or smart_price <= 0:
            if log_fn:
                log_fn("[稳定性]   → 预检未通过: Steam 卖单已返回，但智能参考价为空或无效", "warn")
            return False
        if est_ratio is None or est_ratio <= 0:
            if log_fn:
                plan_str = f"{plan_price:.2f}" if isinstance(plan_price, (int, float)) else "无效"
                ref_str = f"{ref_price_est:.2f}" if isinstance(ref_price_est, (int, float)) else "无效"
                log_fn(f"[稳定性]   → 预检未通过: 无法计算预估比例 (Buff最低价={plan_str}, Steam参考价={ref_str})", "warn")
            return False
        if est_ratio >= max_discount_float:
            if log_fn:
                log_fn(f"[稳定性]   → 预检未通过: (Buff最低价/Steam参考价)×1.15={est_ratio:.4f} 需<{max_discount_float} (Steam参考价={ref_price_est:.2f})", "warn")
            return False
    return True


def _passes_net_cost(cost, reference, pipeline_cfg, log_fn):
    cap = pipeline_cfg.get("max_final_cost_ratio")
    if cap is None:
        return True
    status, reason = final_cost_check(cost, reference, cap)
    if status != "pass" and log_fn:
        log_fn(f"[成本率] {reason}，跳过", "warn")
    return status == "pass"


def _passes_final_buff_precheck(
    item: Dict[str, Any],
    gid: int,
    config: dict,
    buff_client: Optional[Any],
    smart_price: Optional[float],
    ref_price_est: Optional[float],
    max_discount: Optional[float],
    log_fn: Optional[Callable[[str, str], None]],
) -> bool:
    """Fetch BUFF only after the candidate passed the non-BUFF guards."""
    if not buff_client or not is_strategy_module_enabled(config, "buy", "buy.buff_realtime_price"):
        return True
    buff_ok, realtime_price = _check_buff_price(
        item,
        gid,
        item.get("min_price"),
        buff_client,
        config,
        log_fn,
    )
    if not buff_ok:
        return False

    # The earlier discount check used the feed price. Re-check with the actual
    # BUFF snapshot so a small but threshold-crossing price rise is still safe.
    if max_discount is not None:
        realtime_ratio = None
        if ref_price_est is not None and ref_price_est > 0 and realtime_price is not None:
            realtime_ratio = (realtime_price / ref_price_est) * STEAM_FEE_FACTOR
        if not _check_max_discount_precheck(
            item,
            gid,
            smart_price,
            realtime_ratio,
            ref_price_est,
            realtime_price,
            max_discount,
            log_fn,
        ):
            return False
    return _passes_net_cost(realtime_price, ref_price_est, config.get("pipeline", {}), log_fn)


def _build_buy_strategy_outputs(
    item: Dict[str, Any],
    steam_sell_data: Optional[Dict[str, Any]] = None,
    smart_price: Optional[float] = None,
    est_ratio: Optional[float] = None,
    ref_price_est: Optional[float] = None,
    report: Optional[Dict[str, Any]] = None,
    pipeline_cfg: Optional[dict] = None,
) -> Dict[str, Any]:
    outputs: Dict[str, Any] = {}
    if steam_sell_data:
        orders = steam_sell_data.get("sell_orders") or []
        daily_volume = int(item.get("daily_volume", 0) or 0)
        sell_pressure = None
        if daily_volume > 0 and orders:
            n = int((pipeline_cfg or {}).get("sell_pressure_orders_n", 5) or 5)
            sell_pressure = _compute_sell_pressure_from_orders(orders, daily_volume, n)
        outputs["buy.steam_sell_depth"] = {
            "smart_price": smart_price if smart_price is not None else steam_sell_data.get("smart_price"),
            "sell_orders_count": len(orders),
            "sell_pressure": sell_pressure,
            "reference_price": ref_price_est,
            "estimated_ratio": est_ratio,
        }
    if report:
        outputs["guard.history_data_window"] = {
            key: report.get(key)
            for key in (
                "status", "avg", "cv", "r_squared", "slope", "price_percentile",
                "ma7", "ma30", "is_stable",
            )
        }
    if est_ratio is not None:
        outputs["guard.max_discount"] = {
            "estimated_ratio": est_ratio,
            "limit": (pipeline_cfg or {}).get("max_discount"),
        }
    return outputs


def _passes_custom_buy_modules(
    item: Dict[str, Any],
    config: dict,
    *,
    steam_sell_data: Optional[Dict[str, Any]] = None,
    smart_price: Optional[float] = None,
    est_ratio: Optional[float] = None,
    ref_price_est: Optional[float] = None,
    report: Optional[Dict[str, Any]] = None,
    log_fn: Optional[Callable[[str, str], None]] = None,
) -> bool:
    outputs = _build_buy_strategy_outputs(
        item,
        steam_sell_data=steam_sell_data,
        smart_price=smart_price,
        est_ratio=est_ratio,
        ref_price_est=ref_price_est,
        report=report,
        pipeline_cfg=config.get("pipeline") or {},
    )
    context = {
        "item": item,
        "config": config,
    }
    results, blocking = evaluate_strategy_runtime_modules(
        config,
        "buy",
        "buy.candidate_guard",
        context=context,
        outputs=outputs,
    )
    if log_fn:
        for result in results:
            level = "warn" if result.get("status") in {"reject", "error"} else "info"
            log_fn(f"[策略模块] {result.get('module_name')}: {result.get('reason')} ({result.get('status')})", level)
    return blocking is None


def pick_stable_item(
    filtered: List[Dict[str, Any]],
    config: dict,
    steam_client: SteamClient,
    analyzer: StabilityAnalyzer,
    is_stop_requested: callable,
    log_fn: Optional[Callable[[str, str], None]] = None,
    exclude_goods_ids: Optional[set] = None,
    buff_client: Optional[Any] = None,
    is_policy_current: Optional[Callable[[], bool]] = None,
    is_auth_blocked: Optional[Callable[[], bool]] = None,
    *, capture_decisions: bool = True,
) -> Tuple[Optional[Dict[str, Any]], Set[int]]:
    # 遍历候选饰品，返回第一个通过所有检测的
    # 同一份 Steam 历史用于成交量、价格修正和稳定性，最后才请求 BUFF。
    min_volume = int((config.get("iflow") or {}).get("steam_min_volume_24h", 200))
    stability_cfg = config.get("stability", {})
    stability_days = int(stability_cfg.get("days", 30))
    cv_threshold = float(stability_cfg.get("cv_threshold", 0.05))
    r2_threshold = float(stability_cfg.get("r2_threshold", 0.6))
    min_daily_trades = float(stability_cfg.get("min_daily_trades", 5))
    excluded = exclude_goods_ids or set()
    stability_failed: Set[int] = set()
    n = len(filtered)
    request_interval = float(stability_cfg.get("request_interval_seconds", 2.5))
    failure_delay = max(0, float(stability_cfg.get("request_failure_delay_seconds", 5) or 5))
    legacy_history_enabled = is_strategy_module_enabled(config, "buy", "guard.history_stability", default=False)
    history_data_enabled = legacy_history_enabled or is_strategy_module_enabled(config, "buy", "guard.history_data_window")
    volatility_enabled = legacy_history_enabled or is_strategy_module_enabled(config, "buy", "guard.volatility_cv")
    trend_quality_enabled = legacy_history_enabled or is_strategy_module_enabled(config, "buy", "guard.trend_quality")
    price_position_enabled = legacy_history_enabled or is_strategy_module_enabled(config, "buy", "guard.price_position")
    history_analysis_enabled = any((
        legacy_history_enabled,
        history_data_enabled,
        volatility_enabled,
        trend_quality_enabled,
        price_position_enabled,
    ))
    for i, item in enumerate(filtered):
        if is_policy_current is not None and not is_policy_current():
            return None, stability_failed
        if is_stop_requested():
            return None, stability_failed
        if is_auth_blocked is not None and is_auth_blocked():
            return None, stability_failed
        gid = item.get("goods_id")
        if gid is not None and gid in excluded:
            continue
        if i > 0 and request_interval > 0:
            jittered_sleep(request_interval)
        name = item.get("name", "")
        market_hash_name = item.get("steam_market_name") or name
        from app.decision_capture_buy import begin as begin_decision
        item.pop("daily_volume", None)
        evidence = begin_decision(config, item, get_purchases) if capture_decisions else None
        steam_sell_data = None
        def record_result(outcome):
            get_state().record_scan_result(str(gid or market_hash_name), outcome)
            if evidence is not None:
                evidence.finish(steam_sell_data)
        # 带饰品名称前缀的日志包装，方便追踪每条日志对应哪个饰品
        _short = (name[:30] + "…") if len(name) > 30 else name
        item_log = (lambda msg, level, _n=_short: log_fn(f"[{_n}] {msg}", level)) if log_fn else None
        next_name = filtered[i + 1].get("name", "") if i + 1 < n else ""
        set_status("running", step="STABILITY_CHECK", progress_total=n, progress_done=i, progress_item=f"({i+1}/{n}) {name}", next_progress_item=f"({i+2}/{n}) {next_name}" if next_name else "")
        pipeline_cfg = config.get("pipeline", {})
        verbose_detail = bool(pipeline_cfg.get("verbose_debug", False))
        if item_log and verbose_detail:
            item_log(f"[稳定性] 开始预检 ({i+1}/{n}) Buff参考价={item.get('min_price')} 比例={item.get('ratio')}", "debug")
        evaluated_at = evidence.evaluated_at if evidence is not None else time.time()
        raw = steam_client.fetch_history(market_hash_name, return_currency=True)
        history = raw.get("history") if isinstance(raw, dict) else raw
        currency = raw.get("currency") if isinstance(raw, dict) else None
        if evidence is not None:
            evidence.history(raw)
        volume = steam_volume_24h(history, evaluated_at)
        item["daily_volume"] = volume
        status, reason = steam_volume_decision(volume, min_volume)
        if item_log and (verbose_detail or status != "pass"):
            item_log(f"[成交量] {reason}（SteamDT 初筛 {item.get('steamdt_volume', '未知')} 件）",
                     "warn" if status == "unavailable" else "info")
        if status != "pass":
            record_result("steam_volume_missing" if status == "unavailable" else "steam_volume")
            if gid:
                stability_failed.add(gid)
            if not raw and failure_delay > 0:
                jittered_sleep(failure_delay)
            continue

        max_discount = pipeline_cfg.get("max_discount") if is_strategy_module_enabled(config, "buy", "guard.max_discount") else None
        sell_pressure_threshold = _parse_threshold(pipeline_cfg.get("sell_pressure_threshold")) if is_strategy_module_enabled(config, "buy", "guard.sell_pressure") else None
        steam_depth_enabled = is_strategy_module_enabled(config, "buy", "buy.steam_sell_depth")
        need_steam = (
            steam_depth_enabled
            and (
                max_discount is not None
                or pipeline_cfg.get("max_final_cost_ratio") is not None
                or (sell_pressure_threshold is not None and sell_pressure_threshold > 0 and int(item.get("daily_volume", 0) or 0) > 0)
            )
        )
        steam_sell_data: Optional[Dict[str, Any]] = None
        smart_price: Optional[float] = None
        est_ratio: Optional[float] = None
        ref_price_est: Optional[float] = None

        if need_steam:
            plan_price = item.get("min_price")

            # 1. 拉取 Steam 挂单数据。BUFF 实时预检延后到所有非 BUFF
            # 策略通过之后，避免对注定淘汰的候选消耗请求。
            if item_log and verbose_detail:
                item_log("[稳定性] 拉取 Steam 卖单深度…", "debug")
            steam_sell_data, steam_error = _fetch_steam_sell_data(
                market_hash_name, config, app_id=730, return_error=True
            )
            if not steam_sell_data:
                record_result("market_data")
                if item_log:
                    item_log(f"[稳定性] 预检未通过: 无法获取 Steam 卖单信息：{steam_error or '未知原因'}", "warn")
                if gid:
                    stability_failed.add(gid)
                if failure_delay > 0:
                    jittered_sleep(failure_delay)
                continue
            if item_log and verbose_detail:
                orders_count = len(steam_sell_data.get("sell_orders") or [])
                smart_dbg = steam_sell_data.get("smart_price")
                smart_str = f"{smart_dbg:.2f}" if isinstance(smart_dbg, (int, float)) else "无"
                item_log(f"[稳定性] Steam 卖单获取成功: {orders_count} 档 智能参考价={smart_str}", "debug")

            # 2. 卖压检测
            if not _check_sell_pressure_precheck(
                item, steam_sell_data, sell_pressure_threshold, pipeline_cfg, item_log
            ):
                record_result("sell_pressure")
                if gid:
                    stability_failed.add(gid)
                if failure_delay > 0:
                    jittered_sleep(failure_delay)
                continue

            # 3A. 使用原始 Steam 参考价进行提前折扣预检
            smart_price = steam_sell_data.get("smart_price")

            if (
                max_discount is not None
                and smart_price is not None
                and smart_price > 0
                and plan_price is not None
                and plan_price > 0
            ):
                raw_ratio = (plan_price / smart_price) * STEAM_FEE_FACTOR

                if raw_ratio >= float(max_discount):
                    record_result("discount")
                    if item_log:
                        item_log(
                            f"[稳定性] 原始折扣预检未通过: "
                            f"成本率={raw_ratio:.4f}, "
                            f"阈值={max_discount}，跳过稳定性分析",
                            "info",
                        )

                    if gid:
                        stability_failed.add(gid)

                    if failure_delay > 0:
                        jittered_sleep(failure_delay)

                    continue

            # 3B. 用已核验的同一份历史修正参考价
            if smart_price is not None and smart_price > 0 and plan_price and plan_price > 0:
                ref_price_est = _adjust_ref_price_for_daily_high(
                    market_hash_name, smart_price, config, log_fn, app_id=730, evidence=evidence, raw=raw
                )
                est_ratio = (plan_price / ref_price_est) * STEAM_FEE_FACTOR

            # 4. 保留原有最高折扣检测
            if not _check_max_discount_precheck(
                item, gid, smart_price, est_ratio, ref_price_est, plan_price, max_discount, item_log
            ):
                record_result("discount")
                if gid:
                    stability_failed.add(gid)

                if failure_delay > 0:
                    jittered_sleep(failure_delay)

                continue

        if not _passes_net_cost(item.get("min_price"), ref_price_est, pipeline_cfg, item_log):
            record_result("discount")
            if gid:
                stability_failed.add(gid)
            continue

        if not history_analysis_enabled:
            if smart_price is None and not need_steam:
                steam_sell_data = _fetch_steam_sell_data(market_hash_name, config, app_id=730)
                smart_price = steam_sell_data.get("smart_price") if steam_sell_data else None
            item["_steam_sell_data"] = steam_sell_data
            if not _passes_custom_buy_modules(
                item,
                config,
                steam_sell_data=steam_sell_data,
                smart_price=smart_price,
                est_ratio=est_ratio,
                ref_price_est=ref_price_est,
                log_fn=item_log,
            ):
                record_result("custom_module")
                if gid:
                    stability_failed.add(gid)
                continue
            if not _passes_final_buff_precheck(
                item,
                gid,
                config,
                buff_client,
                smart_price,
                ref_price_est,
                max_discount,
                item_log,
            ):
                record_result("buff_precheck")
                if gid:
                    stability_failed.add(gid)
                continue
            if item_log:
                item_log("[稳定性] 历史稳定性模块未启用，跳过历史分析，选定本件", "info")
            record_result("passed")
            return item, stability_failed

        # 利润特别大时适当放宽价格分位限制
        dyn_price_percentile_ceil = float(stability_cfg.get("price_percentile_ceil", 0.8)) if price_position_enabled else 999.0
        if est_ratio is not None and est_ratio > 0 and max_discount is not None:
            max_discount_float = float(max_discount)
            huge_offset = float(pipeline_cfg.get("huge_profit_offset", 0.05))
            huge_ratio = max_discount_float - huge_offset
            high_ratio = max_discount_float - (huge_offset / 2.0)
            if est_ratio < huge_ratio:
                dyn_price_percentile_ceil = 0.88
                if item_log:
                    item_log(f"[稳定性] 检测到巨额预期利润 (比例={est_ratio:.4f} < {huge_ratio:.4f})，放宽价格分位点限制至 {dyn_price_percentile_ceil}", "info")
            elif est_ratio < high_ratio:
                dyn_price_percentile_ceil = max(dyn_price_percentile_ceil, 0.85)
                if item_log:
                    item_log(f"[稳定性] 检测到极高预期利润 (比例={est_ratio:.4f} < {high_ratio:.4f})，放宽价格分位点限制至 {dyn_price_percentile_ceil}", "info")

        analysis_evidence = {}
        if evidence is not None:
            if _supports_keyword_argument(analyzer.analyze, "evaluated_at"):
                analysis_evidence["evaluated_at"] = evidence.evaluated_at
            if _supports_keyword_argument(analyzer.analyze, "rate_map"):
                analysis_evidence["rate_map"] = evidence.rates
        report = analyzer.analyze(
            history,
            days=stability_days,
            currency=currency,
            cv_threshold=cv_threshold if volatility_enabled else 999.0,
            r2_threshold=r2_threshold if trend_quality_enabled else 2.0,
            min_daily_trades=min_daily_trades if history_data_enabled else 0,
            current_price=smart_price,
            price_percentile_ceil=dyn_price_percentile_ceil,
            r2_rising_threshold=float(stability_cfg.get("r2_rising_threshold", 0.8)) if trend_quality_enabled else -1.0,
            slope_pct_ceil=float(stability_cfg.get("slope_pct_ceil", 0.01)) if trend_quality_enabled else 999.0,
            ma_deviation_ceil=float(stability_cfg.get("ma_deviation_ceil", 1.1)) if price_position_enabled else 999.0,
            last_price_ma30_ceil=float(stability_cfg.get("last_price_ma30_ceil", 1.05)) if price_position_enabled else 999.0,
            slope_stable_floor=float(stability_cfg.get("slope_stable_floor", -0.005)) if trend_quality_enabled else -999.0,
            price_percentile_ceil_rising=float(stability_cfg.get("price_percentile_ceil_rising", 0.5)) if price_position_enabled else 999.0,
            use_vwap=bool(stability_cfg.get("use_vwap", True)),
            **analysis_evidence,
        )
        if smart_price is not None and not report.get("valid"):
            record_result("history_data")
            if gid:
                stability_failed.add(gid)
            if item_log:
                item_log(f"[稳定性] 分析异常: {report.get('msg', '无效')}，试下一个", "warn")
            if failure_delay > 0:
                jittered_sleep(failure_delay)
            continue

        if not report.get("is_stable"):
            record_result("stability")
            _log_stability_rejection(report, stability_cfg, smart_price, item_log)
            if gid:
                stability_failed.add(gid)
            if failure_delay > 0:
                jittered_sleep(failure_delay)
            continue
        if smart_price is None and not need_steam:
            steam_sell_data = _fetch_steam_sell_data(market_hash_name, config, app_id=730)
            smart_price = steam_sell_data.get("smart_price") if steam_sell_data else None
        item["_steam_sell_data"] = steam_sell_data
        if not _passes_custom_buy_modules(
            item,
            config,
            steam_sell_data=steam_sell_data,
            smart_price=smart_price,
            est_ratio=est_ratio,
            ref_price_est=ref_price_est,
            report=report,
            log_fn=item_log,
        ):
            record_result("custom_module")
            if gid:
                stability_failed.add(gid)
            if failure_delay > 0:
                jittered_sleep(failure_delay)
            continue
        if not _passes_final_buff_precheck(
            item,
            gid,
            config,
            buff_client,
            smart_price,
            ref_price_est,
            max_discount,
            item_log,
        ):
            record_result("buff_precheck")
            if gid:
                stability_failed.add(gid)
            continue
        if item_log:
            st = report.get("status", "")
            sl = report.get("slope", 0)
            r2 = report.get("r_squared", 0)
            pp = report.get("price_percentile")
            pp_str = f" 分位={pp:.2f}" if pp is not None else ""
            smart_str = f" 智能选价={smart_price:.2f}" if smart_price is not None else ""
            ma_str = f" EMA7={report.get('ma7',0):.2f} EMA30={report.get('ma30',0):.2f}"
            bb_upper = report.get("bb_upper")
            bb_str = f" BB+={bb_upper:.2f}" if bb_upper is not None else ""
            item_log(f"[稳定性] ✓ 通过 status={st} cv={report.get('cv',0):.3f} R2={r2:.3f} 均价={report.get('avg',0):.2f} slope={sl:.4f}{ma_str}{bb_str}{smart_str}{pp_str}，选定本件", "info")
        record_result("passed")
        return item, stability_failed
    return None, stability_failed


def _poll_single_order_payment(
    buff_client: Any, game: str, checkout: dict, is_stop_requested: callable,
) -> Optional[dict]:
    lookup = getattr(buff_client, "get_order_payment", None)
    if not callable(lookup) or not payment_checkout_ready(checkout, game):
        return None
    for delay in (0, 2, 2, 2, 5, 10):
        if delay:
            if is_stop_requested():
                return None
            jittered_sleep(delay)
            if is_stop_requested():
                return None
        if get_unresolved_checkout() != checkout:
            return None
        verify_payment_buyer(buff_client, checkout)
        proof = lookup(game, checkout["order_id"], checkout["goods_id"], str(checkout["price"]))
        if isinstance(proof, dict):
            if proof.get("review_code") in REVIEW_CODES or channel_conflict(checkout, proof):
                return proof
            if proof.get("identity_conflict"):
                return None
            if proof.get("paid") is True or proof.get("closed") is True:
                return proof
    return None


def record_verified_purchase(
    buff_client, item, config, guard, proof, append_purchase, log_fn, game_buff, *, market_price=None,
):
    order_id = guard["order_id"]
    checkout_intent_id = guard["intent_id"]
    goods_id, unit_price = guard["goods_id"], float(guard["price"])
    sell_order_id, seller_id = guard["sell_order_id"], guard.get("seller_id") or ""
    shipping_verified = proof.get("offer_started") is True
    defer_offer = guard["stage"] == "manual_offer_required" or proof.get("state_text") == "等待你发起报价"
    verified_name = proof.get("market_hash_name") or ""
    saved_name = (item.get("steam_market_name") or item.get("name") or "").strip()
    conflict = bool(verified_name and saved_name and saved_name != verified_name)
    base_rec = {
        "name": verified_name or saved_name,
        "goods_id": goods_id,
        "price": unit_price,
        "at": time.time(),
        "pending_receipt": True,
        "fulfillment": "identity_conflict" if conflict else ("pending_receipt" if shipping_verified else "pending_offer"),
        "platform": "BUFF",
        "app_id": 730,
        "run_id": guard.get("run_id"),
        "account_id": guard.get("account_id") or "",
        "buff_order_id": str(order_id),
        "buff_sell_order_id": str(sell_order_id),
    }
    if market_price is not None and market_price > 0:
        base_rec["market_price"] = round(float(market_price), 2)
    if "pay_method" in guard:
        base_rec["buff_pay_method"] = guard["pay_method"]
    existing = [p for p in get_purchases() if p.get("buff_order_id") == str(order_id)]
    if proof.get("paid") is not True or not payment_matches(buff_client, guard, proof, game_buff):
        raise PurchaseOrderCreatedPending("原订单或买家已变化，暂停记账", order_id=order_id)
    if existing:
        if not recorded_purchase_matches(guard, existing):
            raise PurchaseOrderCreatedPending("已记录订单与当前付款信息不一致", order_id=order_id)
        if not shipping_verified and existing[0].get("fulfillment") != "pending_receipt":
            raise PurchaseOrderCreatedPending("已记账，原报价结果待核，不重复提交", order_id=order_id)
        shipping_verified = True
    elif guard["stage"] == "purchase_recorded":
        raise PurchaseOrderCreatedPending("已记账订单缺少原记录，保留门禁", order_id=order_id)
    else:
        append_purchase(dict(base_rec))

    def owner_changed():
        halted = PurchaseOrderCreatedPending("已记账，原订单或买家已变化，暂停履约", order_id=order_id)
        return _mark_committed(halted, unit_price)

    if get_unresolved_checkout() != guard:
        raise owner_changed()
    if conflict:
        update_checkout(expected_intent_id=checkout_intent_id, stage="identity_conflict",
                        reason="已记录扣款，但 BUFF 商品与候选不一致，暂停履约")
        halted = PurchaseOrderCreatedPending("已扣款，商品身份待核", order_id=order_id)
        _mark_committed(halted, unit_price)
        raise halted
    guard = update_checkout(
        expected_intent_id=checkout_intent_id,
        stage="purchase_recorded",
        reason="订单已写入本地交易记录",
    )

    def require_owner():
        if not payment_matches(buff_client, guard, proof, game_buff):
            raise owner_changed()

    buyer_offer_submitted = False
    try:
        require_owner()
        shipping_ok = shipping_verified or (not defer_offer and buff_client.ask_seller_to_send(order_id, game_buff))
        if not shipping_ok:
            error_lookup = getattr(buff_client, "get_last_offer_error", None)
            reason = (error_lookup(order_id) if callable(error_lookup) else "") or ""
            if defer_offer and not reason:
                reason = "等待你发起报价"
            require_owner()
            buyer_offer_submitted = try_send_buyer_offer(buff_client, base_rec, config, reason, log_fn)
            shipping_ok = buyer_offer_submitted
        if shipping_ok and log_fn and not buyer_offer_submitted:
            log_fn("[Buff]   → 已提醒卖家发货，请留意 Steam 报价", "info")
        elif not shipping_ok and log_fn:
            log_fn("[Buff]   → 发货或报价请求未完成，请到 BUFF 订单页核对", "warn")
    except BuffBindingChanged as exc:
        raise owner_changed() from exc
    except PurchaseOrderCreatedPending:
        raise
    except (BuffAuthExpired, BuffRequestBlocked) as exc:
        resolve_checkout(
            "single_purchase_recorded_shipping_prompt_blocked",
            expected_intent_id=checkout_intent_id,
        )
        _mark_committed(exc, unit_price)
        raise
    except Exception as exc:
        update_checkout(
            expected_intent_id=checkout_intent_id,
            stage="shipping_reminder_unknown",
            order_id=str(order_id),
            reason=f"{type(exc).__name__}: {exc}",
            last_error_type=type(exc).__name__,
        )
        if log_fn:
            log_fn(
                f"[Buff]   → 成交已记录；提醒卖家发货结果未知 ({type(exc).__name__})，已停止后续 BUFF 写请求",
                "warn",
            )
        halted = PurchaseWriteResultUnknown(
            "成交已记录，但提醒卖家发货的写请求结果未知",
            order_id=str(order_id),
        )
        _mark_committed(halted, unit_price)
        raise halted from exc
    if not shipping_ok:
        error_lookup = getattr(buff_client, "get_last_offer_error", None)
        reason = error_lookup(order_id) if callable(error_lookup) else "卖家发起报价请求未成功"
        reason = reason or "卖家发起报价请求未成功"
        update_checkout(expected_intent_id=checkout_intent_id,
                        stage="offer_deferred", order_id=str(order_id),
                        reason=reason)
        try:
            remember_app_only_seller(seller_id, order_id, reason,
                                     buyer_offer_failed=buyer_offer_available(config))
            token = str((config.get("notify") or {}).get("pushplus_token") or "").strip()
            if token:
                send_pushplus(token, "BUFF 已付款：自动报价未完成",
                              f"订单 {order_id}，金额 {unit_price:.2f} 元。{reason}。"
                              "未处理的订单会继续跟踪，"
                              "超时失败后自动归档。程序继续筛选其他卖单。", template="txt")
        except Exception as exc:
            if log_fn:
                log_fn(f"[Buff] 报价异常提醒或卖家能力记录未完成 ({type(exc).__name__})", "warn")
        if log_fn:
            log_fn(f"[Buff]   → 订单 {order_id} 已付款，报价待处理: {reason}；保留待收货跟踪，继续筛选其他卖单", "warn")
        resolve_checkout("single_paid_offer_deferred", expected_intent_id=checkout_intent_id)
        return unit_price
    from app.database import mark_offer_started
    mark_offer_started(order_id, guard["run_id"])
    resolve_checkout(
        "single_purchase_recorded",
        expected_intent_id=checkout_intent_id,
    )
    return unit_price


def _same_price_listing(order, snapshot, goods_id, price):
    """The filtered set can hide duplicate IDs. Check uniqueness on the raw snapshot."""
    if any(type(order.get(key)) not in (str, int) or not valid_order_id(str(order[key]))
           for key in ("id", "user_id")):
        return False
    oid = str(order["id"])
    return (sum(str(row.get("id")) == oid for row in snapshot) == 1
            and matches_charge(order, price)
            and preview_matches_request(order, "csgo", goods_id, oid, None))


def _listing_unavailable(preparation):
    if not isinstance(preparation, dict):
        return False
    evidence = preparation.get("payment_capability")
    return (preparation.get("success") is False and preparation.get("created") is False
            and preparation.get("code") == "PAY_METHOD_UNAVAILABLE"
            and preparation.get("can_check_another_listing") is True
            and isinstance(evidence, dict) and evidence.get("eligible") is False
            and evidence.get("reason") == PaymentReason.NOT_CLICKABLE.value)


_PREFLIGHT_NOTICES = {
    PaymentReason.FREE_PAY_ONLY: "该卖单未能确认免人工扣款，本次不创建订单",
    PaymentReason.NOT_CLICKABLE: "该卖单的指定支付渠道不可用，本次不创建订单",
    PaymentReason.CHANNEL_ERROR: "该卖单的支付渠道返回错误，本次不创建订单",
    PaymentReason.INSUFFICIENT_FUNDS: "该支付渠道可用额度不足，本次不创建订单",
    PaymentReason.PREVIEW_MISMATCH: "预检与原购买请求不符，本次不创建订单",
    PaymentReason.FREE_PASSWORD_DISABLED: AUTOPAY_DISABLED,
    PaymentReason.FREE_PASSWORD_MISSING: AUTOPAY_UNVERIFIED,
    PaymentReason.FREE_PASSWORD_INVALID: AUTOPAY_UNVERIFIED,
    PaymentReason.EXTRA_AUTHORIZATION: "该支付渠道需要额外授权，本次不创建订单",
    PaymentReason.AUTHORIZATION_INVALID: "该支付渠道的额外授权状态不明，本次不创建订单",
    PaymentReason.FEE_MISSING: "该支付渠道未提供手续费率，本次不创建订单",
    PaymentReason.FEE_NONZERO: "该支付渠道需要手续费，本次不创建订单",
    PaymentReason.FEE_INVALID: "预检金额或手续费无法核实，本次不创建订单",
}


def _failed_preflight(preparation, log_fn):
    # Do not forward free-form channel errors or URLs to the dashboard or log.
    if not isinstance(preparation, dict) or preparation.get("code") != "PAY_METHOD_UNAVAILABLE":
        return _PurchaseAttempt(_PurchaseAttemptStatus.FAILED, reason="BUFF 购买预检未通过")
    capability = preparation.get("payment_capability")
    cause = capability.get("reason") if isinstance(capability, dict) else None
    notice = _PREFLIGHT_NOTICES.get(cause if isinstance(cause, str) else None,
                                    "该支付渠道暂不可用于自动付款，本次不创建订单")
    get_state().record_payment_notice(notice)
    if log_fn:
        log_fn(f"[BUFF] 付款预检：{notice}", "warn")
    status = (_PurchaseAttemptStatus.SKIP_PAYMENT_UNAVAILABLE if _listing_unavailable(preparation)
              else _PurchaseAttemptStatus.FAILED)
    return _PurchaseAttempt(status, reason=notice)


def lock_and_confirm_payment(
    buff_client: Any,
    item: Dict[str, Any],
    config: dict,
    target_balance: float,
    acc: float,
    is_stop_requested: callable,
    append_purchase: callable,
    log_fn: Optional[Callable[[str, str], None]] = None,
    is_time_allowed: Optional[Callable[[], bool]] = None,
    is_policy_current: Optional[Callable[[], bool]] = None,
    *,
    managed_single: Optional[Callable[..., float]] = None,
) -> Optional[float]:
    def policy_current():
        return is_policy_current is None or bool(is_policy_current())

    if not policy_current():
        return POLICY_CHANGED
    source = config.get("iflow") or {}
    run = config.get("_buy_run") or {}
    platform, route_error = resolve_configured_execution_platform(config)
    app_id, game, game_error = resolve_configured_game(config)
    selected = item.get("execution_platform", item.get("platform", "" if run else "BUFF"))
    if (route_error or game_error or not is_auto_execution_allowed(platform, app_id, "single")
            or str(item.get("app_id", "" if run else 730)) != "730"
            or normalize_platform(selected) != "BUFF"
            or item.get("game", "csgo") != game
            or "BUFF" not in parse_source_platforms(source.get("platforms", "buff"))
            or (run and parse_buff_goods_id(item.get("execution_link")) != item.get("goods_id"))):
        if log_fn:
            log_fn("[Buff] 非 CS2 / BUFF 执行渠道或缺少商品身份，本件未下单", "warn")
        return SKIP_VERIFICATION_FAILED
    if "steamdt_volume" in item or "steam_min_volume_24h" in source:
        status, reason = steam_volume_decision(item.get("daily_volume"), source.get("steam_min_volume_24h", 200))
        if status != "pass":
            if log_fn:
                log_fn(f"[Buff] 购买前核验失败，{reason}", "warn")
            return SKIP_VERIFICATION_FAILED
    buff_cfg = config.get("buff", {})
    game_buff = buff_cfg.get("game", "csgo")
    channel = configured_channel(buff_cfg.get("pay_method", "alipay"))
    if not channel or getattr(buff_client, "single_pay_method", channel) != channel:
        if log_fn:
            log_fn("[Buff] 支付渠道无效或与当前会话不一致，不创建订单", "warn")
        return SKIP_VERIFICATION_FAILED
    tolerance = float(buff_cfg.get("price_tolerance", 0.5))
    goods_id = item["goods_id"]
    name = item["name"]
    plan_price = item.get("_buff_lowest_price") or item.get("min_price")
    try:
        orders_cache_ttl = float(
            config.get("pipeline", {}).get(
                "buff_sell_orders_cache_ttl_seconds",
                BUFF_ORDERS_CACHE_TTL_SECONDS,
            )
        )
    except (TypeError, ValueError):
        orders_cache_ttl = BUFF_ORDERS_CACHE_TTL_SECONDS
    orders_cache_ttl = max(2.0, min(orders_cache_ttl, BUFF_ORDERS_CACHE_TTL_SECONDS))
    orders = item.get("_buff_sell_orders") if _buff_orders_cache_is_fresh(item, orders_cache_ttl) else None
    if orders is None:
        orders = buff_client.get_sell_orders(goods_id, game_buff)
        if orders:
            _cache_buff_sell_orders(item, orders)
        if log_fn:
            log_fn(f"[Buff] 拉取在售 goods_id={goods_id} game={game_buff} → {len(orders or [])} 条", "info")
    else:
        if log_fn:
            log_fn(f"[Buff]   → 复用 {orders_cache_ttl:.1f} 秒 TTL 内的 Buff 卖单数据 → {len(orders)} 条", "info")
    if not orders:
        if log_fn:
            reason = "接口返回 None，可能是网络/鉴权/风控问题" if orders is None else "Buff 当前无在售卖单"
            log_fn(f"[Buff]   → 无法获取 Buff 卖单信息：{reason}，跳过本件", "warn")
        return None
    lowest_price, count_at_lowest = count_lowest_price_orders(orders)
    if lowest_price <= 0 or count_at_lowest <= 0:
        if log_fn:
            log_fn("[Buff]   → 最低价或可购买数量无效，停止本次购买", "warn")
        return None
    if log_fn:
        log_fn(f"[Buff]   → 最低价={lowest_price:.2f} 同价数量={count_at_lowest} 参考价={plan_price} 容忍={tolerance} 累计={acc:.2f} 目标={target_balance}", "info")
    if _affordable_quantity(target_balance, acc, lowest_price) < 1:
        if log_fn:
            log_fn(f"[Buff]   → 累计+本件={acc + lowest_price:.2f} 已达/超过目标，不再锁单", "info")
        return TARGET_REACHED
    if plan_price is not None and lowest_price - plan_price > tolerance:
        if log_fn:
            log_fn(f"[Buff]   → 当前价较参考价超出容忍 (差{lowest_price - plan_price:.2f})，跳过", "warn")
        return None
    market_hash_name = (item.get("steam_market_name") or item.get("name") or "").strip()
    scfg = config.get("pipeline", {})
    max_discount = scfg.get("max_discount") if is_strategy_module_enabled(config, "buy", "guard.max_discount") else None
    sell_pressure_threshold = _parse_threshold(scfg.get("sell_pressure_threshold")) if is_strategy_module_enabled(config, "buy", "guard.sell_pressure") else None
    steam_depth_enabled = is_strategy_module_enabled(config, "buy", "buy.steam_sell_depth")
    need_steam = (
        steam_depth_enabled
        and (
            max_discount is not None
            or scfg.get("max_final_cost_ratio") is not None
            or (sell_pressure_threshold is not None and sell_pressure_threshold > 0 and int(item.get("daily_volume", 0) or 0) > 0)
        )
    )
    cached_steam_data = item.get("_steam_sell_data")
    steam_sell_error = None
    if need_steam:
        if cached_steam_data is not None:
            steam_sell_data = cached_steam_data
        else:
            steam_sell_data, steam_sell_error = _fetch_steam_sell_data(
                market_hash_name, config, app_id=730, return_error=True
            )
        if cached_steam_data is not None and log_fn:
            log_fn("[Buff]   → 复用稳定性阶段已缓存的 Steam 卖单数据", "info")
    else:
        steam_sell_data = None
    ref_price = steam_sell_data.get("smart_price") if steam_sell_data else None
    sell_orders = steam_sell_data.get("sell_orders") if steam_sell_data else None
    if max_discount is not None or scfg.get("max_final_cost_ratio") is not None:
        if ref_price is None or ref_price <= 0:
            if log_fn:
                reason = steam_sell_error or "Steam 卖单为空或智能参考价无效"
                log_fn(f"[Buff]   → 二次验证: 无法获取 Steam 参考价：{reason}，跳过本件", "warn")
            return SKIP_VERIFICATION_FAILED
        ref_price = _adjust_ref_price_for_daily_high(
            market_hash_name, ref_price, config, log_fn, app_id=730
        )
        if not _passes_net_cost(lowest_price, ref_price, scfg, log_fn):
            return SKIP_VERIFICATION_FAILED
        if max_discount is not None:
            max_discount = float(max_discount)
            value_ratio = (lowest_price / ref_price) * STEAM_FEE_FACTOR
            if value_ratio >= max_discount:
                if log_fn:
                    log_fn(f"[Buff]   → 二次验证未通过 (Buff最低价/参考价)×1.15={value_ratio:.4f} 需<{max_discount} (参考价={ref_price:.2f})", "warn")
                return SKIP_VERIFICATION_FAILED
            if log_fn:
                log_fn(f"[Buff]   → 二次验证通过 (Buff最低价/参考价)×1.15={value_ratio:.4f} 参考价={ref_price:.2f}", "info")
    if ref_price and lowest_price > 0:
        item["value_ratio"] = (lowest_price / ref_price) * STEAM_FEE_FACTOR
    n_sell_orders = int(scfg.get("sell_pressure_orders_n", 5) or 5)
    if sell_pressure_threshold is not None and sell_pressure_threshold > 0:
        daily_vol = int(item.get("daily_volume", 0) or 0)
        if daily_vol > 0 and sell_orders:
            pressure = _compute_sell_pressure_from_orders(sell_orders, daily_vol, n_sell_orders)
            if pressure is not None and pressure > sell_pressure_threshold:
                if log_fn:
                    log_fn(f"[Buff]   → 卖压过高 前{n_sell_orders}档总量/日销={pressure:.2f} 阈值={sell_pressure_threshold}，跳过", "warn")
                return None
        elif daily_vol <= 0 and log_fn:
            log_fn("[Buff]   → 卖压检查: 日销量为0，跳过", "info")

    buy_runtime = ((config or {}).get("_strategy_runtime") or {}).get("buy")
    if buy_runtime:
        legacy_safe_enabled = is_strategy_module_enabled(config, "buy", "guard.safe_purchase_limit", default=False)
        hard_cap_enabled = legacy_safe_enabled or is_strategy_module_enabled(config, "buy", "guard.purchase_hard_cap", default=False)
        liquidity_cap_enabled = legacy_safe_enabled or is_strategy_module_enabled(config, "buy", "guard.purchase_liquidity_cap", default=False)
        low_price_guard_enabled = legacy_safe_enabled or is_strategy_module_enabled(config, "buy", "guard.low_price_purchase_guard", default=False)
        held_same_guard_enabled = legacy_safe_enabled or is_strategy_module_enabled(config, "buy", "guard.held_same_item_guard", default=False)
    else:
        hard_cap_enabled = True
        liquidity_cap_enabled = True
        low_price_guard_enabled = True
        held_same_guard_enabled = True

    def _classify_failure(result: Optional[Dict[str, Any]]) -> _PurchaseAttempt:
        if not result:
            return _PurchaseAttempt(
                _PurchaseAttemptStatus.UNKNOWN_AFTER_SEND,
                reason="写请求无响应，服务端结果未知",
            )
        code = str(result.get("code") or "").strip().lower()
        message = str(result.get("msg") or result.get("error") or "").strip().lower()
        failure_text = f"{code} {message}"
        batch_id = str(result.get("batch_id") or "")
        order_id = result.get("order_id")
        if not valid_order_id(order_id):
            order_id = ""
        if code in {"unknown_after_send", "write_result_unknown", "unknown"} or (
            "created" in result and result.get("created") is None
        ):
            return _PurchaseAttempt(
                _PurchaseAttemptStatus.UNKNOWN_AFTER_SEND,
                reason=message or code or "写请求结果未知",
                order_id=order_id,
                batch_id=batch_id,
            )
        if code in {"created_without_pay_url", "created_pending"} or result.get("created") is True:
            return _PurchaseAttempt(
                _PurchaseAttemptStatus.CREATED_NOT_PAID if order_id else _PurchaseAttemptStatus.UNKNOWN_AFTER_SEND,
                reason=message or code or "订单已创建但支付状态未完成",
                order_id=order_id,
                batch_id=batch_id,
            )
        if "cooling_down" in code or "cooling down" in failure_text or "冷却" in failure_text:
            return _PurchaseAttempt(
                _PurchaseAttemptStatus.COOLING_DOWN,
                reason=message or code or "Buff 处于冷却状态",
            )
        if any(token in failure_text for token in ("risk", "captcha", "verify", "verification", "风控", "验证")):
            return _PurchaseAttempt(
                _PurchaseAttemptStatus.RISK,
                reason=message or code or "Buff 返回风控/验证状态",
            )
        if result.get("created") is False:
            return _PurchaseAttempt(
                _PurchaseAttemptStatus.FAILED,
                reason=message or code or "购买请求被明确拒绝",
            )
        # An unrecognised non-OK body is not proof that the server failed to
        # create an order.  Keep the durable gate instead of trying another
        # sell order or candidate.
        return _PurchaseAttempt(
            _PurchaseAttemptStatus.UNKNOWN_AFTER_SEND,
            reason=message or code or "购买接口返回未识别状态，结果未知",
            order_id=order_id,
            batch_id=batch_id,
        )

    def _prepare_purchase_plan(*, refresh=False) -> Optional[_PurchaseAttempt]:
        """Refresh stale quotes and recompute every price-dependent limit."""
        nonlocal orders, lowest_price, count_at_lowest
        # Read holdings first: slow local work must not age a freshly fetched quote.
        held_same = 0
        if market_hash_name and held_same_guard_enabled:
            from app.trading_ledger import purchase_ledger_states
            same_item = [
                row for row in get_purchases()
                if (row.get("name") or "").strip() == market_hash_name
                and (not row.get("app_id") or row["app_id"] == app_id)
                and (not run or not row.get("account_id") or row["account_id"] == run["account_id"])
            ]
            states = purchase_ledger_states([row.get("_db_id") for row in same_item])
            held_same = sum(not states.get(row.get("_db_id"), {}).get("sold") for row in same_item)
        if refresh or not _buff_orders_cache_is_fresh(item, orders_cache_ttl):
            if log_fn:
                log_fn("[Buff]   → 重新核实当前卖单与采购上限", "info")
            fetch_orders = getattr(buff_client, "get_sell_orders", None)
            refreshed_orders = (
                fetch_orders(goods_id, game_buff) if callable(fetch_orders) else None
            )
            if not refreshed_orders:
                if log_fn:
                    log_fn("[Buff]   → 快照过期且刷新失败，本次不发送锁单请求", "warn")
                return _PurchaseAttempt(
                    _PurchaseAttemptStatus.FAILED,
                    reason="卖单快照已过期且刷新失败",
                )
            orders = refreshed_orders
            _cache_buff_sell_orders(item, orders)
            if log_fn:
                refreshed_price, refreshed_count = count_lowest_price_orders(orders)
                log_fn(
                    f"[Buff]   → 已刷新卖单快照 → 最低价={refreshed_price:.2f} 同价数量={refreshed_count}",
                    "info",
                )
        orders = filter_automatable_sellers(orders, allow_buyer_offer=buyer_offer_available(config))
        lowest_price, count_at_lowest = count_lowest_price_orders(orders)
        if lowest_price <= 0 or count_at_lowest <= 0:
            if log_fn:
                log_fn("[Buff]   → 刷新后最低价无效，本次不发送锁单请求", "warn")
            return _PurchaseAttempt(
                _PurchaseAttemptStatus.FAILED,
                reason="刷新后的卖单最低价无效",
            )
        purchase_plan = compute_purchase_limit(
            lowest_price=lowest_price,
            count_at_lowest=count_at_lowest,
            daily_volume=item.get("daily_volume"),
            target_balance=target_balance,
            accumulated_spend=acc,
            held_same_name=held_same,
            hard_cap_enabled=hard_cap_enabled,
            liquidity_cap_enabled=liquidity_cap_enabled,
            low_price_guard_enabled=low_price_guard_enabled,
            held_same_guard_enabled=held_same_guard_enabled,
            hard_qty_cap=scfg.get("safe_purchase_hard_qty_cap", 50),
            liquidity_ratio=scfg.get("safe_purchase_liquidity_ratio", 0.05),
            low_price_threshold=scfg.get("safe_purchase_low_price_threshold", 5.0),
            low_price_penalty=scfg.get("safe_purchase_low_price_penalty", 0.5),
            low_price_hard_cap=scfg.get("safe_purchase_low_price_hard_cap", 30),
        )
        if purchase_plan["status"] == "unavailable":
            if log_fn:
                log_fn(f"[Buff]   → 采购数量规则输入不完整：{purchase_plan['reason']}，本次不发送锁单请求", "warn")
            return _PurchaseAttempt(
                _PurchaseAttemptStatus.SKIP_VERIFICATION_FAILED,
                reason=str(purchase_plan["reason"]),
            )
        if purchase_plan["status"] == "wait":
            return _PurchaseAttempt(
                _PurchaseAttemptStatus.TARGET_REACHED,
                reason="刷新后价格超出剩余预算",
            )
        if plan_price is not None and lowest_price - plan_price > tolerance:
            if log_fn:
                log_fn("[Buff]   → 刷新后价格超出容忍，本次不发送锁单请求", "warn")
            return _PurchaseAttempt(
                _PurchaseAttemptStatus.FAILED,
                reason="刷新后的卖单价格超出容忍",
            )
        if not _passes_net_cost(lowest_price, ref_price, scfg, log_fn):
            return _PurchaseAttempt(
                _PurchaseAttemptStatus.SKIP_VERIFICATION_FAILED,
                reason="刷新后的卖单未通过扣费后成本率复检",
            )
        if max_discount is not None:
            if ref_price is None or ref_price <= 0:
                return _PurchaseAttempt(
                    _PurchaseAttemptStatus.SKIP_VERIFICATION_FAILED,
                    reason="刷新后缺少 Steam 参考价",
                )
            refreshed_ratio = (lowest_price / ref_price) * STEAM_FEE_FACTOR
            if refreshed_ratio >= max_discount:
                if log_fn:
                    log_fn(
                        f"[Buff]   → 刷新后二次验证未通过，比例={refreshed_ratio:.4f} 需<{max_discount}",
                        "warn",
                    )
                return _PurchaseAttempt(
                    _PurchaseAttemptStatus.SKIP_VERIFICATION_FAILED,
                    reason="刷新后的卖单未通过二次验证",
                )
        if ref_price and lowest_price > 0:
            item["value_ratio"] = (lowest_price / ref_price) * STEAM_FEE_FACTOR
        if purchase_plan.get("held_same_name"):
            if log_fn:
                log_fn(
                    f"[Buff]   → 已持有同名(英文) {purchase_plan['held_same_name']} 件，"
                    f"安全上限 {purchase_plan['limit_before_held']} → {purchase_plan['limit_after_held']}",
                    "info",
                )
        if purchase_plan["status"] == "reject" or purchase_plan["limit_after_held"] <= 0:
            if log_fn:
                log_fn("[Buff]   → 安全采购模块限制为0，跳过本件", "warn")
            return _PurchaseAttempt(
                _PurchaseAttemptStatus.SKIP_NO_FAILED,
                reason="安全采购模块限制为0",
            )
        if purchase_plan["planned_quantity"] < 1:
            return _PurchaseAttempt(_PurchaseAttemptStatus.SKIP_NO_FAILED)
        return None

    def _time_window_is_open() -> bool:
        if is_time_allowed is None:
            return True
        try:
            return bool(is_time_allowed())
        except Exception:
            # A broken clock/config callback must suppress a purchase write.
            return False

    def _checkout_interrupted() -> Optional[_PurchaseAttempt]:
        if not policy_current():
            return _PurchaseAttempt(_PurchaseAttemptStatus.POLICY_CHANGED)
        if is_stop_requested() or not _time_window_is_open():
            return _PurchaseAttempt(_PurchaseAttemptStatus.TIME_WINDOW_CLOSED)
        return None

    def _alternate_listing(first, price, preparation, prepare):
        # One more READ only. No new price tier, payment channel, or retry of create_order.
        if (not run or not _listing_unavailable(preparation) or get_unresolved_checkout()
                or not _supports_keyword_argument(prepare, "can_preview")):
            return None
        snapshot = item["_buff_sell_orders"]
        if not _same_price_listing(first, snapshot, goods_id, price):
            return None
        return next((row for row in orders if row is not first
                     and _same_price_listing(row, snapshot, goods_id, price)), None)

    def _try_single_buy() -> _PurchaseAttempt:
        if not policy_current():
            return _PurchaseAttempt(_PurchaseAttemptStatus.POLICY_CHANGED)
        plan_failure = _prepare_purchase_plan()
        if plan_failure is not None:
            return plan_failure
        o = first_order_at_price(orders, lowest_price)
        if not o:
            return _PurchaseAttempt(
                _PurchaseAttemptStatus.FAILED,
                reason="未找到最低价卖单",
            )
        p = float(o.get("price", 0))
        if not _time_window_is_open():
            return _PurchaseAttempt(
                _PurchaseAttemptStatus.TIME_WINDOW_CLOSED,
                reason="购买时间窗已关闭",
            )
        with get_buff_auth_lock():
            with buff_activity_guard():
                if not _time_window_is_open():
                    return _PurchaseAttempt(
                        _PurchaseAttemptStatus.TIME_WINDOW_CLOSED,
                        reason="等待请求锁期间购买时间窗已关闭",
                    )
                _verify_checkout_session(buff_client, game_buff)
                prepared_preview = None
                prepare_single = getattr(buff_client, "prepare_single_buy", None)
                alternate = None
                if callable(prepare_single):
                    preparation = prepare_single(game_buff, goods_id, str(o.get("id") or ""),
                                                 str(o.get("price") or ""))
                    alternate = _alternate_listing(o, p, preparation, prepare_single)
                    if alternate is not None:
                        if interrupted := _checkout_interrupted():
                            return interrupted
                        verify_payment_buyer(buff_client, run, price=p)

                        def can_preview():
                            # Recheck after waiting for the per-account request slot.
                            if _checkout_interrupted() or get_unresolved_checkout():
                                return False
                            verify_payment_buyer(buff_client, run, price=p)
                            return True

                        o = alternate
                        preparation = prepare_single(game_buff, goods_id, str(o["id"]), str(o["price"]),
                                                     can_preview=can_preview)
                if interrupted := _checkout_interrupted():
                    return interrupted
                if callable(prepare_single):
                    if not isinstance(preparation, dict) or preparation.get("success") is not True:
                        return _failed_preflight(preparation, log_fn)
                    prepared_preview = preparation.get("preview")
                    if alternate is not None and (not isinstance(prepared_preview, dict)
                                                  or preparation.get("created") is not False):
                        return _PurchaseAttempt(_PurchaseAttemptStatus.FAILED, reason="同价卖单预检不完整")
                if not run:
                    # A readable session (or even a successful preview) is not
                    # authorization to spend from an untracked budget.
                    raise BuffRequestBlocked("未找到已授权的买入轮次，未创建订单")
                verify_payment_buyer(buff_client, run, price=p)
                if prepared_preview is not None:
                    # Login + preview at the normal request cadence outlive a 3 s quote.
                    # Refresh only the quote; the exact offer already previewed must still win.
                    failure = _prepare_purchase_plan(refresh=True)
                    if failure is not None:
                        return failure
                    matches = [row for row in orders if str(row.get("id")) == str(o.get("id"))]
                    if (not o.get("id") or len(matches) != 1 or lowest_price != p
                            or (alternate is not None and not _same_price_listing(
                                matches[0], item["_buff_sell_orders"], goods_id, p))
                            or str(matches[0].get("user_id")) != str(o.get("user_id"))
                            or Decimal(str(matches[0].get("price"))) != Decimal(str(o.get("price")))):
                        return _PurchaseAttempt(_PurchaseAttemptStatus.FAILED, reason="预检后卖单或价格已变化，未创建订单")
                    if interrupted := _checkout_interrupted():
                        return interrupted
                if not _buff_orders_cache_is_fresh(item, orders_cache_ttl):
                    return _PurchaseAttempt(_PurchaseAttemptStatus.FAILED, reason="预检时卖单已过期，未发送锁单请求")
                # The managed worker uses the identical strategy checks and
                # refreshed listing, but a separate one-shot Alipay cashier.
                if managed_single is not None:
                    if not prepared_preview or channel != 49 or not run:
                        raise BuffRequestBlocked("未核实单件支付宝预检")
                    def still_allowed():
                        if _checkout_interrupted() or not _buff_orders_cache_is_fresh(item, orders_cache_ttl):
                            return False
                        verify_payment_buyer(buff_client, run, price=p)
                        return not is_stop_requested()

                    amount = managed_single(listing=o, refreshed=matches[0], name=market_hash_name,
                                            preview=prepared_preview, market_price=ref_price,
                                            can_create=still_allowed)
                    return _PurchaseAttempt(_PurchaseAttemptStatus.SUCCESS, amount=amount)
                identity = _checkout_credential_identity(buff_client)
                intent = begin_checkout(
                    "single",
                    goods_id,
                    sell_order_id=str(o.get("id") or ""),
                    quantity=1,
                    credential_generation=identity.get(
                        "credential_generation",
                        0,
                    ),
                    credential_fingerprint=str(
                        identity.get("credential_fingerprint") or ""
                    ),
                    price=p,
                    run_id=run.get("run_id", ""),
                    account_id=run.get("account_id", ""),
                    item_name=market_hash_name,
                    seller_id=str(o.get("user_id") or ""),
                    pay_method=channel,
                )
                checkout_intent_id = str(intent["intent_id"])

                def _on_order_created(order_id: str) -> None:
                    nonlocal intent
                    if (not valid_order_id(order_id) or intent.get("order_id")
                            or get_unresolved_checkout() != intent):
                        raise BuffWriteResultUnknown("锁单回调订单号异常或原门禁已变化")
                    intent = update_checkout(
                        expected_intent_id=checkout_intent_id,
                        stage="order_created",
                        order_id=order_id,
                        reason="订单已创建，正在核实自动扣款",
                    )

                if log_fn:
                    log_fn(
                        f"[Buff]   → 锁单 order_id={o.get('id')} price={o.get('price')}",
                        "info",
                    )
                try:
                    lock_order = buff_client.create_order
                    supports_created = _supports_keyword_argument(
                        lock_order, "on_created"
                    )
                    supports_preview = _supports_keyword_argument(
                        lock_order, "preview"
                    )
                    supports_can_create = _supports_keyword_argument(lock_order, "can_create")
                    if supports_created or supports_preview or supports_can_create:
                        optional_kwargs = {}
                        if supports_can_create:
                            def can_create():
                                if not policy_current() or is_stop_requested() or not _time_window_is_open():
                                    return False
                                try:
                                    verify_payment_buyer(buff_client, run, price=p)
                                except ValueError:
                                    return False
                                return not is_stop_requested() and _buff_orders_cache_is_fresh(item, orders_cache_ttl)

                            optional_kwargs["can_create"] = can_create
                        if supports_created:
                            optional_kwargs["on_created"] = _on_order_created
                        if supports_preview:
                            optional_kwargs["preview"] = prepared_preview
                        result = lock_order(
                            game_buff,
                            goods_id,
                            o["id"],
                            o["price"],
                            **optional_kwargs,
                        )
                    else:
                        result = lock_order(
                            game_buff,
                            goods_id,
                            o["id"],
                            o["price"],
                        )
                    if intent.get("order_id") and (
                            not isinstance(result, dict) or result.get("order_id") != intent["order_id"]
                            or not (result.get("success") is True or result.get("created") is True)):
                        raise BuffWriteResultUnknown("锁单结果与已保存的原订单不一致")
                except BuffWriteResultUnknown as e:
                    saved = get_unresolved_checkout() or {}
                    original_id = intent.get("order_id") or saved.get("order_id") or getattr(e, "order_id", "")
                    update_checkout(
                        expected_intent_id=checkout_intent_id,
                        stage="write_result_unknown",
                        order_id=original_id,
                        reason=str(e) or "锁单写请求结果未知",
                        last_error_type=type(e).__name__,
                    )
                    if log_fn:
                        log_fn(f"[Buff]   → 锁单写请求结果未知: {e}", "warn")
                    return _PurchaseAttempt(
                        _PurchaseAttemptStatus.UNKNOWN_AFTER_SEND,
                        reason=str(e) or "锁单写请求结果未知",
                        order_id=original_id,
                    )
                except (BuffAuthExpired, BuffRequestBlocked):
                    if intent.get("order_id"):
                        raise
                    # A failed preflight is blocked before POST.  BUFF's exact
                    # HTTP-200 `Login Required` response is also a verified
                    # application-level rejection, so neither case created an
                    # order and neither should leave a reconciliation gate.
                    resolve_checkout(
                        "auth_rejected_or_blocked_not_created",
                        expected_intent_id=checkout_intent_id,
                    )
                    raise
                except Exception as e:
                    update_checkout(
                        expected_intent_id=checkout_intent_id,
                        stage="write_result_unknown",
                        reason=str(e) or "锁单网络/接口异常",
                        last_error_type=type(e).__name__,
                    )
                    if log_fn:
                        log_fn(f"[Buff]   → 锁单网络/接口异常: {e}", "warn")
                    return _PurchaseAttempt(
                        _PurchaseAttemptStatus.UNKNOWN_AFTER_SEND,
                        reason=str(e) or "锁单网络/接口异常",
                    )
        if not isinstance(result, dict):
            result = None
        if not result or not (result.get("success") or result.get("created") is True):
            attempt = _classify_failure(result)
            if attempt.status in {
                _PurchaseAttemptStatus.UNKNOWN_AFTER_SEND,
                _PurchaseAttemptStatus.CREATED_NOT_PAID,
                _PurchaseAttemptStatus.COOLING_DOWN,
                _PurchaseAttemptStatus.RISK,
            }:
                update_checkout(
                    expected_intent_id=checkout_intent_id,
                    stage=(
                        "order_created_pending"
                        if attempt.status is _PurchaseAttemptStatus.CREATED_NOT_PAID
                        else "write_result_unknown"
                    ),
                    order_id=attempt.order_id,
                    reason=attempt.reason,
                )
            else:
                resolve_checkout(
                    "known_not_created",
                    expected_intent_id=checkout_intent_id,
                )
            if log_fn:
                code_str = result.get('code') if result else '未知'
                msg_str = result.get('msg', '无响应内容') if result else '请求失败或超时'
                log_fn(f"[Buff]   → 锁单失败 code={code_str} msg={msg_str}", "warn")
            return attempt
        order_id = result.get("order_id")
        with buff_activity_guard():
            if not valid_order_id(order_id) or get_unresolved_checkout() != intent:
                reason = "锁单订单号异常或原订单已变化"
                update_checkout(expected_intent_id=checkout_intent_id, stage="write_result_unknown",
                                reason=reason)
                return _PurchaseAttempt(_PurchaseAttemptStatus.UNKNOWN_AFTER_SEND, reason=reason)
            checkout = update_checkout(expected_intent_id=checkout_intent_id, order_id=order_id,
                                       stage="order_created_pending", reason="正在核实自动扣款")
        try:
            proof = _poll_single_order_payment(buff_client, game_buff, checkout, is_stop_requested)
        except BuffRateLimited as exc:
            update_checkout(expected_intent_id=checkout_intent_id,
                            next_check_at=time.time() + max(60, exc.retry_after))
            raise
        except (BuffAuthExpired, BuffRequestBlocked):
            raise
        except Exception as exc:
            proof = None
            if log_fn:
                log_fn(f"[Buff] 订单状态暂不可读 ({type(exc).__name__})，保留原订单", "warn")
        with get_buff_auth_lock(), buff_activity_guard(), current_account_guard():
            if not payment_matches(buff_client, checkout, proof, game_buff):
                reason = hold_unconfirmed_payment(checkout, proof) or "暂未核实付款及归属，后台仅核对原订单，不会重复下单"
                return _PurchaseAttempt(
                    _PurchaseAttemptStatus.CREATED_NOT_PAID,
                    reason=reason,
                    order_id=order_id,
                )
            if proof.get("closed") is True:
                resolve_checkout("single_order_verified_closed", expected_intent_id=checkout_intent_id)
                return _PurchaseAttempt(_PurchaseAttemptStatus.SKIP_NO_FAILED)
            checkout = update_checkout(expected_intent_id=checkout_intent_id, stage="payment_verified",
                                       reason="已核实自动付款，正在记账")
            paid = record_verified_purchase(
                buff_client, item, config, checkout, proof, append_purchase, log_fn, game_buff,
                market_price=ref_price,
            )
            return _PurchaseAttempt(_PurchaseAttemptStatus.SUCCESS, amount=paid, order_id=order_id)

    def _finish_attempt(attempt: _PurchaseAttempt) -> Optional[float]:
        if attempt.status is _PurchaseAttemptStatus.POLICY_CHANGED:
            return POLICY_CHANGED
        if attempt.status is _PurchaseAttemptStatus.SUCCESS:
            return attempt.amount
        if attempt.status is _PurchaseAttemptStatus.UNKNOWN_AFTER_SEND:
            raise PurchaseWriteResultUnknown(
                attempt.reason or "BUFF 写请求结果未知，已停止后续购买",
                order_id=attempt.order_id,
                batch_id=attempt.batch_id,
            )
        if attempt.status is _PurchaseAttemptStatus.CREATED_NOT_PAID:
            raise PurchaseOrderCreatedPending(
                attempt.reason or "BUFF 订单已创建但未完成，已停止后续购买",
                order_id=attempt.order_id,
                batch_id=attempt.batch_id,
            )
        if attempt.status is _PurchaseAttemptStatus.COOLING_DOWN:
            raise PurchaseCoolingDown(
                attempt.reason or "Buff Cooling Down，已停止后续购买请求",
            )
        if attempt.status is _PurchaseAttemptStatus.RISK:
            raise BuffVerificationRequired(
                attempt.reason or "Buff 返回风控/验证状态，已停止后续购买请求"
            )
        if not policy_current():
            return POLICY_CHANGED
        if attempt.status is _PurchaseAttemptStatus.TIME_WINDOW_CLOSED:
            return TIME_WINDOW_CLOSED
        if attempt.status is _PurchaseAttemptStatus.TARGET_REACHED:
            return TARGET_REACHED
        if attempt.status is _PurchaseAttemptStatus.SKIP_PAYMENT_UNAVAILABLE:
            return SKIP_PAYMENT_UNAVAILABLE if run else None
        if attempt.status is _PurchaseAttemptStatus.SKIP_NO_FAILED:
            return SKIP_NO_FAILED
        if attempt.status is _PurchaseAttemptStatus.SKIP_VERIFICATION_FAILED:
            return SKIP_VERIFICATION_FAILED
        return None

    return _finish_attempt(_try_single_buy())
