"""Offline ownership, proof and replay boundaries shared by both receipt paths."""

import copy
import json
from unittest.mock import Mock

import pytest

from app import accounts, config_loader, receive_flow, state
from app.services import buff_offer_support as support
from app.services import receipt_reconciliation as receipt
from app.services import workers
from buff import BuffRateLimited, BuffWriteResultUnknown, buyer_offer
from tests.test_buff_buyer_offer import COOKIE, STEAM_ID, client, order
from tests.test_case_receipt_reconciliation import case
from tests.test_receipt_reconciliation import sample

OTHER = "76561198000000002"
NAME = "Challengers Capsule"


def pending(**changes):
    row = dict(_db_id=1, buff_order_id="bill-1", goods_id=123, price=2.10,
               name="Test Item", pending_receipt=True, account_id=STEAM_ID,
               platform="BUFF", app_id=730, run_id="past", fulfillment="pending_offer")
    row.update(changes)
    return row


@pytest.fixture
def env(monkeypatch, tmp_path):
    from app.services import buff_checkout_guard as guard

    credentials = {"steam_id": STEAM_ID, "cookies": COOKIE, "session_id": "session-test"}
    account = {"id": "selected", "steam_id": STEAM_ID}
    config = {"buff": {"game": "csgo", "auto_send_buyer_offer": True}}
    monkeypatch.setattr(accounts, "get_current_account", lambda: dict(account))
    monkeypatch.setattr(state, "_instance", state.State())
    for module in (receipt, config_loader, support, workers):
        monkeypatch.setattr(module, "get_steam_credentials", lambda: dict(credentials))
    monkeypatch.setattr(workers, "_buff_background_request_is_safe", lambda: True)
    monkeypatch.setattr(workers, "is_steam_background_allowed", lambda: True)
    monkeypatch.setattr(receipt, "load_app_config_validated", lambda: copy.deepcopy(config))
    monkeypatch.setattr(receipt, "_archive_closed", Mock())
    monkeypatch.setattr(receipt, "db_apply_receipt_reconciliation", Mock(return_value=True))
    monkeypatch.setattr(receipt, "log", Mock())
    monkeypatch.setattr(guard, "_GUARD_PATH", tmp_path / "checkout.json")
    monkeypatch.setattr(buyer_offer, "_JOURNAL_PATH", tmp_path / "offers.json")
    monkeypatch.setattr(receipt, "_evidence_cache", None)
    rows = [pending()]
    monkeypatch.setattr(receipt, "get_purchases", lambda: copy.deepcopy(rows))
    monkeypatch.setattr(workers, "get_purchases", lambda: copy.deepcopy(rows))
    return rows, account, credentials, config


@pytest.mark.parametrize("change", [
    {"account_id": "other"}, {"account_id": ""}, {"account_id": None},
    {"app_id": 570}, {"platform": "other"}, {"platform": "", "app_id": 730},
    {"run_id": "run", "platform": None, "app_id": None},
    {"fulfillment": "identity_conflict"}, {"bill_order_id": "other"},
    {"goods_id": 36327.5}, {"archived_at": 1},
])
@pytest.mark.parametrize("status", ["SUCCESS", "REFUNDED"])
def test_local_order_identity_required_for_receipt_and_archive(change, status):
    p, o, i = sample()
    p.update(change)
    o.update(state=status)
    assert receipt.build_reconciliation_plan([p], [o], [i], "buyer") == ([], [])


@pytest.mark.parametrize("change", [
    {"appid": 570}, {"platform": "other"}, {"goods_id": 36327.5},
    {"buyer_pay_time": 10**15}, {"created_at": 101}, {"buyer_pay_time": True},
    {"state": "CLOSED"}, {"state": "FAIL", "state_text": "未知状态"},
    {"state": "REFUNDED", "_market_hash_name": "Other"},
    {"state": "REFUNDED", "buyer_pay_time": None},
    {"state": "CANCELLED", "buyer_pay_time": 0},
])
def test_conflicting_history_does_not_receive_or_remove_paid_order(change):
    p, o, i = sample()
    p.update(account_id="buyer")
    o.update(change)
    assert receipt.build_reconciliation_plan([p], [o], [i], "buyer") == ([], [])


def test_legacy_order_needs_explicit_owner_but_not_a_new_run():
    p, o, i = sample()
    p.pop("account_id", None)
    assert receipt.build_reconciliation_plan([p], [o], [i], "buyer") == ([], [])
    p.update(account_id="buyer")
    assert receipt.build_reconciliation_plan([p], [o], [i], "buyer")[0] == [
        {"purchase": p, "assetid": i["assetid"]}]


@pytest.mark.parametrize("change", [
    {"contextid": "99"}, {"steam_id": "other"}, {"amount": 2},
    {"assetid": "seller-old-id"}, {"assetid": "0"},
])
def test_fingerprint_does_not_override_conflicting_inventory_identity(change):
    p, o, i = sample()
    p.update(account_id="buyer")
    i.update(change)
    assert receipt.build_reconciliation_plan([p], [o], [i], "buyer") == ([], [])


