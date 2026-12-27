"""Compare a reviewed legacy purchase window. No grant, reservation or run creation."""
import json
import time

from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import select

from app.database import BuyRun, Purchase
from app.services import buy_run
from app.trading_models import TradeEvent
from buff.order_identity import valid_order_id
from utils.money import buy_amount_minor


def _require(ok):
    if not ok:
        raise ValueError("旧轮购买记录或预算不一致，不能续跑")


def _positive_int(value):
    return type(value) is int and 0 < value < 2**53


def _identifier(value):
    return type(value) is str and bool(value) and value.isprintable() and value.strip() == value


def _history(session, revision):
    _require(not (session.new or session.dirty or session.deleted))
    # Require an intact table and no row at all, not just an absent singleton.
    _require(session.exec(select(*BuyRun.__table__.columns).limit(1)).first() is None)
    state = buy_run._read_state(session, None)
    _require(state and state.get("state") == "history_only" and state.get("run_id") == ""
             and state.get("requires_authorization") is True
             and state.get("history_revision") == revision
             and state.get("history_total_minor") is not None)
    return state


def _originals(session):
    # Column projections bypass any stale objects in the caller's identity map.
    query = select(
        TradeEvent.id, TradeEvent.purchase_id, TradeEvent.kind, TradeEvent.dedupe_key,
        TradeEvent.occurred_at, TradeEvent.recorded_at, TradeEvent.source,
        TradeEvent.precision, TradeEvent.details,
    ).where((TradeEvent.kind == "purchased") | TradeEvent.dedupe_key.startswith("purchase:"))
    originals = {}
    ids = set()
    for event in session.exec(query):
        _require(event.kind == "purchased" and _positive_int(event.purchase_id)
                 and event.purchase_id not in originals and event.id not in ids)
        originals[event.purchase_id] = event
        ids.add(event.id)
    return originals


def _legacy_details(pairs):
    # Exactly the three original fields; a duplicate must not win by position.
    _require(len(pairs) == 3)
    return dict(pairs)


def _verify_original(p, event, cost, now):
    _require(event is not None and _identifier(event.id)
             and event.source == "application" and event.precision == "exact"
             and event.dedupe_key == f"purchase:{p.id}" and event.occurred_at == p.at
             and type(event.recorded_at) in (int, float) and p.at <= event.recorded_at <= now
             and type(p.name) is str and p.name.strip() and type(event.details) is str)
    details = json.loads(event.details, object_pairs_hook=_legacy_details)
    _require(type(details) is dict and type(details.get("cost_minor")) is int
             and details == {"order_id": p.buff_order_id, "name": p.name, "cost_minor": cost})


def _window(session, owner, since, now, originals):
    query = select(
        Purchase.id, Purchase.account_id, Purchase.at, Purchase.price, Purchase.name,
        Purchase.buff_order_id, Purchase.buff_sell_order_id, Purchase.batch_id, Purchase.bill_order_id,
        Purchase.run_id, Purchase.platform, Purchase.app_id, Purchase.fulfillment,
    ).order_by(Purchase.id)
    purchases, orders, listings = set(), set(), set()
    previous = gross = count = 0
    for p in session.exec(query):
        oid = p.buff_order_id
        _require(_positive_int(p.id) and p.id not in purchases and p.account_id == owner
                 and all(v is None for v in (p.run_id, p.platform, p.app_id, p.fulfillment))
                 and type(p.at) in (int, float) and 0 < p.at <= now and previous <= p.at
                 and type(p.price) in (int, float) and valid_order_id(oid) and oid not in orders
                 and p.bill_order_id in (None, "", oid))
        purchases.add(p.id)
        orders.add(oid)
        if p.buff_sell_order_id is not None:
            _require(valid_order_id(p.buff_sell_order_id) and p.buff_sell_order_id not in listings)
            listings.add(p.buff_sell_order_id)
        previous = p.at
        cost = buy_amount_minor(p.price)
        event = originals.get(p.id)
        if p.at < since:
            # Earlier imports need not have application originals. They are
            # not debits, but a conflicting event across the cutoff is unsafe.
            _require(event is None or event.occurred_at is None or event.occurred_at < since)
            continue
        _require(p.batch_id in (None, ""))
        _verify_original(p, event, cost, now)
        gross += cost  # Never net out cancellations, archives, sales or pending delivery.
        count += 1
    _require(originals.keys() <= purchases)
    return count, gross


def continuation_budget(session, *, owner: str, since: float, budget_minor: int,
                        spent_minor: int, count: int, history_revision: str) -> int:
    """Return only the verified gross difference in minor units, or raise ValueError.

    Supply independently confirmed inputs and a clean, caller-fenced ledger
    snapshot. The history revision pins purchases and the stop revision, not
    events. Keep writers excluded through the separate one-shot authorization;
    this read neither establishes permission nor prevents a replay on its own.
    """
    now = time.time()
    _require(_identifier(owner)
             and type(since) in (int, float) and 0 < since <= now
             and all(map(_positive_int, (budget_minor, spent_minor, count)))
             and spent_minor < budget_minor and type(history_revision) is str and history_revision)
    try:
        with session.no_autoflush:
            history = _history(session, history_revision)
            originals = _originals(session)
            _require(_window(session, owner, since, now, originals) == (count, spent_minor))
            _require(_originals(session) == originals and _history(session, history_revision) == history)
    except (SQLAlchemyError, ValueError, TypeError, ArithmeticError, RecursionError):
        # Never expose SQL parameters, ledger identifiers or raw receipt details.
        raise ValueError("旧轮账本无法核实或已变化，不能续跑") from None
    return budget_minor - spent_minor
