"""Transaction-local business journal and materialized listing/settlement records."""
import json
import math
import threading
import time
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo
from sqlmodel import select
from app.trading_models import MarketListing, RepriceJob, TradeEvent, TradeSettlement, TradingPolicy
from utils.sale_day import (
    classify_settlement_date,
    local_day_bounds,
    settlement_matches_day_range,
    unique_local_day,
)

OPEN_JOBS = {"planned", "removing", "awaiting_inventory", "ready", "submitting", "confirming", "needs_review"}
OPEN_LISTINGS = {"submitted", "pending_confirmation", "active", "unknown", "repricing"}
TZ = ZoneInfo("Asia/Shanghai")
_snapshot_lock = threading.RLock()


class VerifiedSettlementError(ValueError):
    """Raised when an ordinary edit attempts to overwrite or clear verified settlement evidence."""


def is_verified_settlement(settlement) -> bool:
    """True when a settlement has authoritative external verification (e.g. Steam history)."""
    return settlement is not None and (
        settlement.amount_source == "steam_history" or bool(settlement.external_id)
    )


def _settlement_payload(settlement) -> dict:
    return {
        "purchase_id": settlement.purchase_id,
        "external_id": settlement.external_id,
        "assetid": settlement.assetid,
        "proceeds_minor": settlement.proceeds_minor,
        "currency": settlement.currency or "UNKNOWN",
        "amount_source": settlement.amount_source,
        "verified": is_verified_settlement(settlement),
        "sold_at": settlement.sold_at,
        "sold_day": settlement.sold_day,
        "sold_day_local": settlement.sold_day_local,
        "date_label": settlement.date_label,
        "time_precision": settlement.time_precision,
        "detected_at": settlement.detected_at,
    }


def _aggregate_proceeds_by_currency(settlements):
    by_currency = {}
    estimated_count = 0
    unknown_count = 0
    for settlement in settlements:
        currency = settlement.currency or "UNKNOWN"
        group = by_currency.setdefault(
            currency,
            {"count": 0, "proceeds_minor": None, "estimated_count": 0, "unknown_count": 0},
        )
        group["count"] += 1
        if settlement.amount_source not in ("steam_history", "user_reported"):
            group["estimated_count"] += 1
            estimated_count += 1
        amount = settlement.proceeds_minor
        if amount is None:
            group["unknown_count"] += 1
            unknown_count += 1
            continue
        group["proceeds_minor"] = (group["proceeds_minor"] or 0) + amount
    return by_currency, estimated_count, unknown_count


def purchase_ledger_states(purchase_ids):
    """Return authoritative ledger state and settlement info keyed by purchase_id."""
    ids = [int(pid) for pid in (purchase_ids or ()) if pid]
    if not ids:
        return {}
    from app.database import Purchase, get_session

    with get_session() as s:
        purchases = {
            p.id: p for p in s.exec(select(Purchase).where(Purchase.id.in_(ids))).all()
        }
        settlements = {
            r.purchase_id: r
            for r in s.exec(select(TradeSettlement).where(TradeSettlement.purchase_id.in_(ids))).all()
        }
        listings = s.exec(
            select(MarketListing)
            .where(MarketListing.purchase_id.in_(ids))
            .order_by(MarketListing.submitted_at)
        ).all()
        latest_listings = {r.purchase_id: r for r in listings}
        jobs = s.exec(
            select(RepriceJob)
            .where(RepriceJob.purchase_id.in_(ids), RepriceJob.status.in_(OPEN_JOBS))
            .order_by(RepriceJob.created_at)
        ).all()
        active_jobs = {r.purchase_id: r for r in jobs}
        out = {}
        for pid in ids:
            purchase = purchases.get(pid)
            settlement = settlements.get(pid)
            if purchase is None and settlement is None:
                continue
            state = (
                "sold"
                if settlement is not None
                else purchase_state(purchase, None, latest_listings.get(pid), active_jobs.get(pid))
            )
            out[pid] = {
                "state": state,
                "sold": state == "sold",
                "settlement": _settlement_payload(settlement) if settlement else None,
            }
        return out


def purchase_archive_state(purchase_id: int) -> str:
    """Return 'active', 'archived', or 'missing' for a purchase id."""
    if not purchase_id:
        return "missing"
    from app.database import Purchase, get_session

    with get_session() as s:
        row = s.get(Purchase, int(purchase_id))
        if row is None:
            return "missing"
        return "archived" if row.archived_at is not None else "active"


