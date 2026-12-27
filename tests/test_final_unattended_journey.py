"""Synthetic CS2 single only: channel 49 and the sale echo are not a live contract."""
import json
from functools import partial
from unittest.mock import Mock

import httpx
import pytest
from sqlmodel import select

from app import accounts, config_loader, database as db, pipeline_steps as steps, state
from app.services import buff_checkout_guard as guard, buff_client, buff_offer_support as support
from app.services import buff_reconciliation as recovery, buy_run, receipt_reconciliation as receipt
from app.trading_models import TradeEvent
from buff import buyer, buyer_offer
from tests.test_buff_buyer_offer import COOKIE as STEAM_COOKIE, STEAM_ID, order
from tests.test_buff_purchase_flow_safety import _config, _item
from tests.test_buff_request_policy import (
    FakeResponse, FakeSession, buy_preview_response, no_wait_policy, user_info_response,
)
from tests.test_payment_ownership import COOKIES as BUFF_COOKIES, history
from tests.test_receipt_reconciliation import sample
from tests.test_unattended_run import ledger  # noqa: F401


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    monkeypatch.setattr("socket.socket.connect", lambda *_: pytest.fail("network forbidden"))
    monkeypatch.setattr(db, "_CONFIG_DIR", tmp_path)
    monkeypatch.setattr(support, "_PATH", tmp_path / "sellers.json")
    monkeypatch.setattr(buyer_offer, "_JOURNAL_PATH", tmp_path / "offers.json")
    monkeypatch.setattr(receipt, "_ARCHIVE_PATH", tmp_path / "archive.json")
    monkeypatch.setattr(state, "_instance", state.State())
    monkeypatch.setattr(accounts, "get_current_account", lambda: {"id": "selected", "steam_id": STEAM_ID})
    for module in (config_loader, receipt, support):
        monkeypatch.setattr(module, "get_steam_credentials", lambda: {"steam_id": STEAM_ID, "cookies": STEAM_COOKIE})
    for module in (config_loader, recovery):
        monkeypatch.setattr(module, "get_buff_credentials", lambda: {"cookies": BUFF_COOKIES})
    monkeypatch.setattr(config_loader, "update_buff_creds", lambda *a, **kw: pytest.fail("unexpected rotation"))
    cfg = _config()
    cfg["buff"]["auto_send_buyer_offer"] = True
    for module in (recovery, receipt):
        monkeypatch.setattr(module, "load_app_config_validated", lambda: cfg)
    return cfg


def wire(monkeypatch, *responses):
    session = FakeSession(*responses)
    monkeypatch.setattr(buff_client, "BuffBuyer", partial(
        buyer.BuffBuyer, session=session, request_policy=no_wait_policy()))
    return session


def check_calls(http, *urls):
    writes = {buyer.API_BUY, buyer.API_BUYER_SEND_OFFER}
    assert [(m, u) for m, u, _ in http.calls] == [("POST" if u in writes else "GET", u) for u in urls]


def restart(monkeypatch):
    db.get_engine().dispose()
    monkeypatch.setattr(db, "_engine", None)
    monkeypatch.setattr(state, "_instance", state.State())
    db.init_db()


def check_ledger(run_id, *, received=False):
    run = buy_run.current_run()
    assert (run["run_id"], run["count"], run["spent_minor"], run["remaining_minor"]) == (run_id, 1, 1000, 1000)
    [row] = db.db_get_purchases()
    assert (row["goods_id"], row["price"], row["name"]) == (123, 10, "Challengers")
    assert (row["account_id"], row["run_id"], row["platform"], row["app_id"]) == (STEAM_ID, run_id, "BUFF", 730)
    assert (row["buff_order_id"], row["buff_sell_order_id"], row["buff_pay_method"]) == ("bill-1", "sell", 49)
    assert row["pending_receipt"] is (not received) and bool(row.get("assetid")) is received
    with db.get_session() as session:
        events = session.exec(select(TradeEvent).order_by(TradeEvent.recorded_at, TradeEvent.kind)).all()
        assert [e.kind for e in events] == (["purchased", "received"] if received else ["purchased"])
        assert all(e.purchase_id == row["_db_id"] for e in events)
        assert json.loads(events[0].details)["cost_minor"] == 1000
    return row


