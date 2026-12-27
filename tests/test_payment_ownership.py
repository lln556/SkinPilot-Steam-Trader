"""One BUFF bill, one verified buyer: only synthetic sessions and a disposable ledger."""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from app import accounts, config_loader, database, pipeline, pipeline_steps as steps, state
from app.services import buff_checkout_guard as guard, buff_reconciliation as recovery, buy_run

from app.services.buff_client import BuffClient
from buff import BuffRateLimited, BuffRequestBlocked
from buff.request_policy import BuffRequestPolicy, DEFAULT_MIN_REQUEST_INTERVAL
from buff.buyer import API_ASK_SELLER_SEND, API_BUY, API_HISTORY, BuffBuyer
from test_buff_purchase_flow_safety import _config, _item
from test_unattended_run import ledger
from test_buff_request_policy import (
    FakeResponse, FakeSession, STEAM_ID, buy_preview_response, no_wait_policy, user_info_response,
)

OTHER = "76561198000000002"
COOKIES = "session=fixture; csrf_token=fixture"
PAID = dict(id="bill", goods_id=123, price="10.00", buyer_steamid=STEAM_ID,
            state="SUCCESS", created_at=100, buyer_pay_time=101)
CLOSED = dict(PAID, state="CLOSED", buyer_pay_time=0)
REFUND = dict(PAID, state="FAIL", state_text="购买失败-已退款")


def history(*rows, pages=1):
    return FakeResponse({"code": "OK", "data": {
        "items": list(rows), "total_page": pages,
        "goods_infos": {"123": {"market_hash_name": "Challengers"}},
    }})


def parse(*pages, bound=STEAM_ID):
    session = FakeSession(*pages)
    buyer = BuffBuyer(COOKIES, steam_id=bound, session=session, request_policy=no_wait_policy())
    result = buyer.get_order_payment("csgo", "bill", 123, "10.00")
    assert all(call[:2] == ("GET", API_HISTORY) for call in session.calls)
    return result


@pytest.mark.parametrize("row", [PAID, CLOSED, REFUND], ids=["paid", "closed", "refund"])
@pytest.mark.parametrize("owner", [
    None, "", " ", OTHER, True, int(STEAM_ID), float(STEAM_ID), [STEAM_ID],
    {"steamid": STEAM_ID}, " " + STEAM_ID,
])
def test_wrong_or_malformed_history_owner_is_not_payment_or_closure(row, owner):
    proof = parse(history(dict(row, buyer_steamid=owner)))
    assert not any(proof.get(key) for key in ("paid", "closed", "refunded"))


def test_history_requires_both_owner_and_verified_binding():
    unowned = dict(PAID)
    del unowned["buyer_steamid"]
    assert not parse(history(unowned))["paid"]
    assert not parse(history(PAID), bound="")["paid"]
    assert not parse(history(PAID), bound=OTHER)["paid"]


@pytest.mark.parametrize("fields", [
    {"game": "dota2"}, {"appid": 570}, {"app_id": "570"}, {"platform": "C5"},
    {"goods_id": 123.9}, {"sell_order_id": True}, {"sell_order_id": ["sell"]},
])
def test_conflicting_or_malformed_history_identity_is_unknown(fields):
    assert not parse(history(dict(PAID, **fields)))["paid"]


@pytest.mark.parametrize("row", [PAID, CLOSED, REFUND, dict(REFUND, state="REFUNDED")])
@pytest.mark.parametrize("changes", [
    {"bill_order_id": "other"}, {"order_id": "other"}, {"buff_order_id": "other"},
    {"quantity": 2}, {"quantity": True}, {"asset_info": []}, {"asset_info": None},
    {"asset_info": {"appid": 570}}, {"asset_info": {"app_id": "570"}},
    {"asset_info": {"buyer_steamid": OTHER}}, {"asset_info": {"order_id": "other"}},
    {"asset_info": {"quantity": 2}}, {"asset_info": {"contextid": "16"}},
    {"asset_info": {"amount": 2}}, {"asset_info": {"platform": "OTHER"}},
])
def test_payment_and_closure_reject_conflicting_order_or_asset(row, changes):
    proof = parse(history(dict(row, **changes)))
    assert not any(proof.get(key) for key in ("paid", "closed", "refunded"))


