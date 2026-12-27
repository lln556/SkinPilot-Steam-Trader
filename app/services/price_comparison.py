"""Read-only CS2 price comparison, isolated from the BUFF purchase pipeline."""
import time
from dataclasses import dataclass
from decimal import Decimal

from app.decision_buy import candidate_keyword_match
from app.services.iflow_client import price_bands
from app.services.market_quotes import Quote, fen, official_quotes, quote
from steamdt.fetcher import fetch_ranking
from steamdt.models import SteamDTQueryParams
from steamdt.routing import (
    APP_ID_TO_GAME,
    CS2_APP_ID,
    normalize_platform,
    parse_steam_listing_app_id,
    resolve_steamdt_game_identity,
)
from utils.money import (MAX_FINAL_COST_RATIO, STEAM_FEE_FACTOR, buyer_total_minor,
                         final_cost_check, seller_for_budget_minor)


@dataclass
class Candidate:
    name: str
    title: str
    updated: int
    steam_updated: int
    reference: int | None
    quotes: dict[str, Quote]
    app_id: int = CS2_APP_ID
    game: str = APP_ID_TO_GAME[CS2_APP_ID]

    def rank(self):
        price = min((q.price for q in self.quotes.values()), default=None)
        return (price / self.reference if price and self.reference else float("inf"), self.name)


def _timestamp(value):
    return int(value) if str(value).isascii() and str(value).isdigit() and len(str(value)) <= 10 else 0


def _candidate(item, reference_field):
    if not isinstance(item, dict) or not isinstance(item.get("platformList"), list):
        return None
    name = item.get("marketHashName")
    if not isinstance(name, str) or not name.strip():
        return None
    identity = resolve_steamdt_game_identity(item)
    if identity.status != "verified" or identity.app_id != CS2_APP_ID:
        return None
    quotes = {}
    steam = {}
    for row in item["platformList"]:
        if not isinstance(row, dict):
            continue
        platform = normalize_platform(row.get("platformEnum"))
        if platform == "STEAM":
            steam = row
        elif platform in ("BUFF", "C5", "YOUPIN"):
            offer = quote(row.get("price"), row.get("sellNum"), "SteamDT")
            if offer:
                quotes[platform] = offer
    steam_app_id, steam_invalid = parse_steam_listing_app_id(steam.get("linkUrl"))
    if steam_invalid or steam_app_id != CS2_APP_ID:
        return None
    return Candidate(name, str(item.get("name") or name), _timestamp(item.get("updateTime")),
                     _timestamp(item.get("steamUpdateTime")), fen(steam.get(reference_field)), quotes,
                     app_id=identity.app_id, game=identity.game)


def _candidates(source, policy):
    use_bid = source.get("sort_by") == "buy"
    found = {}
    for low, high in price_bands(source):
        query = SteamDTQueryParams(
            min_sell_price=str(low), max_sell_price=high, page_size=int(source.get("page_size", 200)),
            min_transaction_count=str(source.get("min_volume", 20)),
            platform_list=["BUFF", "C5", "YOUPIN"],
            sale_plan="STEAM_PURCHASE_PRICE" if use_bid else "STEAM_SELL_PRICE",
        )
        ranking = fetch_ranking(query, timeout=min(10, int(source.get("fetch_timeout", 10))), attempts=2)
        for raw in ranking["data"]:
            item = _candidate(raw, "biddingPrice" if use_bid else "price")
            if not item:
                continue
            old = found.get(item.name)
            if not old or item.updated > old.updated:
                found[item.name] = item
            elif item.updated == old.updated and item.reference == old.reference:
                for platform, offer in item.quotes.items():
                    old.quotes.setdefault(platform, offer)
    limit = int(policy.get("iflow_top_n") or 0)
    ranked = sorted(found.values(), key=Candidate.rank)
    if limit > 0:
        ranked = ranked[:limit]
    excluded = policy.get("exclude_keywords", [])
    return [item for item in ranked if candidate_keyword_match(item.name, item.title, excluded)[0] == "pass"]


def _evaluate(offer, reference, net, entry, cap, budget):
    status = "unknown"
    if net:
        status, _ = final_cost_check(offer.price / 100, reference / 100, cap)
        if status == "reject":
            status = "cap"
        elif entry is not None and (
            Decimal(offer.price) * Decimal(str(STEAM_FEE_FACTOR)) >= Decimal(reference) * Decimal(str(entry))
        ):
            status = "entry"
        elif budget is not None and offer.price > budget:
            status = "budget"
    return {"price": offer.price, "count": offer.count, "source": offer.source,
            "ratio": offer.price / net if net else None, "status": status}


def _compare(item, entry, cap, budget):
    ref = item.reference
    net = seller_for_budget_minor(ref) if ref and ref >= buyer_total_minor(1) else None
    quotes = {key: _evaluate(value, ref, net, entry, cap, budget) for key, value in item.quotes.items()}
    lowest = min((q.price for q in item.quotes.values()), default=None)
    best = [key for key, q in item.quotes.items() if q.price == lowest]
    buff = item.quotes.get("BUFF")
    saving = buff.price - lowest if buff and len(quotes) > 1 else None
    passed = [p for p, q in quotes.items() if q["status"] == "pass"]
    return {"name": item.name, "title": item.title, "updated": item.updated,
            "steam_updated": item.steam_updated, "reference": ref, "net": net,
            "quotes": quotes, "best": best, "saving": saving, "passed": passed,
            "extra": bool(passed and buff and "BUFF" not in passed),
            "app_id": item.app_id, "game": item.game}


def compare_prices(config):
    source = config.get("steamdt") or config.get("iflow", {})
    policy = config.get("pipeline", {})
    budget = fen(policy.get("target_balance"))
    entry = policy.get("max_discount")
    cap = min(MAX_FINAL_COST_RATIO, policy.get("max_final_cost_ratio") or MAX_FINAL_COST_RATIO)
    candidates = _candidates(source, policy)
    states, direct = official_quotes([item.name for item in candidates])
    rows = []
    for item in candidates:
        for platform, prices in direct.items():
            item.quotes.pop(platform, None)
            if prices.get(item.name):
                item.quotes[platform] = prices[item.name]
        rows.append(_compare(item, entry, cap, budget))
    rows.sort(key=lambda r: (not r["extra"], not r["passed"], -(r["saving"] or 0)))
    return {"items": rows, "sources": states, "checked_at": int(time.time()),
            "entry": entry, "cap": cap, "budget": budget, "reference_kind": source.get("sort_by", "sell"),
            "summary": {"comparable": sum(len(r["quotes"]) > 1 for r in rows),
                        "cheaper": sum(bool(r["saving"]) for r in rows),
                        "extra": sum(r["extra"] for r in rows)}}
