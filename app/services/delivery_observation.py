"""Read-only legacy delivery evidence. No permission to pay, accept or list an asset."""
from collections import Counter, defaultdict
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time

from buff.order_identity import charge_unverified, matches_cs2_order, sell_link_status, valid_order_id
from utils.money import buy_amount_minor

REPORT = Path("/run/aether-observation/delivery.json")
MAX_AGE = 86400
# One PostgreSQL statement, shared by the read-only observer and the isolated
# console. Count collisions across the whole ledger, including archived rows.
LEDGER_SQL = """
SELECT json_build_object(
  'runs', (SELECT count(*) FROM public.buyrun),
  'run', (SELECT row_to_json(r) FROM (
    SELECT id, run_id, account_id, started_at, budget_minor, spent_minor, count, completed
    FROM public.buyrun ORDER BY id LIMIT 1
  ) r),
  'purchases', (SELECT json_agg(p ORDER BY p._db_id) FROM (
    SELECT id AS _db_id, account_id, name, goods_id, price, at, assetid, listing, sale_price,
           sold_at, pending_receipt, archived_at, buff_order_id, buff_sell_order_id, batch_id,
           bill_order_id, run_id, platform, app_id, fulfillment FROM public.purchase
  ) p),
  'events', (SELECT json_agg(CASE WHEN p.managed THEN json_build_object(
      'id', e.id, 'recorded_at', e.recorded_at,
      'purchase_id', e.purchase_id, 'kind', e.kind, 'occurred_at', e.occurred_at,
      'details', e.details::json, 'source', e.source, 'precision', e.precision,
      'dedupe_key', e.dedupe_key)
    ELSE json_build_object(
      'purchase_id', e.purchase_id, 'kind', e.kind, 'occurred_at', e.occurred_at,
      'details', e.details::json) END ORDER BY e.id)
    FROM public.tradeevent e JOIN (
      SELECT id, pending_receipt, archived_at,
             run_id IS NOT NULL AND EXISTS (SELECT FROM public.buyrun) AS managed
      FROM public.purchase
    ) p ON e.purchase_id=p.id
    WHERE e.kind='purchased' AND (p.managed OR (p.pending_receipt AND p.archived_at IS NULL)))
)::text
"""


def _require(condition):
    if not condition:
        raise ValueError("Unverified delivery continuation")


def _decode(data):
    from app.services.buff_checkout_guard import _reject_duplicate_json_keys, _reject_non_finite_json

    return json.loads(data, object_pairs_hook=_reject_duplicate_json_keys,
                      parse_constant=_reject_non_finite_json)


def _contract(path):
    # Open once, without following links or blocking on a substituted FIFO.
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= 4096
                 and (not info.st_mode & 0o222 or os.fstatvfs(stream.fileno()).f_flag & os.ST_RDONLY))
        data = stream.read(4097)
        _require(len(data) == info.st_size)
    contract = _decode(data)
    amounts = {"budget_minor", "legacy_count", "legacy_max_id", "legacy_cost_minor"}
    _require(isinstance(contract, dict) and set(contract) == amounts | {"run_id", "owner"}
             and re.fullmatch(r"[0-9a-f]{32}", contract["run_id"])
             and re.fullmatch(r"[0-9a-f]{64}", contract["owner"])
             and all(type(contract[k]) is int and contract[k] > 0 for k in amounts))
    return contract


