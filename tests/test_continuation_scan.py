"""Offline one-pass continuation: no real session, credentials, clock waits or writes."""
from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from app import decision_capture_buy, pipeline_steps as steps, trading_ledger
from app.config_schema import DEFAULTS
from app.services import buff_offer_support, continuation_scan as scan
from app.services.continuation_checkout import Unresolved
from app.strategy_engine import SYSTEM_STRATEGIES
from utils.money import USD_TO_CNY_DEFAULT

pytestmark = pytest.mark.usefixtures("reviewed_terms")


def _item(gid):
    return dict(goods_id=gid, app_id=730, game="csgo", execution_platform="BUFF",
                name=f"Challengers {gid}", external_id=str(gid), min_price=2,
                execution_link=f"https://buff.163.com/goods/{gid}")


@pytest.fixture
def batch(monkeypatch):
    cfg = deepcopy(DEFAULTS)
    cfg["pipeline"].update(target_balance=210.00, max_discount=0.78, verbose_debug=True)
    cfg["_strategy_runtime"] = {"buy": dict(active_strategy_id="custom.buy.second",
        enabled_modules=[s["module_id"] for s in SYSTEM_STRATEGIES[0]["steps"]])}
    cfg["_buy_run"] = dict(run_id="a"*32, account_id="76561198000000000", started_at=1,
                           budget_minor=21000, spent_minor=20589, remaining_minor=411,
                           count=51, completed=False, history_revision="f"*64)
    cfg["notify"]["pushplus_token"] = "sensitive-marker"
    items = [_item(i) for i in range(1, 5)]
    client = SimpleNamespace(single_pay_method=49)
    steam = Mock()
    steam.market_hash_name_from_listing_url.return_value = None
    analyzer = Mock()
    fetch = Mock(return_value=[object()] * len(items))
    filter_rows = Mock(return_value=items)
    pick = Mock(return_value=(items[0], set()))
    lock = Mock(return_value=2.15)
    for attr, mock in (("fetch_iflow_rows", fetch), ("filter_iflow_rows", filter_rows),
                       ("pick_stable_item", pick), ("lock_and_confirm_payment", lock),
                       ("SteamClient", Mock(return_value=steam)),
                       ("StabilityAnalyzer", Mock(return_value=analyzer))):
        monkeypatch.setattr(scan, attr, mock)

    forbidden = Mock(side_effect=AssertionError("unexpected side effect"))
    monkeypatch.setattr(decision_capture_buy, "begin", forbidden)
    for attr in ("begin_checkout", "send_pushplus", "get_purchases", "_fetch_steam_sell_data"):
        monkeypatch.setattr(steps, attr, forbidden)
    monkeypatch.setattr(steps, "SteamClient", Mock(return_value=steam))
    monkeypatch.setattr(steps, "set_status", Mock())
    monkeypatch.setattr(steps, "get_state", Mock(return_value=Mock()))
    monkeypatch.setattr(steps, "jittered_sleep", Mock())
    progress = []

    def report(candidates, checked, passed):
        assert all(type(v) is int for v in (candidates, checked, passed))
        assert 0 <= passed <= checked <= candidates
        progress.append((candidates, checked, passed))

    kwargs = dict(stopping=Mock(return_value=False), verify=Mock(return_value=True),
                  report=report, checkout=Mock(return_value=2.15), excluded=set())

    def run():
        return scan.scan_one(cfg, client, **kwargs)

    yield SimpleNamespace(cfg=cfg, client=client, items=items, steam=steam, analyzer=analyzer,
                          fetch=fetch, filter_rows=filter_rows, pick=pick, lock=lock,
                          progress=progress, kwargs=kwargs, run=run)
    forbidden.assert_not_called()