def charge_and_restart(offline, monkeypatch):
    run = buy_run.open_run(STEAM_ID, 20, "", False)
    sell = {"id": "sell", "user_id": "seller", "price": "10.00"}
    item = dict(_item([sell]), name="Challengers", steam_market_name="Challengers")
    # The original bill is known but the first history read times out. No payment URL.
    http = wire(monkeypatch, user_info_response(steam_id=STEAM_ID), buy_preview_response(pay_method=49),
                FakeResponse({"code": "OK", "data": {"items": [sell]}}),
                FakeResponse({"code": "OK", "data": {"id": "bill-1", "sell_order_id": "sell", "pay_method": 49}}),
                httpx.ReadTimeout("history"))
    with pytest.raises(steps.PurchaseOrderCreatedPending):
        steps.lock_and_confirm_payment(buff_client.BuffClient(BUFF_COOKIES), item, dict(offline, _buy_run=run),
                                       20, 0, state.get_state().is_stop_requested, state.append_purchase)
    gate = guard.get_unresolved_checkout()
    assert (gate["stage"], gate["run_id"]) == ("order_created_pending", run["run_id"])
    assert (gate["order_id"], gate["sell_order_id"], gate["pay_method"]) == ("bill-1", "sell", 49)
    assert not db.db_get_purchases() and buy_run.current_run()["spent_minor"] == 0
    check_calls(http, buyer.API_USER_INFO, buyer.API_BUY_PREVIEW, buyer.API_SELL_ORDER, buyer.API_BUY, buyer.API_HISTORY)
    assert http.calls[1][2]["params"]["sell_order_id"] == "sell"
    body = json.loads(http.calls[3][2]["data"])
    assert (body["game"], body["goods_id"]) == ("csgo", "123")
    assert (body["steamid"], body["sell_order_id"], body["pay_method"], body["price"]) == (STEAM_ID, "sell", 49, "10.00")

    # The payment is now verifiable, but no active buyer-offer timer yet.
    paid = order(price=sell["price"], sell_order_id=sell["id"], pay_method=49,
                 created_at=gate["created_at"], buyer_pay_time=gate["updated_at"])
    paid.pop("_market_hash_name")  # Supplied by the history page's goods_infos.
    early = dict(paid, buyer_send_offer_timeout=None)
    http = wire(monkeypatch, user_info_response(steam_id=STEAM_ID), history(early), history(early))
    result = recovery.reconcile_pending_once()
    assert result["ok"] and (result["order_id"], result["amount"]) == ("bill-1", 10)
    assert guard.get_unresolved_checkout() is None and not buyer_offer._JOURNAL_PATH.exists()
    restart(monkeypatch)
    assert not recovery.reconcile_single_payment(gate["intent_id"])["ok"]
    assert recovery.reconcile_pending_once() is None
    check_calls(http, buyer.API_USER_INFO, buyer.API_HISTORY, buyer.API_HISTORY)
    assert check_ledger(run["run_id"])["fulfillment"] == "pending_offer"
    return run["run_id"], paid


def delivery(paid):
    _, delivered, asset = sample()
    final = dict(paid, state="SUCCESS", state_text="交易成功", has_sent_offer=True,
                 asset_info=dict(delivered["asset_info"], assetid="101"))
    return final, dict(asset, market_hash_name="Challengers", assetid="202", steam_id=STEAM_ID)


