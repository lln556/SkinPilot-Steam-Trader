"""One-shot confirmation of one reconciled, managed CS2 listing; no other actions."""
import json
import math
import re
import time
from decimal import Decimal
from typing import NamedTuple

from sqlmodel import select

from app import accounts, config_loader, database as db, steam_confirm, trading_ledger as ledger
from app.operation_mode import require_business
from app.services.lifecycle import is_shutting_down
from app.services.steam_auth import steam_cookie_expiry
from app.services.steam_receipt_evidence import _jwt_subject, _session_token
from app.steam_delist import _get_mylistings_api
from app.steam_listings import MARKET_ACTIONS_URL, currency_code_from_id
from app.trading_models import MarketListing, RepriceJob, TradeEvent, TradeSettlement, TradingPolicy
from steam.session import create_market_session, parse_cookies
from steamdt.routing import resolve_configured_game
from utils.money import list_price_display_to_cents, minimum_proceeds_minor

_PENDING = "pending_confirmation"
_SOURCE = "managed_confirmation"


def _require(ok):
    if not ok:
        raise ValueError("managed confirmation blocked")


def _number(value):
    _require(type(value) in (int, str) and re.fullmatch(r"[1-9][0-9]*", str(value)))
    return str(value)


def _context(verify):
    require_business()
    _require(not is_shutting_down() and verify() is True)
    # The ordinary validated loader coerces truthy strings. Require a literal
    # opt-in in the saved settings, never a default or a redacted UI value.
    cfg = config_loader.load_app_config()
    settings = cfg["steam_confirm"]
    secret = settings["identity_secret"]
    device = settings.get("device_id") or ""
    _require(settings["enabled"] is True and isinstance(secret, str) and secret.strip()
             and secret.strip() != config_loader.REDACTED_SECRET and isinstance(device, str)
             and resolve_configured_game(cfg)[0] == 730)
    account = accounts.get_current_account()
    cred = config_loader.get_steam_credentials()
    owner, cookies = cred["steam_id"], cred["cookies"]
    expires = steam_cookie_expiry(cookies)
    _require(account["id"] and accounts.get_current_id() == account["id"]
             and account["currency_code"] == "CNY" and account["steam_id"] == owner
             and re.fullmatch(r"[1-9][0-9]{16}", owner)
             and _jwt_subject(_session_token(cookies, owner)) == owner
             and expires and math.isfinite(expires) and expires > time.time() + 60)
    effective = config_loader.load_app_config_validated()
    _require(effective["steam_confirm"]["enabled"] is True
             and effective["steam_confirm"]["identity_secret"] == secret
             and (effective["steam_confirm"].get("device_id") or "") == device)
    return owner, cookies, secret, device, account["id"], effective["pipeline"]["max_final_cost_ratio"]


class _Target(NamedTuple):
    purchase: int
    listing: str
    sale: int
    asset: str
    lid: str
    name: str
    buyer: int
    seller: int
    cost: float