def _check_increment(row, event, run, cost):
    oid, listing = row["buff_order_id"], row["buff_sell_order_id"]
    # SQL exposes nullable bill_order_id even for single purchases. Check its
    # alias separately before using the BUFF contradiction checks.
    single = {k: v for k, v in row.items() if k != "bill_order_id"}
    _require(row["run_id"] == run["run_id"] and row["platform"] == "BUFF"
             and type(row["app_id"]) is int and row["app_id"] == 730
             and type(row["goods_id"]) is int and row["goods_id"] > 0
             and isinstance(row["name"], str) and row["name"] and row["name"].strip() == row["name"]
             and type(row["at"]) in (int, float) and run["started_at"] <= row["at"] < 253402300800
             and valid_order_id(oid) and valid_order_id(listing) and listing != oid
             and row.get("batch_id") in (None, "") and row.get("bill_order_id") in (None, "", oid)
             and matches_cs2_order(single, oid, run["account_id"], recorded=True)
             and row.get("archived_at") is None and "buff_pay_method" not in row)
    if row["fulfillment"] == "received":
        _require(_received_identity(row, run["account_id"]))
    else:
        _require(row["fulfillment"] in ("pending_offer", "pending_receipt")
                 and row["pending_receipt"] is True and row.get("assetid") in (None, "")
                 and row.get("listing") in (None, False)
                 and row.get("sale_price") is None and row.get("sold_at") is None)
    details = event["details"]
    _require(valid_order_id(event["id"]) and event["kind"] == "purchased" and event["source"] == "application"
             and type(event["recorded_at"]) in (int, float) and row["at"] <= event["recorded_at"] < 253402300800
             and event["precision"] == "exact" and event["dedupe_key"] == f"purchase:{row['_db_id']}"
             and type(event["occurred_at"]) in (int, float) and event["occurred_at"] == row["at"]
             and isinstance(details, dict) and type(details["buff_pay_method"]) is int
             and type(details["cost_minor"]) is int
             and details == dict(order_id=oid, name=row["name"], cost_minor=cost,
                                 run_id=run["run_id"], buff_sell_order_id=listing, buff_pay_method=49))


def _project(ledger, contract):
    run = ledger["run"]
    owner = run["account_id"]
    _require(type(run["id"]) is int and run["id"] == 1 and run["run_id"] == contract["run_id"]
             and re.fullmatch(r"[1-9][0-9]*", owner)
             and hashlib.sha256(owner.encode()).hexdigest() == contract["owner"]
             and type(run["started_at"]) in (int, float) and 0 < run["started_at"] < 253402300800
             and type(run["completed"]) is bool
             and all(type(run[k]) is int for k in ("budget_minor", "spent_minor", "count"))
             and run["budget_minor"] == contract["budget_minor"]
             and 0 <= run["spent_minor"] <= run["budget_minor"] and run["count"] >= 0)
    purchases, events = ledger["purchases"], ledger["events"]
    _require(isinstance(purchases, list) and isinstance(events, list)
             and len(purchases) == contract["legacy_count"] + run["count"])
    boundary = contract["legacy_max_id"]
    old_events, new_events = [], {}
    for event in events:
        pk = event["purchase_id"]
        _require(type(pk) is int and pk > 0)
        if pk <= boundary:
            old_events.append(event)
        else:
            _require(pk not in new_events)
            new_events[pk] = event

    old, identifiers, assets = [], set(), set()
    last = legacy_cost = spent = 0
    for row in purchases:
        pk = row["_db_id"]
        _require(type(pk) is int and pk > last and row["account_id"] == owner
                 and type(row["price"]) in (int, float))
        last = pk
        cost = buy_amount_minor(row["price"])
        claims = {str(row.get(k) or "").strip()
                  for k in ("buff_order_id", "bill_order_id", "buff_sell_order_id")} - {""}
        asset = str(row.get("assetid") or "").strip()
        if pk <= boundary:
            _require(row.get("run_id") is None)
            old.append(row)
            legacy_cost += cost
        else:
            _require(identifiers.isdisjoint(claims) and (not asset or asset not in assets))
            _check_increment(row, new_events.pop(pk), run, cost)
            spent += cost
        identifiers.update(claims)
        assets.add(asset)

    _require(len(old) == contract["legacy_count"] and old[-1]["_db_id"] == boundary
             and legacy_cost == contract["legacy_cost_minor"] and spent == run["spent_minor"]
             and not new_events)
    return dict(runs=0, purchases=old, events=old_events)


def continuation_view(ledger, *, path=None) -> dict:
    """Validate one append-only cut. Only the old v2 digest can attest its prefix."""
    try:
        keys = {"runs", "purchases", "events"}
        _require(isinstance(ledger, dict) and set(ledger) in (keys, keys | {"run"})
                 and type(ledger["runs"]) is int and ledger["runs"] in (0, 1))
        if ledger["runs"] == 0:
            _require(ledger.get("run") is None)
            return {k: ledger[k] for k in ("runs", "purchases", "events")}
        contract = _contract(REPORT.with_name("buy-contract.json") if path is None else path)
        return _project(ledger, contract)
    except (OSError, TypeError, KeyError, RecursionError) as exc:
        raise ValueError("Unverified delivery continuation") from exc


