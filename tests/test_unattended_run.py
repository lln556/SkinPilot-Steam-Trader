"""Authorization, budget recovery and read-only status on an isolated ledger."""
import pytest
from sqlalchemy.exc import IntegrityError
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app import database, pipeline
from app.routes import pipeline as routes
from app.services import buff_checkout_guard as guard


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.delenv("AETHERSWAP_DATABASE_URL", raising=False)
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "runs.db")
    monkeypatch.setattr(database, "_engine", None)
    monkeypatch.setattr(guard, "_GUARD_PATH", tmp_path / "gate.json")
    database.init_db()
    yield
    database.get_engine().dispose()


def test_old_client_cannot_acknowledge_an_unresolved_order_and_start(ledger, monkeypatch):
    app = FastAPI()
    app.include_router(routes.router)
    pending = guard.begin_checkout("single", 21, price=49)
    monkeypatch.setattr(pipeline, "_run_pipeline", lambda config: pytest.fail("must not start"))
    response = TestClient(app).post("/api/pipeline/start", json={
        "config": {}, "acknowledge_buff_reconciliation": True,
        "buff_reconciliation_intent_id": pending["intent_id"],
    })
    assert response.status_code == 422 or not response.json()["ok"]
    assert guard.get_unresolved_checkout()["intent_id"] == pending["intent_id"]


def test_budget_survives_restart_and_duplicate_proof(ledger, monkeypatch):
    from app.services.buy_run import open_run, current_run
    run = open_run("A", 500, "", False)
    record = dict(name="Test", goods_id=1, price=126, at=1, buff_order_id="one",
                  run_id=run["run_id"], account_id="A", platform="BUFF", app_id=730)
    database.db_append_purchase(record)
    with pytest.raises(IntegrityError):
        database.db_append_purchase(record)
    database.get_engine().dispose()
    database.init_db()
    assert current_run()["spent_minor"] == 12600
    assert current_run()["count"] == 1
    with pytest.raises(ValueError):
        open_run("B", 500, run["run_id"], False)
    with pytest.raises(ValueError):
        open_run("A", 500, "", True)
    with pytest.raises(ValueError):
        open_run("A", 0, run["run_id"], False)
    resumed = open_run("A", 800, run["run_id"], False)
    assert resumed["budget_minor"] == 50000
    assert resumed["spent_minor"] == 12600
    database.db_append_purchase(dict(record, price=49, buff_order_id="two"))
    assert current_run()["spent_minor"] == 17500
    assert current_run()["remaining_minor"] == 32500
    with pytest.raises(ValueError):
        open_run("A", 100, run["run_id"], True)
    from app import accounts, config_loader
    monkeypatch.setattr(accounts, "get_current_account", lambda: {"steam_id": "A"})
    monkeypatch.setattr(config_loader, "get_steam_credentials", lambda: {"steam_id": "A"})
    monkeypatch.setattr(config_loader, "config_revision", lambda: "updated")
    new = open_run("A", 100, run["run_id"], True, revision="updated",
                   confirmed_budget_minor=10000, expected_history_revision=current_run()["history_revision"])
    assert new["spent_minor"] == 0 and new["run_id"] != run["run_id"]


def test_new_receipt_refreshes_cached_run_and_locks_before_accumulating(ledger):
    """A prior receipt committed before this transaction took the budget lock."""
    from sqlalchemy import event, text
    from sqlalchemy.dialects.postgresql import dialect
    from app.services.buy_run import open_run, record_charge, current_run

    run = open_run("A", 100, "", False)
    with database.get_session() as session:
        cached = session.get(database.BuyRun, 1)
        # Simulate stale identity-map contents without a second SQLite writer.
        session.execute(text("UPDATE buyrun SET spent_minor=4037, count=1 WHERE id=1"))
        assert cached.spent_minor == 0
        queries = []

        @event.listens_for(session, "do_orm_execute")
        def observe_lock(query):
            if query.is_select:
                queries.append(str(query.statement.compile(dialect=dialect())))

        record_charge(session, database.Purchase(
            account_id="A", platform="BUFF", app_id=730, run_id=run["run_id"],
            buff_order_id="second", price=59.63,
        ))
        session.commit()
    saved = current_run()
    assert (saved["count"], saved["spent_minor"], saved["remaining_minor"]) == (2, 10000, 0)
    assert any("FROM buyrun" in sql and "FOR UPDATE" in sql for sql in queries)