def test_paid_order_survives_restart_and_replay(offline, ledger, monkeypatch):
    run_id, paid = charge_and_restart(offline, monkeypatch)
    http = wire(monkeypatch, history(paid), user_info_response(steam_id=STEAM_ID), history(paid),
                FakeResponse({"code": "OK", "data": {"bill-1": "OK"}}))
    final, asset = delivery(paid)
    scan = Mock(return_value=(True, [asset], ""))
    result = receipt.reconcile_receipts_once(buff_client.BuffClient(BUFF_COOKIES), scan)
    assert result["ok"] and result["pending"] == 1
    scan.assert_not_called()
    check_calls(http, buyer.API_HISTORY, buyer.API_USER_INFO, buyer.API_HISTORY, buyer.API_BUYER_SEND_OFFER)
    assert json.loads(http.calls[-1][2]["data"])["bill_orders"] == ["bill-1"]
    assert json.loads(buyer_offer._JOURNAL_PATH.read_text())["bill-1"]["state"] == "submitted"

    # The service still shows the previous offer opportunity after a second restart.
    restart(monkeypatch)
    pending = check_ledger(run_id)
    assert pending["fulfillment"] == "pending_receipt"
    http = wire(monkeypatch, history(paid), history(final))
    client = buff_client.BuffClient(BUFF_COOKIES)
    assert receipt.reconcile_receipts_once(client, scan)["pending"] == 1
    assert receipt.reconcile_receipts_once(client, scan)["received"] == 1
    replay = receipt.reconcile_receipts_once(client, scan)
    assert replay["ok"] and replay["received"] == replay["pending"] == replay["closed"] == 0
    assert not db.db_apply_receipt_reconciliation(pending, assetid="303")
    assert not db.db_apply_receipt_reconciliation(pending, closed=True)
    scan.assert_called_once_with()
    check_calls(http, buyer.API_HISTORY, buyer.API_HISTORY)
    row = check_ledger(run_id, received=True)
    assert row["fulfillment"] == "received"
    db.mark_offer_started("bill-1", run_id)
    assert check_ledger(run_id, received=True) == row
    assert (row["_db_id"], row["assetid"]) == (pending["_db_id"], asset["assetid"])


@pytest.mark.parametrize("change", [{"pay_method": 50}, {"sell_order_id": "other"}], ids=["channel", "sale"])
def test_changed_order_cannot_send_or_receive_after_charge(offline, ledger, monkeypatch, change):
    run_id, paid = charge_and_restart(offline, monkeypatch)
    # First read matches; the final pre-offer read and the later success disagree.
    changed = dict(paid, **change)
    final, asset = delivery(changed)
    scan = Mock(return_value=(True, [asset], ""))
    http = wire(monkeypatch, history(paid), user_info_response(steam_id=STEAM_ID), history(changed), history(final))
    client = buff_client.BuffClient(BUFF_COOKIES)
    for _ in range(2):
        result = receipt.reconcile_receipts_once(client, scan)
        assert result["ok"] and (result["pending"], result["received"], result["closed"]) == (1, 0, 0)
    check_calls(http, buyer.API_HISTORY, buyer.API_USER_INFO, buyer.API_HISTORY, buyer.API_HISTORY)
    assert not buyer_offer._JOURNAL_PATH.exists()
    scan.assert_not_called()
    assert check_ledger(run_id)["fulfillment"] == "pending_offer"


def test_late_verified_refund_archives_once_without_restoring_budget(offline, ledger, monkeypatch):
    run_id, paid = charge_and_restart(offline, monkeypatch)
    before = check_ledger(run_id)
    refund = dict(paid, state="REFUNDED", state_text="购买失败-已退款")
    http = wire(monkeypatch, history(refund))
    scan = Mock(side_effect=AssertionError("a refund must not claim inventory"))
    client = buff_client.BuffClient(BUFF_COOKIES)
    assert receipt.reconcile_receipts_once(client, scan)["closed"] == 1
    restart(monkeypatch)
    assert receipt.reconcile_receipts_once(client, scan)["closed"] == 0
    check_calls(http, buyer.API_HISTORY)
    assert not db.db_get_purchases()
    assert not db.db_apply_receipt_reconciliation(before, assetid="late")
    assert not db.db_apply_receipt_reconciliation(before, closed=True)
    db.mark_offer_started("bill-1", run_id)
    with db.get_session() as session:
        archived = session.get(db.Purchase, before["_db_id"])
        assert archived.archived_at and archived.archive_reason == "order_closed"
        assert archived.fulfillment == "closed" and not archived.pending_receipt and not archived.assetid
        assert sorted(e.kind for e in session.exec(select(TradeEvent))) == ["archived", "purchase_cancelled", "purchased"]
    run = buy_run.current_run()
    assert (run["run_id"], run["count"], run["spent_minor"], run["remaining_minor"]) == (run_id, 1, 1000, 1000)
    assert not buyer_offer._JOURNAL_PATH.exists() and not scan.called