@pytest.mark.parametrize("changes", [
    {"buyer_pay_time": None}, {"buyer_pay_time": 0}, {"created_at": 102},
    {"buyer_pay_time": "NaN"}, {"buyer_pay_time": 10**15},
])
@pytest.mark.parametrize("status", ["FAIL", "REFUNDED"])
def test_refund_needs_evidence_of_the_original_payment(changes, status):
    proof = parse(history(dict(REFUND, state=status, **changes)))
    assert not proof["paid"] and not proof.get("closed") and not proof.get("refunded")


def test_consistent_aliases_and_optional_asset_fields_are_accepted():
    from buff.order_identity import matches_cs2_order
    identity = dict(order_id="bill", bill_order_id="bill", buff_order_id="bill",
                    platform="BUFF", quantity="1", app_id=730, appid="730", game="csgo")
    fields = dict(identity, asset_info=dict(identity, buyer_steamid=STEAM_ID, contextid="2", amount=1))
    assert matches_cs2_order(fields, "bill", STEAM_ID)
    assert not parse(history(dict(fields, id="bill", state="SUCCESS", created_at=100, buyer_pay_time=101,
                                  goods_id=123, price=10)))["paid"]  # The top-level buyer is mandatory.
    assert parse(history(dict(PAID, **fields)))["paid"]
    assert parse(history(dict(REFUND, **fields)))["refunded"]


def test_history_proof_preserves_owner_and_optional_sell_identity():
    proof = parse(history(dict(PAID, sell_order_id="sell", game="csgo", appid=730)))
    assert proof["paid"] and proof["buyer_steamid"] == STEAM_ID
    assert proof["sell_order_id"] == "sell"
    assert proof["market_hash_name"] == "Challengers"
    assert parse(history(CLOSED))["closed"]
    assert parse(history(REFUND))["refunded"]


def test_duplicate_on_another_history_page_is_not_a_unique_bill():
    proof = parse(history(PAID, pages=2), history(dict(PAID, buyer_steamid=OTHER), pages=2))
    assert not proof["paid"]


@pytest.mark.parametrize("row,expected_pages", [
    (dict(PAID, state="PAYING", buyer_pay_time=0), ["1"]),
    (dict(PAID, buyer_steamid=OTHER), ["1"]),
    (PAID, ["1", "2", "3"]), (REFUND, ["1", "2", "3"]),
])
def test_history_waits_only_for_necessary_pages_and_uses_normal_pacing(row, expected_pages):
    elapsed = []
    policy = BuffRequestPolicy(clock=lambda: sum(elapsed), sleeper=elapsed.append, persist=False)
    other = history(dict(PAID, id="other"), pages=100)
    session = FakeSession(history(row, pages=100), other, other)
    buyer = BuffBuyer(COOKIES, steam_id=STEAM_ID, session=session, request_policy=policy)
    result = buyer.get_order_payment("csgo", "bill", 123, "10.00")
    assert [args["params"]["page_num"] for _, _, args in session.calls] == expected_pages
    assert elapsed == [DEFAULT_MIN_REQUEST_INTERVAL] * (len(expected_pages) - 1)
    assert result["paid"] is (row == PAID)
    assert bool(result.get("closed")) is (row == REFUND)


def test_limited_history_page_never_uses_partial_proof_or_retries(purchase):
    intent = purchase.pending()
    purchase.session.responses.extend([history(PAID, pages=3), FakeResponse(None, status_code=429)])
    with pytest.raises(BuffRateLimited):
        recovery.reconcile_single_payment(intent)
    assert not recovery.reconcile_single_payment(intent)["ok"]
    assert len(purchase.session.calls) == 3 and not purchase.posts()
    assert not database.db_get_purchases() and guard.get_unresolved_checkout()