def test_first_pass_hands_off_once_with_full_strategy_and_actual_spend(batch, capsys, caplog):
    b = batch
    b.cfg["pipeline"]["target_balance"] = 225.00
    original = deepcopy(b.cfg)
    b.pick.return_value = b.items[1], {1}
    assert b.run() is True
    assert b.cfg == original
    b.fetch.assert_called_once()
    cfg, = b.fetch.call_args.args
    assert cfg == {**original, "pipeline": {**original["pipeline"], "target_balance": 210.00},
                   "_decision_accumulated_spend": 205.89}
    b.filter_rows.assert_called_once_with(b.fetch.return_value, cfg)
    b.pick.assert_called_once()
    rows, used, steam, analyzer, stopping = b.pick.call_args.args
    assert rows == b.items and used == cfg and steam is b.steam and analyzer is b.analyzer
    assert stopping is b.kwargs["stopping"]
    assert b.pick.call_args.kwargs["buff_client"] is b.client
    assert b.pick.call_args.kwargs["capture_decisions"] is False
    assert b.pick.call_args.kwargs["is_policy_current"]() is True
    scan.StabilityAnalyzer.assert_called_once_with(usd_to_cny=USD_TO_CNY_DEFAULT)
    b.lock.assert_called_once()
    client, chosen, used, target, acc, stop, append = b.lock.call_args.args
    assert client is b.client and chosen is b.items[1] and used == cfg
    assert (target, acc, stop) == (210.00, 205.89, stopping)
    assert b.lock.call_args.kwargs["managed_single"] is b.kwargs["checkout"]
    assert b.lock.call_args.kwargs["is_policy_current"]() is True
    with pytest.raises(RuntimeError):
        append({"price": 2.15})
    b.kwargs["checkout"].assert_not_called()  # only the real lock may invoke it
    assert b.kwargs["excluded"] == {1}
    assert b.progress[0] == (4, 0, 0) and b.progress[-1] == (4, 2, 1)
    assert "sensitive-marker" not in caplog.text + str(capsys.readouterr())


@pytest.mark.parametrize("skip", [None, steps.SKIP_PAYMENT_UNAVAILABLE, steps.SKIP_NO_FAILED,
                                   steps.SKIP_VERIFICATION_FAILED, steps.TARGET_REACHED])
def test_no_order_skips_stay_excluded_and_keep_original_ranking(batch, skip):
    b = batch
    b.kwargs["excluded"].update({1, 77})
    seen = []

    def pick(rows, *args, exclude_goods_ids, **kwargs):
        assert rows == b.items
        seen.append(set(exclude_goods_ids))
        return next(row for row in rows if row["goods_id"] not in exclude_goods_ids), set()

    b.pick.side_effect = pick
    b.lock.side_effect = [skip, 4.11]
    assert b.run() is True
    assert seen == [{1, 77}, {1, 2, 77}]
    assert b.kwargs["excluded"] == {1, 2, 77}
    assert b.progress[-1] == (4, 2, 2)
    b.fetch.assert_called_once()
    b.filter_rows.assert_called_once()


def test_real_filter_and_picker_keep_top_n_sell_pressure_discount_and_cooldowns(batch, monkeypatch):
    b = batch
    monkeypatch.setattr(scan, "filter_iflow_rows", steps.filter_iflow_rows)
    monkeypatch.setattr(scan, "pick_stable_item", steps.pick_stable_item)
    b.cfg["pipeline"].update(iflow_top_n=4, exclude_keywords=["excluded"])
    b.fetch.return_value = [SimpleNamespace(
        name="excluded" if i == 1 else f"Challengers {i}", app_id=570 if i == 3 else 730,
        platform=f"https://buff.163.com/goods/{i}", min_price="2.00", sell_ratio=0.1,
        steam_link="", volume=500) for i in range(1, 6)]
    b.steam.fetch_history.return_value = {"history": []}
    monkeypatch.setattr(steps, "steam_volume_24h", lambda *_: 300)
    monkeypatch.setattr(steps, "_fetch_steam_sell_data", Mock(side_effect=[
        (dict(sell_orders=[(5, 9999)], smart_price=5), None),
        (dict(sell_orders=[(2, 1)], smart_price=2), None)]))
    assert b.run() is False
    assert b.steam.fetch_history.call_args_list == [
        call("Challengers 2", return_currency=True), call("Challengers 4", return_currency=True)]
    assert steps.jittered_sleep.call_args_list == [call(5.0), call(2.5), call(5.0)]
    assert b.kwargs["excluded"] == {2, 4}
    assert b.progress[-1] == (2, 2, 0)
    b.lock.assert_not_called()


def test_empty_and_already_excluded_never_lock(batch):
    b = batch
    b.filter_rows.return_value = []
    assert b.run() is False
    assert b.progress[-1] == (0, 0, 0)
    b.filter_rows.return_value = b.items
    b.kwargs["excluded"].update(range(1, 5))
    assert b.run() is False
    b.pick.assert_not_called()
    b.lock.assert_not_called()