@pytest.mark.parametrize("change", [
    {"pending_protection": ["100"]}, {"error": "incomplete"},
])
def test_incomplete_or_protected_mapping_cannot_claim_an_asset(change):
    p, o, i, proof = case()
    p.update(account_id="buyer")
    evidence = dict(mappings=[proof], **change)
    assert receipt.build_reconciliation_plan(
        [p], [o], [i], "buyer", trade_evidence=evidence) == ([], [])


@pytest.mark.parametrize("change", [
    {"account_id": OTHER}, {"account_id": None}, {"account_id": ""},
    {"platform": "other"}, {"app_id": 570}, {"fulfillment": "identity_conflict"},
    {"goods_id": 999}, {"price": 2.11}, {"name": "other"}, {"listing": True},
    {"sale_price": 2.1}, {"sold_at": 1}, {"_db_id": 0}, {"batch_id": "batch"},
])
def test_no_buyer_offer_helper_or_login_before_local_identity_filter(monkeypatch, env, change):
    rows, *_ = env
    rows[0].update(change)
    buyer = Mock(verified_steam_id=STEAM_ID)
    buyer.get_purchase_history_orders.return_value = [order()]
    send = Mock()
    monkeypatch.setattr(support, "try_send_buyer_offer", send)
    receipt.reconcile_receipts_once(buyer)
    send.assert_not_called()
    buyer.verify_session.assert_not_called()


@pytest.mark.parametrize("change", [
    {"buyer_steamid": OTHER}, {"buyer_steamid": None}, {"game": "dota2"},
    {"goods_id": 124}, {"price": "2.11"}, {"buyer_pay_time": 0},
    {"_market_hash_name": "other"}, {"error_text": "error"}, {"state": "CLOSED"},
    {"state": "DELIVERING"}, {"has_sent_offer": 1}, {"has_sent_offer": None},
    {"is_seller_asked_to_send_offer": True}, {"tradeofferid": "999"},
    {"pay_expire_timeout": 0}, {"buyer_send_offer_timeout": 0},
])
def test_reject_wrong_unpaid_and_already_started_before_login_or_offer(monkeypatch, env, change):
    buyer = Mock(verified_steam_id=STEAM_ID)
    buyer.get_purchase_history_orders.return_value = [order(**change)]
    send = Mock()
    monkeypatch.setattr(support, "try_send_buyer_offer", send)
    receipt.reconcile_receipts_once(buyer)
    send.assert_not_called()
    buyer.verify_session.assert_not_called()


@pytest.mark.parametrize("reason", ["disabled", "local duplicate", "duplicate", "bad cookie", "wrong game"])
def test_no_external_verification_without_eligible_unique_action(env, reason):
    rows, _, credentials, config = env
    records = [order()]
    if reason == "disabled":
        config["buff"]["auto_send_buyer_offer"] = False
    if reason == "local duplicate":
        rows.append(pending(_db_id=2, account_id=OTHER))
    if reason == "duplicate":
        records.append(order(buyer_steamid=OTHER))
    if reason == "bad cookie":
        credentials["cookies"] = COOKIE.replace(STEAM_ID, OTHER)
    if reason == "wrong game":
        config["buff"]["game"] = "dota2"
    buyer = Mock(verified_steam_id=STEAM_ID)
    buyer.get_purchase_history_orders.return_value = records
    receipt.reconcile_receipts_once(buyer)
    buyer.send_buyer_offer.assert_not_called()
    buyer.verify_session.assert_not_called()


@pytest.mark.parametrize("reason", ["missing", "expired", "binding", "changed", "switched", "stale", "disabled"])
def test_buyer_offer_rechecks_identity_and_authorization_at_write(env, reason):
    rows, account, credentials, config = env
    buyer = Mock(verified_steam_id=OTHER if reason == "binding" else STEAM_ID)
    buyer.get_purchase_history_orders.return_value = [order()]

    def verify(_game):
        if reason == "changed":
            credentials["session_id"] = "new"
        if reason == "switched":
            account.update(id="b", steam_id=OTHER)
        if reason == "stale":
            rows[0]["account_id"] = OTHER
        if reason == "disabled":
            config["buff"]["auto_send_buyer_offer"] = False
        return reason != "expired"

    buyer.verify_session = None if reason == "missing" else Mock(side_effect=verify)
    receipt.reconcile_receipts_once(buyer)
    buyer.send_buyer_offer.assert_not_called()


@pytest.mark.parametrize("unknown", [False, True])
def test_only_owned_missed_offer_is_attempted_once_even_after_unknown(monkeypatch, env, unknown):
    rows, *_ = env
    rows.insert(0, pending(account_id=OTHER, _db_id=2, buff_order_id="foreign"))
    buyer, calls = client(monkeypatch, exception=TimeoutError() if unknown else None)
    verify = Mock(return_value=True)
    monkeypatch.setattr(buyer, "verify_session", verify)
    monkeypatch.setattr(buyer, "steam_id", STEAM_ID, raising=False)
    if unknown:
        with pytest.raises(BuffWriteResultUnknown):
            receipt.reconcile_receipts_once(buyer)
    else:
        assert receipt.reconcile_receipts_once(buyer)["pending"] == 2
    assert receipt.reconcile_receipts_once(buyer)["pending"] == 2
    verify.assert_called_once_with("csgo")
    assert len(calls) == 1
    journal = json.loads(buyer_offer._JOURNAL_PATH.read_text())
    assert list(journal) == ["bill-1"]
    assert journal["bill-1"]["state"] == ("sending_or_unknown" if unknown else "submitted")