@pytest.mark.parametrize("change", ["generation", "cookies", "failed_verification"])
def test_old_binding_cannot_follow_replaced_credentials_or_failed_verification(monkeypatch, change):
    credentials = {"cookies": COOKIES, "generation": 1}
    session = FakeSession(user_info_response(), BuffRateLimited(120))
    monkeypatch.setattr(BuffClient, "_new_buyer", lambda self, cookies, ua: BuffBuyer(
        cookies, steam_id=self._steam_id, session=session, request_policy=no_wait_policy()))
    client = BuffClient(COOKIES, credential_generation=1, credentials_provider=lambda: credentials)
    assert client.verify_session() and client.verified_steam_id == STEAM_ID
    if change == "failed_verification":
        with pytest.raises(BuffRateLimited):
            client.verify_session()
    else:
        credentials[change] = 2 if change == "generation" else "session=replaced"
    assert not client.verified_steam_id


@pytest.fixture
def purchase(ledger, monkeypatch):
    selected = {"id": "selected", "steam_id": STEAM_ID}
    steam = {"steam_id": STEAM_ID}
    monkeypatch.setattr(accounts, "get_current_account", lambda: selected)
    monkeypatch.setattr(config_loader, "get_steam_credentials", lambda: steam)
    monkeypatch.setattr(pipeline, "is_pipeline_running", lambda: False)
    monkeypatch.setattr(pipeline, "is_shutdown_pending", lambda: False)
    monkeypatch.setattr(steps, "jittered_sleep", lambda *_: None)
    monkeypatch.setattr(recovery, "get_buff_credentials", lambda: {})
    monkeypatch.setattr(recovery, "get_state", state.State)
    monkeypatch.setattr(recovery, "load_app_config_validated", _config)
    monkeypatch.setattr(recovery, "log", lambda *a, **kw: None)
    session = FakeSession(user_info_response())
    buyer = BuffBuyer(COOKIES, session=session, request_policy=no_wait_policy())
    monkeypatch.setattr(BuffClient, "_new_buyer", lambda *_: buyer)
    client = BuffClient(COOKIES)
    monkeypatch.setattr(recovery, "create_buff_client_from_config", lambda *_: client)
    cfg = _config()
    run = cfg["_buy_run"] = buy_run.open_run(STEAM_ID, 20, "", False)
    sell = {"id": "sell", "price": "10.00", "user_id": "seller"}
    item = dict(_item([sell]), app_id=730, game="csgo", execution_platform="BUFF",
                execution_link="https://buff.163.com/goods/123", name="Challengers",
                steam_market_name="Challengers")

    def pending(**changes):
        fields = dict(run_id=run["run_id"], account_id=STEAM_ID, item_name="Challengers",
                      price=10, sell_order_id="sell")
        guard.begin_checkout("single", 123, **dict(fields, **changes))
        return guard.update_checkout(order_id="bill", stage="order_created_pending")["intent_id"]

    def check(path, row=PAID, *, append=database.db_append_purchase):
        if path == "immediate":
            # The single checkout now records its request channel, unlike pending() legacy fixtures.
            row = {"pay_method": 49, "sell_order_id": "sell", **row}
            session.responses.extend([buy_preview_response(),
                                      FakeResponse({"code": "OK", "data": {"items": [sell]}}),
                                      FakeResponse({"code": "OK", "data": {"id": "bill"}})])
        session.responses.extend([history(row), FakeResponse({"code": "OK", "data": {"bill": "OK"}})])
        if path == "delayed":
            return recovery.reconcile_single_payment(pending())
        return steps.lock_and_confirm_payment(
            client, item, cfg, 20, 0, lambda: any(url == API_HISTORY for _, url, _ in session.calls),
            append,
        )

    return SimpleNamespace(check=check, pending=pending, selected=selected, steam=steam, client=client,
                           session=session, posts=lambda: [url for m, url, _ in session.calls if m == "POST"])


@pytest.mark.parametrize("path", ["immediate", "delayed"])
@pytest.mark.parametrize("row", [PAID, CLOSED, REFUND], ids=["paid", "closed", "refund"])
def test_bound_original_bill_has_one_outcome(purchase, path, row):
    result = purchase.check(path, dict(row, sell_order_id="sell"))
    if path == "delayed":
        assert result["ok"]
    assert guard.get_unresolved_checkout() is None
    assert buy_run.current_run()["spent_minor"] == (1000 if row is PAID else 0)
    assert purchase.posts() == ([API_BUY] if path == "immediate" else []) + (
        [API_ASK_SELLER_SEND] if row is PAID else [])


