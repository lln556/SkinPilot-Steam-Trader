"""Local, read-only comparison of a frozen legacy round. Never a spend grant.

Only a trusted local reader may supply Evidence: original authorization and
opening manifest, independently reconciled order receipts, old process cut,
fresh controls and an audit journal *outside* the rollback domain. Not HTTP
input. Neither a policy timestamp nor pending=False proves any of these.
Use a caller-owned, complete, post-migration SQLAlchemy Core snapshot (no ORM
flush; explicit SQLite BEGIN or PostgreSQL READ ONLY REPEATABLE READ / SERIALIZABLE
with search_path=public and row_security=off). SQLite must use the main ledger.
The whole event journal is pinned across the freeze, but only unannotated
legacy purchased events can substantiate debits, including in the opening set.
Keep pin(conn, read) private for independent review. In a NEW snapshot
call precheck(conn, read, expected=pin_from_review); expose only Verdict.value.

A future importer would need separate authorization B, fence all writers,
hold config/start/checkout/account guards and take exclusive ledger locks
(including empty BuyRun, purchases, events and claims) BEFORE the fresh read.
Recheck the pinned evidence under those locks through commit. Reserve BOTH
handoff and original grant IDs uniquely in a rollback-resistant journal;
atomically bind the audit record and one import to that reservation. Never
release an uncertain reservation, even on restore. This module takes no locks,
makes no reservation, and does not prove the caller holds those guards.
"""
from __future__ import annotations

import hashlib
import json
import math
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from enum import Enum
from typing import Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.engine import Connection

from utils.money import buy_amount_minor


class Verdict(Enum):
    MATCHED_NOT_AUTHORIZED = "matched_not_authorized"
    MISSING_PIN = "missing_review_snapshot"
    TRANSACTION = "consistent_transaction_required"
    UNAVAILABLE = "evidence_read_failed"
    MISSING_GRANT = "original_authorization_missing"
    MISSING_HANDOFF = "explicit_handoff_missing"
    ROUND_BOUNDARY = "round_start_or_manifest_unverified"
    MIGRATED = "existing_run_or_partial_migration"
    IDENTITY = "account_or_binding_mismatch"
    POLICY = "effective_policy_or_schedule_unverified"
    WINDOW_CLOSED = "outside_effective_window"
    STALE = "stale_or_future_cut"
    DRIFT = "snapshot_changed"
    FENCE = "freeze_fence_unverified"
    STOPPED = "user_stop_or_revision_changed"
    REVOKED = "revoked"
    COMPLETED = "completed"
    EXECUTOR = "executor_not_excluded"
    INTENT_UNKNOWN = "stop_or_completion_unknown"
    IN_FLIGHT = "inflight_not_excluded"
    UNBOUND_CHECKOUT = "unbound_legacy_checkout"
    PENDING_PAYMENT = "pending_payment"
    CHECKOUT_UNKNOWN = "checkout_or_write_unknown"
    RESTRICTED = "platform_restricted"
    COOLDOWN = "cooldown_not_cleared"
    JOURNAL = "independent_journal_unverified"
    REPLAY = "handoff_or_grant_already_claimed"
    AMOUNT = "invalid_minor_amount"
    ORDERS = "original_orders_unverified"
    EVENTS = "original_purchase_events_unverified"
    TOTALS = "round_count_or_spend_mismatch"
    EXHAUSTED = "no_remaining_budget"

    def __bool__(self):
        raise TypeError("A comparison is not permission to trade")


class Intent(Enum):
    FROZEN = "frozen_for_handoff"
    STOPPED = "stopped"
    REVOKED = "revoked"
    COMPLETED = "completed"
    RUNNING = "running"
    UNKNOWN = "unknown"


class Checkout(Enum):
    CLEAR = "clear"
    UNBOUND = "unbound"
    PENDING = "pending"
    UNKNOWN = "unknown"
    RESTRICTED = "restricted"


class Payment(Enum):
    PAID = "paid"
    REFUNDED = "refunded_after_payment"


