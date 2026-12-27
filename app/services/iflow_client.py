import math
from typing import Any, Dict, List, Optional

from steamdt.routing import (
    DEFAULT_EXECUTION_PLATFORM,
    normalize_platform,
    parse_source_platforms,
    resolve_configured_execution_platform,
)

steamdt_fetch_timeout = 15
steamdt_retry_attempts = 3

_SORT_BY_TO_SALE_PLAN = {
    "sell": "STEAM_SELL_PRICE",
    "buy": "STEAM_PURCHASE_PRICE",
}


def _resolve_fetch_target_platform(params: Dict[str, Any]) -> str:
    has_exec = "execution_platform" in params
    has_target = "target_platform" in params
    if has_exec and has_target:
        exec_plat = normalize_platform(params.get("execution_platform"))
        target_plat = normalize_platform(params.get("target_platform"))
        return exec_plat if exec_plat and exec_plat == target_plat else ""
    if has_exec:
        return normalize_platform(params.get("execution_platform"))
    if has_target:
        return normalize_platform(params.get("target_platform"))
    return DEFAULT_EXECUTION_PLATFORM


def _row_dedup_key(row: Any) -> Optional[tuple]:
    name = (getattr(row, "name", None) or "").strip()
    steam_link = (getattr(row, "steam_link", None) or "").strip()
    platform_link = (getattr(row, "platform", None) or "").strip()
    identity = name or steam_link or platform_link
    if not identity:
        return None
    app_id = getattr(row, "app_id", None)
    game = (getattr(row, "game", None) or "").strip().lower()
    game_status = (getattr(row, "game_identity_status", None) or "").strip().lower()
    exec_platform = normalize_platform(getattr(row, "execution_platform", ""))
    external_id = (getattr(row, "external_id", None) or "").strip()
    return (exec_platform, app_id, game, game_status, identity, external_id)


class IflowClient:

    def __init__(self, timeout_sec: int = steamdt_fetch_timeout) -> None:
        self._timeout = timeout_sec

    def fetch(self, params: Optional[Dict[str, Any]] = None, headless: bool = True) -> List[Any]:
        from steamdt.fetcher import fetch_steamdt_data
        from steamdt.models import SteamDTQueryParams

        p = params or {}
        platform_raw = p.get("platforms", p.get("platform_list", "buff"))
        platform_list = parse_source_platforms(platform_raw)

        query = SteamDTQueryParams(
            page=int(p.get("page_num", p.get("page", 1))),
            page_size=int(p.get("page_size", 200)),
            type=p.get("type", "swap"),
            want_to_get=p.get("want_to_get", "STEAM_BALANCE"),
            purchase_plan=p.get("purchase_plan", ""),
            sale_plan=p.get("sale_plan", "STEAM_SELL_PRICE"),
            min_sell_price=str(p.get("min_price", p.get("min_sell_price", "1"))),
            max_sell_price=int(p.get("max_price", p.get("max_sell_price", 5000))),
            min_transaction_count=str(p.get("min_volume", p.get("min_transaction_count", "20"))),
            platform_list=platform_list,
            currency=p.get("currency", "CNY"),
            language=p.get("language", "zh_CN"),
        )

        target = _resolve_fetch_target_platform(p)

        return fetch_steamdt_data(
            query,
            timeout=float(self._timeout),
            attempts=steamdt_retry_attempts,
            target_platform=target,
            source_platforms=platform_list,
        )


_PRICE_BREAKS = (2, 3, 5, 10, 20, 50, 100, 500)


def price_bands(source: dict):
    low = float(source.get("min_price", 1))
    high = int(source.get("max_price", 5000))
    if low > high:
        raise ValueError("SteamDT 最低价不能高于最高价")
    if low.is_integer():
        low = int(low)
    edges = [low, *(v for v in _PRICE_BREAKS if low < v < high), high]
    return zip(edges, edges[1:])


def fetch_iflow_rows(config: dict) -> List[Any]:
    """Merge one page per price band before the strategy applies its global top N."""
    source = config.get("steamdt") or config.get("iflow", {})
    client = IflowClient(timeout_sec=int(source.get("fetch_timeout", steamdt_fetch_timeout)))
    sort_by = (source.get("sort_by") or "").strip()
    sale_plan = _SORT_BY_TO_SALE_PLAN.get(sort_by) or source.get("sale_plan") or "STEAM_SELL_PRICE"
    execution_platform, platform_err = resolve_configured_execution_platform(config)
    params = {
        **source,
        "page_num": 1,
        "min_volume": source.get("min_volume", 20),
        "sale_plan": sale_plan,
        "execution_platform": "" if platform_err else execution_platform,
    }
    unique = {}
    for lower, upper in price_bands(source):
        batch = client.fetch({**params, "min_price": lower, "max_price": upper})
        for row in batch:
            key = _row_dedup_key(row)
            if key and (key not in unique or (not unique[key].platform and row.platform)):
                unique[key] = row

    def ratio(row):
        try:
            value = float(row.buy_ratio if sale_plan == "STEAM_PURCHASE_PRICE" else row.sell_ratio)
        except (TypeError, ValueError):
            return math.inf
        return value if value > 0 and math.isfinite(value) else math.inf

    return sorted(unique.values(), key=ratio)
