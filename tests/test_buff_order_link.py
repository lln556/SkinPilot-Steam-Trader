"""Offline BUFF single-order attribution, including the redacted 2026-12-27 shapes."""

from copy import deepcopy
from unittest.mock import Mock, call

import pytest

from app import database
from app.services import buff_checkout_guard as guard, buff_reconciliation as payment
from app.services import receipt_reconciliation as receipt
from buff import order_identity
from buff.buyer import API_HISTORY, BuffBuyer
from test_case_receipt_reconciliation import case
from test_payment_ownership import CLOSED, PAID, REFUND, STEAM_ID, history, parse, purchase
from test_unattended_run import ledger


REVIEW = "SELL_LINK_UNVERIFIED"
MESSAGE = "平台未提供可核验的卖单号，保留原订单，不重复下单"


@pytest.mark.parametrize("fields", [
    {"sell_order_id": "sell", "asset_info": {"sell_order_id": "another"}},
    {"sell_order_id": "sell", "buff_sell_order_id": "another"},
    {"sell_order_id": "sell", "asset_info": {"buff_sell_order_id": "another"}},
    {"sell_order_id": "sell", "asset_info": {"sell_order_id": None}},
    {"asset_info": {"sell_order_id": "sell"}},
    {"buff_sell_order_id": "sell"},
    {"asset_info": {"goods_id": 124}},
    {"asset_info": {"goods_id": True}},
    {"asset_info": {"goods_id": None}},
])
@pytest.mark.parametrize("row", [PAID, REFUND, CLOSED, dict(PAID, state="PAYING", buyer_pay_time=0)])
def test_history_cannot_drop_contradictions_when_projecting_payment(row, fields):
    proof = parse(history(dict(row, **fields)))
    assert not any(proof.get(key) for key in ("paid", "closed", "refunded"))
    assert proof.get("identity_conflict") and proof.get("review_code") != REVIEW


@pytest.mark.parametrize("fields", [
    {"sell_order_id": None}, {"sell_order_id": "another"},
    {"sell_order_id": "sell", "buff_sell_order_id": "another"},
    {"sell_order_id": "sell", "asset_info": {"sell_order_id": "another"}},
    {"asset_info": {"sell_order_id": "sell"}}, {"asset_info": {"goods_id": 124}},
    {"review_code": REVIEW},
])
@pytest.mark.parametrize("terminal", [dict(paid=True), dict(closed=True, refunded=True), dict(closed=True)])
def test_projected_terminal_proof_must_still_belong_to_original(purchase, monkeypatch, fields, terminal):
    proof = dict(order_id="bill", buyer_steamid=STEAM_ID, price="10", goods_id=123, **terminal, **fields)
    monkeypatch.setattr(purchase.client, "get_order_payment", lambda *_: proof)
    assert not purchase.check("delayed")["ok"]
    assert guard.get_unresolved_checkout()["order_id"] == "bill"
    assert not purchase.posts() and not database.db_get_purchases()


@pytest.mark.parametrize("fields", [
    {"sell_order_id": None}, {"sell_order_id": "bad/id"},
    {"sell_order_id": "sell", "buff_sell_order_id": "another"},
    {"asset_info": {"sell_order_id": "sell"}},
    {"sell_order_id": "sell", "asset_info": {"sell_order_id": "another"}},
    {"asset_info": {"goods_id": 123}},
])
@pytest.mark.parametrize("state", ["SUCCESS", "REFUNDED", "TO_DELIVER"])
def test_even_matching_transfer_cannot_repair_order_link(fields, state):
    p, row, item, transfer = case()
    if "asset_info" in fields:
        row["asset_info"].update(fields["asset_info"])
    row.update(state=state, **{k: v for k, v in fields.items() if k != "asset_info"})
    assert receipt.owned_orders([p], [row], "buyer") == {}
    assert receipt.build_reconciliation_plan(
        [p], [row], [item], "buyer", trade_evidence={"mappings": [transfer]}) == ([], [])


@pytest.mark.parametrize("state,cents,delay", [
    ("SUCCESS", 215, 9), ("TO_DELIVER", 214, 9), ("SUCCESS", 213, 4), ("SUCCESS", 213, 4),
])
def test_projected_receipts_and_one_field_controls(state, cents, delay):
    # deployment-drill-20261227/evidence/{buff-receipts,buff-channel}.json:
    # state, amount, paid delay, channel and field shapes only; synthetic IDs, name and epoch.
    buyer = object.__new__(BuffBuyer)
    buyer.steam_id = STEAM_ID
    price = f"{cents // 100}.{cents % 100:02d}"
    p = dict(_db_id=1, account_id=STEAM_ID, buff_order_id="bill", buff_sell_order_id="sell",
             price=price, name="Challengers", goods_id=34457, pending_receipt=True)
    row = dict(id="bill", game="csgo", appid=730, buyer_steamid=STEAM_ID, goods_id=34457, price=price,
               state=state, created_at=1700000000, buyer_pay_time=1700000000 + delay, pay_method=50,
               asset_info=dict(appid=730, goods_id=34457), _market_hash_name="Challengers")

    def lookup(order, allowed):
        def response(method, url, **kwargs):
            assert (method, url, kwargs["params"]["page_num"]) == ("GET", API_HISTORY, "1")
            return {"code": "OK", "data": {"items": [order], "total_page": 1}}

        buyer._make_request = response
        proof = buyer.get_order_payment("csgo", "bill", 34457, price)
        assert proof["paid"] is allowed and not proof.get("closed")
        assert bool(receipt.owned_orders([p], [order], STEAM_ID)) is allowed

    lookup(dict(row, sell_order_id=None), False)
    lookup(dict(row, sell_order_id="sell"), True)
    lookup(dict(row, sell_order_id="sell", buyer_steamid="2" * 17), False)
    lookup(row, True)  # Genuine absence, not the observed null shape.


