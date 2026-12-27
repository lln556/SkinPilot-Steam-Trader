import pytest

from app.config_schema import get_app_config
from app.decision_buy import evaluate
from utils.money import final_cost_check, minimum_proceeds_minor


@pytest.mark.parametrize("price,expected", [(3.08, 385), (3.09, 387), (1.01, 127), (80, 10000)])
def test_final_cost_includes_equality_and_rounds_proceeds_up(price, expected):
    assert minimum_proceeds_minor(price, .8) == expected
    assert minimum_proceeds_minor(price, .8, 7) == (expected + 6) // 7


@pytest.mark.parametrize("invalid", [0, -1, None, "nan", float("inf")])
def test_invalid_cost_or_rate_blocks_pricing(invalid):
    assert final_cost_check(invalid, 100, .8)[0] == "unavailable"
    with pytest.raises(ValueError):
        minimum_proceeds_minor(1.00, .8, invalid)


def test_policy_cannot_be_weakened_and_can_be_stricter():
    for value, expected in ((.9, .8), (.7, .7), (0, .8), (float("nan"), .8)):
        cfg = get_app_config({"app": {"pipeline": {"max_final_cost_ratio": value}}})
        assert cfg["pipeline"]["max_final_cost_ratio"] == expected


def test_hard_cap_with_disabled_estimate_and_minimum_fees():
    assert final_cost_check(.20, .30, .8)[0] == "reject"
    assert final_cost_check(3.08, 4.42, .8)[0] == "pass"
    assert final_cost_check(3.09, 4.42, .8)[0] == "reject"
    strategy = {"steps": [{"module_id": "buy.steam_sell_depth"}, {"module_id": "buy.buff_realtime_price"}]}
    inputs = {"policy": {"max_final_cost_ratio": .8, "price_tolerance": .5},
              "item": {"min_price": 3.08},
              "market": {"steam": {"smart_price": 4.42, "sell_orders": [[4.42, 5]]},
                         "buff": {"available": True, "lowest_price": 3.09, "count_at_lowest": 1,
                                  "orders": [[3.09, 1]]}}}
    result = evaluate(inputs, strategy, 1793260800)
    assert result["status"] == "reject", result
    assert "扣费后成本率" in result["steps"][-1]["reason"]
