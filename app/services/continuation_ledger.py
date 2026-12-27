"""Read one pinned continuation. A matching ledger is not permission to trade."""
import json
import re
from decimal import Decimal

from app.services import continuation_terms
from sqlalchemy import text
from sqlalchemy.engine import Connection

from buff.order_identity import valid_order_id
from utils.money import buy_amount_minor


# One statement snapshot even at READ COMMITTED. Keep the LEFT JOIN: a missing
# event must not hide its purchase. The independent count also catches orphan
# debits after the cut. Only the fixed schema name is interpolated.
_SNAPSHOT = """
SELECT r.id AS run_pk, r.run_id, r.account_id AS run_owner, r.started_at,
       r.budget_minor, r.spent_minor, r."count" AS run_count, r.completed,
       p.id AS pid, p.run_id AS purchase_run, p.account_id, p.name, p.price, p.at,
       p.platform, p.app_id, p.goods_id, p.fulfillment, p.pending_receipt, p.assetid,
       p.buff_order_id, p.buff_sell_order_id, p.batch_id, p.bill_order_id,
       e.id AS event_id, e.dedupe_key, e.source, e."precision" AS event_precision,
       e.occurred_at, e.recorded_at, e.details
FROM {schema}.buyrun r CROSS JOIN {schema}.purchase p
LEFT JOIN {schema}.tradeevent e ON p.id > :legacy_max_id
    AND e.purchase_id = p.id AND e.kind = 'purchased'
WHERE (SELECT count(*) FROM {schema}.buyrun) = 1
  AND (SELECT count(*) FROM {schema}.tradeevent
       WHERE purchase_id > :legacy_max_id AND kind = 'purchased') = r."count"
ORDER BY p.id
"""


def _require(condition, reason):
    if not condition:
        raise ValueError("Continuation ledger rejected: " + reason)


def _boolean(value, sqlite):
    # Untyped text() returns SQLite INTEGERs and native psycopg booleans.
    if sqlite:
        _require(type(value) is int and value in (0, 1), "invalid boolean")
    else:
        _require(type(value) is bool, "invalid boolean")
    return bool(value)


def _epoch(value):
    if type(value) is Decimal and not value.is_finite():
        return False
    return type(value) in (int, float, Decimal) and 0 < value < 253402300800


def _unique_fields(pairs):
    fields = dict(pairs)
    _require(len(fields) == len(pairs), "duplicate event field")
    return fields