@pytest.mark.parametrize("gate,value", [("stopping", True), ("verify", False)])
def test_closed_gate_before_fetch_and_after_pick(batch, gate, value):
    b = batch
    gate_fn = b.kwargs[gate]
    original = gate_fn.return_value
    gate_fn.return_value = value
    assert b.run() is False
    b.fetch.assert_not_called()
    gate_fn.return_value = original

    def close(*args, **kwargs):
        gate_fn.return_value = value
        return b.items[0], set()

    b.pick.side_effect = close
    assert b.run() is False
    b.pick.assert_called_once()
    b.lock.assert_not_called()


@pytest.mark.parametrize("stage", ["verify", "stopping", "fetch", "filter_rows", "pick", "report", "lock"])
def test_exceptions_escape_unchanged(batch, stage):
    error = RuntimeError("halt")
    if stage == "report":
        batch.kwargs[stage] = Mock(side_effect=error)
    else:
        (batch.kwargs[stage] if stage in batch.kwargs else getattr(batch, stage)).side_effect = error
    with pytest.raises(RuntimeError) as caught:
        batch.run()
    assert caught.value is error
    assert batch.lock.call_count <= 1


@pytest.mark.parametrize("error", [Unresolved("cashier"), steps.PurchaseOrderCreatedPending("pending"),
                                   steps.PurchaseWriteResultUnknown("unknown"),
                                   steps.PurchaseCoolingDown("cooldown")])
def test_unresolved_is_never_a_skip_or_retry(batch, error):
    batch.lock.side_effect = error
    with pytest.raises(type(error)) as caught:
        batch.run()
    assert caught.value is error
    batch.lock.assert_called_once()
    assert not batch.kwargs["excluded"]


@pytest.mark.parametrize("result", [steps.TIME_WINDOW_CLOSED, steps.POLICY_CHANGED])
def test_interrupted_is_not_a_listing_failure(batch, result):
    batch.lock.return_value = result
    assert batch.run() is False
    batch.lock.assert_called_once()
    assert not batch.kwargs["excluded"]


@pytest.mark.parametrize("result", [True, False, "2.15", -1, 0, 2.151, float("nan"), 4.12, object()])
def test_ambiguous_or_over_budget_result_cannot_be_retried(batch, result):
    batch.lock.return_value = result
    with pytest.raises(ValueError):
        batch.run()
    batch.lock.assert_called_once()
    assert not batch.kwargs["excluded"]


@pytest.mark.parametrize("section,name,value", [
    ("buff", "game", "dota2"), ("buff", "pay_method", "wechat"),
    ("iflow", "execution_platform", "C5"), ("iflow", "platforms", "C5"),
    ("_buy_run", "account_id", " "), ("_buy_run", "run_id", 123),
    ("pipeline", "target_balance", 209.99), ("pipeline", "sell_pressure_threshold", None),
    ("_buy_run", "run_id", ""), ("_buy_run", "completed", True),
    ("_buy_run", "spent_minor", True), ("_buy_run", "remaining_minor", 412),
    ("_buy_run", "budget_minor", 21001), ("_buy_run", "requires_authorization", True),
    ("pipeline", "max_discount", None), ("pipeline", "max_final_cost_ratio", 0.81),
    ("_strategy_runtime", "buy", {}), ("kwargs", "checkout", None),
])
def test_invalid_input_cannot_fall_back_to_unmanaged_flow(batch, section, name, value):
    (batch.kwargs if section == "kwargs" else batch.cfg[section])[name] = value
    with pytest.raises(ValueError):
        batch.run()
    batch.fetch.assert_not_called()
    batch.lock.assert_not_called()


@pytest.mark.parametrize("mutation", [dict(app_id=570), dict(game="dota2"),
                                      dict(execution_platform="C5"), dict(goods_id=99)])
def test_conflicting_pick_identity_never_reaches_lock(batch, mutation):
    batch.items[0].update(mutation)
    with pytest.raises(ValueError):
        batch.run()
    batch.lock.assert_not_called()