@pytest.mark.parametrize("path", ["immediate", "delayed"])
@pytest.mark.parametrize("row", [PAID, CLOSED, REFUND], ids=["paid", "closed", "refund"])
@pytest.mark.parametrize("conflict", [
    "buyer", "sell_order", "selected", "steam", "buff_session", "changed_gate", "changed_stage", "wrong_bill",
    "alias", "quantity", "asset_app",
])
def test_checkout_stays_frozen_on_conflicting_payment(purchase, monkeypatch, path, row, conflict):
    lookup = purchase.client.get_order_payment

    def switch_during_read(*args, **kwargs):
        proof = lookup(*args, **kwargs)
        if conflict == "selected":
            purchase.selected["steam_id"] = OTHER
        if conflict == "steam":
            purchase.steam["steam_id"] = OTHER
        if conflict == "buff_session":
            purchase.client._credentials_provider = lambda: {"cookies": "session=other"}
        if conflict == "changed_gate":
            guard.update_checkout(order_id="")
        if conflict == "changed_stage":
            guard.update_checkout(stage="write_result_unknown")
        if conflict == "wrong_bill":
            proof["order_id"] = "another"
        return proof

    monkeypatch.setattr(purchase.client, "get_order_payment", switch_during_read)
    changes = {"buyer": {"buyer_steamid": OTHER}, "sell_order": {"sell_order_id": "another"},
               "alias": {"bill_order_id": "other"}, "quantity": {"quantity": 2},
               "asset_app": {"asset_info": {"appid": 570}}}
    try:
        result = purchase.check(path, dict(row, **changes.get(conflict, {})))
    except (steps.PurchaseOrderCreatedPending, ValueError):
        pass
    else:
        assert path == "delayed" and not result["ok"]
    assert guard.get_unresolved_checkout()
    assert buy_run.current_run()["spent_minor"] == 0 and not database.db_get_purchases()
    assert purchase.posts() == ([API_BUY] if path == "immediate" else [])


@pytest.mark.parametrize("returned", ["another", "", "0", True, ["bill"]])
def test_create_result_cannot_replace_the_original_bill(purchase, monkeypatch, returned):
    create = purchase.client.create_order

    def conflict(*args, **kwargs):
        return dict(create(*args, **kwargs), order_id=returned)

    monkeypatch.setattr(purchase.client, "create_order", conflict)
    with pytest.raises(steps.PurchaseWriteResultUnknown):
        purchase.check("immediate")
    gate = guard.get_unresolved_checkout()
    assert gate["order_id"] == "bill" and gate["stage"] == "write_result_unknown"
    assert purchase.posts() == [API_BUY]
    assert not any(url == API_HISTORY for _, url, _ in purchase.session.calls)
    assert not recovery.reconcile_single_payment(gate["intent_id"])["ok"]


def test_order_callback_cannot_replace_an_unknown_original_write(purchase, monkeypatch):
    create = purchase.client.create_order

    def changed(*args, on_created, **kwargs):
        def replaced(oid):
            guard.update_checkout(stage="write_result_unknown", order_id="original")
            on_created(oid)
        return create(*args, on_created=replaced, **kwargs)

    monkeypatch.setattr(purchase.client, "create_order", changed)
    with pytest.raises(steps.PurchaseWriteResultUnknown):
        purchase.check("immediate")
    gate = guard.get_unresolved_checkout()
    assert gate["order_id"] == "original" and not recovery.can_auto_check(gate)
    assert purchase.posts() == [API_BUY] and not database.db_get_purchases()


