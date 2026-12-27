import time

import pytest

from app import pipeline_steps as steps
from app import pipeline as pipeline_module
from buff import BuffAuthExpired, BuffWriteResultUnknown
from buff.request_policy import BuffRateLimited


@pytest.fixture(autouse=True)
def _isolated_checkout_guard(monkeypatch, tmp_path):
    from app.services import buff_checkout_guard

    monkeypatch.setattr(
        buff_checkout_guard,
        "_GUARD_PATH",
        tmp_path / "buff_checkout_guard.json",
    )


def _config(pay_method="alipay"):
    return {
        "buff": {
            "game": "csgo",
            "pay_method": pay_method,
            "price_tolerance": 0.5,
        },
        "pipeline": {"buff_sell_orders_cache_ttl_seconds": 3},
        "_strategy_runtime": {"buy": {"enabled_modules": []}},
    }


_PAYMENT_OWNER = "76561198000000001"


def _payment_config(monkeypatch, pay_method="alipay"):
    """A selected, authorized account for tests recording into in-memory lists."""
    from app import accounts, config_loader, database
    from app.services import buy_run

    run = dict(run_id="test-run", account_id=_PAYMENT_OWNER, completed=False, remaining_minor=10000,
               budget_minor=10000, spent_minor=0, count=0)
    monkeypatch.setattr(buy_run, "current_run", lambda: run)
    monkeypatch.setattr(accounts, "get_current_account", lambda: {"steam_id": _PAYMENT_OWNER})
    monkeypatch.setattr(config_loader, "get_steam_credentials", lambda: {"steam_id": _PAYMENT_OWNER})
    monkeypatch.setattr(database, "mark_offer_started", lambda order, run_id: None)
    return dict(_config(pay_method), _buy_run=run)


class _BoundClient:
    verified_steam_id = _PAYMENT_OWNER


class _PaidClient(_BoundClient):
    expected_sell = "sell-1"

    def verify_session(self, game):
        return True

    def get_order_payment(self, game, order_id, goods_id, price):
        return dict(self.legacy_payment(game, order_id, goods_id, price),
                    pay_method=49, sell_order_id=self.expected_sell)

    def legacy_payment(self, game, order_id, goods_id, price):
        return dict(paid=True, game=game, order_id=order_id, goods_id=goods_id,
                    price=price, buyer_steamid=self.verified_steam_id)


def _item(orders, fetched_at=None):
    return {
        "app_id": 730, "game": "csgo", "platform": "BUFF",
        "execution_link": "https://buff.163.com/goods/123",
        "name": "Test Item",
        "steam_market_name": "Test Item",
        "goods_id": 123,
        "min_price": 10.0,
        "daily_volume": 100,
        "_buff_lowest_price": 10.0,
        "_buff_sell_orders": orders,
        "_buff_sell_orders_fetched_at": time.time() if fetched_at is None else fetched_at,
    }


def _checkout_args(wait_result=False):
    pending = []
    purchases = []
    return {
        "target_balance": 100.0,
        "acc": 0.0,
        "is_stop_requested": lambda: False,
        "append_purchase": purchases.append,
    }, pending, purchases


class _FakeState:
    def __init__(self, *, payment_confirmed=False):
        self.payment_confirmed = payment_confirmed
        self.pending = None
        self.purchases = []
        self.status = ("idle", "")
        self.logs = []

    def clear_stop(self):
        return None

    def is_stop_requested(self):
        return False

    def set_buff_auth_expired(self, _value):
        return None

    def set_buff_verification_required(self, _value, _reason=""):
        return None

    def set_status(self, status, step="", **_kwargs):
        self.status = (status, step)

    def log(self, msg, level="info", category="", flow_id=""):
        self.logs.append((msg, level, category, flow_id))

    def set_pending_payment(self, value):
        self.pending = value

    def begin_payment_wait(self):
        self.payment_wait_generation = getattr(self, "payment_wait_generation", 0) + 1
        return self.payment_wait_generation

    def wait_payment_confirm(self, **_kwargs):
        return self.payment_confirmed

    def confirm_payment(self, value, **_kwargs):
        self.payment_confirmed = bool(value)

    def append_purchase(self, value):
        self.purchases.append(value)


class _FakeContext:
    def __init__(self, state):
        self.state = state
        self.verbose = False

    def is_stop_requested(self):
        return self.state.is_stop_requested()

    def log(self, msg, level="info", category="pipeline"):
        self.state.log(msg, level, category=category)

    def set_status(self, status, step="", **kwargs):
        self.state.set_status(status, step, **kwargs)

    def debug(self, _msg, category="pipeline"):
        return None


