"""Receipt-only diagnostics for the redacted BUFF history shape; synthetic identities."""

from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from app.services import receipt_reconciliation as receipt
from tests.test_case_receipt_reconciliation import case
from tests.test_receipt_ownership import env, pending  # noqa: F401
from tests.test_receipt_reconciliation import sample


def projected(n=1):
    purchase = pending(_db_id=n, buff_order_id=f"bill-{n}", buff_sell_order_id=f"sale-{n}",
                       goods_id=34457, price="2.15", name="Challengers", fulfillment="pending_receipt")
    order = dict(id=purchase["buff_order_id"], buyer_steamid=purchase["account_id"], game="csgo",
                 goods_id=34457, _market_hash_name=purchase["name"], asset_info=dict(goods_id=34457, appid=730),
                 price="2.15", pay_channel_fee="0", price_with_pay_fee=None, sell_order_id=None, pay_method=50,
                 state="SUCCESS", state_text="not-for-diagnostics", created_at=1700000000, buyer_pay_time=1700000009)
    return purchase, order


def test_only_active_pending_bills_are_counted_once_without_more_requests_or_writes(env):
    rows, *_ = env
    rows.clear()
    orders = []
    for n in range(1, 30):
        purchase, order = projected(n)
        if n > 14:
            purchase.update(assetid=str(n), pending_receipt=False)
        else:
            orders.append(order)
        rows.append(purchase)
    client = Mock(verified_steam_id=rows[0]["account_id"])
    client.get_purchase_history_orders.return_value = orders
    scan = Mock()
    result = receipt.reconcile_receipts_once(client, scan_inventory=scan)
    assert result["ok"] and result["received"] == result["closed"] == 0 and result["pending"] == 14
    assert result["unmatched_reasons"] == {"buff_charge_unverified": 14}
    assert client.method_calls == [call.get_purchase_history_orders("csgo", [o["id"] for o in orders])]
    scan.assert_not_called()
    receipt.db_apply_receipt_reconciliation.assert_not_called()
    receipt._archive_closed.assert_not_called()


@pytest.mark.parametrize("changes,reason", [
    ({"price_with_pay_fee": None, "sell_order_id": None}, "buff_charge_unverified"),
    ({"price_with_pay_fee": None, "sell_order_id": "sale"}, "buff_charge_unverified"),
    ({"sell_order_id": None}, "buff_sell_link_unverified"),
    ({"price_with_pay_fee": "6.12", "sell_order_id": None}, "buff_sell_link_unverified"),
])
def test_even_exact_transfer_cannot_replace_unverified_evidence(changes, reason):
    p, order, item, proof = case()
    p.update(buff_sell_order_id="sale", buff_pay_method=49)
    order.update(pay_method="49", pay_channel_fee="0", **changes)
    reasons = {}
    assert not receipt.owned_orders([p], [order], "buyer")
    assert receipt.build_reconciliation_plan([p], [order], [item], "buyer", diagnostics=reasons,
                                             trade_evidence={"mappings": [proof]}) == ([], [])
    assert reasons == {reason: 1}


@pytest.mark.parametrize("local,remote", [
    ({"archived_at": 1}, {}), ({"assetid": "taken"}, {}), ({"pending_receipt": False}, {}),
    ({"account_id": "other"}, {}), ({"_db_id": None}, {}), ({"batch_id": "batch"}, {}),
    ({"buff_pay_method": 49}, {}), ({"buff_pay_method": 49, "buff_sell_order_id": None}, {"pay_method": 49}),
    ({}, {"buyer_steamid": "other"}), ({}, {"bill_order_id": "other"}), ({}, {"goods_id": 1}),
    ({}, {"_market_hash_name": "other"}), ({}, {"asset_info": {"appid": 570}}), ({}, {"quantity": 2}),
    ({}, {"price": "2.16"}), ({}, {"price": None}), ({}, {"pay_channel_fee": "0.01"}),
    ({}, {"pay_channel_fee": False}), ({}, {"price_with_pay_fee": "2.16"}),
    ({}, {"price_with_pay_fee": 0}), ({}, {"price_with_pay_fee": ""}),
    ({}, {"sell_order_id": "other"}), ({}, {"asset_info": {"sell_order_id": "other"}}),
    ({}, {"sell_order_id": ""}), ({}, {"buyer_pay_time": 0}), ({}, {"created_at": 1700000010}),
    ({}, {"error_text": "not-for-diagnostics"}), ({}, {"state": "TO_DELIVER"}),
    ({}, {"state": "REFUNDED"}), ({}, {"state": "FAIL", "state_text": "购买失败-已退款"}),
])
def test_other_blockers_are_not_missing_charge_or_sale_evidence(local, remote):
    p, order = projected()
    reasons = {}
    assert receipt.build_reconciliation_plan([dict(p, **local)], [dict(order, **remote)], [],
                                             p["account_id"], diagnostics=reasons) == ([], [])
    assert reasons == {}