@dataclass(frozen=True, slots=True, repr=False)
class Policy:
    """Versions of the effective rules (including channel/fee) and config."""
    strategy_id: str
    strategy_revision: str
    config_revision: str
    timezone: str
    limited: bool
    start_hour: int
    end_hour: int


@dataclass(frozen=True, slots=True, repr=False)
class Grant:
    """Original authorization, including ALL prior order IDs in purchase PK order."""
    grant_id: str
    account_id: str
    started_at: float
    opening_orders: tuple[str, ...]
    budget_minor: int
    policy: Policy
    stop_revision: int


@dataclass(frozen=True, slots=True, repr=False)
class Order:
    """Independent single-order payment evidence. Cost is the gross CNY debit."""
    order_id: str
    sell_order_id: str
    buyer_id: str
    goods_id: int
    platform: str
    app_id: int
    paid_at: float
    cost_minor: int
    state: Payment


@dataclass(frozen=True, slots=True, repr=False)
class Cut:
    """Drained process cut plus explicit transfer ID. Times are UTC epoch seconds.

    Supply the FULL original order set for the round. A zero-order round lacks
    an independent link to this ledger and is outside this verifier's scope.
    """
    handoff_id: str
    grant_id: str
    account_id: str
    started_at: float
    frozen_at: float
    fence: str
    policy: Policy
    ceiling_minor: int
    spent_minor: int
    count: int
    orders: tuple[Order, ...]


@dataclass(frozen=True, slots=True, repr=False)
class Controls:
    """Fresh observations from the same freeze fence, not saved login flags.

    All identity fields are Steam IDs. Stop revision must survive restart.
    Claims include pending/unknown reservations, even after a database restore.
    Grant and handoff IDs must be distinct across both columns of the journal.
    """
    fence: str
    account_id: str
    credential_id: str
    buff_steam_id: str
    policy: Policy
    ceiling_minor: int
    stop_revision: int
    intent: Intent
    executors: int
    inflight: int
    checkout: Checkout
    cooldown_until: float
    journal_revision: str
    claims: tuple[tuple[str, str], ...]  # (handoff_id, grant_id)


@dataclass(frozen=True, slots=True, repr=False)
class Evidence:
    grant: Grant
    cut: Cut
    live: Controls


@dataclass(frozen=True, slots=True, repr=False)
class Pin:
    _digest: bytes

    def __bool__(self):
        raise TypeError("A snapshot is not permission to trade")


class _Blocked(Exception):
    pass


def _require(condition, reason):
    if not condition:
        raise _Blocked(reason)


def _id(value):
    return type(value) is str and bool(value) and value.isprintable() and value == value.strip()


def _integer(value, low=0, high=2**53 - 1):
    return type(value) is int and low <= value <= high


