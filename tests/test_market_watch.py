"""Offline market-only scans: real strategy, SteamDT projection, merge and filter."""
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import accounts, database, decision_records, pipeline_steps
from app import strategy_engine as engine
from app.config_schema import DEFAULTS
from app.services import market_watch as watch
from steamdt import fetcher


def _item(gid, rate=None, *, name="Challengers", app=730, bid=0.95):
    quote = {"platformEnum": "BUFF", "linkUrl": f"https://buff.163.com/goods/{gid}",
             "price": 2, "purchaseRate": bid}
    if rate is not None:
        quote["sellRate"] = rate
    return {"marketHashName": f"{name} {gid}", "appId": app,
            "platformList": [quote, {"platformEnum": "STEAM", "price": 3}]}


@pytest.fixture
def market(monkeypatch):
    config = deepcopy(DEFAULTS)
    config["iflow"].update(min_price=1, max_price=3)
    config["pipeline"].update(max_discount=0.90, retry_interval_seconds=731)
    config["strategies"]["active_buy_strategy_id"] = "custom.buy.first"
    second = deepcopy(engine.SYSTEM_STRATEGIES[0])
    second.update(id="custom.buy.second", origin="custom", readonly=False)
    steps = {s["module_id"]: s for s in second["steps"]}
    steps["guard.max_discount"]["params"] = {"max_discount": 0.78}
    steps["buy.exclude_keywords"]["params"] = {"exclude_keywords": ["excluded"]}
    first = deepcopy(second)
    first["id"] = "custom.buy.first"
    next(s for s in first["steps"] if s["module_id"] == "guard.max_discount")["params"]["max_discount"] = 0.9
    strategies = [first, second]
    monkeypatch.setattr(engine, "_strategy_store", lambda: {"strategies": strategies})
    monkeypatch.setattr(engine, "_module_store", lambda: {"modules": []})
    monkeypatch.setattr(watch, "load_app_config_validated", lambda: config)
    # 14:00 UTC is 22:00 in the configured Shanghai timezone.
    stamp = int(datetime(2026, 12, 27, 14, tzinfo=timezone.utc).timestamp())
    monkeypatch.setattr(watch, "time", SimpleNamespace(time=lambda: stamp + 0.9))
    rows = []
    ranking = Mock(return_value={"success": True, "data": rows})
    monkeypatch.setattr(fetcher, "fetch_ranking", ranking)
    forbidden = Mock(side_effect=AssertionError("unexpected side effect"))
    for obj, names in (
        (engine, ("activate_strategy", "save_strategy", "save_app_config_validated")),
        (fetcher.http, ("post", "get")),
        (database, ("get_engine", "get_session")),
        (accounts, ("get_current_account",)),
        (decision_records, ("capture_decision",)),
        (pipeline_steps, ("get_state", "set_status", "begin_checkout", "lock_and_confirm_payment")),
        (pipeline_steps.SteamClient, ("fetch_history",)),
    ):
        for name in names:
            monkeypatch.setattr(obj, name, forbidden)
    yield SimpleNamespace(config=config, steps=steps, strategies=strategies, sid=second["id"],
                          stamp=stamp, ranking=ranking, rows=rows)
    forbidden.assert_not_called()


def test_exact_strategy_dedup_basic_filters_and_strict_entry_cost(market):
    before = deepcopy((market.config, market.strategies))
    # Derived cost 2 * 1.15 / 3 passes. Never multiply SteamDT ratios by fees again.
    market.rows.extend([_item(1), _item(2, 0.7799), _item(3, 0.78), _item(4, 0.81),
                        _item(5, 0.4, name="excluded"), _item(6, 0.3, app=570)])
    result = watch.scan_market(market.sid)
    assert result == dict(state="filtered", started_at=market.stamp, candidates=6,
                          checked=4, passed=2, retry_interval=731, max_discount=0.78,
                          max_final_cost_ratio=0.8)
    assert type(result["started_at"]) is int
    assert market.ranking.call_count == 2
    assert all(call.args[0].platform_list == ["BUFF"] for call in market.ranking.call_args_list)
    assert (market.config, market.strategies) == before


def test_buy_sort_uses_purchase_ratio_and_final_cap_is_not_an_entry_test(market):
    market.config["iflow"]["sort_by"] = "buy"
    market.config["pipeline"]["max_final_cost_ratio"] = 0.65
    market.rows.append(_item(1, 0.99, bid=0.75))
    result = watch.scan_market(market.sid)
    assert result["passed"] == 1 and result["max_final_cost_ratio"] == 0.65


@pytest.mark.parametrize("start,end,waiting", [(8, 22, True), (23, 7, True),
                                               (22, 7, False), (9, 9, False)])
def test_schedule_uses_configured_timezone_and_original_delays(market, start, end, waiting):
    market.config["pipeline"].update(start_time_limit_enabled=True,
                                     start_time_hour=start, end_time_hour=end)
    result = watch.scan_market(market.sid)
    assert result["state"] == ("waiting" if waiting else "empty")
    assert result["retry_interval"] == (60 if waiting else 731)
    assert result["candidates"] == result["checked"] == result["passed"] == 0
    assert market.ranking.call_count == (0 if waiting else 2)


