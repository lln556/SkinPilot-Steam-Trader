from dataclasses import dataclass
from enum import Enum
import math
import re
from typing import Any, Dict, List, Mapping, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

DEFAULT_EXECUTION_PLATFORM = "BUFF"
CS2_APP_ID = 730
DOTA2_APP_ID = 570

APP_ID_TO_GAME: Mapping[int, str] = {
    CS2_APP_ID: "csgo",
    DOTA2_APP_ID: "dota2",
}

GAME_ALIAS_TO_APP_ID: Mapping[str, int] = {
    "730": CS2_APP_ID,
    "csgo": CS2_APP_ID,
    "cs2": CS2_APP_ID,
    "cs:go": CS2_APP_ID,
    "cs": CS2_APP_ID,
    "counter-strike 2": CS2_APP_ID,
    "counter-strike: global offensive": CS2_APP_ID,
    "570": DOTA2_APP_ID,
    "dota2": DOTA2_APP_ID,
    "dota 2": DOTA2_APP_ID,
    "dota": DOTA2_APP_ID,
}

_APP_ID_KEYS = ("appId", "app_id", "appid")
_GAME_KEYS = ("game", "gameName", "gameCode")
_BUFF_GOODS_PATH_RE = re.compile(r"^/goods/(\d+)(?:/|$)")
_EXTERNAL_URL_ID_RE = re.compile(r"/(?:goods|item|items|sku|product|template)/(\d+)(?:/|$)")


class CapabilityStatus(str, Enum):
    COMPARE_ONLY = "compare_only"
    UNVERIFIED = "unverified"
    AUTO_ENABLED = "auto_enabled"


EXECUTION_CAPABILITIES: Mapping[Tuple[str, int, str], CapabilityStatus] = {
    ("BUFF", CS2_APP_ID, "single"): CapabilityStatus.AUTO_ENABLED,
    ("BUFF", CS2_APP_ID, "batch"): CapabilityStatus.UNVERIFIED,
    ("BUFF", DOTA2_APP_ID, "single"): CapabilityStatus.UNVERIFIED,
    ("BUFF", DOTA2_APP_ID, "batch"): CapabilityStatus.UNVERIFIED,
    ("C5", CS2_APP_ID, "single"): CapabilityStatus.COMPARE_ONLY,
    ("YOUPIN", CS2_APP_ID, "single"): CapabilityStatus.COMPARE_ONLY,
    ("ECO", CS2_APP_ID, "single"): CapabilityStatus.COMPARE_ONLY,
}


@dataclass(frozen=True)
class GameIdentity:
    app_id: Optional[int]
    game: str
    status: str
    reason: str = ""