def _epoch(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _check_policy(policy, now):
    _require(type(policy) is Policy and all(_id(v) for v in (
        policy.strategy_id, policy.strategy_revision, policy.config_revision, policy.timezone,
    )) and type(policy.limited) is bool and _integer(policy.start_hour, 0, 23)
             and _integer(policy.end_hour, 0, 23), Verdict.POLICY)
    try:
        hour = datetime.fromtimestamp(now, ZoneInfo(policy.timezone)).hour
    except (ValueError, ZoneInfoNotFoundError):
        raise _Blocked(Verdict.POLICY) from None
    start, end = policy.start_hour, policy.end_hour
    if policy.limited and start != end:
        _require(start <= hour < end if start < end else hour >= start or hour < end,
                 Verdict.WINDOW_CLOSED)


def _check_sources(e, now):
    _require(type(e) is Evidence and type(e.grant) is Grant and _id(e.grant.grant_id),
             Verdict.MISSING_GRANT)
    g, c, live = e.grant, e.cut, e.live
    _require(type(c) is Cut and _id(c.handoff_id) and c.handoff_id != g.grant_id,
             Verdict.MISSING_HANDOFF)
    _require(type(live) is Controls and _id(c.fence) and c.fence == live.fence, Verdict.FENCE)
    _require(_epoch(c.frozen_at) and 0 <= now - c.frozen_at <= 300, Verdict.STALE)
    _require(c.grant_id == g.grant_id and _epoch(g.started_at) and _epoch(c.started_at)
             and g.started_at == c.started_at <= c.frozen_at and type(g.opening_orders) is tuple
             and all(_id(k) for k in g.opening_orders), Verdict.ROUND_BOUNDARY)
    _require(_id(g.account_id) and g.account_id == c.account_id == live.account_id
             == live.credential_id == live.buff_steam_id, Verdict.IDENTITY)
    _require(live.intent is Intent.FROZEN, {
        Intent.STOPPED: Verdict.STOPPED, Intent.COMPLETED: Verdict.COMPLETED,
        Intent.REVOKED: Verdict.REVOKED, Intent.RUNNING: Verdict.EXECUTOR,
    }.get(live.intent, Verdict.INTENT_UNKNOWN))
    _require(_integer(g.stop_revision) and _integer(live.stop_revision)
             and live.stop_revision == g.stop_revision, Verdict.STOPPED)
    _require(_integer(live.executors, 0, 0), Verdict.EXECUTOR)
    _require(_integer(live.inflight, 0, 0), Verdict.IN_FLIGHT)
    _require(live.checkout is Checkout.CLEAR, {
        Checkout.UNBOUND: Verdict.UNBOUND_CHECKOUT, Checkout.PENDING: Verdict.PENDING_PAYMENT,
        Checkout.RESTRICTED: Verdict.RESTRICTED,
    }.get(live.checkout, Verdict.CHECKOUT_UNKNOWN))
    until = live.cooldown_until
    _require(type(until) in (int, float) and 0 <= until <= c.frozen_at, Verdict.COOLDOWN)
    _check_claims(g.grant_id, c.handoff_id, live)
    _require(_integer(g.budget_minor, 1) and _integer(c.ceiling_minor, 1)
             and _integer(live.ceiling_minor, 1), Verdict.AMOUNT)
    _require(g.policy == c.policy == live.policy and c.ceiling_minor == live.ceiling_minor, Verdict.POLICY)
    for policy in (g.policy, c.policy, live.policy):
        _check_policy(policy, now)
    _require(type(c.orders) is tuple and c.orders, Verdict.ORDERS)
    # Check both reads before encoding. A wire string such as "paid" encodes
    # exactly like Payment.PAID but is not a verified payment state.
    for o in c.orders:
        _require(type(o) is Order and _id(o.order_id) and _id(o.sell_order_id)
                 and _id(o.buyer_id) and o.buyer_id == g.account_id
                 and _integer(o.goods_id, 1) and type(o.platform) is str and o.platform == "BUFF"
                 and _integer(o.app_id, 730, 730) and type(o.state) is Payment
                 and _integer(o.cost_minor, 1) and _epoch(o.paid_at)
                 and g.started_at <= o.paid_at <= c.frozen_at, Verdict.ORDERS)


def _check_claims(grant_id, handoff_id, live):
    _require(_id(live.journal_revision) and type(live.claims) is tuple, Verdict.JOURNAL)
    # IDs are opaque. Changing their role must not free a prior reservation.
    requested = {grant_id, handoff_id}
    seen = set()
    for claim in live.claims:
        _require(type(claim) is tuple and len(claim) == 2 and all(map(_id, claim)), Verdict.JOURNAL)
        _require(requested.isdisjoint(claim), Verdict.REPLAY)
        _require(claim[0] != claim[1] and seen.isdisjoint(claim), Verdict.JOURNAL)
        seen.update(claim)


def _unique_object(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs), Verdict.EVENTS)
    return result


def _invalid_constant(_):
    # The default decoder accepts NaN and infinities outside the JSON grammar.
    raise _Blocked(Verdict.EVENTS)