def _check_event(row, cost):
    _require(valid_order_id(row["event_id"]) and row["dedupe_key"] == f"purchase:{row['pid']}"
             and row["source"] == "application" and row["event_precision"] == "exact"
             and _epoch(row["at"]) and _epoch(row["occurred_at"]) and _epoch(row["recorded_at"])
             and row["started_at"] <= row["at"] == row["occurred_at"] <= row["recorded_at"],
             "missing or inconsistent original event")
    _require(type(row["details"]) is str, "invalid event format")
    try:
        fields = json.loads(row["details"], object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        raise ValueError("Continuation ledger rejected: invalid event JSON") from None
    # Match audit_purchase's complete single-order format. JSON true and 1.0
    # compare equal to 1 in Python but neither is an integer receipt.
    _require(type(fields) is dict and type(fields.get("cost_minor")) is int
             and type(fields.get("buff_pay_method")) is int and fields == {
                 "name": row["name"], "cost_minor": cost, "order_id": row["buff_order_id"],
                 "buff_pay_method": 49, "run_id": row["run_id"],
                 "buff_sell_order_id": row["buff_sell_order_id"],
             }, "payment evidence mismatch")


def _check_purchase(row, sqlite):
    _require(row["purchase_run"] == row["run_id"] and row["platform"] == "BUFF"
             and type(row["app_id"]) is int and row["app_id"] == 730
             and type(row["goods_id"]) is int and row["goods_id"] > 0
             and row["batch_id"] in (None, "") and row["bill_order_id"] in (None, "")
             and type(row["name"]) is str and row["name"] and row["name"] == row["name"].strip()
             and valid_order_id(row["buff_order_id"]) and valid_order_id(row["buff_sell_order_id"]),
             "invalid single purchase")
    state = row["fulfillment"]
    pending = _boolean(row["pending_receipt"], sqlite)
    asset = row["assetid"]
    # Match the receipt observer's canonical Steam asset identity. A BUFF
    # order ID, unlike a Steam asset ID, may also contain letters.
    received_asset = type(asset) is str and re.fullmatch(r"[1-9][0-9]*", asset)
    _require(state in ("pending_offer", "pending_receipt", "received", "closed")
             and pending == (state in ("pending_offer", "pending_receipt"))
             and (received_asset if state == "received" else asset in (None, "")),
             "conflicting fulfillment")


def check_continuation(connection: Connection, *, owner: str, run_id: str, budget_minor: int,
                       legacy_count: int, legacy_max_id: int, legacy_cost_minor: int) -> dict:
    """Return gross debits or raise ValueError. Never start, finish or commit a run.

    The caller owns the connection, execution lock and trusted pre-run pins.
    Archived, refunded and resold purchases still consume the original amount.
    """
    _require(type(owner) is str and owner and owner == owner.strip() and owner.isprintable()
             and type(run_id) is str and re.fullmatch(r"[0-9a-fA-F]{32}", run_id)
             and all(type(n) is int and n > 0 for n in (
                 budget_minor, legacy_count, legacy_max_id, legacy_cost_minor))
             and budget_minor <= continuation_terms.load().budget_minor and legacy_count <= legacy_max_id, "invalid pins")
    schema = {"postgresql": "public", "sqlite": "main"}.get(connection.dialect.name)
    _require(schema and not connection.closed and not connection.invalidated, "connection unavailable")
    rows = list(connection.execute(text(_SNAPSHOT.format(schema=schema)),
                                   {"legacy_max_id": legacy_max_id}).mappings())
    _require(rows, "missing or ambiguous run, purchases or events")
    run = rows[0]
    _require(type(run["run_pk"]) is int and run["run_pk"] == 1 and run["run_id"] == run_id
             and run["run_owner"] == owner and _epoch(run["started_at"])
             and type(run["budget_minor"]) is int and run["budget_minor"] == budget_minor
             and type(run["spent_minor"]) is int and 0 <= run["spent_minor"] <= budget_minor
             and type(run["run_count"]) is int and run["run_count"] >= 0, "run mismatch")
    sqlite = schema == "main"
    completed = _boolean(run["completed"], sqlite)

    orders, listings, assets = set(), set(), set()
    previous = old_count = old_max = old_cost = count = spent = 0
    for row in rows:
        pid = row["pid"]
        _require(type(pid) is int and pid > previous and row["account_id"] == owner,
                 "non-unique purchase or owner mismatch")
        previous = pid
        _require(type(row["price"]) in (int, float, Decimal), "invalid price")
        cost = buy_amount_minor(row["price"])
        if pid <= legacy_max_id:
            _require(row["purchase_run"] is None, "legacy run mismatch")
            old_count += 1
            old_max = pid
            old_cost += cost
        else:
            _check_purchase(row, sqlite)
            _require(row["buff_order_id"] not in orders and row["buff_sell_order_id"] not in listings
                     and (not row["assetid"] or row["assetid"] not in assets), "duplicate claim")
            _check_event(row, cost)
            count += 1
            spent += cost

        # Include archived legacy aliases in collision checks, not just active orders.
        for key, seen in (("buff_order_id", orders), ("bill_order_id", orders),
                          ("buff_sell_order_id", listings), ("assetid", assets)):
            if row[key] is not None:
                _require(type(row[key]) is str, "invalid identifier")
                seen.add(row[key].strip())

    _require((old_count, old_max, old_cost) == (legacy_count, legacy_max_id, legacy_cost_minor),
             "legacy boundary or gross cost mismatch")
    _require(count == run["run_count"] and spent == run["spent_minor"], "debits mismatch")
    return dict(spent_minor=spent, count=count, remaining_minor=budget_minor - spent, completed=completed)