def _legacy_event(p, events):
    if len(events) != 1 or "buff_pay_method" in p or any(
        p.get(k) is not None for k in ("run_id", "platform", "app_id", "fulfillment")
    ):
        return False
    event = events[0]
    details = event.get("details")
    return (event.get("kind") == "purchased" and event.get("occurred_at") == p.get("at")
            and isinstance(details, dict) and set(details) == {"order_id", "name", "cost_minor"}
            and details["order_id"] == p["buff_order_id"] and details["name"] == p["name"]
            and type(details["cost_minor"]) is int
            and details["cost_minor"] == buy_amount_minor(p["price"]))


def discover(ledger, orders, owner, now):
    """Select the double-null, pre-run history shape *only* for a Steam read."""
    from app.services.receipt_reconciliation import pending_by_order, positive_id, seller_asset_id

    if ledger["runs"] != 0 or not positive_id(owner):
        return {}
    purchases = ledger["purchases"]
    pending = pending_by_order(purchases, owner)
    events = defaultdict(list)
    for event in ledger["events"] or []:
        events[event["purchase_id"]].append(event)
    bills = Counter(str(o.get("id", "")).strip() for o in orders)
    assets = Counter(seller_asset_id(o) for o in orders)
    listings = Counter(p.get("buff_sell_order_id") for p in purchases)
    targets = {}
    for order in orders:
        oid = order.get("id")
        p = pending.get(oid)
        if not p or bills[oid] != 1 or not _legacy_event(p, events[p["_db_id"]]):
            continue
        listing = p.get("buff_sell_order_id")
        created, paid = order.get("created_at"), order.get("buyer_pay_time")
        if not (valid_order_id(listing) and listings[listing] == 1
                and matches_cs2_order(order, oid, owner)
                and order.get("buyer_steamid") == owner and order.get("game") == "csgo"
                and order.get("state") == "SUCCESS" and not order.get("error_text")
                and positive_id(order.get("goods_id")) == positive_id(p["goods_id"])
                and order.get("_market_hash_name") == p["name"]
                and type(created) is int and type(paid) is int and 0 < created <= paid <= now
                and "pay_channel_fee" in order and charge_unverified(order, p["price"])
                and sell_link_status(order, listing) == "null"):
            continue
        asset = order.get("asset_info", {})
        old = positive_id(asset.get("assetid"))
        if (old and assets[old] == 1 and positive_id(asset.get("classid"))
                and str(asset.get("appid")) == "730" and str(asset.get("contextid")) == "2"
                and positive_id(asset.get("goods_id")) == positive_id(p["goods_id"])):
            targets[old] = (p["_db_id"], str(asset["classid"]), paid)
    return targets


def _revision(ledger, owner):
    return hashlib.sha256(json.dumps([owner, ledger], sort_keys=True, allow_nan=False,
                                     separators=(",", ":")).encode()).hexdigest()


def _received_identity(row, owner):
    """Only an unambiguous, individually identified asset can outlive a sale update."""
    asset, oid = row.get("assetid"), row.get("buff_order_id")
    legacy = all(row.get(k) is None for k in ("run_id", "platform", "app_id", "fulfillment"))
    if (not isinstance(owner, str) or not re.fullmatch(r"[1-9][0-9]*", owner)
            or row.get("account_id") != owner or row.get("pending_receipt") is not False
            or row.get("archived_at") is not None
            or not isinstance(asset, str) or not re.fullmatch(r"[1-9][0-9]*", asset)
            or not valid_order_id(oid) or not valid_order_id(row.get("buff_sell_order_id"))
            or row.get("batch_id") or row.get("bill_order_id") not in (None, "", oid)
            or any(type(row.get(k)) is not int or row[k] <= 0 for k in ("_db_id", "goods_id"))
            or type(row.get("at")) not in (int, float) or not 0 < row["at"] < 253402300800
            or not isinstance(row.get("name"), str) or not row["name"] or row["name"] != row["name"].strip()
            or not legacy and (row.get("platform") != "BUFF" or row.get("app_id") != 730
                               or row.get("fulfillment") != "received")):
        return False
    try:
        buy_amount_minor(row.get("price"))
    except ValueError:
        return False
    return True