def _target(s, owner, ratio, *, claimed=False):
    policy = s.get(TradingPolicy, 1)
    _require(not policy or policy.mutation_retry_at <= time.time())
    _require(not s.exec(select(RepriceJob.id).where(RepriceJob.status.in_(ledger.OPEN_JOBS))).first())
    _require(not s.exec(select(MarketListing.id).where(
        MarketListing.account_id.in_(("", owner)),
        MarketListing.status.in_(("submitted", "unknown", "repricing")))).first())
    # No choice among several pending listings, even if some could be ours.
    listing = s.exec(select(MarketListing).where(MarketListing.account_id == owner,
                                                MarketListing.status == _PENDING)).one_or_none()
    pending = s.exec(select(db.Purchase).where(db.Purchase.account_id == owner,
                                              db.Purchase.listing_status == _PENDING)).one_or_none()
    if listing is None and pending is None:
        return None
    _require(listing and pending and listing.purchase_id == pending.id)
    p = pending
    aid, lid = _number(listing.assetid), _number(listing.steam_listing_id)
    legacy = all(v is None for v in (p.platform, p.app_id, p.run_id, p.fulfillment))
    _require(legacy or (p.platform == "BUFF" and p.app_id == 730 and p.fulfillment == "received"))
    _require(p.assetid == aid and p.name and p.name == p.name.strip() and p.listing is True
             and p.pending_receipt is False and not p.batch_id and p.archived_at is None
             and p.sale_price is None and p.sold_at is None and not listing.last_reason
             and listing.ended_at is None and listing.activated_at is None and listing.legacy_sale_id)
    _require(s.exec(select(db.Purchase.id).where(db.Purchase.assetid == aid)).one() == p.id)
    _require(s.exec(select(MarketListing.id).where(
        (MarketListing.assetid == aid) | (MarketListing.purchase_id == p.id)
        | (MarketListing.steam_listing_id == lid))).one() == listing.id)
    _require(not s.exec(select(TradeSettlement).where(
        (TradeSettlement.purchase_id == p.id) | (TradeSettlement.assetid == aid))).first())
    _require(not s.exec(select(RepriceJob).where(
        (RepriceJob.purchase_id == p.id) | (RepriceJob.assetid == aid) | (RepriceJob.old_assetid == aid)
        | (RepriceJob.listing_id == listing.id) | (RepriceJob.old_steam_listing_id == lid))).first())

    sale = s.exec(select(db.Sale).where(db.Sale.assetid == aid)).one()
    buyer, seller = listing.buyer_minor, listing.seller_minor
    _require(sale.id == listing.legacy_sale_id and sale.name == p.name and listing.currency == "CNY"
             and type(buyer) is int and type(seller) is int and buyer > seller > 0
             and Decimal(str(sale.price)) * 100 == buyer
             and list_price_display_to_cents(sale.price, "CNY") == seller
             and seller >= minimum_proceeds_minor(p.price, ratio))
    events = s.exec(select(TradeEvent).where(TradeEvent.purchase_id == p.id)).all()
    _require(not any(e.kind in ("listing_unknown", "listing_rejected") for e in events))

    def evidence(kind, key, source, expected):
        event, = [e for e in events if e.kind == kind]
        _require(event.dedupe_key == key and event.source == source)
        details = json.loads(event.details, object_pairs_hook=ledger._unique_details)
        _require(details == expected and all(type(details[k]) is type(v) for k, v in expected.items()))

    evidence("listing_attempt", f"managed-sale:{aid}", "managed_sale",
             dict(buyer_minor=buyer, seller_minor=seller, currency="CNY"))
    evidence("listing_submitted", f"listing-action:{sale.id}", "listing_action", dict(buyer_minor=buyer))
    evidence("listing_verified", f"listing:{lid}:{_PENDING}", "application",
             dict(listing_id=lid, state=_PENDING))
    reservations = [e.dedupe_key for e in events if e.source == _SOURCE]
    _require(reservations == ([f"managed-confirm:{lid}"] if claimed else []))
    return _Target(p.id, listing.id, sale.id, aid, lid, p.name, buyer, seller, p.price)