@pytest.mark.parametrize("duplicate", ["local", "history", "seller_asset"])
def test_ambiguous_bill_or_asset_has_no_attributed_reason(duplicate):
    p, order = projected()
    order["asset_info"]["assetid"] = "100"
    purchases, orders = [p], [order]
    if duplicate == "local":
        purchases.append(dict(p, _db_id=2, account_id="other"))
    elif duplicate == "history":
        orders.append(dict(order, asset_info={}))
    else:
        orders.append(dict(order, id="other"))
    reasons = {}
    assert receipt.build_reconciliation_plan(purchases, orders, [], p["account_id"], diagnostics=reasons) == ([], [])
    assert reasons == {}


def test_steam_replan_keeps_prior_diagnostics_but_replaces_provisional_fingerprint_counts(monkeypatch):
    p, order, item, _ = case()
    session = SimpleNamespace(steam_id="buyer", credentials={}, current=lambda: True)
    owned = receipt.owned_orders([p], [order], session.steam_id)
    read = Mock(return_value={"mappings": [], "error": "unavailable"})
    monkeypatch.setattr(receipt, "_load_case_evidence", read)
    reasons = {"buff_charge_unverified": 2, "steam_trade_history_unavailable": 1}
    assert receipt.plan_with_evidence([p], owned, [item], session, reasons) == ([], [])
    read.assert_called_once_with(session.credentials, [order])
    assert reasons == {"buff_charge_unverified": 2, "steam_trade_history_unavailable": 2}


def test_legacy_omissions_do_not_become_nulls_or_trigger_steam_reads(monkeypatch):
    p, order, item = sample()
    session = SimpleNamespace(steam_id="buyer", credentials={}, current=lambda: True)
    owned = receipt.owned_orders([p], [order], session.steam_id)
    assert owned == {"bill": (p, order)}
    read = Mock()
    monkeypatch.setattr(receipt, "_load_case_evidence", read)
    # A prior count is not a reason to query Steam for an unrelated bill.
    reasons = {"missing_item_fingerprint": 1}
    received, closed = receipt.plan_with_evidence([p], owned, [item], session, reasons)
    assert received == [{"purchase": p, "assetid": item["assetid"]}] and not closed
    read.assert_not_called()
    assert reasons == {"missing_item_fingerprint": 1}


def test_background_reports_each_missing_buff_fact_without_exposing_bills(monkeypatch):
    from app.services import buff_client, buff_reconciliation, workers

    client, logs = Mock(), Mock()
    monkeypatch.setattr(workers, "is_shutting_down", lambda: False)
    monkeypatch.setattr(workers, "wait_for_shutdown", Mock(side_effect=[False, False, True]))
    monkeypatch.setattr(workers, "load_app_config_validated", lambda: {})
    monkeypatch.setattr(workers, "is_steam_background_allowed", lambda: True)
    monkeypatch.setattr(workers, "_buff_background_request_is_safe", lambda: True)
    monkeypatch.setattr(workers, "get_buff_credentials", lambda: {"cookies": "fixture"})
    monkeypatch.setattr(buff_client, "create_buff_client_from_config", lambda *_: client)
    monkeypatch.setattr(buff_reconciliation, "reconcile_pending_once", lambda: None)
    monkeypatch.setattr(workers, "log", logs)
    monkeypatch.setattr(workers, "run_receive_check_once", Mock(return_value={"unmatched_reasons": {
        "buff_charge_unverified": 14, "buff_sell_link_unverified": 2, "private-bill": 1,
    }}))
    workers.receive_worker()
    messages = [c.args[0] for c in logs.call_args_list if "[收货对账]" in c.args[0]]
    assert len(messages) == 1 and "private-bill" not in messages[0]
    assert "含费总价：14 笔" in messages[0] and "卖单号：2 笔" in messages[0]