def test_eligible_buyer_offer_obeys_verification_circuit(env):
    buyer = Mock(verified_steam_id=STEAM_ID)
    buyer.get_purchase_history_orders.return_value = [order()]
    buyer.verify_session.side_effect = BuffRateLimited(60)
    with pytest.raises(BuffRateLimited):
        receipt.reconcile_receipts_once(buyer)
    buyer.send_buyer_offer.assert_not_called()


def test_worker_stops_on_failed_reconciliation_before_switching_to_accept(monkeypatch, env):
    failure = {"ok": False, "error": "Steam session changed"}
    monkeypatch.setattr(receipt, "reconcile_receipts_once", lambda _: dict(failure))
    accept = Mock(return_value=0)
    monkeypatch.setattr(receive_flow, "try_receive_once", accept)
    result = workers.run_receive_check_once(object())
    assert result["ok"] is False
    accept.assert_not_called()


def test_session_epoch_switch_invalidates_inventory_even_if_same_account_returns(monkeypatch, env):
    p, o, i = sample()
    p["account_id"] = o["buyer_steamid"] = STEAM_ID
    env[0][:] = [p]
    buyer = Mock()
    buyer.get_purchase_history_orders.return_value = [o]

    def scan():
        state.invalidate_inventory_cache()
        return True, [i], ""

    result = receipt.reconcile_receipts_once(buyer, scan)
    assert result["ok"] is False
    buyer.verify_session.assert_not_called()
    receipt.db_apply_receipt_reconciliation.assert_not_called()


@pytest.fixture
def incoming(monkeypatch, env):
    """BUFF steam_trade references seller assets, not our remapped asset IDs."""
    from app import database
    from app.services import steam_receipt_evidence
    from tests.test_steam_receipt_evidence import make_token
    from sqlmodel import create_engine
    from sqlalchemy.pool import StaticPool
    from types import SimpleNamespace

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    monkeypatch.setattr(database, "_engine", engine)
    database.init_db()
    rows, account, credentials, config = env
    credentials["cookies"] = COOKIE.replace("test-token", make_token())
    rows[0].update(name=NAME, at=2)
    rows.insert(0, pending(name=NAME, _db_id=2, account_id=OTHER, buff_order_id="foreign", at=1))
    goods = {"assetid": "100", "appid": 730, "contextid": "2", "classid": "class", "amount": "1"}
    task = {"state": 1, "tradeofferid": "500", "created_at": 110,
            "items_to_trade": [{"assetid": "100", "goods_id": "123"}],
            "goods_infos": {"123": {"name": "测试物品", "market_hash_name": NAME}}}
    steam = {"tradeofferid": "500", "is_our_offer": False, "trade_offer_state": 2,
             "items_to_receive": [dict(goods)]}
    history = [order(state="RECEIVING", state_text="待收货", _market_hash_name=NAME,
                     created_at=90, buyer_pay_time=100, has_sent_offer=True,
                     tradeofferid="500", asset_info=goods)]
    item = dict(assetid="200", market_hash_name=NAME, classid="class", appid=730, contextid="2")
    proof = dict(case()[-1], steam_id=STEAM_ID)
    buyer = Mock(verified_steam_id=STEAM_ID)
    buyer.verify_session.return_value = True
    buyer.get_steam_trades.return_value = [task]
    accepted = Mock(return_value=True)
    buyer.get_purchase_history_orders.side_effect = lambda *_: [
        dict(record, state="SUCCESS") if accepted.called else dict(record) for record in history]
    scan = Mock(side_effect=lambda: (True, [item] if accepted.called else [], ""))
    steam_get = Mock(return_value=SimpleNamespace(
        status_code=200, json=lambda: {"response": {"offer": copy.deepcopy(steam)}}))
    monkeypatch.setattr(receive_flow.http, "get", steam_get)
    monkeypatch.setattr(receive_flow, "accept_steam_trade_offer", accepted)
    monkeypatch.setattr(receive_flow, "jittered_sleep", lambda *_: None)
    evidence = Mock(return_value={"mappings": [proof]})
    monkeypatch.setattr(steam_receipt_evidence, "read_receipt_evidence", evidence)
    updates = []

    def apply(db_id, data):
        updates.append((db_id, data))
        next(row for row in rows if row["_db_id"] == db_id).update(data)
        return True

    def run():
        return receive_flow.try_receive_once(
            receipt.get_purchases, lambda *_: pytest.fail("positional write"),
            lambda: buyer, receipt.get_steam_credentials, scan, apply)

    return SimpleNamespace(rows=rows, account=account, credentials=credentials, buyer=buyer,
                           task=task, steam=steam, history=history, item=item, proof=proof,
                           accepted=accepted, scan=scan, steam_get=steam_get, evidence=evidence,
                           updates=updates, run=run)