@pytest.mark.parametrize("proof,changed,flagged", [
    ({"review_code": REVIEW, "paid": False, "identity_conflict": True}, False, True),
    ({"review_code": REVIEW}, True, False),
    ({"review_code": "OTHER"}, False, False),
    ({"identity_conflict": True}, False, False),
    (None, False, False),
])
def test_background_review_is_bound_to_exact_checkout(purchase, monkeypatch, proof, changed, flagged):
    intent = purchase.pending()
    updates = Mock(wraps=payment.update_checkout)
    monkeypatch.setattr(payment, "update_checkout", updates)

    def read(*args):
        if changed:
            guard.update_checkout(expected_intent_id=intent, stage="write_result_unknown")
        return proof

    monkeypatch.setattr(purchase.client, "get_order_payment", read)
    result = payment.reconcile_single_payment(intent)
    assert not result["ok"] and (result["error"] == MESSAGE) is flagged
    assert updates.call_count == 1 + int(flagged)
    if flagged:
        assert updates.call_args == call(expected_intent_id=intent, review_code=REVIEW)
    gate = guard.get_unresolved_checkout()
    assert gate["stage"] == ("write_result_unknown" if changed else "order_created_pending")
    assert gate["next_check_at"] == updates.call_args_list[0].kwargs["next_check_at"]
    assert not purchase.posts() and not database.db_get_purchases()


@pytest.mark.parametrize("row,expected,status", [
    ({}, None, "missing"), ({"asset_info": {}}, "sell", "missing"),
    ({"sell_order_id": None}, "sell", "null"),
    ({"sell_order_id": None, "asset_info": {"sell_order_id": "sell"}}, "sell", "null"),
    ({"sell_order_id": None, "asset_info": {"sell_order_id": "other"}}, "sell", "conflict"),
    ({"sell_order_id": None, "buff_sell_order_id": "other"}, "sell", "conflict"),
    ({"sell_order_id": "sell", "asset_info": {"sell_order_id": "sell"}}, "sell", "matched"),
    ({"sell_order_id": 123, "buff_sell_order_id": "123"}, None, "matched"),
    ({"sell_order_id": 123, "asset_info": {"buff_sell_order_id": "123"}}, "123", "matched"),
    ({"sell_order_id": "sell"}, "other", "conflict"),
    ({"asset_info": {"sell_order_id": "sell"}}, None, "conflict"),
    ({"buff_sell_order_id": "sell"}, "sell", "conflict"),
    ({"asset_info": None}, None, "conflict"),
    ({"sell_order_id": "sell", "asset_info": {"goods_id": 124}, "goods_id": 123}, None, "conflict"),
    (None, None, "conflict"),
])
def test_sell_link_status(row, expected, status):
    original = deepcopy(row)
    assert order_identity.sell_link_status(row, expected) == status
    assert row == original


@pytest.mark.parametrize("invalid", [False, True, 0, -1, 1.0, [], {}, "0", "", " a", "bad/id", "a" * 201])
def test_invalid_identifiers_never_become_absence(invalid):
    assert order_identity.sell_link_status({"sell_order_id": invalid}) == "conflict"
    assert order_identity.sell_link_status({}, invalid) == "conflict"


@pytest.mark.parametrize("terminal", [dict(paid=True), dict(closed=True), dict(closed=True, refunded=True)])
def test_previously_null_link_needs_positive_evidence_not_a_later_omission(purchase, monkeypatch, terminal):
    purchase.pending()
    assert purchase.client.verify_session()
    gate = dict(guard.get_unresolved_checkout(), review_code=REVIEW)
    monkeypatch.setattr(payment, "get_unresolved_checkout", lambda: gate)
    proof = dict(order_id="bill", buyer_steamid=STEAM_ID, price="10", goods_id=123, **terminal)
    assert not payment.payment_matches(purchase.client, gate, proof, "csgo")
    assert payment.payment_matches(purchase.client, gate, dict(proof, sell_order_id="sell"), "csgo")