def _check_snapshot(target, owner, cookies):
    # Use the existing read-only, session-injected market pager. The ordinary
    # fetch_listing_snapshot transport follows redirects and retries. Inspect
    # original rows before the pager collapses duplicates by asset ID.
    totals, counts, seen = {}, {}, set()
    matches = []

    class Reads:
        def get(self, url, **kwargs):
            _require(url == MARKET_ACTIONS_URL)
            response = session.get(url, follow_redirects=False, **kwargs)
            _require(response.status_code == 200)
            _require(session.cookies.get("steamLoginSecure") == parse_cookies(cookies)["steamLoginSecure"])
            data = response.json()["data"]
            total, rows = data["cTotal"], data["rgItems"]
            category = json.loads(kwargs["params"]["qp"])[2]["category"]
            _require(type(total) is int and total >= 0 and isinstance(rows, list)
                     and totals.setdefault(category, total) == total)
            counts[category] = counts.get(category, 0) + len(rows)
            for row in rows:
                listing = row["listing"]
                asset = listing["asset"]
                aid, lid = _number(asset["id"]), _number(listing["listingid"])
                _require(lid not in seen)
                seen.add(lid)
                if aid == target.asset or lid == target.lid:
                    _require(category == "pendingconfirmation" and aid == target.asset and lid == target.lid
                             and str(asset["appid"]) == "730" and str(asset["contextid"]) == "2")
                    matches.append(row)
            return response

    with create_market_session(cookies, owner, verify=True) as session:
        session.follow_redirects = False
        snapshot = _get_mylistings_api(Reads())
    _require(snapshot is not None and totals == counts and set(totals) == {"active", "pendingconfirmation"})
    row, = matches
    listing = row["listing"]
    _require(row["description"]["market_hash_name"] == target.name
             and currency_code_from_id(_number(listing["currencyid"])) == "CNY"
             and _number(listing["price"]) == str(target.seller))
    if "steam_fee" in listing or "publisher_fee" in listing:
        fee = int(_number(listing["steam_fee"])) + int(_number(listing["publisher_fee"]))
    else:
        fee = int(_number(listing["fee"]))
    _require(target.seller + fee == target.buyer)


def _confirm(verify):
    context = _context(verify)
    owner, cookies, secret, device, _, ratio = context
    with db.get_session() as s:
        ledger._guard_managed_reservation(s)
        target = _target(s, owner, ratio)
        if target is None:
            return 0
        # Spend the one attempt before *any* remote read. A failed read, crash,
        # ambiguous reply or failed POST must never lead to a second attempt.
        _require(_context(verify) == context)
        ledger.add_event(s, target.purchase, "listing_confirmation_attempt", "受管上架确认已占用",
                         key=f"managed-confirm:{target.lid}", source=_SOURCE,
                         at=time.time(), require_new=True)
        s.commit()

    _check_snapshot(target, owner, cookies)
    _require(_context(verify) == context)
    bot = steam_confirm.SteamConfirmer(secret, device, owner, cookies)
    try:
        bot.session.follow_redirects = False
        ok, entries, error = bot.get_confirmations()
        _require(ok is True and not error)
        _require(bot.session.cookies.get("steamLoginSecure") == parse_cookies(cookies)["steamLoginSecure"])
        _require(len({_number(e["id"]) for e in entries}) == len(entries))
        entry, = [e for e in entries if str(e["type"]) == "3" and _number(e["creator_id"]) == target.lid]
        _number(entry["nonce"])
        _require(_context(verify) == context)
        _check_snapshot(target, owner, cookies)
        with accounts.current_account_guard(), config_loader._config_update_lock, db.get_session() as s:
            _require(_target(s, owner, ratio, claimed=True) == target)
            _require(_context(verify) == context)
            ok, count, error = bot.accept_all([entry])
            _require(ok is True and type(count) is int and count == 1 and not error)
            return 1
    finally:
        bot.session.close()


def confirm_managed_listings(*, verify) -> dict:
    """One serialized pass. Count accepted requests, never infer an active listing."""
    try:
        return dict(confirmed=_confirm(verify), blocked=False)
    except Exception as exc:
        # The worker disables logging. Emit only a category and our own calling
        # line, not a traceback, exception text, remote URL or request details.
        tb = exc.__traceback__
        line = tb.tb_lineno
        while tb:
            frame = tb.tb_frame
            if frame.f_globals is globals() and frame.f_code not in (_require.__code__, _number.__code__):
                line = tb.tb_lineno
            tb = tb.tb_next
        kind = type(exc).__name__
        if not re.fullmatch(r"[a-zA-Z_]{1,64}", kind):
            kind = "Exception"
        try:
            print(json.dumps(dict(kind=kind, line=line)), flush=True)
        except (OSError, ValueError):
            pass
        return dict(confirmed=0, blocked=True)