def test_unresolved_gate_cannot_be_bypassed_by_starting_a_new_round(ledger):
    from app.services.buy_run import open_run
    run = open_run("A", 500, "", False)
    guard.begin_checkout("single", 21, price=49)
    with pytest.raises(ValueError):
        open_run("A", 500, run["run_id"], True)


def test_stop_while_opening_budget_is_not_erased(ledger, monkeypatch):
    from app import config_loader, state
    from app.services import buy_run
    instance = state.State()
    monkeypatch.setattr(pipeline, "get_state", lambda: instance)
    monkeypatch.setattr(pipeline, "get_pipeline_start_blocker", lambda: {})
    monkeypatch.setattr(pipeline, "get_buff_credentials", lambda: {"cookies": "fixture"})
    monkeypatch.setattr(config_loader, "get_steam_credentials", lambda: {"steam_id": "A"})
    def stop_during_open(**kwargs):
        instance.request_stop()
        return {"run_id": "stopped"}
    monkeypatch.setattr(buy_run, "open_run", stop_during_open)
    launched = []
    monkeypatch.setattr(pipeline, "_run_pipeline", lambda config: launched.append(True))
    assert not pipeline.start_pipeline({}, authorization=dict(account_id="A", budget=100, expected_run_id="", new_round=False))
    assert instance.is_stop_requested() and not launched


def test_unaffordable_item_does_not_consume_remaining_budget(monkeypatch):
    from test_buff_purchase_flow_safety import _FakeContext, _FakeState
    from app.pipeline_steps import TARGET_REACHED
    choices = [{"name": "A", "goods_id": 1, "price": 11}, {"name": "B", "goods_id": 2, "price": 4}]
    def pick(items, *args, exclude_goods_ids, **kwargs):
        return next((i for i in items if i["goods_id"] not in exclude_goods_ids), None), set()
    monkeypatch.setattr(pipeline, "pick_stable_item", pick)
    def checkout(buyer, chosen, *args, **kwargs):
        choices.remove(chosen)
        return TARGET_REACHED if chosen["price"] == 11 else 4
    monkeypatch.setattr(pipeline, "lock_and_confirm_payment", checkout)
    monkeypatch.setattr(pipeline, "jittered_sleep", lambda *_: None)
    result = pipeline._process_deals_for_target(
        _FakeContext(_FakeState()), choices, {}, 100, 90, 0,
        None, None, None, set(), set(), set())
    assert result == (94, 1, False)