@pytest.mark.parametrize("name,checked", [("excluded", 0), ("Challengers", 1)])
def test_no_hits_is_not_an_empty_market(market, name, checked):
    market.rows.append(_item(1, 0.78, name=name))
    result = watch.scan_market(market.sid)
    assert result["state"] == "filtered" and result["candidates"] == 1
    assert result["checked"] == checked and result["passed"] == 0


def test_fetch_error_is_not_a_zero_or_partial_result(market):
    market.ranking.side_effect = [{"success": True, "data": [_item(1)]},
                                  fetcher.SteamDTFetchError("unavailable")]
    with pytest.raises(fetcher.SteamDTFetchError):
        watch.scan_market(market.sid)


@pytest.mark.parametrize("sid", [None, "", " ", "missing", "system.sell.pause"])
def test_no_implicit_strategy(market, sid):
    with pytest.raises(ValueError):
        watch.scan_market(sid)
    market.ranking.assert_not_called()


def test_unreadable_or_duplicate_strategy_never_falls_back(market, monkeypatch):
    market.strategies.append(deepcopy(market.strategies[-1]))
    with pytest.raises(ValueError):
        watch.scan_market(market.sid)
    monkeypatch.setattr(engine, "_strategy_store", Mock(side_effect=engine.StrategyError("invalid")))
    with pytest.raises(engine.StrategyError):
        watch.scan_market(market.sid)
    market.ranking.assert_not_called()


@pytest.mark.parametrize("value", [None, False, True, 0, -0.3, 1.01, "NaN", "inf", "invalid"])
def test_invalid_strategy_threshold_cannot_inherit_saved_threshold(market, value):
    market.steps["guard.max_discount"]["params"]["max_discount"] = value
    with pytest.raises(ValueError):
        watch.scan_market(market.sid)
    market.ranking.assert_not_called()


@pytest.mark.parametrize("section,key,value", [
    ("pipeline", "max_final_cost_ratio", float("nan")), ("pipeline", "max_final_cost_ratio", 0.81),
    ("pipeline", "retry_interval_seconds", 0), ("pipeline", "retry_interval_seconds", True),
    ("pipeline", "retry_interval_seconds", 2.1), ("buff", "game", "dota2"),
    ("iflow", "execution_platform", "C5"), ("iflow", "platforms", "C5"),
    ("iflow", "sort_by", "invalid"),
])
def test_bad_policy_or_wrong_market_is_not_zero_hits(market, section, key, value):
    market.config[section][key] = value
    with pytest.raises(ValueError):
        watch.scan_market(market.sid)
    market.ranking.assert_not_called()


def test_nonpositive_or_nonfinite_ratios_never_pass(market):
    for i, rate in enumerate(["nan", "inf", "-inf", "invalid", 0, -1, False], 1):
        item = _item(i, rate)
        item["platformList"].pop()  # No Steam price available for parser recovery.
        market.rows.append(item)
    with pytest.raises(ValueError):
        watch.scan_market(market.sid)
    market.rows.append(_item(8, 0.77))
    result = watch.scan_market(market.sid)
    assert result["checked"] == 8 and result["passed"] == 1


@pytest.mark.parametrize("change", [{"enabled": False}, {"enabled": "false"}, {"params": []}, {"params": {}}])
def test_missing_or_malformed_entry_guard_cannot_inherit_other_strategy(market, change):
    market.steps["guard.max_discount"].update(change)
    with pytest.raises(ValueError):
        watch.scan_market(market.sid)
    market.ranking.assert_not_called()


def test_never_accept_strategy_resolution_drift(market, monkeypatch):
    monkeypatch.setattr(watch, "apply_strategy_to_config", lambda *a, **k: market.config)
    with pytest.raises(ValueError):
        watch.scan_market(market.sid)
    market.ranking.assert_not_called()


def test_top_n_applies_to_global_ranking_before_keyword_filter(market):
    market.steps["buy.steamdt_top_n"]["params"] = {"iflow_top_n": 1}
    market.rows.extend([_item(1, 0.71), _item(2, 0.70, name="excluded")])
    result = watch.scan_market(market.sid)
    assert result["candidates"] == 2 and result["checked"] == result["passed"] == 0


def test_fetch_and_filter_see_only_the_requested_active_id_in_memory(market, monkeypatch):
    fetch = Mock(wraps=watch.fetch_iflow_rows)
    select = Mock(wraps=watch.filter_iflow_rows)
    monkeypatch.setattr(watch, "fetch_iflow_rows", fetch)
    monkeypatch.setattr(watch, "filter_iflow_rows", select)
    market.rows.append(_item(1))
    watch.scan_market(market.sid)
    cfg = fetch.call_args.args[0]
    assert select.call_args.args[1] is cfg
    assert cfg["strategies"]["active_buy_strategy_id"] == market.sid
    assert cfg["_strategy_runtime"]["buy"]["active_strategy_id"] == market.sid
    assert market.config["strategies"]["active_buy_strategy_id"] == "custom.buy.first"