def _check_event(p, event, frozen_at):
    _require(type(p["price"]) in (int, float), Verdict.AMOUNT)
    try:
        cost = buy_amount_minor(p["price"])
    except ValueError:
        raise _Blocked(Verdict.AMOUNT) from None
    _require(_integer(p["id"], 1) and _integer(event["purchase_id"], 1)
             and event["kind"] == "purchased" and event["source"] == "application"
             and event["precision"] == "exact" and _id(event["id"])
             and event["dedupe_key"] == f"purchase:{p['id']}"
             and _epoch(p["at"]) and p["at"] == event["occurred_at"]
             and _epoch(event["recorded_at"]) and p["at"] <= event["recorded_at"] <= frozen_at,
             Verdict.EVENTS)
    try:
        details = json.loads(event["details"], object_pairs_hook=_unique_object,
                             parse_constant=_invalid_constant)
    except (ValueError, TypeError):
        raise _Blocked(Verdict.EVENTS) from None
    _require(type(details) is dict, Verdict.EVENTS)
    # audit_purchase writes these together for the newer receipt format.
    # A partial set or an explicit null is not an old, unannotated original.
    _require({"buff_pay_method", "run_id", "buff_sell_order_id"}.isdisjoint(details),
             Verdict.MIGRATED)
    _require(details.get("order_id") == p["buff_order_id"]
             and type(p["name"]) is str and p["name"].strip()
             and details.get("name") == p["name"] and _integer(details.get("cost_minor"), 1)
             and details["cost_minor"] == cost, Verdict.EVENTS)
    return cost


def _check_ledger(e, purchases, events):
    g, c = e.grant, e.cut
    by_purchase = {event["purchase_id"]: event for event in events}
    _require(len(purchases) == len(events) == len(by_purchase)
             and len({event["id"] for event in events}) == len(events)
             and by_purchase.keys() == {p["id"] for p in purchases}, Verdict.EVENTS)
    ids = tuple(p["buff_order_id"] for p in purchases)
    for keys in (ids, tuple(p["buff_sell_order_id"] for p in purchases)):
        _require(all(map(_id, keys)) and len(set(keys)) == len(keys), Verdict.ORDERS)
    boundary = len(g.opening_orders)
    # Membership comes from the two manifests. Time can disprove, never create, a boundary.
    _require(ids[:boundary] == g.opening_orders and all(
        _epoch(p["at"]) and (p["at"] < g.started_at) == (i < boundary)
        for i, p in enumerate(purchases)
    ), Verdict.ROUND_BOUNDARY)
    orders = {o.order_id: o for o in c.orders}
    _require(len(orders) == len(c.orders) and orders.keys() == set(ids[boundary:]), Verdict.ORDERS)

    spent = 0
    for i, p in enumerate(purchases):
        _require(all(p[k] is None for k in ("run_id", "platform", "app_id", "fulfillment")),
                 Verdict.MIGRATED)
        event = by_purchase[p["id"]]
        cost = _check_event(p, event, c.frozen_at)
        for changed_at in (p["archived_at"], p["sold_at"]):
            if changed_at is not None:
                _require(_epoch(changed_at) and p["at"] <= changed_at <= c.frozen_at, Verdict.STALE)
        if i < boundary:
            _require(event["recorded_at"] < g.started_at, Verdict.ROUND_BOUNDARY)
            continue
        _require(p["account_id"] == g.account_id, Verdict.IDENTITY)
        o = orders[p["buff_order_id"]]
        _require(o.sell_order_id == p["buff_sell_order_id"]
                 and not p["batch_id"] and not p["bill_order_id"]
                 and o.goods_id == p["goods_id"] and o.paid_at <= p["at"] and o.cost_minor == cost,
                 Verdict.ORDERS)
        spent += cost  # Gross: no credit for archive, cancellation, refund, resale or pending receipt.
    _require(_integer(c.count) and c.count == len(orders)
             and _integer(c.spent_minor) and c.spent_minor == spent, Verdict.TOTALS)
    _require(spent < min(g.budget_minor, c.ceiling_minor), Verdict.EXHAUSTED)


