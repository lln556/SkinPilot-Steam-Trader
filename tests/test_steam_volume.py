from datetime import datetime, timezone

import pytest

from app import decision_buy as buy

NOW = datetime(2026, 12, 16, 9, tzinfo=timezone.utc)
ROWS = [
    ["Dec 15 2026 09: +0", 1, 10000],
    ["Dec 15 2026 10: +0", 1, "150"],
    ["Dec 15 2026 18: +0800", 1, "150"],
    ["Dec 16 2026 09: +0", 1, "50"],
    ["Dec 16 2026 10: +0", 1, 10000],
    ["bad", 1, 10000],
    ["Dec 16 2026 07: +0", 1, -1],
    ["Dec 16 2026 08: +0", 1, "1.2"],
]


@pytest.mark.parametrize("rows,expected", [(ROWS, 200), ([], None), ([ROWS[0]], None),
                                           ([ROWS[-1]], None), ([ROWS[3]], 50)])
def test_steam_volume_counts_each_valid_hour_once(rows, expected):
    assert buy.steam_volume_24h(rows, NOW) == expected


@pytest.mark.parametrize("rows,status", [(ROWS, "pass"), ([ROWS[3]], "reject"), ([], "unavailable")])
def test_preview_recomputes_volume_before_sell_pressure(rows, status):
    strategy = {"steps": [
        {"module_id": "buy.basic_candidate_filter"},
        {"module_id": "buy.steam_sell_depth"},
        {"module_id": "guard.sell_pressure", "params": {"sell_pressure_threshold": 1}},
    ]}
    inputs = {
        "item": {"name": "Case", "min_price": 1, "goods_id": 1, "daily_volume": 99999, "steamdt_volume": 20},
        "candidate": {"has_buff_link": True},
        "policy": {"steam_min_volume_24h": 200},
        "market": {"history": {"rows": rows, "available": bool(rows)},
                   "steam": {"smart_price": 2, "sell_orders": [[2, 100]]}},
    }
    result = buy.evaluate(inputs, strategy, NOW)
    assert result["status"] == status
    assert result["steps"][0]["status"] == status
    assert inputs["item"]["daily_volume"] == 99999
    if status == "pass":
        assert result["steps"][2]["actual"] == .5
    else:
        assert result["steps"][1]["status"] == "not_run"