def _display_revision(ledger, owner):
    """V2 is for presentation only. Never normalize the collector's actual ledger."""
    purchases = ledger["purchases"]
    keys = ("_db_id", "buff_sell_order_id", "assetid")
    # Count before filtering: foreign, archived and pending rows can still collide.
    counts = {k: Counter(str(row.get(k)).strip() for row in purchases) for k in keys}
    # A single order can echo its own bill ID, but no other row may claim it.
    orders = Counter(oid for row in purchases for oid in {
        str(row.get("buff_order_id") or "").strip(), str(row.get("bill_order_id") or "").strip()
    })
    projected = []
    for row in purchases:
        if (_received_identity(row, owner) and orders[row["buff_order_id"]] == 1
                and all(counts[k][str(row[k])] == 1 for k in keys)):
            row = {k: v for k, v in row.items() if k not in ("listing", "sale_price", "sold_at")}
        projected.append(row)
    # Bind the version even when no rows qualify; relabelling a v1 file must fail.
    return _revision({"v": 2, "ledger": {**ledger, "purchases": projected}}, owner)


def _valid_times(start, end, now):
    return (type(start) is int and type(end) is int and 0 < start <= now
            and start <= end < 253402300800)


def report(ledger, owner, targets, facts, now):
    items = []
    for old, (pk, expected_class, paid) in targets.items():
        fact = facts.get(old)
        if fact and fact.get("classid") == expected_class:
            start, end = fact.get("transferred_at"), fact.get("settles_at")
            if _valid_times(start, end, now) and paid <= start:
                items.append(dict(id=pk, transferred_at=start, settles_at=end))
    return dict(v=2, revision=_display_revision(ledger, owner), checked_at=now,
                items=sorted(items, key=lambda item: item["id"]))


def present(snapshot, ledger, owner, now):
    """Reject stale or mismatched snapshots. Never forward arbitrary file contents."""
    if (not isinstance(snapshot, dict) or set(snapshot) != {"v", "revision", "checked_at", "items"}
            or type(snapshot["v"]) is not int or snapshot["v"] not in (1, 2)
            or type(snapshot["checked_at"]) is not int or not 0 <= now - snapshot["checked_at"] <= MAX_AGE
            or not owner or ledger["runs"] != 0 or not ledger["purchases"]
            or not isinstance(snapshot["items"], list) or not snapshot["items"]):
        return None
    revision = _revision if snapshot["v"] == 1 else _display_revision
    if snapshot["revision"] != revision(ledger, owner):
        return None
    allowed = {p["_db_id"] for p in ledger["purchases"] if p["account_id"] == owner
               and p.get("pending_receipt") is True and not p.get("archived_at") and not p.get("assetid")}
    for entry in snapshot["items"]:
        if (not isinstance(entry, dict) or set(entry) != {"id", "transferred_at", "settles_at"}
                or type(entry["id"]) is not int or entry["id"] not in allowed
                or not _valid_times(entry["transferred_at"], entry["settles_at"], snapshot["checked_at"])):
            return None
        allowed.remove(entry["id"])
    return {"checked_at": snapshot["checked_at"], "items": snapshot["items"]}


def read_console_snapshot():
    """Only local reads. Failure of an optional observation cannot hide the ledger."""
    from app.accounts import get_current_account
    from app.database import get_session
    from app.operation_mode import is_console

    if not is_console():
        return None
    try:
        if REPORT.is_symlink() or not REPORT.is_file() or REPORT.stat().st_size > 65536:
            return None
        snapshot = _decode(REPORT.read_bytes())
        owner = (get_current_account() or {}).get("steam_id")
        with get_session() as session:
            ledger = _decode(session.connection().exec_driver_sql(LEDGER_SQL).scalar_one())
        view = continuation_view(ledger)
        # v1 always requires the exact original, complete ledger, not a prefix.
        if ledger["runs"] and (not isinstance(snapshot, dict) or snapshot.get("v") != 2):
            return None
        return present(snapshot, view, owner, time.time())
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None