def test_real_picker_and_lock_reject_held_and_blocked_sellers_then_recheck_first_match(batch, monkeypatch):
    b = batch
    monkeypatch.setattr(scan, "pick_stable_item", steps.pick_stable_item)
    monkeypatch.setattr(scan, "lock_and_confirm_payment", steps.lock_and_confirm_payment)
    b.cfg["_strategy_runtime"]["buy"]["modules"] = {"guard.max_discount": {}}
    b.cfg["pipeline"]["safe_purchase_hard_qty_cap"] = 1
    b.steam.fetch_history.return_value = {"history": []}
    b.analyzer.analyze.return_value = dict(valid=True, is_stable=True)
    monkeypatch.setattr(steps, "steam_volume_24h", lambda *_: 300)
    monkeypatch.setattr(steps, "_fetch_steam_sell_data", Mock(return_value=(
        dict(sell_orders=[(5, 1)], smart_price=5), None)))
    monkeypatch.setattr(steps, "_adjust_ref_price_for_daily_high", lambda name, price, *a, **kw: price)
    monkeypatch.setattr(steps, "get_purchases", lambda: [dict(name="Challengers 1", _db_id=1)])
    monkeypatch.setattr(trading_ledger, "purchase_ledger_states", lambda ids: {1: {"sold": False}})
    monkeypatch.setattr(steps, "buyer_offer_available", lambda cfg: False)
    monkeypatch.setattr(buff_offer_support, "_read", lambda: {"seller-2": {}})
    monkeypatch.setattr(steps, "get_buff_auth_lock", nullcontext)
    monkeypatch.setattr(steps, "buff_activity_guard", nullcontext)
    monkeypatch.setattr(steps, "verify_payment_buyer", Mock())
    b.client.verify_session = Mock(return_value=True)
    b.client.prepare_single_buy = Mock(return_value={"success": True, "preview": {"ready": True}})
    b.client.get_sell_orders = Mock(side_effect=lambda gid, game: [
        dict(goods_id=gid, id=f"sale-{gid}", user_id=f"seller-{gid}", price="2.15")])

    def checkout(*, listing, refreshed, name, preview, market_price, can_create):
        assert listing == refreshed and listing["goods_id"] == 3
        assert name == "Challengers 3" and preview == {"ready": True} and market_price == 5
        assert can_create()
        return 2.15

    b.kwargs["checkout"].side_effect = checkout
    assert b.run() is True
    b.client.prepare_single_buy.assert_called_once_with("csgo", 3, "sale-3", "2.15")
    assert b.client.get_sell_orders.call_args_list == [
        call(1, "csgo"), call(2, "csgo"), call(3, "csgo"), call(3, "csgo")]
    assert b.kwargs["excluded"] == {1, 2}
    assert b.progress == [(4, 0, 0), (4, 1, 1), (4, 2, 2), (4, 3, 3)]
    assert steps.jittered_sleep.call_args_list == [call(2.5), call(2.5)]
    b.kwargs["checkout"].assert_called_once()


def test_duplicate_goods_never_reenter_after_a_skip(batch):
    b = batch
    b.filter_rows.return_value = [b.items[0], dict(b.items[0])]
    b.lock.return_value = None
    assert b.run() is False
    b.lock.assert_called_once()
    assert b.progress[-1] == (1, 1, 1)
    assert b.kwargs["excluded"] == {1}


def test_mismatched_client_channel_is_not_a_no_match(batch):
    batch.client.single_pay_method = 6
    with pytest.raises(ValueError):
        batch.run()
    batch.fetch.assert_not_called()


@pytest.mark.parametrize("guard", ["guard.held_same_item_guard", "guard.sell_pressure",
                                   "guard.max_discount", "buy.steam_sell_depth",
                                   "buy.buff_realtime_price", "action.buff_lock_pay"])
def test_missing_mandatory_guard_never_trades(batch, guard):
    batch.cfg["_strategy_runtime"]["buy"]["enabled_modules"].remove(guard)
    with pytest.raises(ValueError):
        batch.run()
    batch.fetch.assert_not_called()


def test_first_debit_returns_before_any_more_checks(batch):
    b = batch
    b.cfg["_buy_run"].update(spent_minor=0, count=0, remaining_minor=21000)

    b.kwargs["report"] = Mock(wraps=b.kwargs["report"])

    def committed(*args, **kwargs):
        assert args[3:5] == (210.00, 0.0)
        for key in ("stopping", "verify", "report"):
            b.kwargs[key].side_effect = AssertionError("post-charge gate")
        return 2.15

    b.lock.side_effect = committed
    assert b.run() is True
    b.pick.assert_called_once()
    b.lock.assert_called_once()