def test_real_offer_shape_selects_owned_order_not_older_foreign_same_name_and_price(incoming):
    x = incoming
    assert x.run() == 1
    assert x.updates == [(1, {"assetid": "200", "pending_receipt": False})]
    assert x.rows[0]["pending_receipt"]
    x.accepted.assert_called_once()
    x.buyer.verify_session.assert_called_once_with("csgo")
    x.steam_get.assert_called_once()
    assert x.steam_get.call_args.kwargs["allow_redirects"] is False
    assert x.steam_get.call_args.kwargs["params"]["tradeofferid"] == "500"
    assert "cookies" not in x.steam_get.call_args.kwargs


def test_same_buyer_same_price_is_resolved_by_asset_not_arrival(incoming):
    x = incoming
    x.rows[0].update(account_id=STEAM_ID)
    x.history.insert(0, dict(x.history[0], id="foreign", tradeofferid="501",
                             asset_info=dict(x.history[0]["asset_info"], assetid="101")))
    assert x.run() == 1
    assert x.updates[0][0] == 1


@pytest.mark.parametrize("fault", [
    "no order", "no owner", "no credentials", "bad cookie", "no history", "wrong buyer",
    "unpaid", "wrong amount", "wrong game", "wrong platform", "foreign offer",
    "duplicate order", "duplicate asset", "duplicate task", "partial task", "item order",
    "offer buyer", "asset mismatch", "local sold", "no goods", "no asset", "extra item",
])
def test_incomplete_or_conflicting_offer_never_accepted_or_scanned(incoming, fault):
    x = incoming
    p, o, item = x.rows[1], x.history[0], x.task["items_to_trade"][0]
    if fault == "no order":
        p.pop("buff_order_id")
    elif fault == "no owner":
        p.pop("account_id")
    elif fault == "no credentials":
        x.credentials.pop("steam_id")
    elif fault == "bad cookie":
        x.credentials["cookies"] = x.credentials["cookies"].replace(STEAM_ID, OTHER)
    elif fault == "no history":
        x.history.clear()
    elif fault == "wrong buyer":
        o["buyer_steamid"] = OTHER
    elif fault == "unpaid":
        o["buyer_pay_time"] = 0
    elif fault == "wrong amount":
        o["price"] = "2.11"
    elif fault == "wrong game":
        o["game"] = "dota2"
    elif fault == "wrong platform":
        p["platform"] = "other"
    elif fault == "foreign offer":
        o["tradeofferid"] = "501"
    elif fault == "duplicate order":
        x.history.append(dict(o))
    elif fault == "duplicate asset":
        x.rows[0]["account_id"] = STEAM_ID
        x.history.append(dict(o, id="foreign"))
    elif fault == "duplicate task":
        x.buyer.get_steam_trades.return_value.append(dict(x.task))
    elif fault == "partial task":
        x.task["items_to_trade"].append({"assetid": "101", "goods_id": "123"})
    elif fault == "item order":
        item["bill_order_id"] = "foreign"
    elif fault == "offer buyer":
        x.task["buyer_steamid"] = OTHER
    elif fault == "asset mismatch":
        item["assetid"] = "101"
    elif fault == "local sold":
        p["sold_at"] = 1000
    elif fault == "no goods":
        item.pop("goods_id")
    elif fault == "no asset":
        item.pop("assetid")
    elif fault == "extra item":
        x.task["items_to_give"] = [dict(item)]
    assert x.run() == 0
    x.accepted.assert_not_called()
    x.scan.assert_not_called()
    x.buyer.verify_session.assert_not_called()
    assert not x.updates


@pytest.mark.parametrize("change", [
    {"is_our_offer": True}, {"items_to_give": [{"assetid": "personal"}]},
    {"tradeofferid": "999"}, {"trade_offer_state": 3}, {"items_to_receive": []},
    {"items_to_receive": [{"assetid": "100", "appid": 570, "amount": 1, "contextid": "2"}]},
])
def test_steam_offer_itself_must_be_active_receive_only_and_exact(incoming, change):
    x = incoming
    x.steam.update(change)
    assert x.run() == 0
    x.accepted.assert_not_called()
    assert not x.updates


@pytest.mark.parametrize("at", ["before", "verify", "after", "account", "record", "binding"])
def test_switch_during_offer_pass_stops_before_next_mutation(incoming, at):
    x = incoming

    def scan():
        if at == "before" or (at == "after" and x.accepted.called):
            x.credentials["cookies"] += "; changed=1"
        if at == "account":
            x.account.update(id="b", steam_id=OTHER)
        if at == "record":
            x.rows[1]["price"] += 1
        return True, [x.item] if x.accepted.called else [], ""

    if at == "binding":
        x.buyer.verified_steam_id = OTHER
    if at == "verify":
        x.buyer.verify_session.side_effect = lambda *_: x.credentials.update(steam_id=OTHER) or True
    x.scan.side_effect = scan
    assert x.run() == 0
    assert x.accepted.call_count == int(at == "after")
    assert not x.updates