@pytest.mark.parametrize("oid", [True, 0, ["bill"], " "])
def test_legacy_pending_result_does_not_stringify_an_invalid_bill(purchase, monkeypatch, oid):
    monkeypatch.setattr(purchase.client, "create_order",
                        lambda *_a, **_k: {"code": "created_pending", "order_id": oid})
    with pytest.raises(steps.PurchaseWriteResultUnknown):
        purchase.check("immediate")
    gate = guard.get_unresolved_checkout()
    assert gate["stage"] == "write_result_unknown" and not recovery.can_auto_check(gate)


@pytest.mark.parametrize("fields", [
    {"intent_id": None}, {"account_id": None}, {"account_id": " "}, {"account_id": int(STEAM_ID)},
    {"sell_order_id": None}, {"sell_order_id": "0"}, {"order_id": True}, {"goods_id": 0},
    {"run_id": " "}, {"price": None}, {"price": "10.001"}, {"game": "dota2"},
    {"stage": "manual_offer_required"}, {"stage": []}, {"quantity": True}, {"app_id": 730.0},
    {"bill_order_id": "other"}, {"appid": 570}, {"batch_id": "batch"}, {"unresolved": False},
    {"next_check_at": float("nan")}, {"next_check_at": []},
])
def test_auto_check_requires_a_complete_single_payment_gate(fields):
    gate = dict(kind="single", quantity=1, stage="order_created_pending", platform="BUFF",
                app_id=730, goods_id=123, account_id=STEAM_ID, intent_id="intent",
                run_id="run", price=10, order_id="bill", sell_order_id="sell")
    assert recovery.can_auto_check(gate)
    assert not recovery.can_auto_check(dict(gate, **fields))


def test_conflicting_buyer_is_not_polled_until_a_different_answer_arrives(purchase):
    purchase.pending()
    checkout = guard.get_unresolved_checkout()
    assert purchase.client.verify_session()
    purchase.session.responses.extend([history(dict(PAID, buyer_steamid=OTHER)), history(PAID)])
    proof = steps._poll_single_order_payment(purchase.client, "csgo", checkout, lambda: False)
    assert not proof and len(purchase.session.calls) == 2


@pytest.mark.parametrize("fields", [{"run_id": ""}, {"account_id": ""}, {"sell_order_id": ""}])
def test_incomplete_gate_cannot_be_recovered_even_manually(purchase, fields):
    intent = purchase.pending(**fields)
    purchase.session.responses.append(history(REFUND))
    assert not recovery.reconcile_single_payment(intent)["ok"]
    assert guard.get_unresolved_checkout() and not purchase.session.calls


def test_invalid_cooldown_is_not_permission_for_a_payment_probe(purchase):
    intent = purchase.pending()
    guard.update_checkout(next_check_at="nan")
    assert not recovery.reconcile_single_payment(intent)["ok"]
    assert not purchase.session.calls and guard.get_unresolved_checkout()


def test_switch_after_commit_stops_before_reminder(purchase):
    def append(record):
        database.db_append_purchase(record)
        purchase.selected["steam_id"] = OTHER

    with pytest.raises(steps.PurchaseOrderCreatedPending) as halted:
        purchase.check("immediate", append=append)
    assert halted.value.committed_amount == 10
    assert purchase.posts() == [API_BUY]
    assert buy_run.current_run()["spent_minor"] == 1000
    assert guard.get_unresolved_checkout()["stage"] == "purchase_recorded"


def test_recovery_rate_limit_is_not_retried(purchase):
    intent = purchase.pending()
    purchase.session.responses.append(BuffRateLimited(120))
    with pytest.raises(BuffRateLimited):
        recovery.reconcile_single_payment(intent)
    assert not recovery.reconcile_single_payment(intent)["ok"]
    assert len(purchase.session.calls) == 2 and not purchase.posts()
    assert guard.get_unresolved_checkout()["order_id"] == "bill"


@pytest.mark.parametrize("patch", [
    {"buyer_steamid": None}, {"buyer_steamid": OTHER}, {"price": "10.001"},
    {"goods_id": 124}, {"order_id": ""}, {"game": "dota2"}, {"platform": "OTHER"},
    {"sell_order_id": "other"}, {"closed": True}, {"bill_order_id": "other"},
    {"quantity": 2}, {"asset_info": {"appid": 570}}, {"id": "other"},
])
def test_terminal_flag_by_itself_is_not_payment_evidence(purchase, monkeypatch, patch):
    proof = dict(paid=True, order_id="bill", buyer_steamid=STEAM_ID, price="10.00", goods_id=123)
    monkeypatch.setattr(purchase.client, "get_order_payment", lambda *_: dict(proof, **patch))
    assert not purchase.check("delayed")["ok"]
    assert guard.get_unresolved_checkout() and not purchase.posts()
    assert not database.db_get_purchases()