def test_realtime_buff_check_runs_only_after_other_candidate_guards(monkeypatch):
    items = [
        {"name": "Rejected", "goods_id": 1, "min_price": 10.0, "daily_volume": 10},
        {"name": "Selected", "goods_id": 2, "min_price": 10.0, "daily_volume": 10},
    ]
    buff_calls = []

    class BuffClient:
        def get_sell_orders(self, goods_id, _game):
            buff_calls.append(goods_id)
            return [{"id": f"order-{goods_id}", "price": "10.0"}]

    config = {
        "buff": {"game": "csgo", "price_tolerance": 0.5},
        "pipeline": {},
        "stability": {"request_interval_seconds": 0},
        "_strategy_runtime": {
            "buy": {"enabled_modules": ["buy.buff_realtime_price"]}
        },
    }
    monkeypatch.setattr(steps, "set_status", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(steps, "_fetch_steam_sell_data", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        steps,
        "_passes_custom_buy_modules",
        lambda item, *_args, **_kwargs: item["goods_id"] == 2,
    )

    class SteamHistory:
        def fetch_history(self, *args, **kwargs):
            stamp = time.strftime("%b %d %Y %H: +0", time.gmtime())
            return {"history": [[stamp, 15, 200]], "currency": "CNY"}

    selected, failed = steps.pick_stable_item(
        items,
        config,
        steam_client=SteamHistory(),
        analyzer=object(),
        is_stop_requested=lambda: False,
        buff_client=BuffClient(),
    )

    assert selected is items[1]
    assert selected["daily_volume"] == 200
    assert failed == {1}
    assert buff_calls == [2]
    assert isinstance(selected["_buff_sell_orders_fetched_at"], float)


def test_closed_time_window_blocks_checkout_post_after_validation():
    class BuffClient:
        _pay_method = "alipay"

        def __init__(self):
            self.lock_calls = 0

        def create_order(self, *_args):
            self.lock_calls += 1
            raise AssertionError("checkout POST must not be called")

    client = BuffClient()
    kwargs, _pending, _purchases = _checkout_args()
    window_checks = iter([True, False])

    result = steps.lock_and_confirm_payment(
        client,
        _item([{"id": "sell-1", "price": "10.0"}]),
        _config(),
        is_time_allowed=lambda: next(window_checks),
        **kwargs,
    )

    from app.services.buff_checkout_guard import get_unresolved_checkout

    assert result is steps.TIME_WINDOW_CLOSED
    assert client.lock_calls == 0
    assert get_unresolved_checkout() is None


def test_time_window_closing_during_candidate_analysis_skips_checkout(monkeypatch):
    item = _item([{"id": "sell-1", "price": "10.0"}])
    state = _FakeState()
    ctx = _FakeContext(state)
    checkout_calls = []
    window_checks = iter([True, False])

    monkeypatch.setattr(
        pipeline_module,
        "pick_stable_item",
        lambda *_args, **_kwargs: (item, set()),
    )
    monkeypatch.setattr(
        pipeline_module,
        "lock_and_confirm_payment",
        lambda *_args, **_kwargs: checkout_calls.append(True),
    )

    acc, bought, stopped = pipeline_module._process_deals_for_target(
        ctx,
        [item],
        _config(),
        20.0,
        0.0,
        0,
        object(),
        object(),
        object(),
        set(),
        set(),
        set(),
        is_time_allowed=lambda: next(window_checks),
    )

    assert (acc, bought) == (0.0, 0)
    assert stopped is steps.TIME_WINDOW_CLOSED
    assert checkout_calls == []


def test_time_window_closing_after_first_purchase_prevents_second(monkeypatch):
    item = _item([{"id": "sell-1", "price": "10.0"}])
    state = _FakeState()
    ctx = _FakeContext(state)
    checkout_calls = []
    window_checks = iter([True, True, False])

    monkeypatch.setattr(
        pipeline_module,
        "pick_stable_item",
        lambda *_args, **_kwargs: (item, set()),
    )

    def checkout(*_args, **_kwargs):
        checkout_calls.append(True)
        return 10.0

    monkeypatch.setattr(
        pipeline_module,
        "lock_and_confirm_payment",
        checkout,
    )

    acc, bought, stopped = pipeline_module._process_deals_for_target(
        ctx,
        [item],
        _config(),
        30.0,
        0.0,
        0,
        object(),
        object(),
        object(),
        set(),
        set(),
        set(),
        is_time_allowed=lambda: next(window_checks),
    )

    assert (acc, bought) == (10.0, 1)
    assert stopped is steps.TIME_WINDOW_CLOSED
    assert checkout_calls == [True]


def test_stale_buff_cache_is_refreshed_before_locking(monkeypatch):
    class BuffClient(_BoundClient):
        _pay_method = "alipay"

        def __init__(self):
            self.get_calls = 0
            self.locked_order_ids = []

        def get_sell_orders(self, _goods_id, _game):
            self.get_calls += 1
            return [{"id": "new-order", "price": "10.0"}]

        def create_order(self, _game, _goods_id, order_id, _price):
            self.locked_order_ids.append(order_id)
            return {
                "success": False,
                "code": "FAIL",
                "msg": "sold",
                "created": False,
            }

    client = BuffClient()
    item = _item(
        [{"id": "stale-order", "price": "10.0"}],
        fetched_at=time.time() - 10,
    )
    kwargs, _pending, _purchases = _checkout_args()

    result = steps.lock_and_confirm_payment(client, item, _payment_config(monkeypatch), **kwargs)

    assert result is None
    assert client.get_calls == 1
    assert client.locked_order_ids == ["new-order"]
    assert item["_buff_sell_orders"][0]["id"] == "new-order"


def test_unproved_single_order_does_not_lock_again(monkeypatch):
    class BuffClient(_BoundClient):
        _pay_method = "alipay"

        def __init__(self):
            self.lock_calls = 0

        def get_sell_orders(self, _goods_id, _game):
            raise AssertionError("fresh cache should be reused")

        def create_order(self, _game, _goods_id, _order_id, _price):
            self.lock_calls += 1
            return {
                "success": True,
                "order_id": "bill-1",
                "pay_url": "https://pay.invalid/1",
                "pay_type": "alipay",
            }

        def ask_seller_to_send(self, *_args):
            raise AssertionError("unconfirmed payment must not prompt shipping")

    client = BuffClient()
    kwargs, pending, purchases = _checkout_args(wait_result=False)

    with pytest.raises(steps.PurchaseOrderCreatedPending) as exc_info:
        steps.lock_and_confirm_payment(
            client,
            _item([{"id": "sell-1", "price": "10.0"}]),
            _payment_config(monkeypatch),
            **kwargs,
        )

    assert exc_info.value.order_id == "bill-1"
    assert client.lock_calls == 1
    assert pending == []
    assert purchases == []


def test_rate_limit_is_not_swallowed_or_retried(monkeypatch):
    class BuffClient(_BoundClient):
        _pay_method = "alipay"

        def __init__(self):
            self.lock_calls = 0

        def get_sell_orders(self, _goods_id, _game):
            raise AssertionError("fresh cache should be reused")

        def create_order(self, *_args):
            self.lock_calls += 1
            raise BuffRateLimited(30)

    client = BuffClient()
    kwargs, _pending, _purchases = _checkout_args()

    with pytest.raises(BuffRateLimited):
        steps.lock_and_confirm_payment(
            client,
            _item([{"id": "sell-1", "price": "10.0"}]),
            _payment_config(monkeypatch),
            **kwargs,
        )

    assert client.lock_calls == 1


def test_failed_checkout_session_preflight_sends_no_post_or_guard():
    class BuffClient:
        _pay_method = "alipay"

        def __init__(self):
            self.verify_calls = []
            self.lock_calls = 0

        def verify_session(self, game):
            self.verify_calls.append(game)
            return False

        def create_order(self, *_args):
            self.lock_calls += 1
            raise AssertionError("failed session preflight must suppress checkout POST")

    client = BuffClient()
    kwargs, _pending, _purchases = _checkout_args()

    with pytest.raises(BuffAuthExpired, match="未发送锁单请求"):
        steps.lock_and_confirm_payment(
            client,
            _item([{"id": "sell-1", "price": "10.0"}]),
            _config(),
            **kwargs,
        )

    from app.services.buff_checkout_guard import get_unresolved_checkout

    assert client.verify_calls == ["csgo"]
    assert client.lock_calls == 0
    assert get_unresolved_checkout() is None


def test_failed_read_only_buy_preview_sends_no_post_or_guard():
    class BuffClient:
        _pay_method = "alipay"

        def __init__(self):
            self.preview_calls = []
            self.lock_calls = 0

        def verify_session(self, _game):
            return True

        def prepare_single_buy(self, game, goods_id, sell_order_id, price):
            self.preview_calls.append((game, goods_id, sell_order_id, price))
            return {
                "success": False,
                "created": False,
                "code": "PAY_METHOD_UNAVAILABLE",
                "msg": "payment method disabled",
            }

        def create_order(self, *_args):
            self.lock_calls += 1
            raise AssertionError("failed preview must suppress checkout POST")

    client = BuffClient()
    kwargs, _pending, _purchases = _checkout_args()

    result = steps.lock_and_confirm_payment(
        client,
        _item([{"id": "sell-1", "price": "10.0"}]),
        _config(),
        **kwargs,
    )

    from app.services.buff_checkout_guard import get_unresolved_checkout

    assert result is None
    assert client.preview_calls == [("csgo", 123, "sell-1", "10.0")]
    assert client.lock_calls == 0
    assert get_unresolved_checkout() is None


def test_successful_preview_is_reused_after_matching_offer_refresh(monkeypatch):
    preview = {"code": "OK", "data": {"pay_methods": []}}

    class BuffClient(_BoundClient):
        _pay_method = "alipay"

        def __init__(self):
            self.received_preview = None

        def verify_session(self, _game):
            return True

        def prepare_single_buy(self, *_args):
            return {"success": True, "created": False, "preview": preview}

        def get_sell_orders(self, *_args):
            return [{"id": "sell-1", "price": "10.0"}]

        def create_order(self, *_args, preview=None):
            self.received_preview = preview
            return {"success": False, "code": "FAIL", "created": False}

    client = BuffClient()
    kwargs, _pending, _purchases = _checkout_args()

    result = steps.lock_and_confirm_payment(
        client,
        _item([{"id": "sell-1", "price": "10.0"}]),
        _payment_config(monkeypatch),
        **kwargs,
    )

    assert result is None
    assert client.received_preview is preview


def test_definitive_login_rejection_resolves_guard_and_sends_one_post(monkeypatch):
    class BuffClient(_BoundClient):
        _pay_method = "alipay"

        def __init__(self):
            self.verify_calls = 0
            self.locked_order_ids = []

        def verify_session(self, _game):
            self.verify_calls += 1
            return True

        def create_order(self, _game, _goods_id, order_id, _price):
            self.locked_order_ids.append(order_id)
            raise BuffAuthExpired(
                "BUFF 明确拒绝请求：登录状态已失效，订单未创建"
            )

    client = BuffClient()
    kwargs, _pending, _purchases = _checkout_args()

    with pytest.raises(BuffAuthExpired, match="订单未创建"):
        steps.lock_and_confirm_payment(
            client,
            _item(
                [
                    {"id": "sell-1", "price": "10.0"},
                    {"id": "sell-2", "price": "10.0"},
                ]
            ),
            _payment_config(monkeypatch),
            **kwargs,
        )

    from app.services.buff_checkout_guard import get_unresolved_checkout

    assert client.verify_calls == 1
    assert client.locked_order_ids == ["sell-1"]
    assert get_unresolved_checkout() is None


def test_transport_unknown_write_is_converted_to_terminal_purchase_state(monkeypatch):
    class BuffClient(_BoundClient):
        _pay_method = "alipay"

        def __init__(self):
            self.lock_calls = 0

        def create_order(self, *_args):
            self.lock_calls += 1
            raise BuffWriteResultUnknown(
                "socket closed after POST",
                method="POST",
                url="https://buff.invalid/buy",
            )

    client = BuffClient()
    kwargs, _pending, _purchases = _checkout_args()

    with pytest.raises(steps.PurchaseWriteResultUnknown, match="socket closed"):
        steps.lock_and_confirm_payment(
            client,
            _item([{"id": "sell-1", "price": "10.0"}]),
            _payment_config(monkeypatch),
            **kwargs,
        )

    assert client.lock_calls == 1


@pytest.mark.parametrize("method", ["wechat", "alipay"])
@pytest.mark.parametrize("batch_available", [False, True])
def test_only_one_single_post_even_if_client_advertises_batch(monkeypatch, method, batch_available):
    class BuffClient(_BoundClient):
        _pay_method = method
        supports_batch_buy = batch_available

        def __init__(self):
            self.batch_calls = 0
            self.single_calls = 0

        def verify_session(self, _game):
            return True

        def try_batch_buy(self, *_args):
            self.batch_calls += 1
            raise AssertionError("disabled batch protocol must never send a POST")

        def create_order(self, *_args):
            self.single_calls += 1
            return {"success": False, "code": "FAIL", "created": False}

    client = BuffClient()
    kwargs, _pending, _purchases = _checkout_args()

    result = steps.lock_and_confirm_payment(
        client,
        _item(
            [
                {"id": "sell-1", "price": "10.0"},
                {"id": "sell-2", "price": "10.0"},
            ]
        ),
        _payment_config(monkeypatch, method),
        **kwargs,
    )

    assert result is None
    assert client.batch_calls == 0
    assert client.single_calls == 1


def test_unknown_write_result_stops_entire_pipeline_with_explicit_status(monkeypatch):
    item = _item([{"id": "sell-1", "price": "10.0"}])
    item.update(steamdt_volume=20, daily_volume=200, _steam_sell_data={"smart_price": 15, "sell_orders": [(15, 5)]})
    state = _FakeState()

    class BuffClient(_BoundClient):
        _pay_method = "alipay"

        def get_sell_orders(self, *_args):
            return item["_buff_sell_orders"]

        def __init__(self):
            self.lock_calls = 0

        def create_order(self, *_args):
            self.lock_calls += 1
            return {
                "success": False,
                "code": "UNKNOWN_AFTER_SEND",
                "created": None,
            }

    class ProxyManager:
        def is_proxy_enabled(self):
            return False

    class NetworkChecker:
        def report_success(self):
            return None

    client = BuffClient()
    monkeypatch.setattr(steps, "_adjust_ref_price_for_daily_high", lambda name, price, *a, **k: price)
    monkeypatch.setattr(pipeline_module, "get_state", lambda: state)
    monkeypatch.setattr(
        pipeline_module,
        "apply_strategy_to_config",
        lambda cfg, _kind: {
            **cfg,
            "_strategy_runtime": {"buy": {"enabled_modules": ["buy.steam_sell_depth"]}},
        },
    )
    monkeypatch.setattr(
        pipeline_module,
        "get_buff_credentials",
        lambda: {"cookies": "session=test"},
    )
    monkeypatch.setattr(
        pipeline_module,
        "create_buff_client_from_config",
        lambda *_args, **_kwargs: client,
    )
    monkeypatch.setattr(pipeline_module, "get_proxy_manager", ProxyManager)
    monkeypatch.setattr(pipeline_module, "get_network_checker", NetworkChecker)
    monkeypatch.setattr(
        pipeline_module,
        "_fetch_and_filter_deals",
        lambda *_args, **_kwargs: ([item], False),
    )
    monkeypatch.setattr(
        pipeline_module,
        "pick_stable_item",
        lambda *_args, **_kwargs: (item, set()),
    )
    monkeypatch.setattr(pipeline_module, "SteamClient", lambda: object())
    monkeypatch.setattr(pipeline_module, "StabilityAnalyzer", lambda **_kwargs: object())

    pipeline_module._run_pipeline(dict(_payment_config(monkeypatch), pipeline={"target_balance": 100}))

    assert client.lock_calls == 1
    assert state.status == ("error", "BUFF_WRITE_RESULT_UNKNOWN")
    assert any("停止全部后续购买请求" in entry[0] for entry in state.logs)


def test_purchase_amount_is_counted_when_post_commit_shipping_prompt_is_blocked(monkeypatch):
    item = _item([{"id": "sell-1", "price": "10.0"}])
    state = _FakeState(payment_confirmed=True)
    ctx = _FakeContext(state)

    class BuffClient(_PaidClient):
        _pay_method = "alipay"

        def create_order(self, *_args):
            return {
                "success": True,
                "order_id": "bill-committed",
                "pay_url": "https://pay.invalid/committed",
                "pay_type": "alipay",
            }

        def ask_seller_to_send(self, *_args):
            raise BuffRateLimited(30)

    monkeypatch.setattr(
        pipeline_module,
        "pick_stable_item",
        lambda *_args, **_kwargs: (item, set()),
    )
    config = _payment_config(monkeypatch)

    acc, bought, stopped = pipeline_module._process_deals_for_target(
        ctx,
        [item],
        config,
        10.0,
        0.0,
        0,
        object(),
        object(),
        BuffClient(),
        set(),
        set(),
        set(),
    )

    assert (acc, bought, stopped) == (10.0, 1, True)
    assert state.status == ("error", "BUFF_RATE_LIMITED")
    assert len(state.purchases) == 1
    assert state.purchases[0]["buff_order_id"] == "bill-committed"
    assert state.pending is None


def test_single_created_without_pay_url_keeps_order_id_and_never_auto_resumes(monkeypatch):
    class BuffClient(_BoundClient):
        _pay_method = "alipay"

        def create_order(self, *_args):
            return {
                "success": False,
                "code": "CREATED_WITHOUT_PAY_URL",
                "created": True,
                "order_id": "bill-created",
                "msg": "verification required while reading payment link",
            }

    kwargs, _pending, purchases = _checkout_args()

    with pytest.raises(steps.PurchaseOrderCreatedPending) as exc_info:
        steps.lock_and_confirm_payment(
            BuffClient(),
            _item([{"id": "sell-1", "price": "10.0"}]),
            _payment_config(monkeypatch),
            **kwargs,
        )

    assert exc_info.value.order_id == "bill-created"
    assert purchases == []


def test_cooling_down_has_dedicated_terminal_state(monkeypatch):
    class BuffClient(_BoundClient):
        _pay_method = "alipay"

        def create_order(self, *_args):
            return {"success": False, "code": "COOLING_DOWN"}

    kwargs, _pending, _purchases = _checkout_args()

    with pytest.raises(steps.PurchaseCoolingDown):
        steps.lock_and_confirm_payment(
            BuffClient(),
            _item([{"id": "sell-1", "price": "10.0"}]),
            _payment_config(monkeypatch),
            **kwargs,
        )


def test_expired_snapshot_immediately_before_write_sends_no_post(monkeypatch):
    class BuffClient(_BoundClient):
        _pay_method = "alipay"

        def __init__(self):
            self.lock_calls = 0

        def create_order(self, *_args):
            self.lock_calls += 1
            return {"success": False, "code": "FAIL"}

    freshness = iter((True, True, False))
    monkeypatch.setattr(
        steps,
        "_buff_orders_cache_is_fresh",
        lambda *_args, **_kwargs: next(freshness),
    )
    client = BuffClient()
    kwargs, _pending, _purchases = _checkout_args()

    result = steps.lock_and_confirm_payment(
        client,
        _item([{"id": "sell-1", "price": "10.0"}]),
        _payment_config(monkeypatch),
        **kwargs,
    )

    assert result is None
    assert client.lock_calls == 0


def test_invalid_zero_lowest_price_is_rejected_before_quantity_math():
    class BuffClient:
        _pay_method = "alipay"

        def create_order(self, *_args):
            raise AssertionError("invalid prices must not reach the write endpoint")

    kwargs, _pending, _purchases = _checkout_args()

    result = steps.lock_and_confirm_payment(
        BuffClient(),
        _item([{"id": "sell-1", "price": "0"}]),
        _config(),
        **kwargs,
    )

    assert result is None


def test_unrecognised_non_ok_write_result_stays_unresolved(monkeypatch):
    class BuffClient(_BoundClient):
        _pay_method = "alipay"

        def create_order(self, *_args):
            return {"success": False, "code": "NEW_SERVER_STATE", "msg": "unknown"}

    kwargs, _pending, _purchases = _checkout_args()

    with pytest.raises(steps.PurchaseWriteResultUnknown):
        exc_info = steps.lock_and_confirm_payment(
            BuffClient(),
            _item([{"id": "sell-1", "price": "10.0"}]),
            _payment_config(monkeypatch),
            **kwargs,
        )

    from app.services.buff_checkout_guard import get_unresolved_checkout

    assert get_unresolved_checkout()["stage"] == "write_result_unknown"


def test_single_order_id_is_durable_before_payment_link_fetch_can_crash(monkeypatch):
    class BuffClient(_BoundClient):
        _pay_method = "alipay"

        def create_order(
            self,
            *_args,
            on_created=None,
        ):
            on_created("bill-before-crash")
            raise SystemExit("simulated hard stop during pay-link GET")

    kwargs, _pending, _purchases = _checkout_args()

    with pytest.raises(SystemExit):
        steps.lock_and_confirm_payment(
            BuffClient(),
            _item([{"id": "sell-1", "price": "10.0"}]),
            _payment_config(monkeypatch),
            **kwargs,
        )

    from app.services.buff_checkout_guard import get_unresolved_checkout

    unresolved = get_unresolved_checkout()
    assert unresolved["stage"] == "order_created"
    assert unresolved["order_id"] == "bill-before-crash"


@pytest.mark.parametrize("legacy_setting", [None, False])
def test_single_purchase_automatically_prompts_shipping_after_recording(monkeypatch, legacy_setting):
    class BuffClient(_PaidClient):
        _pay_method = "alipay"

        def __init__(self):
            self.shipping_calls = []

        def create_order(self, *_args):
            return {
                "success": True,
                "order_id": "bill-auto-prompt",
                "pay_url": "https://pay.invalid/auto-prompt",
                "pay_type": "alipay",
            }

        def ask_seller_to_send(self, order_id, game):
            assert len(purchases) == 1
            self.shipping_calls.append((order_id, game))
            return True

    client = BuffClient()
    kwargs, _pending, purchases = _checkout_args(wait_result=True)
    config = _payment_config(monkeypatch)
    if legacy_setting is not None:
        config["buff"]["auto_ask_seller_to_send"] = legacy_setting

    paid = steps.lock_and_confirm_payment(
        client,
        _item([{"id": "sell-1", "price": "10.0"}]),
        config,
        **kwargs,
    )

    assert paid == 10.0
    assert client.shipping_calls == [("bill-auto-prompt", "csgo")]
    assert len(purchases) == 1


def test_shipping_prompt_unknown_halts_after_recording(monkeypatch):
    class BuffClient(_PaidClient):
        _pay_method = "alipay"

        def create_order(self, *_args):
            return {
                "success": True,
                "order_id": "bill-shipping-unknown",
                "pay_url": "https://pay.invalid/shipping-unknown",
                "pay_type": "alipay",
            }

        def ask_seller_to_send(self, *_args):
            raise BuffWriteResultUnknown(
                "seller prompt timed out",
                method="POST",
                url="https://buff.invalid/ask",
            )

    config = _payment_config(monkeypatch)
    kwargs, _pending, purchases = _checkout_args(wait_result=True)

    with pytest.raises(steps.PurchaseWriteResultUnknown) as exc_info:
        steps.lock_and_confirm_payment(
            BuffClient(),
            _item([{"id": "sell-1", "price": "10.0"}]),
            config,
            **kwargs,
        )

    from app.services.buff_checkout_guard import get_unresolved_checkout

    assert len(purchases) == 1
    assert exc_info.value.committed_amount == 10.0
    assert get_unresolved_checkout()["stage"] == "shipping_reminder_unknown"


@pytest.mark.parametrize("price,available,budget", [
    ("10.40", 2, 20.0), ("10.40", 3, 30.0), ("10.00", 1, 30.0), ("10.00", 2, 30.0),
])
def test_slow_holdings_read_refreshes_seller_and_still_writes_one(
    monkeypatch, price, available, budget,
):
    clock = [1000.0]
    monkeypatch.setattr(steps.time, "time", lambda: clock[0])
    item = _item([{"id": f"old-{i}", "price": "10.00"} for i in range(3)])
    config = _payment_config(monkeypatch, "wechat")
    config["_strategy_runtime"]["buy"]["enabled_modules"] = ["guard.held_same_item_guard"]

    def slow_holdings_read():
        clock[0] += 4
        return []

    monkeypatch.setattr(steps, "get_purchases", slow_holdings_read)
    attempts = []

    class BuffClient(_BoundClient):
        _pay_method = "wechat"

        def get_sell_orders(self, *_args):
            return [{"id": f"fresh-{i}", "price": price} for i in range(available)]

        def try_batch_buy(self, goods, game, orders, unit_price, quantity, **_kwargs):
            attempts.append(("batch", unit_price, quantity, [order["id"] for order in orders]))
            return {"success": False, "created": False, "code": "FAIL"}

        def create_order(self, game, goods, sell_id, unit_price, **_kwargs):
            attempts.append(("single", float(unit_price), 1, [sell_id]))
            return {"success": False, "created": False, "code": "FAIL"}

    kwargs, _, _ = _checkout_args()
    kwargs["target_balance"] = budget
    steps.lock_and_confirm_payment(BuffClient(), item, config, **kwargs)
    assert len(attempts) == 1
    mode, unit_price, quantity, sell_ids = attempts[0]
    assert unit_price * quantity <= budget, attempts
    assert (mode, quantity) == ("single", 1)
    assert all(sell_id.startswith("fresh-") for sell_id in sell_ids)


@pytest.mark.parametrize("expire_snapshot", [False, True])
def test_checkout_rechecks_changed_holdings(monkeypatch, expire_snapshot):
    clock = [1000.0]
    monkeypatch.setattr(steps.time, "time", lambda: clock[0])
    holdings = []
    monkeypatch.setattr(steps, "get_purchases", lambda: list(holdings))
    orders = [{"id": f"sell-{i}", "price": "10.00"} for i in range(3)]
    config = _config("wechat")
    config["_strategy_runtime"]["buy"]["enabled_modules"] = [
        "guard.purchase_hard_cap", "guard.held_same_item_guard",
    ]
    config["pipeline"]["safe_purchase_hard_qty_cap"] = 2
    batch_quantities = []

    class BuffClient:
        _pay_method = "wechat"

        def try_batch_buy(self, goods, game, orders, price, quantity, **_kwargs):
            batch_quantities.append(quantity)
            holdings.extend([{"name": "Test Item"}, {"name": "Test Item"}])
            if expire_snapshot:
                clock[0] += 4
            return {"success": False, "created": False, "code": "NOT_SUPPORTED"}

        def get_sell_orders(self, *_args):
            return orders

        def create_order(self, *_args, **_kwargs):
            raise AssertionError("new holdings exhausted the purchase cap")

    kwargs, _, _ = _checkout_args()
    item = _item(orders)
    holdings.extend([{"name": "Test Item"}, {"name": "Test Item"}])
    if expire_snapshot:
        clock[0] += 4
    result = steps.lock_and_confirm_payment(BuffClient(), item, config, **kwargs)
    assert batch_quantities == []
    assert result is steps.SKIP_NO_FAILED
    from app.services.buff_checkout_guard import get_unresolved_checkout
    assert get_unresolved_checkout() is None


@pytest.mark.parametrize("cap,expected_writes", [(0, []), (1, [("fresh-low", "4.90")])])
def test_stale_quote_rechecks_low_price_purchase_guard(monkeypatch, cap, expected_writes):
    clock = [1000.0]
    monkeypatch.setattr(steps.time, "time", lambda: clock[0])
    item = _item([{"id": "old-1", "price": "5.10"}, {"id": "old-2", "price": "5.10"}])
    item.update(min_price=5.10, _buff_lowest_price=5.10)
    config = _payment_config(monkeypatch, "wechat")
    config["_strategy_runtime"]["buy"]["enabled_modules"] = ["guard.low_price_purchase_guard"]
    config["pipeline"].update(safe_purchase_low_price_threshold=5, safe_purchase_low_price_hard_cap=cap)
    writes = []

    class BuffClient(_BoundClient):
        _pay_method = "wechat"

        def try_batch_buy(self, *_args, **_kwargs):
            clock[0] += 4
            return {"success": False, "created": False, "code": "NOT_SUPPORTED"}

        def get_sell_orders(self, *_args):
            return [{"id": "fresh-low", "price": "4.90"}]

        def create_order(self, game, goods, sell_id, price, **_kwargs):
            writes.append((sell_id, price))
            return {"success": False, "created": False, "code": "FAIL"}

    kwargs, _, _ = _checkout_args()
    clock[0] += 4
    result = steps.lock_and_confirm_payment(BuffClient(), item, config, **kwargs)
    assert writes == expected_writes
    if not cap:
        assert result is steps.SKIP_NO_FAILED
    from app.services.buff_checkout_guard import get_unresolved_checkout
    assert get_unresolved_checkout() is None


@pytest.mark.parametrize("guard", ["budget", "tolerance", "discount"])
def test_quote_refresh_preserves_guard_outcomes(monkeypatch, guard):
    clock = [1000.0]
    monkeypatch.setattr(steps.time, "time", lambda: clock[0])
    item = _item([{"id": "old-1", "price": "10.00"}, {"id": "old-2", "price": "10.00"}])
    config = _config("wechat")
    price = "20.01" if guard == "budget" else "11.00" if guard == "tolerance" else "10.40"
    if guard == "budget":
        config["buff"]["price_tolerance"] = 100
    if guard == "discount":
        config["_strategy_runtime"]["buy"]["enabled_modules"] = ["buy.steam_sell_depth", "guard.max_discount"]
        config["pipeline"]["max_discount"] = 0.59
        item["_steam_sell_data"] = {"smart_price": 20.0, "sell_orders": [(20.0, 10)]}
        monkeypatch.setattr(steps, "_adjust_ref_price_for_daily_high", lambda name, price, *args, **kwargs: price)

    class BuffClient:
        _pay_method = "wechat"

        def try_batch_buy(self, *_args, **_kwargs):
            clock[0] += 4
            return {"success": False, "created": False, "code": "NOT_SUPPORTED"}

        def get_sell_orders(self, *_args):
            return [{"id": "fresh-1", "price": price}]

        def create_order(self, *_args, **_kwargs):
            raise AssertionError("rejected refresh must not lock an order")

    kwargs, _, _ = _checkout_args()
    kwargs["target_balance"] = 20
    clock[0] += 4
    result = steps.lock_and_confirm_payment(BuffClient(), item, config, **kwargs)
    expected = {"budget": steps.TARGET_REACHED, "tolerance": None,
                "discount": steps.SKIP_VERIFICATION_FAILED}
    assert result is expected[guard]
    from app.services.buff_checkout_guard import get_unresolved_checkout
    assert get_unresolved_checkout() is None


def test_guarded_runner_sets_error_for_unhandled_exception(monkeypatch):
    state = _FakeState()
    monkeypatch.setattr(pipeline_module, "get_state", lambda: state)
    monkeypatch.setattr(
        pipeline_module,
        "_run_pipeline",
        lambda _config: (_ for _ in ()).throw(RuntimeError("boom")),
    )

    pipeline_module._run_pipeline_guarded({})

    assert state.status == ("error", "PIPELINE_UNEXPECTED_ERROR")
    assert state.pending is None


@pytest.mark.parametrize("volume", [None, 199])
def test_unverified_or_insufficient_steam_volume_stops_before_checkout(volume):
    item = {**_item([]), "steamdt_volume": 20000, "daily_volume": volume}
    args, pending, purchases = _checkout_args()
    result = steps.lock_and_confirm_payment(object(), item, _config(), **args)
    assert result is steps.SKIP_VERIFICATION_FAILED
    assert not pending and not purchases


def test_final_cost_limit_blocks_refresh_above_boundary_before_single_write(monkeypatch):
    item = _item([{"id": "first", "price": "10.00"}, {"id": "second", "price": "10.00"}])
    item["_steam_sell_data"] = {"smart_price": 14.37, "sell_orders": [(14.37, 20)]}
    cfg = _config()
    cfg["pipeline"]["max_final_cost_ratio"] = .8
    cfg["_strategy_runtime"]["buy"]["enabled_modules"] = ["buy.steam_sell_depth"]
    monkeypatch.setattr(steps, "_adjust_ref_price_for_daily_high", lambda name, price, *a, **k: price)
    calls = []

    class BuffClient:
        _pay_method = "alipay"
        batch_pay_methods = ("wechat", "alipay")

        def try_batch_buy(self, *_args):
            calls.append("batch")
            item["_buff_sell_orders_fetched_at"] = time.time() - 30
            return {"success": False, "created": False, "code": "NOT_SUPPORTED", "safe_to_fallback": True}

        def get_sell_orders(self, *_args):
            calls.append("refresh")
            return [{"id": "fresh", "price": "10.01"}]

        def create_order(self, *_args, **_kwargs):
            raise AssertionError("refreshed price exceeds cap")

    kwargs, pending, purchases = _checkout_args()
    item["_buff_sell_orders_fetched_at"] = time.time() - 30
    steps.lock_and_confirm_payment(BuffClient(), item, cfg, **kwargs)
    assert calls == ["refresh"]
    assert not pending and not purchases