@pytest.mark.parametrize("fault", ["missing", "duplicate", "other owner", "protected", "old", "claimed"])
def test_new_same_name_private_asset_is_not_a_receipt_even_after_accept(incoming, fault):
    x = incoming
    if fault == "missing":
        x.evidence.return_value = {"mappings": []}
    elif fault == "duplicate":
        x.evidence.return_value = {"mappings": [x.proof, x.proof]}
    elif fault == "other owner":
        x.proof["steam_id"] = OTHER
    elif fault == "protected":
        x.evidence.return_value = {"pending_protection": ["100"]}
    elif fault == "old":
        x.scan.side_effect = lambda: (True, [x.item], "")
    elif fault == "claimed":
        x.rows.append({"_db_id": 3, "assetid": "200"})
    assert x.run() == 0
    x.accepted.assert_called_once()
    assert not x.updates


def test_unknown_steam_post_not_replayed_even_if_offer_still_visible(incoming):
    x = incoming
    x.accepted.return_value = None
    x.evidence.return_value = {"mappings": []}
    x.scan.side_effect = lambda: (True, [], "")
    x.buyer.get_purchase_history_orders.side_effect = lambda *_: copy.deepcopy(x.history)
    assert x.run() == x.run() == 0
    x.accepted.assert_called_once()
    x.buyer.verify_session.assert_called_once_with("csgo")
    assert not x.updates


def test_worker_rechecks_context_between_manual_and_automatic_receipt(monkeypatch, env):
    def reconcile(_client):
        state.invalidate_inventory_cache()
        return {"ok": True, "received": 0, "inventory": [{"assetid": "prior"}]}

    monkeypatch.setattr(receipt, "reconcile_receipts_once", reconcile)
    accept = Mock(return_value=0)
    monkeypatch.setattr(receive_flow, "try_receive_once", accept)
    result = workers.run_receive_check_once(object())
    assert result["ok"] is False
    accept.assert_not_called()


def test_post_commit_unknown_blocks_background_fulfillment(monkeypatch):
    monkeypatch.setattr(workers, "get_status", lambda: {
        "status": "error", "step": "BUFF_POST_COMMIT_WRITE_UNKNOWN"})
    assert not workers._buff_background_request_is_safe()


def test_same_goods_never_uses_fifo_or_a_unique_name_as_order_proof():
    item = {"goods_id": 123, "market_hash_name": NAME}
    rows = [pending(name=NAME), pending(name=NAME, _db_id=2, buff_order_id="second")]
    assert receive_flow._match_purchase_for_item(item, rows, set()) is None
    assert receive_flow._match_purchase_for_item({"market_hash_name": NAME}, rows[:1], set()) is None


def test_accept_post_never_replays_redirect(monkeypatch):
    manager = Mock()
    manager.get_proxies_for_request.return_value = {}
    monkeypatch.setattr("utils.proxy_manager.get_proxy_manager", lambda: manager)
    post = Mock(return_value=Mock(status_code=307))
    monkeypatch.setattr(receive_flow.http, "post", post)
    assert receive_flow.accept_steam_trade_offer("500", {"sessionid": "s", "steamLoginSecure": "t"}) is None
    post.assert_called_once()
    assert post.call_args.kwargs["allow_redirects"] is False


@pytest.mark.parametrize("fault", [
    "no selection", "unbound selection", "missing cookies", "duplicate cookie", "malformed cookie",
])
def test_even_passive_application_needs_current_local_identity(env, fault):
    rows, account, credentials, _ = env
    p, o, i = sample()
    p["account_id"] = o["buyer_steamid"] = STEAM_ID
    rows[:] = [p]
    if fault == "no selection":
        account.clear()
    elif fault == "unbound selection":
        account["steam_id"] = ""
    elif fault == "missing cookies":
        credentials.pop("cookies")
    elif fault == "duplicate cookie":
        credentials["cookies"] += f"; steamLoginSecure={OTHER}%7C%7Cother"
    elif fault == "malformed cookie":
        credentials["cookies"] = "steamLoginSecure=invalid; sessionid=session-test"
    buyer = Mock()
    buyer.get_purchase_history_orders.return_value = [o]
    receipt.reconcile_receipts_once(buyer, lambda: (True, [i], ""))
    receipt.db_apply_receipt_reconciliation.assert_not_called()
    buyer.verify_session.assert_not_called()


@pytest.mark.parametrize("change", [
    {"bill_order_id": "other"}, {"order_id": "other"}, {"buyer_steamid": " buyer "},
    {"id": "bill "}, {"quantity": 2}, {"asset_info": {"appid": 570, "assetid": "100"}},
])
def test_history_may_not_contradict_its_own_order_or_asset(monkeypatch, env, change):
    rows, *_ = env
    change = dict(change)
    if "buyer_steamid" in change:
        change["buyer_steamid"] = f" {STEAM_ID} "
    if "id" in change:
        change["id"] = rows[0]["buff_order_id"] + " "
    buyer = Mock(verified_steam_id=STEAM_ID)
    buyer.verify_session.return_value = True
    buyer.get_purchase_history_orders.return_value = [order(**change)]
    receipt.reconcile_receipts_once(buyer)
    buyer.verify_session.assert_not_called()
    buyer.send_buyer_offer.assert_not_called()