def _transaction(conn):
    _require(isinstance(conn, Connection) and conn.in_transaction(), Verdict.TRANSACTION)
    changes = None
    if conn.dialect.name == "sqlite":
        # SQLAlchemy autobegin alone may not have opened a real SQLite transaction.
        driver = conn.connection.driver_connection
        _require(driver.in_transaction, Verdict.TRANSACTION)
        # Unlike the read-only PG snapshot, SQLite can see its own writes
        # without changing the transaction, even during the last reader call.
        changes = driver.total_changes
    else:
        _require(conn.dialect.name == "postgresql"
                 and conn.connection.driver_connection.autocommit is False
                 and conn.exec_driver_sql("SHOW transaction_isolation").scalar_one()
                 in ("repeatable read", "serializable")
                 and conn.exec_driver_sql("SHOW transaction_read_only").scalar_one() == "on"
                 and conn.exec_driver_sql("SHOW row_security").scalar_one() == "off"
                 and conn.exec_driver_sql("SHOW search_path").scalar_one() == "public"
                 and conn.exec_driver_sql("SELECT pg_catalog.pg_my_temp_schema()").scalar_one() == 0,
                 Verdict.TRANSACTION)
    return conn.get_transaction(), changes


def _encode(e):
    return json.dumps(asdict(e), default=lambda v: v.value, sort_keys=True, allow_nan=False).encode()


def _original_events(rows, frozen_at, digest):
    # A receipt, cancellation or other journal write can invalidate the fence
    # without touching the original debit. Pin those rows but don't count them.
    originals = []
    for row in rows:
        event = dict(row)
        key = event["dedupe_key"]
        if event["kind"] == "purchased" or (key is not None and key.startswith("purchase:")):
            originals.append(event)
            continue
        recorded, occurred = event["recorded_at"], event["occurred_at"]
        _require(_epoch(recorded) and recorded <= frozen_at
                 and (occurred is None or _epoch(occurred) and occurred <= recorded), Verdict.STALE)
        digest.update(json.dumps(event, sort_keys=True, allow_nan=False).encode())
    return originals


def pin(conn: Connection, read: Callable[[], Evidence]) -> Pin | Verdict:
    """Pin all relevant rows, not just counts/sums. No transaction or engine creation."""
    try:
        tx, changes = _transaction(conn)
        evidence = read()
        _check_sources(evidence, time.time())
        initial = _encode(evidence)
        # Unqualified SQLite names can silently resolve to a temporary copy
        # or an attached database. PG's search path is checked in _transaction.
        schema = "main." if conn.dialect.name == "sqlite" else ""
        # Select named columns even when empty: a half-created table is not proof.
        existing = conn.exec_driver_sql(
            "SELECT id, run_id, account_id, started_at, budget_minor, spent_minor, count, completed "
            f"FROM {schema}buyrun LIMIT 1").first()
        _require(existing is None, Verdict.MIGRATED)
        purchases = [dict(row) for row in conn.exec_driver_sql(
            f"SELECT * FROM {schema}purchase ORDER BY id").mappings()]
        digest = hashlib.sha256(initial)
        rows = conn.exec_driver_sql(f"SELECT * FROM {schema}tradeevent ORDER BY id").mappings()
        events = _original_events(rows, evidence.cut.frozen_at, digest)
        _check_ledger(evidence, purchases, events)
        digest.update(json.dumps([purchases, events], sort_keys=True, allow_nan=False).encode())
        final = read()
        _check_sources(final, time.time())
        final_tx, final_changes = _transaction(conn)
        _require(final_tx is tx and final_changes == changes and initial == _encode(final), Verdict.DRIFT)
        return Pin(digest.digest())
    except _Blocked as exc:
        return exc.args[0] if exc.args and type(exc.args[0]) is Verdict else Verdict.UNAVAILABLE
    except Exception:
        # Do not echo SQL, receipt contents, local reader errors or identifiers.
        return Verdict.UNAVAILABLE


def precheck(conn: Connection, read: Callable[[], Evidence], *, expected: Pin | None) -> Verdict:
    """Local advisory comparison only; pin does not authorize or consume anything."""
    if type(expected) is not Pin or type(expected._digest) is not bytes or len(expected._digest) != 32:
        return Verdict.MISSING_PIN
    actual = pin(conn, read)
    if isinstance(actual, Verdict):
        return actual
    return Verdict.MATCHED_NOT_AUTHORIZED if actual == expected else Verdict.DRIFT