def minor(value):
    return int((Decimal(str(value)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def add_event(session, purchase_id, kind, message, *, key=None, at=None,
              precision="exact", source="application", details=None, require_new=False):
    if key and session.exec(select(TradeEvent).where(TradeEvent.dedupe_key == key)).first():
        if require_new:
            raise ValueError("原始交易事件已存在，不能覆盖")
        return
    session.add(TradeEvent(purchase_id=purchase_id, kind=kind, message=message,
                          dedupe_key=key, occurred_at=at, precision=precision, source=source,
                          details=json.dumps(details or {}, ensure_ascii=False, sort_keys=True)))


# Absence is legitimate history. None is reserved for unusable evidence.
NO_PAY_METHOD = object()


def _valid_pay_method(value):
    return type(value) is int and value in (49, 6)


def _unique_details(pairs):
    details = dict(pairs)
    if len(details) != len(pairs):
        raise ValueError("购买事件包含重复字段")
    return details


def _original_pay_method(row, event):
    if event is None or event.dedupe_key != f"purchase:{row.id}" or not row.buff_order_id:
        return None
    try:
        details = json.loads(event.details, object_pairs_hook=_unique_details)
        if not isinstance(details, dict) or details.get("order_id") != row.buff_order_id:
            return None
        old = not {"buff_pay_method", "run_id", "buff_sell_order_id"}.intersection(details)
        if old and not row.run_id:
            return NO_PAY_METHOD
        # A bootstrap-generated legacy event cannot replace a lost run receipt.
        if (event.source != "application" or details.get("name") != row.name
                or type(details.get("cost_minor")) is not int or details["cost_minor"] != minor(row.price)):
            return None
        if old:
            return NO_PAY_METHOD
        method = details.get("buff_pay_method")
        if (not _valid_pay_method(method) or details["run_id"] != row.run_id
                or details["buff_sell_order_id"] != row.buff_sell_order_id):
            return None
        return method
    except (TypeError, ValueError, KeyError, RecursionError, ArithmeticError):
        return None


def purchase_pay_methods(session, rows, *, for_update=False):
    """Read only original events for the requested BUFF orders, keyed by purchase id."""
    orders = {row.id: row for row in rows if row.platform in (None, "BUFF")
              and (row.buff_order_id or row.run_id)}
    ids = list(orders)
    methods = {}
    for start in range(0, len(ids), 500):
        batch = ids[start:start + 500]  # Bound the number of SQL parameters on SQLite.
        stmt = select(TradeEvent.purchase_id, TradeEvent.dedupe_key, TradeEvent.source,
                      TradeEvent.details).where(TradeEvent.kind == "purchased", TradeEvent.purchase_id.in_(batch))
        if for_update:
            stmt = stmt.with_for_update()
        originals = {}
        for event in session.exec(stmt):
            # Never resolve ambiguous evidence by picking the first or last event.
            pid = event.purchase_id
            originals[pid] = event if pid not in originals else None
        for pid in batch:
            row = orders[pid]
            if pid not in originals and not row.run_id:
                continue  # Pre-run imports may have no journal at all.
            method = _original_pay_method(row, originals.get(pid))
            if method is not NO_PAY_METHOD:
                methods[pid] = method
    return methods


def audit_purchase(session, row, before, *, legacy=False, account_id=None, buff_pay_method=NO_PAY_METHOD):
    """Called before the same DB transaction commits the purchase mutation.

    ``account_id`` is the Steam account this purchase belongs to.  It is an
    input, never read from the ambient credentials here: the credentials can
    have switched since the buy, and binding then would attach the item to the
    wrong account (which the receipt audit later refuses to reconcile).
    """
    now = time.time()
    if not row.account_id and not legacy and before is None and account_id:
        row.account_id = str(account_id)
    after = row.model_dump()
    if before is None:
        details = {"name": row.name, "cost_minor": minor(row.price), "order_id": row.buff_order_id}
        if buff_pay_method is not NO_PAY_METHOD:
            if (not _valid_pay_method(buff_pay_method) or legacy or not row.buff_order_id
                    or row.platform not in (None, "BUFF")):
                raise ValueError("BUFF 订单付款渠道必须是整数 49 或 6")
            # Bind the channel to the original order, not a later edit or a different run.
            details.update(buff_pay_method=buff_pay_method, run_id=row.run_id,
                           buff_sell_order_id=row.buff_sell_order_id)
        add_event(session, row.id, "purchased", "已记录购买", key=f"purchase:{row.id}",
                  at=row.at or None, source="legacy" if legacy else "application", details=details,
                  require_new=buff_pay_method is not NO_PAY_METHOD)
    else:
        tracked = ("assetid", "pending_receipt", "listing", "listing_status", "sale_price", "price", "name")
        changes = {k: {"old": before.get(k), "new": after.get(k)} for k in tracked if before.get(k) != after.get(k)}
        if changes:
            kind, message = "record_updated", "交易记录已更新"
            if before.get("pending_receipt") and not row.pending_receipt and row.assetid:
                kind, message = "received", "饰品已收货"
            elif before.get("assetid") and before.get("assetid") != row.assetid:
                kind, message = "asset_changed", "资产标识已变更"
            elif "listing_status" in changes:
                labels = {"submitted": "上架请求已提交，等待核实", "pending_confirmation": "等待 Steam 确认", "active": "已核实正式在售", "error": "状态需要核实"}
                kind, message = "listing_state", labels.get(row.listing_status, "挂单状态已更新")
            add_event(session, row.id, kind, message, at=now, details=changes)
    # Legacy sold_at is discovery time, never a precise Steam execution time.
    if row.sale_price and row.sale_price > 0 and not session.get(TradeSettlement, row.id):
        session.add(TradeSettlement(purchase_id=row.id, assetid=row.assetid or "",
                                   proceeds_minor=minor(Decimal(str(row.sale_price)) / Decimal("1.15")),
                                   detected_at=row.sold_at or now, amount_source="estimated_legacy"))
        add_event(session, row.id, "sale_recorded", "已记录售出，实际成交时间待核实",
                  key=f"legacy-settlement:{row.id}", precision="unknown", source="legacy")


def import_listing_action(session, sale):
    from app.database import Purchase
    if session.exec(select(MarketListing).where(MarketListing.legacy_sale_id == sale.id)).first():
        return
    rows = session.exec(select(Purchase).where(Purchase.assetid == sale.assetid)).all()
    if len(rows) != 1:
        return  # Never bind personal or same-name items by name.
    p = rows[0]
    pending = session.exec(select(MarketListing).where(MarketListing.purchase_id == p.id,
                  MarketListing.status == "submitted", MarketListing.legacy_sale_id == None,
                  MarketListing.steam_listing_id == None).order_by(MarketListing.submitted_at.desc())).first()
    if pending:
        pending.legacy_sale_id = sale.id
        session.add(pending)
    else:
        session.add(MarketListing(purchase_id=p.id, account_id=p.account_id, assetid=sale.assetid,
                                 legacy_sale_id=sale.id, buyer_minor=minor(sale.price),
                                 submitted_at=sale.at, status="sold" if p.sale_price else "submitted"))
    add_event(session, p.id, "listing_submitted", "上架请求已提交", key=f"listing-action:{sale.id}",
              at=sale.at, source="listing_action", details={"buyer_minor": minor(sale.price)})


def bootstrap_ledger():
    from app.database import Purchase, Sale, get_session
    with get_session() as s:
        for p in s.exec(select(Purchase)).all():
            audit_purchase(s, p, None, legacy=True)
        for action in s.exec(select(Sale).order_by(Sale.at)).all():
            import_listing_action(s, action)
        if not s.get(TradingPolicy, 1):
            s.add(TradingPolicy())
        s.commit()
    backfill_sold_day_local()


def backfill_sold_day_local():
    """Derive the local sale day for settlements recorded before it existed."""
    from app.database import Purchase, get_session
    with get_session() as s:
        rows = s.exec(select(TradeSettlement).where(
            TradeSettlement.sold_day.is_not(None),
            TradeSettlement.sold_day_local.is_(None),
        )).all()
        for settlement in rows:
            latest = s.exec(select(MarketListing).where(MarketListing.purchase_id == settlement.purchase_id)
                            .order_by(MarketListing.submitted_at.desc())).first()
            purchase = s.get(Purchase, settlement.purchase_id)
            settlement.sold_day_local = unique_local_day(
                settlement.sold_day,
                submitted_at=latest.submitted_at if latest else (purchase.at if purchase else None),
                detected_at=settlement.detected_at,
            )
            s.add(settlement)
        if rows:
            s.commit()


def get_policy():
    from app.database import get_session
    with get_session() as s:
        p = s.get(TradingPolicy, 1)
        return (p or TradingPolicy()).model_dump()


def live_listing(s, purchase_id):
    return s.exec(select(MarketListing).where(MarketListing.purchase_id == purchase_id,
                  MarketListing.status.in_(OPEN_LISTINGS)).order_by(MarketListing.submitted_at.desc())).first()


def record_snapshot(snapshot, account_id, now=None, *, purchase_ids=None):
    """A complete remote snapshot provides positive listing evidence, not sale evidence."""
    from app.database import Purchase, get_session
    now = time.time() if now is None else now
    with _snapshot_lock, get_session() as s:
        policy = s.get(TradingPolicy, 1) or TradingPolicy()
        for p in s.exec(select(Purchase)).all():
            if purchase_ids is not None and (p.id not in purchase_ids or not p.listing):
                continue
            if p.archived_at or p.sale_price or p.pending_receipt or (p.account_id and p.account_id != account_id):
                continue
            remote = snapshot.get(str(p.assetid or ""))
            if not remote:
                current = live_listing(s, p.id)
                if current and current.status in ("active", "pending_confirmation"):
                    current.status = "unknown"
                    current.checked_at = now
                    current.last_reason = "挂单未出现在最新列表，等待成交或返库证据"
                    s.add(current)
                continue
            p.account_id = account_id
            current = s.exec(select(MarketListing).where(MarketListing.steam_listing_id == remote["listing_id"])).first()
            if current and current.purchase_id != p.id:
                continue
            if not current:
                candidate = live_listing(s, p.id)
                if candidate and not candidate.steam_listing_id:
                    current = candidate
                else:
                    current = MarketListing(purchase_id=p.id, assetid=p.assetid, account_id=account_id,
                                            submitted_at=now)
                current.steam_listing_id = remote["listing_id"]
            old_status = current.status
            current.account_id = account_id
            current.status = remote["status"]
            current.checked_at = now
            if remote.get("buyer_minor") is not None:
                current.buyer_minor = remote["buyer_minor"]
            if remote.get("seller_minor") is not None:
                current.seller_minor = remote["seller_minor"]
            if remote.get("currency"):
                current.currency = remote["currency"]
            if current.status == "active" and current.activated_at is None:
                remote_created = remote.get("created_at")
                if old_status != "pending_confirmation" and isinstance(remote_created, (int, float)) and p.at <= remote_created <= now:
                    current.activated_at = remote_created
                    current.activation_source = "steam_created"
                else:
                    current.activated_at = now
                    current.activation_source = "first_verified"
                current.next_evaluation_at = current.activated_at + policy.age_hours * 3600
            p.listing = True
            p.listing_status = current.status
            s.add(current)
            s.add(p)
            if old_status != current.status:
                # A temporarily missing/repricing listing can be observed again.
                # Its identity is unchanged: record each verified state once.
                previous = s.exec(select(TradeEvent).where(
                    TradeEvent.purchase_id == p.id, TradeEvent.kind == "listing_verified")).all()
                observed = any(json.loads(e.details).get("listing_id") == current.steam_listing_id
                               and json.loads(e.details).get("state") == current.status for e in previous)
                if not observed:
                    add_event(s, p.id, "listing_verified", "已核实正式在售" if current.status == "active" else "等待 Steam 确认",
                              key=f"listing:{current.steam_listing_id}:{current.status}",
                              at=now, details={"listing_id": current.steam_listing_id, "state": current.status})
        s.commit()


def record_settlements(records, account_id):
    from app.database import Purchase, get_session
    now = time.time()
    count = 0
    with get_session() as s:
        purchases = s.exec(select(Purchase)).all()
        for rec in records:
            matches = [p for p in purchases if str(p.assetid or "") == rec["assetid"] and (not p.account_id or p.account_id == account_id)]
            if len(matches) != 1:
                # A relisted item can have an earlier asset ID.
                listings = s.exec(select(MarketListing).where(MarketListing.assetid == rec["assetid"], MarketListing.account_id == account_id)).all()
                ids = {q.purchase_id for q in listings}
                matches = [p for p in purchases if p.id in ids]
            if len(matches) != 1:
                continue
            p = matches[0]
            existing = s.get(TradeSettlement, p.id)
            if existing and existing.external_id == rec["external_id"] and existing.amount_source == "steam_history":
                continue
            settlement = existing or TradeSettlement(purchase_id=p.id)
            settlement.external_id = rec["external_id"]
            settlement.assetid = rec["assetid"]
            settlement.proceeds_minor = rec["proceeds_minor"]
            settlement.currency = rec["currency"]
            settlement.amount_source = "steam_history"
            settlement.date_label = rec.get("date_label", "")
            settlement.sold_day = rec.get("sold_day")
            settlement.detected_at = existing.detected_at if existing else now
            p.account_id = account_id
            p.listing = False
            p.listing_status = None
            # Compatibility values are not used as authoritative amounts in the new UI.
            if rec["currency"] == "CNY":
                p.sale_price = round(rec["proceeds_minor"] / 100 * 1.15, 2)
            sold_at = rec.get("sold_at")
            if isinstance(sold_at, (int, float)) and sold_at > 0:
                settlement.sold_at = float(sold_at)
                settlement.time_precision = "exact"
                settlement.sold_day_local = datetime.fromtimestamp(float(sold_at), TZ).date().isoformat()
                p.sold_at = p.sold_at or float(sold_at)
            else:
                settlement.time_precision = "day" if settlement.sold_day else "unknown"
                p.sold_at = p.sold_at or now
                # A sorted re-read can return old rows whose listing we still hold
                # as open.  Read the bounds before closing anything so the local
                # day is derived from what we observed, not from this detection.
                latest = s.exec(select(MarketListing).where(MarketListing.purchase_id == p.id)
                                .order_by(MarketListing.submitted_at.desc())).first()
                settlement.sold_day_local = unique_local_day(
                    settlement.sold_day,
                    submitted_at=latest.submitted_at if latest else p.at,
                    detected_at=settlement.detected_at,
                )
            s.add(p)
            s.add(settlement)
            for listing in s.exec(select(MarketListing).where(MarketListing.purchase_id == p.id)).all():
                if listing.status in OPEN_LISTINGS:
                    listing.status = "sold"
                    listing.ended_at = now
                    listing.last_reason = "Steam 成交历史已确认售出"
                    s.add(listing)
            for job in s.exec(select(RepriceJob).where(RepriceJob.purchase_id == p.id, RepriceJob.status.in_(OPEN_JOBS))).all():
                job.status, job.updated_at = "sold", now
                s.add(job)
            add_event(s, p.id, "sold", "Steam 已确认成交", key="sale:" + rec["external_id"],
                      precision=settlement.time_precision, source="steam_history",
                      details={"proceeds_minor": rec["proceeds_minor"], "currency": rec["currency"],
                               "date_label": settlement.date_label, "sold_day": settlement.sold_day,
                               "sold_day_local": settlement.sold_day_local})
            count += 1
        s.commit()
    return count


def record_error(purchase_id, message, key=None):
    from app.database import get_session
    with get_session() as s:
        add_event(s, purchase_id, "attention", message, key=key, at=time.time())
        s.commit()


def managed_sale_candidates(session, owner, remote, submitted=()):
    """Read-only, exact ownership index. Include archived/foreign rows in collisions."""
    from collections import Counter
    from app.database import Purchase, Sale

    purchases = session.exec(select(Purchase)).all()
    counts = Counter(str(p.assetid or "").strip() for p in purchases)
    occupied_ids, occupied_assets = set(), set(remote)
    policy = session.get(TradingPolicy, 1)
    blocked = bool(policy and policy.mutation_retry_at > time.time())
    for row in session.exec(select(TradeSettlement)).all():
        occupied_ids.add(row.purchase_id)
        occupied_assets.add(row.assetid)
    for job in session.exec(select(RepriceJob).where(RepriceJob.status.in_(OPEN_JOBS | {"sold"}))).all():
        occupied_ids.add(job.purchase_id)
        occupied_assets.update((job.assetid, job.old_assetid))
    for row in session.exec(select(MarketListing).where(MarketListing.status.in_(OPEN_LISTINGS | {"sold"}))).all():
        occupied_ids.add(row.purchase_id)
        occupied_assets.add(row.assetid)
        if (row.account_id in ("", owner) and row.status in ("unknown", "submitted", "active", "pending_confirmation")
                and row.assetid not in submitted and row.assetid not in remote):
            blocked = True
    occupied_assets.update(session.exec(select(Sale.assetid)).all())
    # Do not rely solely on a mutable Purchase.listing bit or a process-local cache.
    claimed_ids, claimed_keys = set(), set()
    for pid, key in session.exec(select(TradeEvent.purchase_id, TradeEvent.dedupe_key)
                                 .where(TradeEvent.source == "managed_sale")):
        claimed_ids.add(pid)
        claimed_keys.add(key)
    rows = {}
    for p in purchases:
        aid = p.assetid
        if p.account_id != owner or not aid:
            continue
        claimed = p.id in claimed_ids or f"managed-sale:{aid}" in claimed_keys
        if ((claimed or p.listing or p.listing_status in OPEN_LISTINGS) and aid not in remote
                and aid not in submitted and p.sale_price is None and p.sold_at is None
                and p.archived_at is None and p.id not in occupied_ids):
            blocked = True
        legacy = all(value is None for value in (p.platform, p.app_id, p.run_id, p.fulfillment))
        if (not legacy and (p.platform != "BUFF" or p.app_id != 730 or p.fulfillment != "received")
                or counts[aid] != 1 or not p.name or p.name != p.name.strip()
                or p.archived_at is not None or p.pending_receipt or p.listing or p.listing_status
                or p.sale_price is not None or p.sold_at is not None or p.batch_id
                or not math.isfinite(p.price) or p.price <= 0
                or p.id in occupied_ids or aid in occupied_assets or claimed):
            continue
        rows[aid] = dict(p.model_dump(), _db_id=p.id)
    return rows, blocked


def _guard_managed_reservation(session):
    """Refuse a transient ledger or a schema without the cross-process claim."""
    from sqlalchemy import inspect
    from app.database import _begin_fulfillment_write

    conn = session.connection()
    if conn.dialect.name == "sqlite":
        if (not any(row[1] == "main" and row[2] for row in conn.exec_driver_sql("PRAGMA database_list"))
                or not conn.exec_driver_sql("PRAGMA synchronous").scalar_one()
                or conn.exec_driver_sql("PRAGMA journal_mode").scalar_one() in ("memory", "off")):
            raise ValueError("non-durable ledger")
        _begin_fulfillment_write(session)  # SQLite ignores FOR UPDATE.
    elif conn.dialect.name == "postgresql":
        if conn.exec_driver_sql("SELECT relpersistence FROM pg_class WHERE oid = 'tradeevent'::regclass").scalar_one() != "p":
            raise ValueError("non-durable ledger")
    else:
        raise ValueError("unsupported ledger")
    keys = inspect(conn).get_unique_constraints(TradeEvent.__tablename__)
    if not any(key["column_names"] == ["dedupe_key"] for key in keys):
        raise ValueError("missing unique claim")


def begin_listing_attempt(purchase_id, assetid, buyer_minor, seller_minor, currency, *,
                          max_final_cost_ratio=None, cny_per_account=None,
                          managed_purchase=None, remote=None, submitted=()):
    from app.database import get_session, Purchase
    from app.services.repricing import item_has_job
    with get_session() as s:
        managed = managed_purchase is not None
        if managed:
            _guard_managed_reservation(s)
            p = s.get(Purchase, purchase_id, with_for_update=True)
            candidates, blocked = managed_sale_candidates(s, managed_purchase["account_id"], remote, submitted)
            if (blocked or not p or p.id != managed_purchase["_db_id"]
                    or candidates.get(assetid) != managed_purchase or currency != "CNY"
                    or max_final_cost_ratio is None):
                raise ValueError("受管资产或占用状态已变化，未提交上架")
        else:
            p = s.get(Purchase, purchase_id)
        if (not p or p.archived_at or p.assetid != assetid or p.listing or p.pending_receipt or p.sale_price
                or s.get(TradeSettlement, p.id) or (not managed and item_has_job(p.id))):
            raise ValueError("物品状态已变化，未提交上架")
        if max_final_cost_ratio is not None:
            from utils.money import minimum_proceeds_minor
            rate = 1 if currency == "CNY" else cny_per_account
            if seller_minor < minimum_proceeds_minor(p.price, max_final_cost_ratio, rate):
                raise ValueError("按最新购入成本核算后净到账不足，未提交上架")
        listing = MarketListing(purchase_id=p.id, account_id=p.account_id, assetid=assetid,
                                buyer_minor=buyer_minor, seller_minor=seller_minor, currency=currency)
        p.listing, p.listing_status = True, "submitted"
        s.add(p); s.add(listing)
        # A unique event and the reservation commit *before* the managed POST.
        # Even independent processes racing the same asset cannot both submit.
        claim = (dict(key=f"managed-sale:{assetid}", source="managed_sale", require_new=True)
                 if managed else {})
        add_event(s, p.id, "listing_attempt", "准备提交 Steam 上架请求", at=time.time(),
                  details={"buyer_minor": buyer_minor, "seller_minor": seller_minor, "currency": currency},
                  **claim)
        s.commit()
        return listing.id


def finish_listing_attempt(listing_id, *, rejected=False, message=""):
    if not listing_id:
        return
    from app.database import get_session, Purchase
    with get_session() as s:
        listing = s.get(MarketListing, listing_id)
        if not listing or listing.status != "submitted":
            return
        listing.last_reason = message
        if rejected:
            listing.status, listing.ended_at = "rejected", time.time()
            p = s.get(Purchase, listing.purchase_id)
            if p and p.assetid == listing.assetid and p.listing_status == "submitted":
                p.listing, p.listing_status = False, "error"
                s.add(p)
        s.add(listing)
        add_event(s, listing.purchase_id, "listing_rejected" if rejected else "listing_unknown",
                  "上架被拒绝" if rejected else "上架结果待核实", at=time.time(), details={"reason": message})
        s.commit()


def sync_manual_sale(session, row, data):
    settlement = session.get(TradeSettlement, row.id)
    if is_verified_settlement(settlement):
        mutates_settlement = (
            "_sale_proceeds_minor" in data
            or "sale_price" in data
            or "sold_at" in data
            or data.get("listing") is True
            or data.get("pending_receipt") is True
        )
        if mutates_settlement:
            raise VerifiedSettlementError("该记录已有核实成交结算，不可通过普通编辑改写或清除")
    if "_sale_proceeds_minor" not in data:
        return
    amount = data["_sale_proceeds_minor"]
    if amount > 0:
        settlement = settlement or TradeSettlement(purchase_id=row.id, assetid=row.assetid or "")
        settlement.proceeds_minor, settlement.currency = amount, "CNY"
        settlement.amount_source = "user_reported"
        settlement.external_id = None
        settlement.sold_at, settlement.sold_day, settlement.sold_day_local, settlement.time_precision = (
            None, None, None, "unknown"
        )
        settlement.detected_at = time.time()
        row.listing, row.listing_status = False, None
        session.add(row); session.add(settlement)
    elif settlement:
        session.delete(settlement)
    add_event(session, row.id, "manual_settlement", "用户修正成交记录", at=time.time(), source="user",
              details={"proceeds_minor": amount, "currency": "CNY"})


def purchase_state(purchase, settlement, listing=None, job=None):
    """Shared sale/holding classification; compatibility prices are not evidence."""
    if settlement is not None:
        return "sold"
    if purchase.archived_at:
        return "archived"
    if job:
        return "attention" if job.status == "needs_review" else "repricing"
    if purchase.pending_receipt:
        return "pending_receipt"
    if listing and listing.status in OPEN_LISTINGS:
        return listing.status
    return "unknown" if purchase.listing or purchase.listing_status == "error" else "holding"


def dashboard_overview():
    """Aggregate the same durable purchase/settlement facts as the trading center."""
    from app.database import Purchase, get_session
    with get_session() as s:
        purchases = s.exec(select(Purchase).order_by(Purchase.at.desc(), Purchase.id.desc())).all()
        settlements = {r.purchase_id: r for r in s.exec(select(TradeSettlement)).all()}
        states = {p.id: purchase_state(p, settlements.get(p.id)) for p in purchases}
        sold = [p for p in purchases if states[p.id] == "sold"]
        holdings = [p for p in purchases if states[p.id] not in ("sold", "archived")]
        recent = [p for p in purchases if p.archive_reason != "order_closed" or states[p.id] == "sold"]
        by_currency, estimated_count, unknown_count = _aggregate_proceeds_by_currency(
            [settlements[p.id] for p in sold]
        )
        profit_minor, cny_count = 0, 0
        ratios = []
        for p in sold:
            settlement = settlements[p.id]
            currency = settlement.currency or "UNKNOWN"
            amount = settlement.proceeds_minor
            if amount is None:
                continue
            if currency == "CNY":
                cny_count += 1
                cost = minor(p.price)
                profit_minor += amount - cost
                if amount > 0 and cost > 0:
                    ratios.append(Decimal(cost) / Decimal(amount))
        return {
            "holding_cost": sum(minor(p.price) for p in holdings) / 100,
            "holding_count": len(holdings),
            "sold_count": len(sold),
            "total_purchased": sum(minor(p.price) for p in sold) / 100,
            # Retain the old CNY gross field for API compatibility only. The UI
            # uses proceeds_by_currency and never reverses fees on this value.
            "total_sold": sum(minor(p.sale_price or 0) for p in sold
                              if settlements[p.id].currency == "CNY") / 100,
            "total_profit": profit_minor / 100 if cny_count or not sold else None,
            "discount_ratio": float(round(sum(ratios) / len(ratios), 4)) if ratios else None,
            "proceeds_by_currency": by_currency,
            "cny_settled_count": cny_count,
            "estimated_sold_count": estimated_count,
            "unknown_proceeds_count": unknown_count,
            "last_purchase_at": max((p.at for p in recent), default=None),
            "recent_purchases": [{"name": p.name, "price": p.price, "at": p.at,
                                  "sold": states[p.id] == "sold", "state": states[p.id],
                                  "pending_receipt": bool(p.pending_receipt)} for p in recent[:5]],
        }


def trading_overview(days=0, status="", query="", page=1, page_size=50):
    from app.database import Purchase, get_session
    today = datetime.now(TZ).date()
    today_iso = today.isoformat()
    cutoff = datetime.combine(today - timedelta(days=max(days - 1, 0)), datetime.min.time(), TZ).timestamp() if days else 0
    cutoff_date = datetime.fromtimestamp(cutoff, TZ).date() if days else None
    with get_session() as s:
        purchases = s.exec(select(Purchase).order_by(Purchase.at.desc())).all()
        settlements = {r.purchase_id: r for r in s.exec(select(TradeSettlement)).all()}
        listings = s.exec(select(MarketListing).order_by(MarketListing.submitted_at)).all()
        latest = {r.purchase_id: r for r in listings}
        jobs = s.exec(select(RepriceJob).order_by(RepriceJob.created_at)).all()
        active_jobs = {r.purchase_id: r for r in jobs if r.status in OPEN_JOBS}
        summary = {"today_bought": 0, "today_cost_minor": 0, "today_sold": 0, "today_proceeds_minor": 0,
                   "today_proceeds_by_currency": {}, "today_ambiguous_sold": 0, "unknown_date_sold": 0,
                   "active": 0, "pending_confirmation": 0, "attention": 0, "repricing": 0}
        today_confirmed_settlements = []
        items, sold_rows, listed_rows = [], [], []
        for p in purchases:
            settlement, listing, job = settlements.get(p.id), latest.get(p.id), active_jobs.get(p.id)
            state = purchase_state(p, settlement, listing, job)
            date_info = None
            settlement_dict = None
            if settlement:
                submitted_at = listing.submitted_at if listing else (p.at if p.at else None)
                date_info = classify_settlement_date(
                    sold_at=settlement.sold_at,
                    time_precision=settlement.time_precision,
                    sold_day=settlement.sold_day,
                    sold_day_local=settlement.sold_day_local,
                    submitted_at=submitted_at,
                    detected_at=settlement.detected_at,
                )
                settlement_dict = {
                    **settlement.model_dump(),
                    "currency": settlement.currency or "UNKNOWN",
                    "verified": is_verified_settlement(settlement),
                    "date_status": date_info["status"],
                    "effective_local_day": date_info["local_day"],
                    "possible_local_days": (
                        list(date_info["possible_days"])
                        if date_info["status"] == "ambiguous" and date_info["possible_days"]
                        else None
                    ),
                }
            row = {"id": p.id, "name": p.name, "assetid": p.assetid, "icon_url": p.icon_url,
                   "cost_minor": minor(p.price), "purchased_at": p.at, "state": state,
                   "listing": listing.model_dump() if listing else None,
                   "settlement": settlement_dict,
                   "job": job.model_dump() if job else None,
                   "listing_count": sum(r.purchase_id == p.id for r in listings)}
            if p.archive_reason != "order_closed" and p.at and datetime.fromtimestamp(p.at, TZ).date() == today:
                summary["today_bought"] += 1
                summary["today_cost_minor"] += minor(p.price)
            if settlement and date_info:
                if date_info["status"] == "confirmed" and date_info["local_day"] == today_iso:
                    summary["today_sold"] += 1
                    today_confirmed_settlements.append(settlement)
                elif date_info["status"] == "ambiguous" and settlement_matches_day_range(date_info, today, today):
                    summary["today_ambiguous_sold"] += 1
                elif date_info["status"] == "unknown":
                    summary["unknown_date_sold"] += 1
            if not settlement and not p.archived_at and listing and listing.status in ("active", "pending_confirmation"):
                summary[listing.status] += 1
            if state == "repricing":
                summary["repricing"] += 1
            if state in ("attention", "unknown", "submitted") or (job and job.error):
                summary["attention"] += 1
            matches_query = not query or query.casefold() in p.name.casefold() or query in str(p.assetid or "")
            if matches_query:
                if settlement and (not days or settlement_matches_day_range(date_info, cutoff_date, today)):
                    sold_rows.append(row)
                if not settlement and (listing and listing.status in OPEN_LISTINGS or job):
                    listed_rows.append(row)
                if p.at >= cutoff and (not status or state == status):
                    items.append(row)
        today_by_currency, _, _ = _aggregate_proceeds_by_currency(today_confirmed_settlements)
        summary["today_proceeds_by_currency"] = today_by_currency
        cny_today = today_by_currency.get("CNY")
        summary["today_proceeds_minor"] = (
            cny_today["proceeds_minor"]
            if cny_today is not None
            else (0 if not today_confirmed_settlements else None)
        )
        sold_rows.sort(
            key=lambda r: (
                r["settlement"].get("effective_local_day")
                or (r["settlement"].get("possible_local_days") or [None, None])[1]
                or "",
                r["settlement"].get("sold_at") or r["settlement"]["detected_at"],
            ),
            reverse=True,
        )
        start = (page - 1) * page_size
        return {"items": items[start:start + page_size], "total": len(items), "page": page, "page_size": page_size,
                "listings": listed_rows, "settlements": sold_rows[start:start + page_size], "settlements_total": len(sold_rows),
                "summary": summary, "timezone": "Asia/Shanghai", "policy": get_policy()}