def test_duplicate_seller_asset_across_bills_never_launches_a_fallback(env):
    rows, *_ = env
    rows.append(pending(_db_id=2, buff_order_id="bill-2"))
    buyer = Mock(verified_steam_id=STEAM_ID)
    buyer.verify_session.return_value = True
    buyer.get_purchase_history_orders.return_value = [
        order(id=p["buff_order_id"], asset_info={"assetid": "100"}) for p in rows]
    receipt.reconcile_receipts_once(buyer)
    buyer.verify_session.assert_not_called()
    buyer.send_buyer_offer.assert_not_called()


@pytest.mark.parametrize("change", [
    {"steam_id": "other"}, {"assetid": "201"}, {"time_init": 10},
])
def test_matching_fingerprint_cannot_override_conflicting_transfer(change):
    p, o, i, proof = case()
    o["asset_info"].update(info={"paintseed": 42}, paintwear=".1")
    i.update(paintseed=42, paintwear=".1")
    proof.update(change)
    assert receipt.build_reconciliation_plan(
        [p], [o], [i], "buyer", trade_evidence={"mappings": [proof]}) == ([], [])


@pytest.mark.parametrize("change", [
    {"tradeofferid": "900"}, {"buyer_pay_time": 101},
    {"asset_info": {"assetid": "100", "appid": 730, "contextid": "2", "classid": "different"}},
])
def test_post_accept_receipt_must_still_reference_the_same_transfer(incoming, change):
    x = incoming
    x.buyer.get_purchase_history_orders.side_effect = [
        copy.deepcopy(x.history), [dict(x.history[0], state="SUCCESS", **change)]]
    assert x.run() == 0
    x.accepted.assert_called_once()
    assert not x.updates


def test_explicit_circuit_change_at_last_check_prevents_accept(monkeypatch, incoming):
    x = incoming
    original = receive_flow._claim_accept

    def claim(*args):
        result = original(*args)
        monkeypatch.setattr(workers, "_buff_background_request_is_safe", lambda: False)
        return result

    monkeypatch.setattr(receive_flow, "_claim_accept", claim)
    assert x.run() == 0
    x.accepted.assert_not_called()


def test_worker_commits_verified_mapping_with_audit_once(monkeypatch, incoming):
    from app import database
    from app.trading_models import TradeEvent
    from sqlmodel import select

    x = incoming
    for row in x.rows:
        database.db_append_purchase(dict(row, run_id=None))
    for module in (receipt, workers):
        monkeypatch.setattr(module, "get_purchases", database.db_get_purchases)
    monkeypatch.setattr(receipt, "db_apply_receipt_reconciliation", database.db_apply_receipt_reconciliation)
    monkeypatch.setattr(workers, "scan_cs2_inventory", x.scan)
    monkeypatch.setattr(workers, "_consume_inventory_update_for_sell", Mock())
    result = workers.run_receive_check_once(x.buyer)
    assert result["received"] == result["pending"] == 1
    first, second = database.db_get_purchases()
    assert first["account_id"] == OTHER and first["pending_receipt"]
    assert second["account_id"] == STEAM_ID and second["assetid"] == "200"
    assert workers.run_receive_check_once(x.buyer)["received"] == 0
    x.accepted.assert_called_once()
    assert set(x.accepted.call_args.args[1]) == {"sessionid", "steamLoginSecure"}
    with database.get_session() as db:
        records = db.exec(select(TradeEvent).where(TradeEvent.kind == "receipt_verified")).all()
        assert len(records) == 1 and records[0].purchase_id == second["_db_id"]
        assert json.loads(records[0].details) == x.proof


def test_paid_history_needs_original_creation_time():
    p, o, i = sample()
    o.pop("created_at", None)
    assert receipt.build_reconciliation_plan([p], [o], [i], "buyer") == ([], [])


@pytest.mark.parametrize("fault", ["stale row", "stale verification"])
def test_no_online_buff_probe_when_steam_check_or_baseline_invalidates_action(incoming, fault):
    x = incoming
    response = x.steam_get.return_value

    def check(*args, **kwargs):
        if fault == "stale row":
            x.rows[1].update(price=2.12)
        else:
            response.status_code = 403
        return response

    x.steam_get.side_effect = check
    assert x.run() == 0
    x.buyer.verify_session.assert_not_called()
    x.accepted.assert_not_called()


@pytest.mark.parametrize("when", ["initial", "after probe"])
def test_different_sender_session_must_not_be_delegated(monkeypatch, env, when):
    buyer = Mock(verified_steam_id=STEAM_ID)
    buyer.get_purchase_history_orders.return_value = [order()]

    def switch_sender():
        monkeypatch.setattr(support, "get_steam_credentials",
                            lambda: {"steam_id": OTHER, "cookies": COOKIE.replace(STEAM_ID, OTHER)})
        return True

    if when == "initial":
        switch_sender()
    buyer.verify_session.side_effect = lambda *_: switch_sender()
    receipt.reconcile_receipts_once(buyer)
    buyer.send_buyer_offer.assert_not_called()
    assert buyer.verify_session.call_count == int(when == "after probe")


