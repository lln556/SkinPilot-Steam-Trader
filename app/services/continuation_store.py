"""Read the pinned continuation; append a verified charge to the original ledger."""
from hashlib import sha256
import json
import re
import time

from sqlmodel import select

from app.database import BuyRun, Purchase, get_session, _purchase_from_dict
from app.services.buy_run import record_charge
from app.services.continuation_ledger import check_continuation
from app.trading_ledger import add_event, audit_purchase
from app.trading_models import TradeEvent
from utils.money import buy_amount_minor


def status(connection, owner, contract):
    if (type(contract) is not dict or set(contract) != {
            "owner", "run_id", "budget_minor", "legacy_count", "legacy_max_id", "legacy_cost_minor"}
            or not isinstance(owner, str) or sha256(owner.encode()).hexdigest() != contract["owner"]):
        raise ValueError("continuation_contract")
    return check_continuation(connection, **{**contract, "owner": owner})


def expected_orders(owner, since):
    """Include archived purchases so a historical failure cannot refill the cap."""
    with get_session() as session:
        orders = session.exec(select(Purchase).where(Purchase.account_id == owner, Purchase.at >= since)).all()
        result = {}
        for row in orders:
            if row.buff_order_id in result:
                raise ValueError("duplicate_order")
            item = dict(goods_id=row.goods_id, price=row.price, archived=row.archived_at is not None)
            if row.run_id is not None:
                proof = session.exec(select(TradeEvent).where(
                    TradeEvent.purchase_id == row.id, TradeEvent.kind == "cashier_verified")).all()
                if len(proof) != 1 or not re.fullmatch("cashier:[a-f0-9]{32}", proof[0].dedupe_key):
                    raise ValueError("missing_payment_evidence")
                fields = json.loads(proof[0].details)
                if (not isinstance(fields, dict) or any(type(v) is not int for v in fields.values())
                        or fields.get("requested_method") != 49 or fields.get("actual_method") not in (49, 50)
                        or fields.get("fee_minor") != 0 or fields.get("cost_minor") != buy_amount_minor(row.price)
                        or not 0 < fields.get("paid_at", 0) <= row.at):
                    raise ValueError("invalid_payment_evidence")
                item.update(actual_method=fields["actual_method"], paid_at=fields["paid_at"],
                            listing=row.buff_sell_order_id)
            result[row.buff_order_id] = item
        return result


def record_payment(payment, contract):
    """One commit for the purchase, request evidence, receipt and gross debit."""
    owner = payment["account_id"]
    cost = buy_amount_minor(payment["price"])
    with get_session() as session:
        run = session.get(BuyRun, 1, with_for_update=True)
        before = status(session.connection(), owner, contract)
        if (not run or run.completed or run.run_id != payment["run_id"] or cost > before["remaining_minor"]
                or type(payment["buff_pay_method"]) is not int or payment["buff_pay_method"] != 49
                or type(payment["actual_method"]) is not int or payment["actual_method"] not in (49, 50)
                or type(payment["fee_minor"]) is not int or payment["fee_minor"] != 0
                or type(payment["paid_at"]) is not int or not 0 < payment["paid_at"] <= time.time()
                or not re.fullmatch("[0-9a-f]{32}", payment["checkout_id"])
                or payment["platform"] != "BUFF" or payment["app_id"] != 730
                or payment["pending_receipt"] is not True
                or payment["fulfillment"] not in ("pending_offer", "pending_receipt")
                or session.exec(select(Purchase.id).where(
                    (Purchase.buff_order_id == payment["buff_order_id"])
                    | (Purchase.buff_sell_order_id == payment["buff_sell_order_id"]))).first() is not None):
            raise ValueError("continuation_charge")
        row = _purchase_from_dict({k:payment[k] for k in (
            "run_id", "account_id", "platform", "app_id", "name", "price", "goods_id", "market_price",
            "at", "pending_receipt", "fulfillment", "buff_order_id", "buff_sell_order_id")})
        session.add(row)
        session.flush()
        audit_purchase(session, row, None, account_id=owner, buff_pay_method=49)
        add_event(session, row.id, "cashier_verified", "支付宝免密与原单实付已核对",
                  key="cashier:"+payment["checkout_id"], at=row.at, require_new=True,
                  details=dict(actual_method=payment["actual_method"], requested_method=49,
                               paid_at=payment["paid_at"], fee_minor=0, cost_minor=cost))
        record_charge(session, row)
        session.flush()
        after = status(session.connection(), owner, contract)
        if after["count"] != before["count"] + 1 or after["spent_minor"] != before["spent_minor"] + cost:
            raise ValueError("continuation_postcondition")
        session.commit()