def test_switch_between_reminder_and_fallback_never_sends_buyer_offer(purchase, monkeypatch):
    offers = []

    def reject(*_):
        purchase.selected["steam_id"] = OTHER
        return False

    monkeypatch.setattr(purchase.client, "ask_seller_to_send", reject)
    monkeypatch.setattr(purchase.client, "get_last_offer_error", lambda *_: "等待你发起报价")
    monkeypatch.setattr(steps, "try_send_buyer_offer", lambda *_: offers.append(True) or True)
    with pytest.raises(steps.PurchaseOrderCreatedPending) as halted:
        purchase.check("immediate")
    assert halted.value.committed_amount == 10
    assert guard.get_unresolved_checkout() and not offers
    assert buy_run.current_run()["count"] == 1


def test_rate_limited_immediate_history_retains_original_order_and_cooldown(purchase, monkeypatch):
    def rate_limited(*_):
        raise BuffRateLimited(120)

    monkeypatch.setattr(purchase.client, "get_order_payment", rate_limited)
    with pytest.raises(BuffRateLimited):
        purchase.check("immediate")
    gate = guard.get_unresolved_checkout()
    assert gate["order_id"] == "bill" and purchase.posts() == [API_BUY]
    before = list(purchase.session.calls)
    assert not recovery.reconcile_single_payment(gate["intent_id"])["ok"]
    assert before == purchase.session.calls


def test_switched_selection_after_preview_stops_the_create_post(purchase, monkeypatch):
    refresh = purchase.client.get_sell_orders

    def switch(*args):
        result = refresh(*args)
        purchase.selected["steam_id"] = OTHER
        return result

    monkeypatch.setattr(purchase.client, "get_sell_orders", switch)
    purchase.check("immediate")
    assert not purchase.posts() and not guard.get_unresolved_checkout()


def test_session_rotation_preserves_binding_but_replacement_requires_reverification(monkeypatch):
    credentials = {"cookies": COOKIES, "generation": 1}
    info = user_info_response()
    info.cookies.set("session", "rotated")
    session = FakeSession(info, history(PAID), user_info_response(steam_id=OTHER),
                          history(dict(PAID, buyer_steamid=OTHER)))

    def persist(cookies, ua):
        credentials.update(cookies=cookies, user_agent=ua, generation=credentials["generation"] + 1)

    monkeypatch.setattr(BuffClient, "_new_buyer", lambda self, cookies, ua: BuffBuyer(
        cookies, steam_id=self._steam_id, session=session, user_agent=ua, request_policy=no_wait_policy()))
    client = BuffClient(COOKIES, credential_generation=1, credentials_provider=lambda: credentials,
                        credentials_update_callback=persist)
    assert client.verify_session() and "session=rotated" in credentials["cookies"]
    assert client.get_order_payment("csgo", "bill", 123, "10")["buyer_steamid"] == STEAM_ID
    credentials["cookies"] = "session=changed"
    assert not client.get_order_payment("csgo", "bill", 123, "10")["paid"]
    assert client.verify_session() and client.verified_steam_id == OTHER
    assert client.get_order_payment("csgo", "bill", 123, "10")["buyer_steamid"] == OTHER


@pytest.mark.parametrize("action", ["remind", "offer", "wrong_steam"])
def test_binding_is_rechecked_inside_the_final_write_slot(purchase, monkeypatch, action):
    client = purchase.client
    assert client.verify_session()
    if action != "wrong_steam":
        client._credentials_provider = lambda: {"cookies": "session=other"}
    for method in ("ask_seller_to_send", "send_buyer_offer"):
        monkeypatch.setattr(client._buyer, method, lambda *_: pytest.fail("unbound write"))
    with pytest.raises(ValueError):
        if action == "remind":
            client.ask_seller_to_send("bill")
        else:
            client.send_buyer_offer("csgo", "bill", 123, "10", "fixture",
                                    OTHER if action == "wrong_steam" else STEAM_ID, "Challengers")