@pytest.mark.parametrize("change", ["changed offer", "changed asset", "changed payment", "unchanged"])
def test_later_reconciliation_honors_the_original_steam_accept_claim(incoming, change):
    x = incoming
    x.accepted.return_value = None
    x.buyer.get_purchase_history_orders.side_effect = lambda *_: copy.deepcopy(x.history)
    assert x.run() == 0
    x.accepted.assert_called_once()
    o = x.history[0]
    o.update(state="SUCCESS")
    if change == "changed offer":
        o["tradeofferid"] = "888"
    if change == "changed asset":
        o["asset_info"]["assetid"] = x.proof["old_assetid"] = "888"
    if change == "changed payment":
        o["buyer_pay_time"] += 1
    result = receipt.reconcile_receipts_once(x.buyer, x.scan)
    assert result["received"] == int(change == "unchanged")
    assert receipt.db_apply_receipt_reconciliation.call_count == int(change == "unchanged")
    x.buyer.verify_session.assert_called_once()
    x.accepted.assert_called_once()


def _same_print(incoming):
    """The unrecorded private copy has exactly the paid item's full fingerprint."""
    incoming.history[0]["asset_info"].update(info={"paintseed": 42}, paintwear=".1")
    incoming.item.update(paintseed=42, paintwear=".1")
    return dict(incoming.item, assetid="987654321")


@pytest.mark.parametrize("outcome", [True, None])
@pytest.mark.parametrize("prior_shape", ["full", "id only"])
def test_pre_accept_private_asset_cannot_become_a_receipt_on_a_later_pass(monkeypatch, incoming, outcome, prior_shape):
    x = incoming
    private = _same_print(x)
    prior = private if prior_shape == "full" else {"assetid": private["assetid"]}
    x.evidence.return_value = {"mappings": []}
    x.accepted.return_value = outcome
    x.scan.side_effect = lambda: (True, [private if x.accepted.called else prior], "")
    assert x.run() == 0
    assert not x.updates
    # Simulate loss of all process-local memory after the POST.
    monkeypatch.setattr(receipt, "_evidence_cache", None)
    state.invalidate_inventory_cache()
    for _ in range(2):
        result = receipt.reconcile_receipts_once(x.buyer, x.scan)
        assert result["received"] == 0
    receipt.db_apply_receipt_reconciliation.assert_not_called()
    assert x.run() == 0
    x.accepted.assert_called_once()
    x.buyer.verify_session.assert_called_once()


@pytest.mark.parametrize("fault", ["no mapping", "old mapped", "wrong owner", "duplicate", "protected", "valid"])
def test_delayed_twin_needs_unique_transfer_to_a_nonbaseline_asset(incoming, fault):
    x = incoming
    private = _same_print(x)
    x.accepted.return_value = None
    # The order does not reach SUCCESS until the next reconciliation.
    x.buyer.get_purchase_history_orders.side_effect = lambda *_: copy.deepcopy(x.history)
    x.scan.side_effect = lambda: (True, [private], "")
    assert x.run() == 0
    x.history[0]["state"] = "SUCCESS"
    x.scan.side_effect = lambda: (True, [private, x.item], "")
    if fault == "no mapping":
        x.evidence.return_value = {"mappings": []}
    elif fault == "old mapped":
        x.proof["assetid"] = private["assetid"]
    elif fault == "wrong owner":
        x.proof["steam_id"] = OTHER
    elif fault == "duplicate":
        x.evidence.return_value = {"mappings": [x.proof, x.proof]}
    elif fault == "protected":
        x.evidence.return_value["pending_protection"] = ["100"]
    result = receipt.reconcile_receipts_once(x.buyer, x.scan)
    assert result["received"] == int(fault == "valid")
    if fault == "valid":
        receipt.db_apply_receipt_reconciliation.assert_called_once_with(
            x.rows[1], assetid="200", receipt_evidence=x.proof)
    else:
        receipt.db_apply_receipt_reconciliation.assert_not_called()
    x.evidence.assert_called_once()
    x.accepted.assert_called_once()
    x.buyer.verify_session.assert_called_once()


def test_new_unique_fingerprint_after_delayed_accept_still_works(incoming):
    x = incoming
    _same_print(x)
    x.evidence.return_value = {"mappings": []}
    x.buyer.get_purchase_history_orders.side_effect = lambda *_: copy.deepcopy(x.history)
    x.scan.side_effect = lambda: (True, [dict(x.item, assetid="201", paintseed=43)], "")
    assert x.run() == 0
    x.history[0]["state"] = "SUCCESS"
    result = receipt.reconcile_receipts_once(x.buyer, lambda: (True, [x.item], ""))
    assert result["received"] == 1
    receipt.db_apply_receipt_reconciliation.assert_called_once_with(x.rows[1], assetid="200")
    x.accepted.assert_called_once()


def test_receipt_baseline_is_committed_before_post_and_preserved_after_interruption(incoming):
    from app import database
    from app.trading_models import TradeEvent
    from sqlmodel import select

    x = incoming
    private = _same_print(x)
    x.scan.side_effect = lambda: (True, [private], "")

    def interrupted(*_):
        with database.get_session() as db:
            snapshot = db.exec(select(TradeEvent).where(
                TradeEvent.dedupe_key == "steam-accept-offer:500")).one()
            assert snapshot.details != "{}"
            assert private["assetid"] not in snapshot.details
            assert "session-test" not in snapshot.details
        raise RuntimeError("simulated crash")

    x.accepted.side_effect = interrupted
    with pytest.raises(RuntimeError, match="simulated crash"):
        x.run()
    # Even a contradictory mapping may not override inventory from before the POST.
    x.proof["assetid"] = private["assetid"]
    assert receipt.reconcile_receipts_once(x.buyer, x.scan)["received"] == 0
    receipt.db_apply_receipt_reconciliation.assert_not_called()
    assert x.run() == 0
    x.accepted.assert_called_once()


