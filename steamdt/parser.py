import math
from typing import Any, Dict, List, Optional, Tuple

from .models import PlatformQuote, SteamDTRow
from .routing import (
    APP_ID_TO_GAME,
    normalize_platform,
    parse_app_id,
    parse_buff_goods_id,
    parse_external_id_from_url,
    parse_game_value,
    parse_platform_url_game,
    parse_positive_float,
    resolve_steamdt_game_identity,
)

_STEAM_FEE_FACTOR = 1.15
_EXPLICIT_ID_KEYS = ("goodsId", "goods_id", "itemId", "item_id", "productId", "product_id", "id")


def _parse_sell_num(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isascii() and text.isdigit():
            return int(text)
    return None


def _extract_entry_external_id(platform: str, entry: Dict[str, Any], link_url: str) -> Tuple[str, bool]:
    explicit_id = ""
    for key in _EXPLICIT_ID_KEYS:
        raw = entry.get(key)
        if raw is None or isinstance(raw, bool):
            continue
        text = str(raw).strip()
        if text and text != "0":
            explicit_id = text
            break
    url_id = parse_external_id_from_url(platform, link_url)
    if explicit_id and url_id and explicit_id != url_id:
        return "", True
    return explicit_id or url_id, False


def _entry_game(entry: Dict[str, Any], link_url: str) -> Tuple[Optional[int], str]:
    app_id = None
    for key in ("appId", "app_id", "appid"):
        if key in entry:
            app_id = parse_app_id(entry.get(key))
            break
    if app_id is None:
        for key in ("game", "gameName", "gameCode"):
            if key in entry:
                app_id = parse_game_value(entry.get(key))
                break
    if app_id is None:
        url_app_id, invalid = parse_platform_url_game(link_url)
        if not invalid:
            app_id = url_app_id
    return app_id, APP_ID_TO_GAME.get(app_id, "") if app_id is not None else ""


def _build_platform_quote(
    platform: str,
    entry: Dict[str, Any],
    default_update_time: str,
) -> Tuple[PlatformQuote, bool]:
    price_val = parse_positive_float(entry.get("price"))
    price_str = str(entry.get("price")).strip() if price_val is not None else ""
    link_url = entry.get("linkUrl").strip() if isinstance(entry.get("linkUrl"), str) else ""
    update_raw = entry.get("updateTime") if entry.get("updateTime") is not None else entry.get("update_time")
    update_time = str(update_raw) if update_raw not in (None, "") else default_update_time
    external_id, id_conflict = _extract_entry_external_id(platform, entry, link_url)
    sell_rate_val = parse_positive_float(entry.get("sellRate"))
    buy_rate_val = parse_positive_float(entry.get("purchaseRate"))
    app_id, game = _entry_game(entry, link_url)
    quote = PlatformQuote(
        platform=platform,
        price=price_str,
        link_url=link_url,
        update_time=update_time,
        external_id=external_id,
        sell_num=_parse_sell_num(entry.get("sellNum")),
        sell_ratio=str(entry.get("sellRate")).strip() if sell_rate_val is not None else "",
        buy_ratio=str(entry.get("purchaseRate")).strip() if buy_rate_val is not None else "",
        app_id=app_id,
        game=game,
    )
    return quote, id_conflict


def _quotes_conflict(existing: PlatformQuote, incoming: PlatformQuote) -> bool:
    return (
        existing.price != incoming.price
        or existing.link_url != incoming.link_url
        or existing.external_id != incoming.external_id
    )


def _resolve_ratio(
    explicit_ratio: str,
    item_ratio: Any,
    target_price: Optional[float],
    steam_ref_price: Optional[float],
    can_use_item_ratio: bool,
) -> str:
    if explicit_ratio:
        return explicit_ratio
    if can_use_item_ratio:
        item_val = parse_positive_float(item_ratio)
        if item_val is not None:
            return str(item_ratio).strip()
    if target_price is not None and steam_ref_price is not None:
        computed = (target_price * _STEAM_FEE_FACTOR) / steam_ref_price
        if math.isfinite(computed) and computed > 0:
            return f"{computed:.6f}".rstrip("0").rstrip(".")
    return "0"


def parse_response(
    result: dict,
    target_platform: str = "BUFF",
    *,
    source_platforms: Optional[List[str]] = None,
) -> List[SteamDTRow]:
    if not isinstance(result, dict) or not result.get("success"):
        return []
    data = result.get("data") or []
    if not isinstance(data, list):
        return []
    exec_platform = normalize_platform(target_platform)
    normalized_sources = [normalize_platform(p) for p in (source_platforms or []) if normalize_platform(p)]
    rows: List[SteamDTRow] = []
    for i, item in enumerate(data, 1):
        if not isinstance(item, dict):
            continue
        identity = resolve_steamdt_game_identity(item)
        plist = item.get("platformList") if isinstance(item.get("platformList"), list) else []
        default_update_time = str(item.get("updateTime", "") or "")
        platform_quotes: Dict[str, PlatformQuote] = {}
        conflicted_platforms = set()
        steam_entry: Optional[Dict[str, Any]] = None
        steam_link = ""

        for entry in plist:
            if not isinstance(entry, dict):
                continue
            enum_val = normalize_platform(entry.get("platformEnum"))
            if not enum_val:
                continue
            if enum_val == "STEAM":
                steam_entry = entry
                if isinstance(entry.get("linkUrl"), str) and entry.get("linkUrl").strip():
                    steam_link = entry.get("linkUrl").strip()
                continue
            quote, id_conflict = _build_platform_quote(enum_val, entry, default_update_time)
            if id_conflict:
                conflicted_platforms.add(enum_val)
            if enum_val in platform_quotes:
                if _quotes_conflict(platform_quotes[enum_val], quote):
                    conflicted_platforms.add(enum_val)
            else:
                platform_quotes[enum_val] = quote

        target_conflict = exec_platform in conflicted_platforms
        target_quote = platform_quotes.get(exec_platform) if (exec_platform and not target_conflict) else None

        steam_sell_price = parse_positive_float(
            steam_entry.get("price") if steam_entry else item.get("steamPrice")
        )
        steam_bid_price = parse_positive_float(steam_entry.get("biddingPrice")) if steam_entry else None

        if target_quote is not None:
            target_price = parse_positive_float(target_quote.price)
            link_ok = (
                parse_buff_goods_id(target_quote.link_url) > 0
                if exec_platform == "BUFF"
                else bool(target_quote.link_url)
            )
            if target_price is not None and link_ok:
                min_price_str = target_quote.price
                platform_link = target_quote.link_url
                external_id = target_quote.external_id
                item_platform_price = parse_positive_float(item.get("platformPrice"))
                only_platform = len(platform_quotes) == 1
                price_matches_item = (
                    item_platform_price is not None
                    and math.isclose(item_platform_price, target_price, rel_tol=1e-9, abs_tol=1e-6)
                )
                can_use_item_ratio = only_platform or price_matches_item
                sell_ratio = _resolve_ratio(
                    target_quote.sell_ratio,
                    item.get("sellRate"),
                    target_price,
                    steam_sell_price,
                    can_use_item_ratio,
                )
                buy_ratio = _resolve_ratio(
                    target_quote.buy_ratio,
                    item.get("purchaseRate"),
                    target_price,
                    steam_bid_price,
                    can_use_item_ratio,
                )
            else:
                min_price_str = "0"
                platform_link = ""
                external_id = ""
                sell_ratio = "0"
                buy_ratio = "0"
        else:
            min_price_str = "0"
            platform_link = ""
            external_id = ""
            sell_ratio = "0"
            buy_ratio = "0"

        safe_buy_ratio = buy_ratio if buy_ratio != "0" else sell_ratio
        rows.append(
            SteamDTRow(
                index=str(i),
                name=item.get("marketHashName", "") if isinstance(item.get("marketHashName"), str) else "",
                volume=str(item.get("transactionCount", 0)),
                min_price=min_price_str,
                sell_ratio=sell_ratio,
                buy_ratio=buy_ratio,
                safe_buy_ratio=safe_buy_ratio,
                recent_ratio=sell_ratio,
                platform=platform_link,
                steam_link=steam_link,
                update_time=default_update_time,
                name_cn=item.get("name", "") if isinstance(item.get("name"), str) else "",
                steam_price=float(steam_sell_price or 0.0),
                profit_amount=float(item.get("profitAmount", 0) or 0),
                app_id=identity.app_id,
                game=identity.game,
                game_identity_status=identity.status,
                game_identity_reason=identity.reason,
                execution_platform=exec_platform,
                external_id=external_id,
                source_platforms=list(normalized_sources),
                platform_quotes=platform_quotes,
                platform_conflict=target_conflict,
                source="steamdt",
            )
        )
    return rows
