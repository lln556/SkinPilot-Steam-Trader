"""Reconcile BUFF orders using unique fingerprints or Steam asset transfers."""

from collections import Counter, defaultdict
from copy import deepcopy
import json
import hashlib
import threading
import math
import os
from pathlib import Path
import re
import struct
import tempfile
import time

import httpx
from sqlmodel import select

from app import accounts
from app.config_loader import get_steam_credentials, load_app_config_validated
from app.database import db_apply_receipt_reconciliation, get_session, mark_missed_offer_started
from app.inventory_cs2 import scan_cs2_inventory
from app.services.buff_auth import get_buff_auth_lock
from app.services.buff_checkout_guard import buff_activity_guard
from app.state import get_inventory_context, get_purchases, log
from app.trading_models import TradeEvent
from buff.order_identity import (
    charge_unverified, matches_channel, matches_charge, matches_cs2_order as same_order,
    sell_link_status, valid_order_id,
)
from utils.money import buy_amount_minor

_ARCHIVE_PATH = Path(__file__).resolve().parents[2] / "config" / "buff_receipt_archive.json"


def identifier(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return ""
    text = str(value).strip()
    return text if text and text != "0" else ""


def positive_id(value):
    text = identifier(value)
    return text if text == str(value) and text.isascii() and text.isdecimal() and not text.startswith("0") else ""


def _finite(value):
    try:
        number = float(value)
        if not isinstance(value, bool) and math.isfinite(number):
            return number
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def cs2_record(row):
    """Optional scope fields must agree even on older API shapes."""
    return (row.get("game", "csgo") == "csgo" and row.get("platform", "BUFF") == "BUFF"
            and str(row.get("quantity", 1)) == "1"
            and all(str(row.get(k, 730)) == "730" for k in ("appid", "app_id")))


def pending_by_order(purchases, steam_id):
    """Index *after* counting collisions, including rows owned by other accounts."""
    owner = identifier(steam_id)
    result = {}
    ids = Counter(identifier(p.get("buff_order_id")) for p in purchases)
    keys = Counter(identifier(p.get("_db_id")) for p in purchases)
    for p in purchases:
        oid = identifier(p.get("buff_order_id"))
        key = positive_id(p.get("_db_id"))
        # The four execution columns were NULL on pre-run purchases. Never
        # infer a missing buyer from the current selection, even for these.
        legacy = all(p.get(k) is None for k in ("run_id", "platform", "app_id", "fulfillment"))
        if (not owner or owner != steam_id or p.get("account_id") != owner
                or oid != p.get("buff_order_id") or not valid_order_id(oid)
                or ids[oid] != 1 or not key or keys[key] != 1
                or p.get("pending_receipt") is not True or p.get("assetid")
                or p.get("listing") or p.get("sale_price") or p.get("sold_at") or p.get("archived_at")
                or not positive_id(p.get("goods_id")) or not isinstance(p.get("name"), str) or not p["name"].strip()
                or p.get("batch_id") or p.get("bill_order_id") not in (None, "", oid)
                or p.get("fulfillment") not in (None, "pending_offer", "pending_receipt")
                or p.get("game", "csgo") != "csgo" or str(p.get("appid", 730)) != "730"
                or str(p.get("quantity", 1)) != "1"
                or not legacy and (p.get("platform") != "BUFF" or str(p.get("app_id")) != "730")):
            continue
        result[oid] = p
    return result


def _add_reason(diagnostics, reason, count=1):
    diagnostics[reason] = diagnostics.get(reason, 0) + count


def _matches_purchase(purchase, order, steam_id, diagnostics=None):
    oid = purchase["buff_order_id"]
    if (str(order.get("id")) != oid or order.get("game") != "csgo"
            or order.get("buyer_steamid") != steam_id or not same_order(order, oid, steam_id)
            or positive_id(order.get("goods_id")) != positive_id(purchase["goods_id"])
            or order.get("_market_hash_name") != purchase["name"]):
        return False
    paid = _finite(order.get("buyer_pay_time"))
    created = _finite(order.get("created_at"))
    if not (created and paid and 0 < created <= paid <= time.time() + 60):
        return False
    expected = purchase.get("buff_sell_order_id")
    channelled = "buff_pay_method" in purchase
    if channelled:
        # A recorded channel binds *both* links. Neither the history nor
        # today's settings can supply a missing original listing.
        if (not valid_order_id(expected)
                or not matches_channel(order, purchase["buff_pay_method"], require_echo=True)):
            return False
    link = sell_link_status(order, None if expected == "" else expected)
    if link == "conflict":
        return False
    price = purchase.get("price")
    charge_ok = matches_charge(order, price)
    if charge_ok and (link == "matched" or not channelled and link == "missing"):
        return True

    # Explain rejected successes only. Count a double null once, charge first;
    # neither a conflicting amount nor a conflicting sale is missing evidence.
    if diagnostics is not None and order.get("state") == "SUCCESS" and not order.get("error_text"):
        if not charge_ok and charge_unverified(order, price):
            _add_reason(diagnostics, "buff_charge_unverified")
        elif charge_ok and link == "null":
            _add_reason(diagnostics, "buff_sell_link_unverified")
    return False


def owned_orders(purchases, orders, steam_id, *, diagnostics=None):
    """The common paid-order boundary for archive, receipt and both kinds of offer.

    Optional diagnostics count rejected bills on discovery, never on write rechecks.
    """
    by_order = defaultdict(list)
    for order in orders:
        if isinstance(order, dict):
            by_order[identifier(order.get("id"))].append(order)
    old_counts = Counter(seller_asset_id(o) for o in orders if isinstance(o, dict))
    matches = {}
    for oid, purchase in pending_by_order(purchases, steam_id).items():
        rows = by_order[oid]
        if len(rows) != 1:
            continue
        order = rows[0]
        old_id = seller_asset_id(order)
        if old_id and old_counts[old_id] != 1:
            continue
        if _matches_purchase(purchase, order, steam_id, diagnostics):
            matches[oid] = (purchase, order)
    return matches


def seller_asset_id(order):
    asset = order.get("asset_info")
    return identifier(asset.get("assetid")) if isinstance(asset, dict) else ""


def _fingerprint(name, classid, seed, wear):
    try:
        if (not name or not identifier(classid) or isinstance(seed, bool) or isinstance(wear, bool)
                or not str(seed).isdigit() or not 0 <= int(seed) <= 1000
                or not math.isfinite(float(wear)) or not 0 <= float(wear) <= 1):
            return None
        # Both services serialize the same IEEE-754 float with different
        # decimal precision. Compare its actual 32-bit representation.
        return (str(name), str(classid), int(seed), struct.pack("!f", float(wear)))
    except (TypeError, ValueError, OverflowError):
        return None


def _mapped_receipts(evidence, inventory, used, asset_ids):
    if not evidence or evidence.get("error"):
        return {}
    rows = evidence.get("mappings")
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        return {}
    old_counts = Counter(str(r.get("old_assetid")) for r in rows)
    new_counts = Counter(str(r.get("assetid")) for r in rows)
    available = {str(i.get("assetid")): i for i in inventory
                 if str(i.get("assetid")) not in used and asset_ids[str(i.get("assetid"))] == 1}
    return {str(r.get("old_assetid")): (r, available[str(r.get("assetid"))]) for r in rows
            if old_counts[str(r.get("old_assetid"))] == 1 and positive_id(r.get("old_assetid"))
            and new_counts[str(r.get("assetid"))] == 1 and str(r.get("assetid")) in available}


def _verified_transfer(mapping, asset, name, steam_id, paid_at):
    proof, item = mapping
    try:
        at = float(proof.get("time_init"))
        return (str(proof.get("steam_id")) == str(steam_id)
                and positive_id(proof.get("trade_id")) and positive_id(proof.get("assetid"))
                and str(proof["assetid"]) != str(asset.get("assetid"))
                and identifier(proof.get("classid"))
                and str(asset.get("appid")) == str(proof.get("appid")) == str(item.get("appid")) == "730"
                and str(asset.get("contextid")) == "2"
                and str(proof.get("contextid")) == str(item.get("contextid")) in {"2", "16"}
                and str(proof.get("classid") or "") == str(asset.get("classid")) == str(item.get("classid"))
                and item.get("market_hash_name") == name
                and not isinstance(proof.get("amount"), bool) and str(proof.get("amount")) == "1"
                and not isinstance(proof.get("time_init"), bool) and math.isfinite(at) and paid_at <= at <= time.time() + 60)
    except (ValueError, TypeError, OverflowError):
        return False


def build_reconciliation_plan(purchases, orders, inventory, steam_id, *, diagnostics=None, trade_evidence=None):
    owned = owned_orders(purchases, orders, steam_id, diagnostics=diagnostics)
    return _build_plan(purchases, owned, inventory, steam_id, diagnostics, trade_evidence)


def _build_plan(purchases, owned, inventory, steam_id, diagnostics, trade_evidence=None):
    unmatched = Counter()
    used = {identifier(p["assetid"]) for p in purchases if p.get("assetid")}
    asset_ids = Counter(identifier(x.get("assetid")) for x in inventory if isinstance(x, dict))
    eligible = [i for i in inventory if isinstance(i, dict) and identifier(i.get("assetid"))
                and str(i.get("appid")) == "730" and str(i.get("contextid")) in ("2", "16")
                and str(i.get("amount", 1)) == "1" and cs2_record(i)
                and identifier(i.get("steam_id", steam_id)) == identifier(steam_id)]
    transfers = _mapped_receipts(trade_evidence, eligible, used, asset_ids)
    # Invalid or nonunique transfers must not disappear from consideration
    # and accidentally authorize an otherwise plausible fingerprint.
    mappings = (trade_evidence or {}).get("mappings") or []
    claimed_old = {identifier(m.get("old_assetid")) for m in mappings if isinstance(m, dict)}
    claimed_new = {identifier(m.get("assetid")) for m in mappings if isinstance(m, dict)}
    protected = {str(x) for x in (trade_evidence or {}).get("pending_protection", [])}
    by_fingerprint = defaultdict(list)
    for item in eligible:
        fp = _fingerprint(item.get("market_hash_name"), item.get("classid"),
                          item.get("paintseed"), item.get("paintwear"))
        if fp:
            by_fingerprint[fp].append(identifier(item["assetid"]))
    received, closed = [], []
    for purchase, order in owned.values():
        # These rows already represent a charge: a generic close or failure
        # without explicit refund evidence is a conflict, not an undo.
        state = order.get("state")
        if state == "REFUNDED" or (state == "FAIL" and order.get("state_text") == "购买失败-已退款"):
            closed.append({"purchase": purchase, "state": state,
                           "state_text": order.get("state_text"), "error": order.get("error_text")})
            continue
        if state != "SUCCESS" or order.get("error_text"):
            continue
        name = purchase["name"]
        asset = order.get("asset_info")
        old_id = seller_asset_id(order)
        if not old_id:
            continue
        if old_id in protected:
            unmatched["steam_trade_protected"] += 1
            continue
        info = asset.get("info") or {}
        if not isinstance(info, dict):
            continue
        fp = _fingerprint(name, asset.get("classid"), info.get("paintseed"), asset.get("paintwear"))
        candidates = by_fingerprint[fp] if fp else []
        mapping = transfers.get(old_id)
        verified = mapping and _verified_transfer(mapping, asset, name, steam_id, float(order["buyer_pay_time"]))
        # An authenticated one-to-one transfer can distinguish twins. If
        # the seller supplied a fingerprint, the mapped asset must match it.
        if verified and (not fp or str(mapping[1]["assetid"]) in candidates):
            proof, item = mapping
            received.append({"purchase": purchase, "assetid": str(item["assetid"]),
                             "receipt_evidence": dict(proof)})
        elif fp:
            if not candidates:
                unmatched["no_matching_inventory_asset"] += 1
            elif (len(candidates) != 1 or asset_ids[candidates[0]] != 1
                  or candidates[0] in used or candidates[0] == old_id
                  or old_id in claimed_old or candidates[0] in claimed_new):
                unmatched["ambiguous_inventory_assets"] += 1
            else:
                received.append({"purchase": purchase, "assetid": candidates[0]})
        elif trade_evidence is None:
            unmatched["missing_item_fingerprint"] += 1
        elif trade_evidence.get("error"):
            unmatched["steam_trade_history_unavailable"] += 1
        else:
            unmatched["steam_asset_mapping_unavailable"] += 1
    claims = Counter(x["assetid"] for x in received)
    for row in received:
        if claims[row["assetid"]] > 1:
            unmatched["ambiguous_inventory_assets"] += 1
    if diagnostics is not None:
        diagnostics.update(unmatched)
    return [x for x in received if claims[x["assetid"]] == 1], closed


def _archive_closed(rows):
    if not rows:
        return
    data = json.loads(_ARCHIVE_PATH.read_text()) if _ARCHIVE_PATH.exists() else {}
    if not isinstance(data, dict):
        raise ValueError("退款归档格式异常，保留原购买记录")
    for row in rows:
        data[str(row["purchase"]["buff_order_id"])] = dict(row, verified_at=time.time())
    _ARCHIVE_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=_ARCHIVE_PATH.parent, prefix=".receipt-archive-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, _ARCHIVE_PATH)
    finally:
        if os.path.exists(name):
            os.unlink(name)


# The worker runs frequently. Cache only public evidence, never tokens or keys;
# changing the Steam session, account or target orders invalidates the cache.
_evidence_cache = None
_evidence_lock = threading.Lock()


def _load_case_evidence(credentials, orders):
    from app.services.steam_receipt_evidence import read_receipt_evidence
    global _evidence_cache
    old_ids = sorted({str((o.get("asset_info") or {}).get("assetid") or "") for o in orders
                      if o.get("state") == "SUCCESS" and isinstance(o.get("asset_info"), dict)})
    old_ids = [x for x in old_ids if x.isdigit() and int(x) > 0]
    key = (str(credentials.get("steam_id") or ""),
           hashlib.sha256(str(credentials.get("cookies") or "").encode()).digest(), tuple(old_ids))
    with _evidence_lock:
        now = time.monotonic()
        if _evidence_cache and _evidence_cache[0] == key and now < _evidence_cache[1]:
            return _evidence_cache[2]
        result = read_receipt_evidence(credentials, old_ids)
        _evidence_cache = (key, time.monotonic() + 300, result)
        return result


class ReceiptSession:
    """Pin the selected account and Steam session (including switch-away-and-back)."""

    def __init__(self, read_credentials):
        self._read = read_credentials
        self.context = get_inventory_context()
        self.credentials = dict(read_credentials() or {})
        self.steam_id = identifier(self.credentials.get("steam_id"))

    def same_credentials(self, other):
        return all(self.credentials.get(k) == (other or {}).get(k)
                   for k in ("steam_id", "cookies", "session_id"))

    def current(self):
        context = get_inventory_context()
        return (bool(self.steam_id) and self.credentials.get("steam_id") == self.steam_id
                and not context.get("mismatch") and not self.context.get("mismatch")
                and context.get("cache_key") == self.context.get("cache_key")
                and context.get("steam_id") == self.steam_id
                and self.same_credentials(self._read()))

    def can_trade(self):
        """Local checks only. No login probe for passive reconciliation."""
        from app.services.steam_auth import steam_cookie_expiry
        from app.services.steam_receipt_evidence import _Failure, _jwt_subject, _session_token
        from buff.buyer_offer import buyer_session
        from utils.cookies import cookies_str_to_dict

        if not self.current():
            return False
        account = accounts.get_current_account() or {}
        if not account.get("id") or account.get("steam_id") != self.steam_id:
            return False
        raw = self.credentials.get("cookies")
        if not isinstance(raw, str):
            return False
        if sum(s.partition("=")[0].strip().lower() == "sessionid" for s in raw.split(";")) != 1:
            return False
        try:
            buyer_session(raw, self.steam_id)
            token = _session_token(raw, self.steam_id)
            if "." in token and _jwt_subject(token) != self.steam_id:
                return False
        except (ValueError, _Failure):
            return False
        session_id = self.credentials.get("session_id")
        expiry = steam_cookie_expiry(raw)
        return ((not session_id or session_id == cookies_str_to_dict(raw).get("sessionid"))
                and (expiry is None or math.isfinite(expiry) and expiry > time.time() + 60))

    def verify_for_write(self, client):
        """Never use a cached BUFF binding, or probe for read-only/blocked work."""
        from app.services.workers import _buff_background_request_is_safe
        verify = getattr(client, "verify_session", None)
        if not callable(verify) or not self.can_trade() or not _buff_background_request_is_safe():
            return False
        if verify("csgo") is not True:
            return False
        return self.binding_current(client)

    def binding_current(self, client, *, passive=False):
        # The shared client clears its binding on credential replacement.
        bound = getattr(client, "verified_steam_id", getattr(client, "steam_id", ""))
        # Passive reconciliation doesn't probe BUFF for a binding. An
        # explicit contradictory binding still vetoes local application.
        return (bound == self.steam_id or passive and not identifier(bound)) and self.can_trade()


def still_pending(expected, purchases, steam_id):
    row = pending_by_order(purchases, steam_id).get(identifier(expected["buff_order_id"]))
    return row is not None and _same_pending(expected, row)


def _same_pending(expected, row):
    return ("buff_pay_method" in row) == ("buff_pay_method" in expected) and all(
        row.get(k) == expected.get(k) for k in (
            "_db_id", "buff_order_id", "buff_sell_order_id", "bill_order_id", "run_id", "account_id",
            "platform", "app_id", "goods_id", "name", "price", "fulfillment", "at", "buff_pay_method",
        )
    )


class ReceiptSnapshot:
    """Pin the initial paid bills, independently of mutable client/adapter rows."""

    def __init__(self, purchases, orders, steam_id, *, diagnostics=None):
        self._orders = orders
        self._steam_id = steam_id
        self.owned = deepcopy(owned_orders(purchases, orders, steam_id, diagnostics=diagnostics))

    def current(self, purchases):
        # Local only. Recheck uniqueness and typed evidence (e.g. 49.0 == 49
        # in Python) before comparing to the original, including nested assets.
        live = owned_orders(purchases, self._orders, self._steam_id)
        return {oid: (p, o) for oid, (p, o) in live.items()
                if oid in self.owned and _same_pending(self.owned[oid][0], p)
                and self.owned[oid][1] == o}


def _claim_filter(keys, purchase_ids):
    # A changed bill number must not make an earlier attempt disappear.
    return TradeEvent.dedupe_key.in_(keys) | (
        (TradeEvent.kind == "steam_accept_attempt") & TradeEvent.purchase_id.in_(purchase_ids))


def has_accept_claim(order_ids, offer_id=None, *, purchase_ids=()):
    keys = [f"steam-accept-order:{oid}" for oid in order_ids]
    if offer_id:
        keys.append(f"steam-accept-offer:{offer_id}")
    with get_session() as db:
        return db.exec(select(TradeEvent.id).where(_claim_filter(keys, purchase_ids))).first() is not None


def accept_identity(purchase, order, offer_id):
    """Persist public links only. The same links must hold on later passes."""
    asset = order.get("asset_info") or {}
    result = {
        "steam_id": purchase["account_id"], "order_id": purchase["buff_order_id"],
        "run_id": purchase.get("run_id"), "goods_id": str(purchase["goods_id"]),
        "price_minor": buy_amount_minor(purchase["price"]),
        "created_at": _finite(order.get("created_at")), "paid_at": _finite(order.get("buyer_pay_time")),
        "tradeofferid": offer_id, "old_assetid": seller_asset_id(order),
        "classid": str(asset.get("classid")), "appid": str(asset.get("appid")),
        "contextid": str(asset.get("contextid")),
    }
    if "buff_pay_method" in purchase:
        result.update(buff_pay_method=purchase["buff_pay_method"],
                      buff_sell_order_id=purchase["buff_sell_order_id"])
    else:
        sale = purchase.get("buff_sell_order_id") or identifier(order.get("sell_order_id"))
        if sale:
            result["sell_order_id"] = sale
    info = asset.get("info")
    if isinstance(info, dict):
        fp = _fingerprint(purchase["name"], asset.get("classid"), info.get("paintseed"), asset.get("paintwear"))
        if fp:
            result["fingerprint"] = [fp[2], fp[3].hex()]
    return result


def matches_accept(saved, purchase, order):
    offer = positive_id(saved.get("tradeofferid"))
    if not offer or order.get("tradeofferid") and positive_id(order["tradeofferid"]) != offer:
        return False
    fresh = accept_identity(purchase, order, offer)
    if "sell_order_id" not in saved:
        # Legacy claims may predate the observed listing. Never discard
        # either of the two original links on a channelled purchase.
        fresh.pop("sell_order_id", None)
    if "fingerprint" not in saved:
        # Inspect data may first appear on the completed order.
        fresh.pop("fingerprint", None)
    return fresh == saved


def _prior_asset_mark(steam_id, offer_id, asset_id):
    return hashlib.sha256(f"{steam_id}:{offer_id}:{asset_id}".encode()).hexdigest()


def accept_snapshot(steam_id, offer_id, baseline):
    """Store only offer-scoped membership marks, once per offer, not private inventory."""
    return json.dumps({
        "steam_id": steam_id, "tradeofferid": offer_id,
        "prior_assets": sorted(_prior_asset_mark(steam_id, offer_id, aid) for aid in baseline),
    }, separators=(",", ":"))


def _snapshot_marks(details, steam_id, offer):
    snapshot = json.loads(details)
    if snapshot == {}:
        # Older reservations did not record inventory. Only a verified
        # transfer may settle one, never a fingerprint.
        return None
    values = snapshot["prior_assets"]
    if (snapshot["steam_id"] != steam_id or snapshot["tradeofferid"] != offer
            or not isinstance(values, list)
            or not all(isinstance(v, str) and re.fullmatch("[0-9a-f]{64}", v) for v in values)):
        raise ValueError("无效的收货前库存凭证")
    return frozenset(values)


def _accept_constraints(owned, steam_id):
    """Restore order links and negative evidence even after a crash or timeout."""
    conflicts, baselines = set(), {}
    keys = {f"steam-accept-order:{oid}": oid for oid in owned}
    if not keys:
        return conflicts, baselines
    purchases = {p["_db_id"]: oid for oid, (p, _) in owned.items()}
    by_offer = defaultdict(list)
    with get_session() as db:
        for event in db.exec(select(TradeEvent).where(_claim_filter(keys, purchases))):
            oid = keys.get(event.dedupe_key)
            by_purchase = purchases.get(event.purchase_id)
            if not oid or oid != by_purchase:
                conflicts.update(key for key in (oid, by_purchase) if key)
                continue
            purchase, order = owned[oid]
            try:
                saved = json.loads(event.details)
                offer = positive_id(saved.get("tradeofferid"))
            except (ValueError, TypeError, AttributeError):
                conflicts.add(oid)
                continue
            if not matches_accept(saved, purchase, order):
                conflicts.add(oid)
                continue
            by_offer[offer].append(oid)

        # A missing/corrupt offer record is a conflict, not an empty snapshot.
        offer_keys = {f"steam-accept-offer:{offer}": offer for offer in by_offer}
        if offer_keys:
            for event in db.exec(select(TradeEvent).where(TradeEvent.dedupe_key.in_(offer_keys))):
                offer = offer_keys[event.dedupe_key]
                try:
                    marks = _snapshot_marks(event.details, steam_id, offer)
                except (KeyError, TypeError, ValueError):
                    continue
                for oid in by_offer.pop(offer):
                    baselines[oid] = (offer, marks)
    for unresolved in by_offer.values():
        conflicts.update(unresolved)
    return conflicts, baselines


def _needs_buyer_offer(purchase, order, started):
    from buff.buyer_offer import awaits_buyer_offer
    return (purchase.get("fulfillment") != "pending_receipt" and awaits_buyer_offer(order)
            and time.monotonic() - started < float(order["buyer_send_offer_timeout"]))


def _send_missed_offers(client, snapshot, session, cfg, started):
    from app.services import buff_offer_support as support
    from app.services import workers
    from buff.buyer_offer import _journal

    if ((cfg.get("buff") or {}).get("auto_send_buyer_offer") is not True
            or not callable(getattr(client, "send_buyer_offer", None))):
        return True
    for oid, (purchase, order) in snapshot.owned.items():
        if not _needs_buyer_offer(purchase, order, started) or not session.can_trade():
            continue
        # A read-only prefilter avoids probing every poll for a known claim.
        # The sender still performs the atomic claim, including across restarts.
        with _journal() as journal:
            if oid in journal:
                continue
        if (has_accept_claim([oid], purchase_ids=[purchase["_db_id"]])
                or not session.same_credentials(support.get_steam_credentials())
                or not support.buyer_offer_available(cfg)
                or oid not in snapshot.current(get_purchases())):
            continue
        if not session.verify_for_write(client):
            return False
        with accounts.current_account_guard():
            current = load_app_config_validated()
            buff = current.get("buff") or {}
            pair = snapshot.current(get_purchases()).get(oid)
            if (buff.get("auto_send_buyer_offer") is not True or buff.get("game", "csgo") != "csgo"
                    or not pair or has_accept_claim([oid], purchase_ids=[purchase["_db_id"]])
                    or not workers._buff_background_request_is_safe() or not session.binding_current(client)
                    or not session.same_credentials(support.get_steam_credentials())
                    or not _needs_buyer_offer(*pair, started)):
                return False
            # Legacy purchases may have no local listing id. Never lose a
            # listing observed in the first read when rechecking before POST.
            sale = purchase.get("buff_sell_order_id") or order.get("sell_order_id")
            candidate = dict(purchase, buff_sell_order_id=sale)
            submitted = support.try_send_buyer_offer(
                client, candidate, current, "等待你发起报价", lambda msg, level: log(msg, level, category="receive"),
            )
            # The durable offer claim prevents retries even if our local commit fails.
            # Acknowledgement advances this bill only; it is NOT evidence of receipt.
            if submitted and "buff_pay_method" in purchase and purchase.get("fulfillment") == "pending_offer":
                if (not session.binding_current(client) or oid not in snapshot.current(get_purchases())
                        or not mark_missed_offer_started(purchase)):
                    return False
    return True


def plan_with_evidence(purchases, owned, inventory, session, diagnostics):
    owner = session.steam_id
    conflicts, baselines = _accept_constraints(owned, owner)
    targets = [o for oid, (_, o) in owned.items()
               if oid not in conflicts and o.get("state") == "SUCCESS" and not o.get("error_text")]

    # Only this pass can trigger a Steam read. Merge the final counts once.
    plan_reasons = {}
    received, closed = _build_plan(purchases, owned, inventory, owner, plan_reasons)
    evidence = None
    # For accepted offers inspect transfers even for complete fingerprints:
    # the sole visible match can be an old copy, and twins can appear later.
    if (inventory and targets and session.current()
            and (plan_reasons.get("missing_item_fingerprint")
                 or any(str(o["id"]) in baselines for o in targets))):
        evidence = _load_case_evidence(session.credentials, targets)
        if not isinstance(evidence, dict) or not isinstance(evidence.get("mappings", []), list):
            evidence = {"mappings": [], "error": "invalid"}
        plan_reasons = {}
        received, closed = _build_plan(purchases, owned, inventory, owner, plan_reasons, evidence)
    for reason, count in plan_reasons.items():
        _add_reason(diagnostics, reason, count)

    allowed = []
    for row in received:
        oid = row["purchase"]["buff_order_id"]
        if oid in conflicts:
            continue
        if oid in baselines:
            if not evidence or evidence.get("error"):
                _add_reason(diagnostics, "steam_trade_history_unavailable")
                continue
            offer, marks = baselines[oid]
            if (marks is None and not row.get("receipt_evidence")
                    or marks is not None and _prior_asset_mark(owner, offer, row["assetid"]) in marks):
                _add_reason(diagnostics, "ambiguous_inventory_assets")
                continue
        allowed.append(row)
    return allowed, [r for r in closed if r["purchase"]["buff_order_id"] not in conflicts]


def apply_receipt(row):
    return db_apply_receipt_reconciliation(
        row["purchase"], assetid=row["assetid"],
        **({"receipt_evidence": row["receipt_evidence"]} if row.get("receipt_evidence") else {}),
    )


def reconcile_receipts_once(buff_client, scan_inventory=scan_cs2_inventory):
    from app.services import workers

    with get_buff_auth_lock(), buff_activity_guard():
        if not workers._buff_background_request_is_safe():
            return {"ok": False, "error": "购买任务或订单门禁正占用 BUFF，请等待购买轮次结束"}
        purchases = [dict(p) for p in get_purchases()]
        pending = [p for p in purchases if p.get("pending_receipt") and not p.get("assetid")]
        if not pending:
            return {"ok": True, "received": 0, "closed": 0, "pending": 0, "inventory": None}
        session = ReceiptSession(lambda: get_steam_credentials())
        cfg = load_app_config_validated()
        game = (cfg.get("buff") or {}).get("game", "csgo")
        blocked = {"ok": False, "pending": len(pending), "error": "账号、会话或履约授权无法核实，保留待收货"}
        if game != "csgo":
            return blocked
        # A history read alone does not require a new BUFF login probe.
        targets = [p["buff_order_id"] for p in pending if p.get("buff_order_id")
                   and (not session.steam_id or identifier(p.get("account_id")) == session.steam_id)]
        started = time.monotonic()
        try:
            orders = buff_client.get_purchase_history_orders(game, targets) if targets else []
        except httpx.RequestError as exc:
            reason = "TLS 连接被提前关闭" if "UNEXPECTED_EOF" in str(exc) or "TLS" in str(exc) else type(exc).__name__
            raise RuntimeError(
                "收货对账失败：BUFF 购买历史 GET buff.163.com/api/market/buy_order/history "
                f"连接异常（{reason}），本轮未应用收货匹配。"
            ) from None
        if not isinstance(orders, list) or not session.binding_current(buff_client, passive=True):
            return blocked
        diagnostics = {}
        snapshot = ReceiptSnapshot(purchases, orders, session.steam_id, diagnostics=diagnostics)
        if not _send_missed_offers(buff_client, snapshot, session, cfg, started) or not session.current():
            return blocked
        inventory, inventory_error = None, ""
        if any(o.get("state") == "SUCCESS" and not o.get("error_text") for _, o in snapshot.owned.values()):
            ok, items, inventory_error = scan_inventory()
            if ok:
                inventory = items
        if not session.current():
            return blocked
        received, closed = plan_with_evidence(purchases, snapshot.owned, inventory or [], session, diagnostics)

        def writable(row):
            return (row["purchase"]["buff_order_id"] in snapshot.current(get_purchases())
                    and session.binding_current(buff_client, passive=True)
                    and workers._buff_background_request_is_safe())

        n_closed = n_received = 0
        with accounts.current_account_guard():
            if not session.can_trade() or not workers._buff_background_request_is_safe():
                return blocked
            for row in closed:
                if not writable(row):
                    return blocked
                _archive_closed([row])  # Durable audit before removing a refunded holding.
                if not writable(row):
                    return blocked
                n_closed += db_apply_receipt_reconciliation(row["purchase"], closed=True)
            for row in received:
                if not writable(row):
                    return blocked
                n_received += apply_receipt(row)
        remaining = sum(bool(p.get("pending_receipt")) for p in get_purchases())
        if n_received or n_closed:
            log(f"[收货对账] 已补记到账 {n_received} 件，已归档失败/退款 {n_closed} 笔，剩余待收货 {remaining} 件",
                "info", category="receive")
        return {"ok": True, "received": n_received, "closed": n_closed,
                "pending": remaining, "inventory": inventory, "inventory_error": inventory_error,
                "unmatched_reasons": diagnostics}