@pytest.mark.parametrize("bad", [[{}], [{"assetid": "0"}], [{"assetid": "123", "steam_id": OTHER}]])
def test_incomplete_or_foreign_pre_accept_snapshot_cannot_authorize_a_post(incoming, bad):
    x = incoming
    x.scan.side_effect = lambda: (True, bad, "")
    assert x.run() == 0
    x.accepted.assert_not_called()
    x.buyer.verify_session.assert_not_called()


@pytest.mark.parametrize("kind", ["legacy", "legacy with transfer", "malformed", "foreign"])
def test_unknown_accept_baseline_is_not_an_empty_snapshot(incoming, kind):
    from app import database
    from app.trading_models import TradeEvent
    from sqlmodel import select

    x = incoming
    _same_print(x)
    x.buyer.get_purchase_history_orders.side_effect = lambda *_: copy.deepcopy(x.history)
    assert x.run() == 0
    with database.get_session() as db:
        event = db.exec(select(TradeEvent).where(TradeEvent.dedupe_key == "steam-accept-offer:500")).one()
        if kind.startswith("legacy"):
            event.details = "{}"
        elif kind == "foreign":
            event.details = json.dumps(dict(json.loads(event.details), steam_id=OTHER))
        else:
            event.details = "not-json"
        db.add(event)
        db.commit()
    if kind == "legacy":
        x.evidence.return_value = {"mappings": []}
    x.history[0]["state"] = "SUCCESS"
    result = receipt.reconcile_receipts_once(x.buyer, x.scan)
    assert result["received"] == int(kind == "legacy with transfer")
    if kind == "legacy with transfer":
        receipt.db_apply_receipt_reconciliation.assert_called_once_with(
            x.rows[1], assetid="200", receipt_evidence=x.proof)
    else:
        receipt.db_apply_receipt_reconciliation.assert_not_called()
    x.accepted.assert_called_once()


def test_parallel_receivers_reserve_the_whole_offer_once(incoming):
    from concurrent.futures import ThreadPoolExecutor
    x = incoming
    x.accepted.return_value = None
    x.buyer.get_purchase_history_orders.side_effect = lambda *_: copy.deepcopy(x.history)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(lambda _: x.run(), range(2))) == [0, 0]
    x.accepted.assert_called_once()
    x.buyer.verify_session.assert_called_once()
    assert not x.updates


@pytest.mark.parametrize("fault", ["fingerprint changed", "evidence ambiguous", "evidence identity"])
def test_later_order_or_steam_conflict_blocks_even_a_new_unique_print(incoming, fault):
    x = incoming
    _same_print(x)
    x.buyer.get_purchase_history_orders.side_effect = lambda *_: copy.deepcopy(x.history)
    assert x.run() == 0
    x.history[0]["state"] = "SUCCESS"
    if fault == "fingerprint changed":
        x.history[0]["asset_info"]["info"]["paintseed"] = x.item["paintseed"] = 43
    else:
        x.evidence.return_value = {"mappings": [], "error": fault}
    assert receipt.reconcile_receipts_once(x.buyer, x.scan)["received"] == 0
    receipt.db_apply_receipt_reconciliation.assert_not_called()
    x.accepted.assert_called_once()


def test_post_accept_binding_change_stops_before_applying(incoming):
    x = incoming

    def switch(*_):
        x.buyer.verified_steam_id = OTHER
        return True

    x.accepted.side_effect = switch
    assert x.run() == 0
    assert not x.updates
    x.accepted.assert_called_once()
    x.buyer.verify_session.assert_called_once()


def test_steam_offer_check_does_not_log_the_query_credential(caplog, incoming):
    import logging
    x = incoming

    def request(url, *, params, **kwargs):
        logging.getLogger("httpx").info("HTTP Request: GET %s?access_token=%s", url, params["access_token"])
        raise TimeoutError("failed to check offer")

    x.steam_get.side_effect = request
    with caplog.at_level(logging.INFO, logger="httpx"):
        assert x.run() == 0
    x.steam_get.assert_called_once()
    assert "access_token=" not in caplog.text
    x.buyer.verify_session.assert_not_called()
    x.accepted.assert_not_called()


def test_partial_bundle_cannot_ignore_another_bill_naming_the_offer(incoming):
    x = incoming
    x.rows[0]["account_id"] = STEAM_ID
    x.history.append(dict(x.history[0], id="foreign", asset_info=dict(x.history[0]["asset_info"], assetid="101")))
    assert x.run() == 0
    x.accepted.assert_not_called()
    x.buyer.verify_session.assert_not_called()


def test_expired_steam_session_blocks_fulfillment(monkeypatch):
    monkeypatch.setattr(workers, "get_status", lambda: {"status": "idle", "steam_auth_expired": True})
    assert not workers._buff_background_request_is_safe()