@pytest.mark.parametrize("case", ["paid", "wrong_owner", "cooldown", "offer_started", "charge_conflict", "identity_conflict"])
def test_restart_only_recovers_verified_charge(ledger, monkeypatch, case):
    from app import state, config_loader
    from app.services import buff_reconciliation as recovery, buy_run
    owner = "76561198000000001"
    run = buy_run.open_run(owner, 100, "", False)
    guard.begin_checkout("single", 21, "sell", price=49, run_id=run["run_id"], account_id=owner, item_name="Item")
    guard.update_checkout(order_id="orig", stage="payment_verified" if case == "charge_conflict" else "order_created_pending",
                          next_check_at=9999999999 if case == "cooldown" else 0)
    database.get_engine().dispose()
    database.init_db()
    calls = []
    class Client:
        verified_steam_id = "another" if case == "wrong_owner" else owner
        def verify_session(self, game):
            calls.append("verify")
            return True
        def get_order_payment(self, game, order, goods, price):
            assert order == "orig" and goods == 21 and float(price) == 49
            calls.append("lookup")
            identity = dict(game=game, buyer_steamid=owner, order_id=order, goods_id=goods, price=price)
            if case == "charge_conflict":
                return {**identity, "closed": True, "paid": False, "state": "CLOSED"}
            return {**identity, "paid": True, "offer_started": case == "offer_started",
                    "market_hash_name": "Other" if case == "identity_conflict" else "Item"}
        def ask_seller_to_send(self, *args):
            calls.append("ship")
            return True
        def close(self):
            pass
    monkeypatch.setattr(pipeline, "is_pipeline_running", lambda: False)
    monkeypatch.setattr(pipeline, "is_shutdown_pending", lambda: False)
    monkeypatch.setattr(state, "get_status", lambda: {})
    monkeypatch.setattr(recovery, "get_state", lambda: state.State())
    monkeypatch.setattr("app.accounts.get_current_account", lambda: {"steam_id": owner})
    monkeypatch.setattr(config_loader, "get_steam_credentials", lambda: {"steam_id": owner})
    monkeypatch.setattr(recovery, "create_buff_client_from_config", lambda *args: Client())
    monkeypatch.setattr(recovery, "load_app_config_validated", lambda: {"buff": {"game": "csgo"}})
    monkeypatch.setattr(recovery, "get_buff_credentials", lambda: {})
    if case == "identity_conflict":
        from app.pipeline_steps import PurchaseOrderCreatedPending
        with pytest.raises(PurchaseOrderCreatedPending):
            recovery.reconcile_pending_once()
    elif case == "wrong_owner":
        with pytest.raises(ValueError):
            recovery.reconcile_pending_once()
    else:
        recovery.reconcile_pending_once()
        recovery.reconcile_pending_once()
    if case in {"wrong_owner", "cooldown", "charge_conflict"}:
        assert guard.get_unresolved_checkout()
        assert buy_run.current_run()["spent_minor"] == 0
        assert calls == {"wrong_owner": ["verify"], "cooldown": [], "charge_conflict": ["verify", "lookup"]}[case]
    elif case == "identity_conflict":
        assert guard.get_unresolved_checkout()
        assert "ship" not in calls
        assert buy_run.current_run()["spent_minor"] == 4900
    else:
        assert guard.get_unresolved_checkout() is None
        assert calls == ["verify", "lookup"] + ([] if case == "offer_started" else ["ship"])
        assert buy_run.current_run()["spent_minor"] == 4900
        assert database.db_get_purchases()[0]["fulfillment"] == "pending_receipt"


def test_restore_without_a_verified_budget_requires_new_authorization(ledger):
    from app.services import buy_run
    database.db_replace_transactions([dict(name="A", price=10, at=1, goods_id=2,
                                            buff_order_id="old", account_id="A")], [])
    with pytest.raises(ValueError, match="新一轮"):
        buy_run.open_run("A", 50, "", False)
    with pytest.raises(ValueError, match="新一轮"):
        buy_run.open_run("A", 50, "", True)
    assert buy_run.current_run()["requires_authorization"] is True


