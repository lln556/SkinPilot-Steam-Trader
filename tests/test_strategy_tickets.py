"""Synthetic tests for strategy tickets 04, 14, 15, and 17."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone

import pytest

from app import decision_buy, decision_preview, decision_records, strategy_engine as se
from app.config_schema import DEFAULTS
from utils.money import MAX_FINAL_COST_RATIO


def _isolated_config(monkeypatch, tmp_path, *, target_balance=500, exclude_keywords=None):
    state = copy.deepcopy(DEFAULTS)
    state["pipeline"]["target_balance"] = target_balance
    if exclude_keywords is not None:
        state["pipeline"]["exclude_keywords"] = list(exclude_keywords)
    monkeypatch.setattr(se, "STRATEGY_STORE_PATH", tmp_path / "strategies.json")
    monkeypatch.setattr(se, "USER_MODULE_STORE_PATH", tmp_path / "modules.json")
    monkeypatch.setattr(se, "load_app_config_validated", lambda: copy.deepcopy(state))

    def fake_save(data):
        state.clear()
        state.update(copy.deepcopy(data))

    monkeypatch.setattr(se, "save_app_config_validated", fake_save)
    return state


def _budget_decision_fixture(*, unit_price=10.0, baseline_budget=100.0, accumulated=0.0):
    evaluated_at = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    rows = [
        [(evaluated_at - timedelta(days=day)).strftime("%b %d %Y %H: +0"), 15.0 + (0.1 if day % 2 else -0.1), "20"]
        for day in range(29, 0, -1)
    ] + [
        [(evaluated_at - timedelta(hours=hour)).strftime("%b %d %Y %H: +0"), 15.0, "10"]
        for hour in range(12, 0, -1)
    ]
    strategy = se.get_strategy("system.buy.default")
    for step in strategy["steps"]:
        if step["module_id"] == "guard.target_balance":
            step["params"] = {"target_balance": baseline_budget}
        elif step["module_id"] == "guard.max_discount":
            step["params"] = {"max_discount": 0.90}
        elif step["module_id"] == "buy.basic_candidate_filter":
            step["params"] = {"steam_min_volume_24h": 50}
        elif step["module_id"] == "guard.purchase_hard_cap":
            step["params"] = {"safe_purchase_hard_qty_cap": 50}
        elif step["module_id"] == "guard.purchase_liquidity_cap":
            step["params"] = {"safe_purchase_liquidity_ratio": 0.2}
    cfg = copy.deepcopy(DEFAULTS)
    cfg["pipeline"]["target_balance"] = baseline_budget
    cfg["pipeline"]["max_discount"] = 0.90
    cfg["iflow"]["steam_min_volume_24h"] = 50
    cfg = se.apply_strategy_to_config(cfg, "buy", strategy_override=strategy)
    snap, modules = decision_records.snapshot_strategy(cfg, "buy")
    inputs = {
        "item": {
            "name": "Budget Test Skin",
            "market_hash_name": "Budget Test Skin",
            "goods_id": 777,
            "min_price": unit_price,
            "daily_volume": 200,
            "ratio": 0.76,
        },
        "candidate": {
            "rank": 1,
            "source_total": 50,
            "name_cn": "预算测试饰品",
            "has_buff_link": True,
        },
        "market": {
            "steam": {
                "available": True,
                "smart_price": 15.0,
                "sell_orders": [{"price": 15.0, "quantity": 5}],
                "currency": "CNY",
            },
            "buff": {
                "available": True,
                "lowest_price": unit_price,
                "count_at_lowest": 20,
                "orders": [{"price": unit_price, "quantity": 20}],
            },
            "history": {
                "available": True,
                "currency": "CNY",
                "rows": rows,
            },
        },
        "account": {
            "target_balance": baseline_budget,
            "accumulated_spend": accumulated,
            "held_same_name": 0,
        },
        "valuation": {"usd_to_cny": 7.2},
        "policy": {
            "price_tolerance": 0.5,
            "huge_profit_offset": 0.05,
            "max_final_cost_ratio": MAX_FINAL_COST_RATIO,
        },
    }
    return cfg, snap, modules, inputs, evaluated_at


# --- Ticket 04: Explicit zero budget must never fall back to previous positive value ---


def test_system_strategy_budget_transitions_zero_one_empty_negative(monkeypatch, tmp_path):
    state = _isolated_config(monkeypatch, tmp_path, target_balance=500)

    def submit(value):
        strategy = se.get_strategy("system.buy.default")
        for step in strategy["steps"]:
            if step["module_id"] == "guard.target_balance":
                step["params"] = {"target_balance": value}
        return se.save_strategy(strategy)

    # Empty string and None must fail without mutating existing budget 500
    for bad in ("", "   ", None, -1, -0.01):
        with pytest.raises(se.StrategyError):
            submit(bad)
        assert state["pipeline"]["target_balance"] == 500

    # Explicit 0 must persist as 0.0 and apply as 0.0
    saved_zero = submit(0)
    zero_step = next(s for s in saved_zero["steps"] if s["module_id"] == "guard.target_balance")
    assert zero_step["params"]["target_balance"] == 0.0
    assert state["pipeline"]["target_balance"] == 0.0
    effective_zero = se.apply_strategy_to_config(state, "buy")
    assert effective_zero["pipeline"]["target_balance"] == 0.0

    # Explicit 1 must persist as 1.0
    saved_one = submit(1)
    one_step = next(s for s in saved_one["steps"] if s["module_id"] == "guard.target_balance")
    assert one_step["params"]["target_balance"] == 1.0
    assert state["pipeline"]["target_balance"] == 1.0
    assert se.apply_strategy_to_config(state, "buy")["pipeline"]["target_balance"] == 1.0


def test_custom_strategy_zero_budget_activates_without_falling_back_to_500(monkeypatch, tmp_path):
    state = _isolated_config(monkeypatch, tmp_path, target_balance=500)

    def make_custom(value):
        draft = copy.deepcopy(se.get_strategy("system.buy.default"))
        draft["id"] = "custom.buy.budget_test"
        draft["name"] = "预算测试策略"
        draft["origin"] = "custom"
        draft["readonly"] = False
        for step in draft["steps"]:
            if step["module_id"] == "guard.target_balance":
                step["params"] = {"target_balance": value}
        return draft

    for bad in ("", None, -5):
        with pytest.raises(se.StrategyError):
            se.save_strategy(make_custom(bad))

    saved_zero = se.save_strategy(make_custom(0))
    se.activate_strategy(saved_zero["id"], risk_confirmed=True)
    effective = se.apply_strategy_to_config(state, "buy")
    assert effective["pipeline"]["target_balance"] == 0.0

    saved_one = se.save_strategy(make_custom(1))
    effective_one = se.apply_strategy_to_config(state, "buy")
    assert effective_one["pipeline"]["target_balance"] == 1.0


def test_zero_budget_blocks_new_buys_with_zero_quantity():
    plan = decision_buy.compute_purchase_limit(
        lowest_price=10.0,
        count_at_lowest=5,
        daily_volume=100,
        target_balance=0.0,
        accumulated_spend=0.0,
        held_same_name=0,
        hard_cap_enabled=True,
        liquidity_cap_enabled=False,
        low_price_guard_enabled=False,
        held_same_guard_enabled=False,
        target_balance_enabled=True,
    )
    assert plan["status"] == "wait"
    assert plan["affordable_quantity"] == 0
    assert plan["planned_quantity"] == 0


# --- Ticket 14: Preview recalculates with temporary budget ---


def test_preview_recalculates_budget_wait_and_boundary(monkeypatch, tmp_path):
    cfg, snap, modules, inputs, evaluated_at = _budget_decision_fixture(
        unit_price=10.0, baseline_budget=100.0, accumulated=0.0
    )
    budget_idx = next(
        i for i, step in enumerate(snap["steps"]) if step["module_id"] == "guard.target_balance"
    )
    original_eval = decision_buy.evaluate(copy.deepcopy(inputs), copy.deepcopy(snap), evaluated_at, modules=modules)
    assert original_eval["status"] == "pass"

    record = {
        "id": "rec-budget-1",
        "kind": "buy",
        "schema_version": decision_records.SCHEMA_VERSION,
        "rules_version": __import__("app.decision_versions", fromlist=["rules_version"]).rules_version("buy"),
        "strategy": snap,
        "modules": modules,
        "inputs": inputs,
        "evaluated_at": evaluated_at.timestamp(),
        "result": original_eval,
    }
    monkeypatch.setattr(decision_preview, "get_record", lambda rid: copy.deepcopy(record))
    monkeypatch.setattr(se, "save_app_config_validated", lambda *_a, **_k: pytest.fail("preview must not save config"))
    monkeypatch.setattr(se, "activate_strategy", lambda *_a, **_k: pytest.fail("preview must not activate"))

    # Temporary budget 5 on a 10 CNY item -> wait, planned_quantity 0
    compared = decision_preview.compare({
        "record_id": "rec-budget-1",
        "params": {str(budget_idx): {"target_balance": 5}},
    })
    assert compared["ok"] is True
    assert compared["original"]["status"] == "pass"
    assert compared["preview"]["status"] == "wait"
    preview_budget_step = compared["preview"]["steps"][budget_idx]
    assert preview_budget_step["status"] == "wait"
    assert preview_budget_step["threshold"] == 5.0
    assert preview_budget_step["actual"]["target_balance"] == 5.0
    assert preview_budget_step["actual"]["affordable_quantity"] == 0
    assert preview_budget_step["actual"]["planned_quantity"] == 0
    assert any(p["key"] == "target_balance" and p["before"] == 100.0 and p["after"] == 5.0 for p in compared["changed_params"])
    assert any(o["module_id"] == "guard.target_balance" and o["before_status"] == "pass" and o["after_status"] == "wait" for o in compared["changed_outcomes"])

    # Temporary budget 0 -> wait, planned_quantity 0
    compared_zero = decision_preview.compare({
        "record_id": "rec-budget-1",
        "params": {str(budget_idx): {"target_balance": 0}},
    })
    assert compared_zero["preview"]["status"] == "wait"
    assert compared_zero["preview"]["steps"][budget_idx]["actual"]["target_balance"] == 0.0
    assert compared_zero["preview"]["steps"][budget_idx]["actual"]["planned_quantity"] == 0

    # Accumulated spend boundary: spent 15, unit 10 -> budget 25 passes (qty 1), budget 24.99 waits (qty 0)
    record["inputs"]["account"]["accumulated_spend"] = 15.0
    exact = decision_preview.compare({
        "record_id": "rec-budget-1",
        "params": {str(budget_idx): {"target_balance": 25}},
    })
    assert exact["preview"]["status"] == "pass"
    assert exact["preview"]["steps"][budget_idx]["actual"]["affordable_quantity"] == 1
    assert exact["preview"]["steps"][budget_idx]["actual"]["planned_quantity"] == 1

    short = decision_preview.compare({
        "record_id": "rec-budget-1",
        "params": {str(budget_idx): {"target_balance": 24.99}},
    })
    assert short["preview"]["status"] == "wait"
    assert short["preview"]["steps"][budget_idx]["actual"]["affordable_quantity"] == 0
    assert short["preview"]["steps"][budget_idx]["actual"]["planned_quantity"] == 0


# --- Ticket 15: Explicit empty exclude_keywords list persists ---


def test_explicit_empty_exclude_keywords_persists_for_system_and_custom(monkeypatch, tmp_path):
    state = _isolated_config(monkeypatch, tmp_path, target_balance=500, exclude_keywords=["印花"])

    system = se.get_strategy("system.buy.default")
    for step in system["steps"]:
        if step["module_id"] == "buy.exclude_keywords":
            step["params"] = {"exclude_keywords": []}
    saved_sys = se.save_strategy(system)
    sys_kw = next(s for s in saved_sys["steps"] if s["module_id"] == "buy.exclude_keywords")
    assert sys_kw["params"]["exclude_keywords"] == []
    assert state["pipeline"]["exclude_keywords"] == []
    assert se.apply_strategy_to_config(state, "buy")["pipeline"]["exclude_keywords"] == []

    # Restore default in shared config, then verify custom strategy explicit [] overrides it
    state["pipeline"]["exclude_keywords"] = ["印花"]
    custom = copy.deepcopy(se.get_strategy("system.buy.default"))
    custom["id"] = "custom.buy.no_kw"
    custom["origin"] = "custom"
    custom["readonly"] = False
    for step in custom["steps"]:
        if step["module_id"] == "buy.exclude_keywords":
            step["params"] = {"exclude_keywords": []}
    saved_custom = se.save_strategy(custom)
    se.activate_strategy(saved_custom["id"], risk_confirmed=True)
    hydrated = next(s for s in se.get_strategy_payload()["strategies"] if s["id"] == saved_custom["id"])
    kw_step = next(s for s in hydrated["steps"] if s["module_id"] == "buy.exclude_keywords")
    assert kw_step["params"]["exclude_keywords"] == []
    assert se.apply_strategy_to_config(state, "buy")["pipeline"]["exclude_keywords"] == []


# --- Ticket 17: Payload exposes canonical effective context ---


def test_strategy_payload_exposes_effective_context_with_zero_budget_and_hard_cap(monkeypatch, tmp_path):
    _isolated_config(monkeypatch, tmp_path, target_balance=0, exclude_keywords=[])
    payload = se.get_strategy_payload()
    ctx = payload["effective_context"]
    assert ctx["target_balance"] == 0.0
    assert ctx["max_final_cost_ratio"] == pytest.approx(MAX_FINAL_COST_RATIO)
    assert ctx["exclude_keywords"] == []
    assert ctx["platforms"] == "buff"
    assert ctx["game"] == "csgo"
    assert "schedule" in ctx