def normalize_platform(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip().upper()


def parse_source_platforms(raw: Any) -> List[str]:
    if raw is None:
        return [DEFAULT_EXECUTION_PLATFORM]
    if isinstance(raw, str):
        tokens = raw.replace("-", ",").split(",")
    elif isinstance(raw, (list, tuple)):
        tokens = raw
    else:
        return [DEFAULT_EXECUTION_PLATFORM]
    out: List[str] = []
    seen = set()
    for token in tokens:
        name = normalize_platform(token)
        if name and name not in seen:
            seen.add(name)
            out.append(name)
    return out


def get_execution_capability(
    platform: Any,
    app_id: Optional[int],
    order_type: str = "single",
) -> CapabilityStatus:
    norm_platform = normalize_platform(platform)
    norm_app_id = parse_app_id(app_id)
    if not norm_platform or norm_app_id is None:
        return CapabilityStatus.UNVERIFIED
    return EXECUTION_CAPABILITIES.get(
        (norm_platform, norm_app_id, (order_type or "").strip().lower()),
        CapabilityStatus.UNVERIFIED,
    )


def is_auto_execution_allowed(
    platform: Any,
    app_id: Optional[int],
    order_type: str = "single",
) -> bool:
    return get_execution_capability(platform, app_id, order_type) is CapabilityStatus.AUTO_ENABLED


def parse_app_id(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isascii() and text.isdigit():
            parsed = int(text)
            return parsed if parsed > 0 else None
    return None


def parse_game_value(value: Any) -> Optional[int]:
    app_id = parse_app_id(value)
    if app_id is not None:
        return app_id
    if not isinstance(value, str):
        return None
    normalized = " ".join(value.strip().lower().split())
    if not normalized:
        return None
    return GAME_ALIAS_TO_APP_ID.get(normalized)


def parse_positive_float(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) and parsed > 0 else None


def parse_buff_goods_id(url: Any) -> int:
    if not isinstance(url, str) or not url.strip():
        return 0
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if host != "buff.163.com" and not host.endswith(".buff.163.com"):
        return 0
    match = _BUFF_GOODS_PATH_RE.match(parsed.path or "")
    return int(match.group(1)) if match else 0


def parse_external_id_from_url(platform: str, url: Any) -> str:
    if normalize_platform(platform) == "BUFF":
        gid = parse_buff_goods_id(url)
        return str(gid) if gid > 0 else ""
    if not isinstance(url, str) or not url.strip():
        return ""
    parsed = urlparse(url.strip())
    if not parsed.hostname:
        return ""
    match = _EXTERNAL_URL_ID_RE.search(parsed.path or "")
    if match:
        return match.group(1)
    query = parse_qs(parsed.query, keep_blank_values=False)
    for key in ("goods_id", "goodsId", "item_id", "itemId", "product_id", "productId", "id"):
        vals = query.get(key)
        if vals and vals[0].strip().isascii() and vals[0].strip().isdigit():
            return vals[0].strip()
    return ""


def parse_steam_listing_app_id(url: Any) -> Tuple[Optional[int], bool]:
    if url is None:
        return None, False
    if not isinstance(url, str):
        return None, True
    raw = url.strip()
    if not raw:
        return None, False
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if host not in {"steamcommunity.com", "www.steamcommunity.com"}:
        return None, True
    parts = [p for p in (parsed.path or "").split("/") if p]
    if len(parts) < 4 or parts[0] != "market" or parts[1] != "listings":
        return None, True
    app_id = parse_app_id(parts[2])
    name = unquote(parts[3]).strip()
    if app_id is None or not name:
        return None, True
    return app_id, False


def parse_platform_url_game(url: Any) -> Tuple[Optional[int], bool]:
    if url is None:
        return None, False
    if not isinstance(url, str):
        return None, True
    raw = url.strip()
    if not raw:
        return None, False
    parsed = urlparse(raw)
    query = parse_qs(parsed.query, keep_blank_values=True)
    observed = set()
    for key in ("game", "appId", "app_id", "appid"):
        if key not in query:
            continue
        for val in query[key]:
            parsed_id = parse_game_value(val)
            if parsed_id is None:
                return None, True
            observed.add(parsed_id)
    host = (parsed.hostname or "").lower()
    if host == "buff.163.com" or host.endswith(".buff.163.com"):
        parts = [p for p in (parsed.path or "").split("/") if p]
        if len(parts) >= 2 and parts[0] == "market" and parts[1].lower() in GAME_ALIAS_TO_APP_ID:
            observed.add(GAME_ALIAS_TO_APP_ID[parts[1].lower()])
    if len(observed) > 1:
        return None, True
    return (next(iter(observed)), False) if observed else (None, False)


def _collect_mapping_game_signals(mapping: Mapping[str, Any], observed: set) -> Optional[str]:
    for key in _APP_ID_KEYS:
        if key in mapping:
            parsed = parse_app_id(mapping.get(key))
            if parsed is None:
                return f"无效的 {key}"
            observed.add(parsed)
    for key in _GAME_KEYS:
        if key in mapping:
            parsed = parse_game_value(mapping.get(key))
            if parsed is None:
                return f"无效的 {key}"
            observed.add(parsed)
    return None


def resolve_steamdt_game_identity(item: Any) -> GameIdentity:
    if not isinstance(item, Mapping):
        return GameIdentity(None, "", "invalid", "行情记录格式无效")
    observed = set()
    err = _collect_mapping_game_signals(item, observed)
    if err:
        return GameIdentity(None, "", "invalid", err)
    plist = item.get("platformList")
    if isinstance(plist, list):
        for entry in plist:
            if not isinstance(entry, Mapping):
                continue
            err = _collect_mapping_game_signals(entry, observed)
            if err:
                return GameIdentity(None, "", "invalid", err)
            enum_val = normalize_platform(entry.get("platformEnum"))
            link_url = entry.get("linkUrl")
            if enum_val == "STEAM":
                url_app_id, invalid = parse_steam_listing_app_id(link_url)
                if invalid:
                    return GameIdentity(None, "", "invalid", "Steam 链接缺少有效游戏标识")
                if url_app_id is not None:
                    observed.add(url_app_id)
            else:
                url_app_id, invalid = parse_platform_url_game(link_url)
                if invalid:
                    return GameIdentity(None, "", "invalid", "平台链接包含无效游戏标识")
                if url_app_id is not None:
                    observed.add(url_app_id)
    if len(observed) > 1:
        ids = ", ".join(str(v) for v in sorted(observed))
        return GameIdentity(None, "", "conflict", f"游戏身份冲突 ({ids})")
    if not observed:
        return GameIdentity(None, "", "unknown", "缺少可验证的游戏身份")
    app_id = next(iter(observed))
    return GameIdentity(app_id, APP_ID_TO_GAME.get(app_id, ""), "verified")


def resolve_configured_execution_platform(config: Optional[Mapping[str, Any]]) -> Tuple[str, Optional[str]]:
    if not isinstance(config, Mapping):
        return DEFAULT_EXECUTION_PLATFORM, None
    found = set()
    sections = (
        config.get("pipeline"),
        config.get("buff"),
        config.get("steamdt"),
        config.get("iflow"),
        config,
    )
    for section in sections:
        if not isinstance(section, Mapping) or "execution_platform" not in section:
            continue
        raw = section.get("execution_platform")
        platform = normalize_platform(raw)
        if not platform:
            return "", "执行平台配置无效"
        found.add(platform)
    if not found:
        return DEFAULT_EXECUTION_PLATFORM, None
    if len(found) > 1:
        return "", f"执行平台配置冲突 ({', '.join(sorted(found))})"
    return next(iter(found)), None


def resolve_configured_game(config: Optional[Mapping[str, Any]]) -> Tuple[Optional[int], str, Optional[str]]:
    if not isinstance(config, Mapping):
        return CS2_APP_ID, APP_ID_TO_GAME[CS2_APP_ID], None
    found = set()
    sections = (
        config.get("buff"),
        config.get("pipeline"),
        config.get("steamdt"),
        config.get("iflow"),
    )
    for section in sections:
        if not isinstance(section, Mapping):
            continue
        for key in ("game", "app_id", "appId", "appid"):
            if key not in section:
                continue
            parsed = parse_game_value(section.get(key))
            if parsed is None:
                return None, "", f"配置项 {key} 的游戏身份无效"
            found.add(parsed)
    if not found:
        return CS2_APP_ID, APP_ID_TO_GAME[CS2_APP_ID], None
    if len(found) > 1:
        ids = ", ".join(str(v) for v in sorted(found))
        return None, "", f"游戏配置冲突 ({ids})"
    app_id = next(iter(found))
    return app_id, APP_ID_TO_GAME.get(app_id, ""), None


def serialize_platform_quotes(raw_quotes: Any) -> Dict[str, Dict[str, Any]]:
    if not isinstance(raw_quotes, dict):
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for key, value in raw_quotes.items():
        norm = normalize_platform(key)
        if not norm:
            continue
        if hasattr(value, "to_dict") and callable(value.to_dict):
            out[norm] = value.to_dict()
        elif isinstance(value, dict):
            out[norm] = dict(value)
    return out


def resolve_row_game_identity(
    row: Any,
    configured_app_id: int,
    configured_game: str,
) -> Tuple[Optional[int], str, str, Optional[str]]:
    from .models import SteamDTRow

    is_steamdt_row = isinstance(row, SteamDTRow)
    is_external = (
        is_steamdt_row
        or getattr(row, "source", None) == "steamdt"
        or hasattr(row, "platform_quotes")
    )
    status = getattr(row, "game_identity_status", None)
    if status not in (None, "") and status != "verified":
        return None, "", "", "game_invalid"

    observed = set()
    has_explicit_game_attr = False
    for key in _APP_ID_KEYS:
        if is_steamdt_row:
            val = getattr(row, key, None)
            if val is None:
                continue
        elif hasattr(row, key):
            has_explicit_game_attr = True
            val = getattr(row, key)
        else:
            continue
        parsed = parse_app_id(val)
        if parsed is None:
            return None, "", "", "game_invalid"
        observed.add(parsed)

    for key in _GAME_KEYS:
        if is_steamdt_row:
            val = getattr(row, key, "")
            if val in (None, ""):
                continue
        elif hasattr(row, key):
            has_explicit_game_attr = True
            val = getattr(row, key)
        else:
            continue
        parsed = parse_game_value(val)
        if parsed is None:
            return None, "", "", "game_invalid"
        observed.add(parsed)

    steam_app_id, steam_invalid = parse_steam_listing_app_id(getattr(row, "steam_link", None) or "")
    if steam_invalid:
        return None, "", "", "game_invalid"
    if steam_app_id is not None:
        observed.add(steam_app_id)

    platform_app_id, platform_invalid = parse_platform_url_game(getattr(row, "platform", None) or "")
    if platform_invalid:
        return None, "", "", "game_invalid"
    if platform_app_id is not None:
        observed.add(platform_app_id)

    if len(observed) > 1:
        return None, "", "", "game_conflict"
    if len(observed) == 1:
        resolved_app_id = next(iter(observed))
        if resolved_app_id != configured_app_id:
            return None, "", "", "game_mismatch"
        return resolved_app_id, APP_ID_TO_GAME.get(resolved_app_id, ""), "external_verified", None
    if is_external or has_explicit_game_attr:
        return None, "", "", "game_unknown"
    return configured_app_id, configured_game, "internal_fixture", None


def validate_row_execution_quote(
    row: Any,
    configured_platform: str,
) -> Tuple[Optional[float], str, Dict[str, Dict[str, Any]], Optional[str]]:
    row_exec_platform = getattr(row, "execution_platform", None)
    if row_exec_platform is not None and normalize_platform(row_exec_platform) != configured_platform:
        return None, "", {}, "platform_mismatch"
    if getattr(row, "platform_conflict", False):
        return None, "", {}, "platform_conflict"
    quotes = serialize_platform_quotes(getattr(row, "platform_quotes", None))
    platform_link = (getattr(row, "platform", "") or "").strip()
    price = parse_positive_float(getattr(row, "min_price", 0))
    if quotes:
        exec_quote = quotes.get(configured_platform)
        if exec_quote is None:
            return None, "", quotes, "buff_missing"
        quote_price = parse_positive_float(exec_quote.get("price"))
        quote_link = (exec_quote.get("link_url") or "").strip()
        if quote_price is None or not quote_link:
            return None, "", quotes, "buff_missing"
        if (
            price is None
            or not math.isclose(price, quote_price, rel_tol=1e-9, abs_tol=1e-6)
            or platform_link != quote_link
        ):
            return None, "", quotes, "platform_conflict"
    if price is None:
        return None, platform_link, quotes, "invalid_price"
    return price, platform_link, quotes, None