@pytest.mark.parametrize("fields", [{"stage": "write_result_unknown"}, {"sell_order_id": "changed"}])
def test_commit_does_not_overwrite_a_changed_original_checkout(purchase, fields):
    def append(record):
        database.db_append_purchase(record)
        guard.update_checkout(**fields)

    with pytest.raises(steps.PurchaseOrderCreatedPending) as halted:
        purchase.check("immediate", append=append)
    assert halted.value.committed_amount == 10 and purchase.posts() == [API_BUY]
    assert guard.get_unresolved_checkout().items() >= fields.items()


@pytest.mark.parametrize("path", ["immediate", "delayed"])
@pytest.mark.parametrize("row", [CLOSED, REFUND])
def test_conflicting_local_bill_prevents_closure(purchase, path, row):
    database.db_append_purchase(dict(name="Challengers", goods_id=123, price=10, at=1,
                                     buff_sell_order_id="another", buff_order_id="bill",
                                     platform="BUFF", app_id=730, account_id=OTHER))
    if path == "delayed":
        assert not purchase.check(path, row)["ok"]
    else:
        with pytest.raises(steps.PurchaseOrderCreatedPending):
            purchase.check(path, row)
    assert guard.get_unresolved_checkout()["order_id"] == "bill"
    assert buy_run.current_run()["count"] == 0


def test_two_recovery_attempts_record_and_remind_once(purchase):
    intent = purchase.pending()
    purchase.session.responses.extend([history(PAID), FakeResponse({"code": "OK", "data": {"bill": "OK"}})])
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(recovery.reconcile_single_payment, [intent, intent]))
    assert sum(result["ok"] for result in results) == 1
    assert purchase.posts() == [API_ASK_SELLER_SEND]
    assert buy_run.current_run()["count"] == len(database.db_get_purchases()) == 1


def test_confirmed_refund_of_a_recorded_bill_does_not_recredit_budget(purchase):
    intent = purchase.pending()
    gate = guard.update_checkout(stage="purchase_recorded")
    database.db_append_purchase(dict(name="Challengers", goods_id=123, price=10, at=1,
                                     buff_sell_order_id="sell", buff_order_id="bill",
                                     platform="BUFF", app_id=730, account_id=STEAM_ID,
                                     run_id=gate["run_id"]))
    purchase.session.responses.append(history(REFUND))
    assert recovery.reconcile_single_payment(intent)["closed"]
    assert not guard.get_unresolved_checkout() and not purchase.posts()
    assert buy_run.current_run()["spent_minor"] == 1000


def test_missing_run_alone_blocks_post_even_on_successful_preflight(purchase):
    purchase.session.responses.extend([
        buy_preview_response(),
        FakeResponse({"code": "OK", "data": {"items": [{"id": "sell", "price": "10.00", "user_id": "seller"}]}}),
        FakeResponse({"code": "OK", "data": {"id": "bill"}}),
    ])
    item = _item([{"id": "sell", "price": "10.00", "user_id": "seller"}])
    with pytest.raises(BuffRequestBlocked, match="已授权的买入轮次"):
        steps.lock_and_confirm_payment(purchase.client, item, _config(), 20, 0, lambda: False,
                                       database.db_append_purchase)
    assert not purchase.posts()
    assert guard.get_unresolved_checkout() is None


@pytest.mark.parametrize("pages", [0, -1, True, 1.5, "00"])
def test_invalid_payment_pagination_does_not_authorize_terminal_proof(pages):
    assert not parse(history(PAID, pages=pages))["paid"]
    assert not parse(history(REFUND, pages=pages)).get("closed")


def test_page_count_changes_do_not_truncate_a_payment_cross_check():
    assert not parse(history(PAID, pages=3), history(dict(PAID, id="other"), pages=2))["paid"]