@pytest.mark.parametrize("source", ["config", "strategy", "modules"])
def test_unreadable_saved_files_block_start_instead_of_running_defaults(ledger, tmp_path, monkeypatch, source):
    import config
    from app import config_loader, strategy_engine as engine
    monkeypatch.setattr(config, "_APP_CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(engine, "STRATEGY_STORE_PATH", tmp_path / "strategy.json")
    monkeypatch.setattr(engine, "USER_MODULE_STORE_PATH", tmp_path / "modules.json")
    (tmp_path / (source + ".json")).write_text('{"bad":')
    config_loader._invalidate_config_cache()
    monkeypatch.setattr(routes, "get_pipeline_start_blocker", lambda: {})
    monkeypatch.setattr(routes, "get_current_account", lambda: {"steam_id": "A"})
    monkeypatch.setattr(routes, "start_pipeline", lambda *a, **kw: pytest.fail("must not run defaults"))
    response = routes.api_pipeline_start(routes.StartBody(account_id="A", revision=config_loader.config_revision()))
    assert not response["ok"]
    config_loader._invalidate_config_cache()


def test_policy_save_during_start_is_detected_before_the_first_order(monkeypatch):
    import copy
    from app.config_schema import DEFAULTS
    from app.services import buy_policy
    from app import strategy_engine as strategies
    applied = strategies.apply_strategy_to_config(copy.deepcopy(DEFAULTS), "buy")
    newer = copy.deepcopy(DEFAULTS)
    newer["pipeline"]["target_balance"] = 0
    monkeypatch.setattr(buy_policy, "load_app_config_validated", lambda: newer)
    monitor = buy_policy.BuyPolicyMonitor(applied)
    assert not monitor.is_current()
    assert monitor.refresh(applied)[0]["pipeline"]["target_balance"] == 0


@pytest.mark.parametrize("raw", [True, False, None, "bad", "Infinity", -1, 0.001, "0.499", "1e20"])
def test_invalid_saved_budget_never_falls_back_to_100_or_rounds(raw):
    from app.config_schema import validate_and_fill
    with pytest.raises(ValueError, match="预算"):
        validate_and_fill({"pipeline": {"target_balance": raw}})


@pytest.mark.parametrize("raw,expected", [(0, 0), ("0.01", 0.01), (99.99, 99.99)])
def test_valid_budget_including_zero_and_cents_survives_validation(raw, expected):
    from app.config_schema import validate_and_fill
    assert validate_and_fill({"pipeline": {"target_balance": raw}})["pipeline"]["target_balance"] == expected


def test_mid_run_payment_route_change_invalidates_the_buyer(monkeypatch):
    import copy
    from app.config_schema import DEFAULTS
    from app.services import buy_policy
    from app import strategy_engine as strategies
    applied = strategies.apply_strategy_to_config(copy.deepcopy(DEFAULTS), "buy")
    newer = copy.deepcopy(DEFAULTS)
    newer["buff"]["game"] = "dota2"
    monkeypatch.setattr(buy_policy, "load_app_config_validated", lambda: newer)
    monitor = buy_policy.BuyPolicyMonitor(applied)
    assert not monitor.is_current()
    with pytest.raises(ValueError, match="BUFF"):
        monitor.refresh(applied)


@pytest.mark.parametrize("seller_can_ship", [True, False])
def test_one_order_five_reads_one_durable_charge_without_a_browser(ledger, monkeypatch, tmp_path, seller_can_ship):
    from app import config_loader, pipeline_steps as steps
    from app.services import buy_run, buff_offer_support
    from test_buff_automatic_payment import lookup, history_item
    from test_buff_purchase_flow_safety import _config, _item

    from test_buff_request_policy import STEAM_ID
    owner = STEAM_ID
    monkeypatch.setattr(steps, "jittered_sleep", lambda *_: None)
    monkeypatch.setattr(buff_offer_support, "_PATH", tmp_path / "offers.json")
    monkeypatch.setattr("app.accounts.get_current_account", lambda: {"steam_id": owner})
    monkeypatch.setattr(config_loader, "get_steam_credentials", lambda: {"steam_id": owner})
    config = _config()
    config["_buy_run"] = buy_run.open_run(owner, 12.34, "", False)
    item = dict(_item([{"id": "sell", "price": "10.00"}]), app_id=730, game="csgo",
                execution_platform="BUFF", execution_link="https://buff.163.com/goods/123")
    ops = []

    class Client:
        verified_steam_id = owner

        def create_order(self, game, goods, sell, price, *, can_create, on_created):
            assert (game, goods, sell, price) == ("csgo", 123, "sell", "10.00")
            assert can_create()
            ops.append("post")
            on_created("bill-auto")
            return {"created": True, "order_id": "bill-auto", "success": True}

        def get_order_payment(self, game, order, goods, price):
            assert (game, order, goods, float(price)) == ("csgo", "bill-auto", 123, 10.0)
            ops.append("read")
            if ops.count("read") < 5:
                return lookup(history_item(buyer_pay_time=0))
            if seller_can_ship:
                return lookup(history_item(state="TO_DELIVER", state_text="等待卖家发起报价",
                                           pay_method=49, sell_order_id="sell"))
            return lookup(history_item(pay_method=49, sell_order_id="sell"))

        def ask_seller_to_send(self, order, game):
            assert buy_run.current_run()["spent_minor"] == 1000
            ops.append("ship")
            return True

    assert steps.lock_and_confirm_payment(
        Client(), item, config, target_balance=12.34, acc=0, is_stop_requested=lambda: False,
        append_purchase=database.db_append_purchase,
    ) == 10
    assert ops == ["post"] + ["read"] * 5 + (["ship"] if seller_can_ship else [])
    assert guard.get_unresolved_checkout() is None
    database.get_engine().dispose()
    database.init_db()
    run = buy_run.current_run()
    assert (run["count"], run["spent_minor"], run["remaining_minor"]) == (1, 1000, 234)
    [record] = database.db_get_purchases()
    assert record["pending_receipt"] and record["account_id"] == owner
    assert record["buff_order_id"] == "bill-auto"
    assert record["fulfillment"] == ("pending_receipt" if seller_can_ship else "pending_offer")


def test_restoring_different_transactions_retires_existing_budget(ledger, monkeypatch):
    from contextlib import nullcontext
    from app.routes import config
    from app.services import buy_run
    import app.accounts as accounts
    current = buy_run.open_run("A", 500, "", False)
    monkeypatch.setattr(pipeline, "exclusive_pipeline_maintenance", lambda _: nullcontext())
    monkeypatch.setattr(accounts, "get_current_id", lambda: "A")
    for key in ("load_app_config", "get_all_credentials"):
        monkeypatch.setattr(config, key, lambda: {})
    monkeypatch.setattr(config, "list_accounts", lambda: [])
    monkeypatch.setattr(config, "get_log", lambda *a: [])
    result = config.api_import_full(config.ImportFullBody(
        transactions={"purchases": [dict(name="restored", price=450, goods_id=77, at=1)], "sales": []}
    ))
    assert result["ok"]
    with pytest.raises(ValueError):
        buy_run.open_run("A", 500, current["run_id"], False)
    assert database.db_get_purchases()[0]["name"] == "restored"


def test_retry_deadline_survives_status_reads_and_clears_on_stop(monkeypatch):
    from app import state, pipeline_context
    instance = state.State()
    context = pipeline_context.PipelineContext(instance, "test")
    observed = []
    monkeypatch.setattr(pipeline_context.time, "time", lambda: 1000)
    monkeypatch.setattr(pipeline_context.time, "sleep", lambda _: observed.append(instance.get_status()["retry_at"]))
    assert not context.wait_retry(2, step="BUFF_RATE_LIMIT_WAIT")
    assert observed == [1002, 1002]
    context.set_status("stopped", "已停止")
    assert not instance.get_status()["retry_at"]


@pytest.mark.parametrize("change", ["same", "price", "order", "seller", "missing", "no_autopay", "slot_late"])
def test_real_buyer_under_normal_throttle_only_writes_against_fresh_matching_offer(
        ledger, monkeypatch, tmp_path, change):
    from app import config_loader, pipeline_steps as steps
    from app.services import buy_run, buff_offer_support
    from app.services.buff_client import BuffClient
    from buff.buyer import BuffBuyer, API_BUY, API_SELL_ORDER, API_BUY_PREVIEW, API_USER_INFO
    from buff.request_policy import BuffRequestPolicy
    from test_buff_automatic_payment import history_item
    from test_buff_purchase_flow_safety import _config, _item
    from test_buff_request_policy import (FakeSession, FakeResponse, STEAM_ID, user_info_response,
                                          buy_preview_response)
    now = [1700000000.]
    def clock():
        return now[0]
    def sleep(seconds):
        now[0] += seconds
        if change == "slot_late" and session.calls and session.calls[-1][1] == API_SELL_ORDER and len(session.calls) >= 4:
            now[0] += 4
    monkeypatch.setattr(steps.time, "time", clock)
    monkeypatch.setattr(steps, "jittered_sleep", lambda *_: None)
    monkeypatch.setattr(buff_offer_support, "_PATH", tmp_path / "offers.json")
    monkeypatch.setattr("app.accounts.get_current_account", lambda: {"steam_id": STEAM_ID})
    monkeypatch.setattr(config_loader, "get_steam_credentials", lambda: {"steam_id": STEAM_ID})
    policy = BuffRequestPolicy(clock=clock, wall_clock=clock, sleeper=sleep, persist=False)
    offer = {"id": "sell", "price": "10.00", "user_id": "owner"}
    updated = dict(offer, **{"order": {"id": "other"}, "price": {"price": "10.01"},
                            "seller": {"user_id": "other"}}.get(change, {}))
    def response(**data):
        return FakeResponse({"code": "OK", "data": data})
    preview = buy_preview_response()
    if change == "no_autopay":
        del preview._data["data"]["pay_methods"][0]["free_password"]
    session = FakeSession(
        response(items=[offer]), user_info_response(), preview,
        response(items=[] if change == "missing" else [updated]),
        response(id="bill-auto"), response(items=[history_item(has_sent_offer=True, pay_method=49, sell_order_id="sell")], total_page=1),
    )
    cookies = "session=fixture; csrf_token=fixture"
    buyer = BuffBuyer(cookies, session=session, request_policy=policy)
    monkeypatch.setattr(BuffClient, "_new_buyer", lambda *_: buyer)
    client = BuffClient(cookies)
    cfg = _config()
    cfg["_buy_run"] = buy_run.open_run(STEAM_ID, 20, "", False)
    item = dict(_item([]), app_id=730, game="csgo", execution_platform="BUFF",
                execution_link="https://buff.163.com/goods/123")
    paid = steps.lock_and_confirm_payment(client, item, cfg, target_balance=20, acc=0,
                                         is_stop_requested=lambda: False, append_purchase=database.db_append_purchase)
    urls = [url for _, url, _ in session.calls]
    assert urls[:3] == [API_SELL_ORDER, API_USER_INFO, API_BUY_PREVIEW]
    assert guard.get_unresolved_checkout() is None
    writes = [url for method, url, _ in session.calls if method == "POST"]
    if change == "same":
        assert writes == [API_BUY] and urls[3] == API_SELL_ORDER
        assert paid == 10 and buy_run.current_run()["spent_minor"] == 1000
        assert now[0] >= 1700000000 + 5 * policy.min_interval
    else:
        assert not writes and buy_run.current_run()["spent_minor"] == 0
        if change != "no_autopay":
            assert urls[3:] == [API_SELL_ORDER]


@pytest.mark.parametrize("case", ["sold_usd", "stale_amount"])
def test_buy_limit_uses_same_settlement_proof_as_assets(ledger, monkeypatch, case):
    from app import pipeline_steps as steps
    from app.trading_models import TradeSettlement
    from test_buff_purchase_flow_safety import _BoundClient, _payment_config, _item, _checkout_args
    from test_ledger_integrity_and_dates import _seed_verified_sale
    if case == "sold_usd":
        _seed_verified_sale(database, name="Test Item")
    else:
        database.db_append_purchase(dict(name="Test Item", at=1, price=10, sale_price=22))
        with database.get_session() as session:
            session.delete(session.get(TradeSettlement, 1))
            session.commit()
    cfg = _payment_config(monkeypatch)
    cfg["_strategy_runtime"]["buy"]["enabled_modules"] = ["guard.purchase_hard_cap", "guard.held_same_item_guard"]
    cfg["pipeline"]["safe_purchase_hard_qty_cap"] = 1
    writes = []
    class Client(_BoundClient):
        def create_order(self, *args):
            writes.append(args[2])
            return {"created": False, "code": "SOLD"}
    kwargs, _, _ = _checkout_args()
    steps.lock_and_confirm_payment(Client(), _item([{"id": "sell", "price": "10.00"}]), cfg, **kwargs)
    assert writes == (["sell"] if case == "sold_usd" else [])
