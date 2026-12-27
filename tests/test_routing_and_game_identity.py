"""Synthetic tests for game identity isolation (ticket 07) and platform routing (ticket 12)."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app import pipeline_steps as steps
from app.services.iflow_client import IflowClient, fetch_iflow_rows
from app.services.price_comparison import _candidate, compare_prices
from steamdt import fetcher
from steamdt.models import SteamDTRow


def _cfg(**overrides):
    base = {
        "iflow": {"min_price": 1, "max_price": 2, "platforms": "buff", "sort_by": "sell"},
        "buff": {"game": "csgo"},
        "pipeline": {"exclude_keywords": [], "iflow_top_n": 0, "max_discount": 0.9, "max_final_cost_ratio": 0.8},
    }
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            base[key] = {**base[key], **value}
        else:
            base[key] = value
    return base


def _raw_item(
    name="AK-47 | Redline",
    *,
    app_id=730,
    include_app_id=True,
    buff_price=10,
    buff_link="https://buff.163.com/goods/123",
    c5_price=8,
    c5_link="https://c5.example/sku/456",
    steam_price=16,
    steam_app_id=730,
    include_buff=True,
    include_c5=True,
    include_steam=True,
    extra=None,
):
    plist = []
    if include_buff:
        entry = {"platformEnum": "BUFF", "sellNum": 2}
        if buff_price is not None:
            entry["price"] = buff_price
        if buff_link is not None:
            entry["linkUrl"] = buff_link
        plist.append(entry)
    if include_c5:
        entry = {"platformEnum": "C5", "sellNum": 3}
        if c5_price is not None:
            entry["price"] = c5_price
        if c5_link is not None:
            entry["linkUrl"] = c5_link
        plist.append(entry)
    if include_steam:
        steam_entry = {"platformEnum": "STEAM", "price": steam_price, "biddingPrice": 14}
        if steam_app_id is not None:
            steam_entry["linkUrl"] = f"https://steamcommunity.com/market/listings/{steam_app_id}/{name}"
        plist.append(steam_entry)
    payload = {
        "marketHashName": name,
        "name": "测试饰品",
        "updateTime": "1788100000",
        "steamUpdateTime": 1788099800,
        "transactionCount": 100,
        "platformPrice": c5_price if (include_c5 and c5_price is not None) else (buff_price or 0),
        "sellRate": 0.575,
        "purchaseRate": 0.65,
        "platformList": plist,
    }
    if include_app_id:
        payload["appId"] = app_id
    if extra:
        payload.update(extra)
    return payload


def _fetch_and_filter(raw_items, *, source="BUFF-C5", cfg=None):
    effective_cfg = cfg if cfg is not None else _cfg(iflow={"platforms": source})
    with patch.object(fetcher, "fetch_ranking", return_value={"success": True, "data": raw_items}):
        rows = IflowClient().fetch({"platforms": source})
    return rows, steps.filter_iflow_rows(rows, effective_cfg)


def test_source_order_does_not_change_buff_candidate_price_or_link():
    raw = [_raw_item(buff_price=10, c5_price=8)]
    _, buff_first = _fetch_and_filter(raw, source="BUFF-C5")
    _, c5_first = _fetch_and_filter(raw, source="C5-BUFF")

    assert len(buff_first) == 1
    assert len(c5_first) == 1
    for key in ("name", "min_price", "goods_id", "platform", "ratio", "app_id", "game", "execution_platform", "external_id"):
        assert buff_first[0][key] == c5_first[0][key]
    assert buff_first[0]["min_price"] == 10.0
    assert buff_first[0]["goods_id"] == 123
    assert buff_first[0]["platform"] == "https://buff.163.com/goods/123"
    assert buff_first[0]["app_id"] == 730
    assert buff_first[0]["game"] == "csgo"
    assert buff_first[0]["execution_platform"] == "BUFF"
    assert buff_first[0]["external_id"] == "123"
    assert set(buff_first[0]["platform_quotes"].keys()) == {"BUFF", "C5"}
    assert buff_first[0]["platform_quotes"]["C5"]["price"] == "8"
    assert buff_first[0]["platform_quotes"]["BUFF"]["price"] == "10"


def test_c5_only_quote_never_falls_back_to_buff_and_logs_missing_buff():
    raw = [_raw_item(include_buff=False, include_c5=True, c5_price=8)]
    logs = []
    with patch.object(fetcher, "fetch_ranking", return_value={"success": True, "data": raw}):
        rows = IflowClient().fetch({"platforms": "C5-BUFF"})
    filtered = steps.filter_iflow_rows(rows, _cfg(iflow={"platforms": "C5-BUFF"}), log_fn=lambda msg, lvl="info": logs.append(msg))

    assert len(rows) == 1
    assert rows[0].platform == ""
    assert float(rows[0].min_price or 0) == 0.0
    assert "C5" in rows[0].platform_quotes
    assert "BUFF" not in rows[0].platform_quotes
    assert filtered == []
    assert any("BUFF" in msg for msg in logs)


def test_buff_entry_missing_price_never_uses_c5_platform_price():
    raw = [_raw_item(buff_price=None, c5_price=8)]
    rows, filtered = _fetch_and_filter(raw, source="BUFF-C5")
    assert len(rows) == 1
    assert float(rows[0].min_price or 0) == 0.0
    assert filtered == []


def test_configured_non_buff_execution_platform_is_blocked():
    raw = [_raw_item()]
    cfg = _cfg(pipeline={"execution_platform": "C5"})
    with patch.object(fetcher, "fetch_ranking", return_value={"success": True, "data": raw}):
        rows = fetch_iflow_rows(cfg)
    assert steps.filter_iflow_rows(rows, cfg) == []


@pytest.mark.parametrize("bad_item", [
    _raw_item(app_id=570, steam_app_id=570),
    _raw_item(app_id=570, steam_app_id=730),
    _raw_item(app_id=730, steam_app_id=570),
    _raw_item(app_id=None, steam_app_id=730),
    _raw_item(app_id="", steam_app_id=730),
    _raw_item(include_app_id=False, include_steam=False),
    _raw_item(app_id=730, buff_link="https://buff.163.com/goods/123?game=dota2"),
    _raw_item(app_id=440, steam_app_id=440),
    _raw_item(app_id=730, steam_app_id=730, extra={"game": "dota2"}),
])
def test_unverified_missing_or_conflicting_external_games_are_rejected(bad_item):
    _, filtered = _fetch_and_filter([bad_item], source="BUFF-C5")
    assert filtered == []


def test_configured_dota2_or_invalid_game_blocks_all_candidates():
    raw = [_raw_item(app_id=570, steam_app_id=570), _raw_item(app_id=730, steam_app_id=730)]
    for bad_game in ("dota2", "570", "", None, "tf2"):
        cfg = _cfg(buff={"game": bad_game})
        _, filtered = _fetch_and_filter(raw, source="BUFF-C5", cfg=cfg)
        assert filtered == []
        internal_row = SimpleNamespace(
            name="Internal Item",
            min_price="10.00",
            sell_ratio="0.75",
            buy_ratio="0.75",
            platform="https://buff.163.com/goods/12345",
            steam_link="",
            volume="500",
        )
        assert steps.filter_iflow_rows([internal_row], cfg) == []


def test_same_name_and_external_id_across_570_and_730_do_not_collide_in_bands():
    dota_item = _raw_item(name="Shared Name", app_id=570, steam_app_id=570, buff_price=5, buff_link="https://buff.163.com/goods/123")
    cs2_item = _raw_item(name="Shared Name", app_id=730, steam_app_id=730, buff_price=10, buff_link="https://buff.163.com/goods/123")
    cfg = _cfg(iflow={"min_price": 1, "max_price": 2, "platforms": "C5-BUFF"})
    with patch.object(fetcher, "fetch_ranking", return_value={"success": True, "data": [dota_item, cs2_item]}):
        rows = fetch_iflow_rows(cfg)
    filtered = steps.filter_iflow_rows(rows, cfg)
    assert len(filtered) == 1
    assert filtered[0]["app_id"] == 730
    assert filtered[0]["game"] == "csgo"
    assert filtered[0]["min_price"] == 10.0


def test_steamdt_row_without_game_identity_is_rejected_while_internal_fixture_passes():
    unknowable_external = SteamDTRow(
        name="External Unknown",
        min_price="10.0",
        sell_ratio="0.75",
        platform="https://buff.163.com/goods/123",
        steam_link="",
    )
    assert steps.filter_iflow_rows([unknowable_external], _cfg()) == []

    explicit_null_internal = SimpleNamespace(
        name="Explicit Null",
        min_price="10.0",
        sell_ratio="0.75",
        platform="https://buff.163.com/goods/123",
        steam_link="",
        app_id=None,
    )
    assert steps.filter_iflow_rows([explicit_null_internal], _cfg()) == []

    normalized_internal = SimpleNamespace(
        name="Normalized Internal",
        min_price="10.0",
        sell_ratio="0.75",
        platform="https://buff.163.com/goods/123",
        steam_link="",
        volume="100",
    )
    passed = steps.filter_iflow_rows([normalized_internal], _cfg())
    assert len(passed) == 1
    assert passed[0]["app_id"] == 730
    assert passed[0]["game"] == "csgo"
    assert passed[0]["execution_platform"] == "BUFF"
    assert passed[0]["external_id"] == "123"


def test_price_comparison_rejects_conflicting_game_signals_and_null_appid(monkeypatch):
    assert _candidate(_raw_item(app_id=730, steam_app_id=570), "price") is None
    assert _candidate(_raw_item(app_id=570, steam_app_id=730), "price") is None
    assert _candidate(_raw_item(app_id=None, steam_app_id=730), "price") is None
    assert _candidate(_raw_item(app_id=730, buff_link="https://buff.163.com/goods/123?game=dota2"), "price") is None
    assert _candidate(_raw_item(include_app_id=False, steam_app_id=730, extra={"game": "dota2"}), "price") is None
    valid = _candidate(_raw_item(include_app_id=False, steam_app_id=730), "price")
    assert valid is not None

    rows = [
        _raw_item(name="CS2 Valid", app_id=730, steam_app_id=730, buff_price=10, c5_price=8, steam_price=16),
        _raw_item(name="Dota Mixed", app_id=570, steam_app_id=570, buff_price=5, c5_price=4, steam_price=16),
        _raw_item(name="Null Game", app_id=None, steam_app_id=730, buff_price=5, c5_price=4, steam_price=16),
    ]
    monkeypatch.setattr(
        fetcher.http,
        "post",
        lambda *a, **kw: SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"success": True, "data": rows},
        ),
    )
    for env_key in ("C5_APP_KEY", "ECO_PARTNER_ID", "ECO_PRIVATE_KEY_FILE"):
        monkeypatch.delenv(env_key, raising=False)
    result = compare_prices(_cfg())
    assert [item["name"] for item in result["items"]] == ["CS2 Valid"]
    assert result["items"][0]["app_id"] == 730
    assert result["items"][0]["game"] == "csgo"


def test_non_buff_host_with_embedded_buff_path_is_rejected():
    spoofed = _raw_item(buff_link="https://c5.example/?next=https://buff.163.com/goods/123")
    _, filtered = _fetch_and_filter([spoofed], source="BUFF-C5")
    assert filtered == []


def test_source_query_preserves_configured_platforms_and_decouples_execution():
    seen_payloads = []

    def fake_ranking(params, **kwargs):
        seen_payloads.append(params.to_payload())
        return {"success": True, "data": [_raw_item(buff_price=10, c5_price=8)]}

    with patch.object(fetcher, "fetch_ranking", side_effect=fake_ranking):
        rows_c5_first = IflowClient().fetch({"platforms": "C5-BUFF", "sale_plan": "STEAM_PURCHASE_PRICE"})
        rows_buff_first = IflowClient().fetch({"platforms": "BUFF-C5", "sale_plan": "STEAM_PURCHASE_PRICE"})

    assert seen_payloads[0]["platformList"] == ["C5", "BUFF"]
    assert seen_payloads[1]["platformList"] == ["BUFF", "C5"]
    assert rows_c5_first[0].min_price == rows_buff_first[0].min_price == "10"
    assert rows_c5_first[0].platform == rows_buff_first[0].platform == "https://buff.163.com/goods/123"
    assert rows_c5_first[0].buy_ratio == rows_buff_first[0].buy_ratio
    assert rows_c5_first[0].sell_ratio == rows_buff_first[0].sell_ratio
    assert rows_c5_first[0].source_platforms == ["C5", "BUFF"]
    assert rows_buff_first[0].source_platforms == ["BUFF", "C5"]


def test_conflicting_duplicate_buff_or_steam_entries_and_goods_id_mismatch_are_rejected():
    dup_buff = _raw_item()
    dup_buff["platformList"].append(
        {"platformEnum": "BUFF", "price": 12, "linkUrl": "https://buff.163.com/goods/999", "sellNum": 1}
    )
    _, filtered_dup_buff = _fetch_and_filter([dup_buff], source="BUFF-C5")
    assert filtered_dup_buff == []

    mismatch_gid = _raw_item()
    mismatch_gid["platformList"][0]["goodsId"] = 999
    _, filtered_mismatch_gid = _fetch_and_filter([mismatch_gid], source="BUFF-C5")
    assert filtered_mismatch_gid == []

    dup_steam = _raw_item()
    dup_steam["platformList"].append(
        {"platformEnum": "STEAM", "price": 16, "linkUrl": "https://steamcommunity.com/market/listings/570/AK-47%20%7C%20Redline"}
    )
    _, filtered_dup_steam = _fetch_and_filter([dup_steam], source="BUFF-C5")
    assert filtered_dup_steam == []
    assert _candidate(dup_steam, "price") is None


def test_c5_price_cannot_be_paired_with_buff_link_in_filter():
    tampered = SimpleNamespace(
        name="Tampered Item",
        min_price="8",
        sell_ratio="0.6",
        buy_ratio="0.6",
        platform="https://buff.163.com/goods/123",
        steam_link="https://steamcommunity.com/market/listings/730/Tampered%20Item",
        volume="100",
        platform_quotes={
            "BUFF": {"platform": "BUFF", "price": "10", "link_url": "https://buff.163.com/goods/123"},
            "C5": {"platform": "C5", "price": "8", "link_url": "https://c5.example/sku/456"},
        },
    )
    assert steps.filter_iflow_rows([tampered], _cfg()) == []

    c5_only_with_buff_link = SimpleNamespace(
        name="C5 Only",
        min_price="8",
        sell_ratio="0.6",
        buy_ratio="0.6",
        platform="https://buff.163.com/goods/123",
        steam_link="https://steamcommunity.com/market/listings/730/C5%20Only",
        volume="100",
        platform_quotes={
            "C5": {"platform": "C5", "price": "8", "link_url": "https://c5.example/sku/456"},
        },
    )
    assert steps.filter_iflow_rows([c5_only_with_buff_link], _cfg()) == []


def test_capability_matrix_and_conflicting_config_semantics():
    from steamdt.routing import CapabilityStatus, get_execution_capability, is_auto_execution_allowed

    assert get_execution_capability("BUFF", 730, "single") is CapabilityStatus.AUTO_ENABLED
    assert is_auto_execution_allowed("BUFF", 730, "single") is True
    assert get_execution_capability("BUFF", 730, "batch") is CapabilityStatus.UNVERIFIED
    assert is_auto_execution_allowed("BUFF", 730, "batch") is False
    assert get_execution_capability("BUFF", 570, "single") is CapabilityStatus.UNVERIFIED
    assert is_auto_execution_allowed("BUFF", 570, "single") is False
    assert get_execution_capability("C5", 730, "single") is CapabilityStatus.COMPARE_ONLY
    assert get_execution_capability("YOUPIN", 730, "single") is CapabilityStatus.COMPARE_ONLY
    assert get_execution_capability("ECO", 730, "single") is CapabilityStatus.COMPARE_ONLY
    assert is_auto_execution_allowed("C5", 730, "single") is False

    conflict_game_cfg = _cfg(buff={"game": "csgo"}, pipeline={"game": "dota2"})
    _, filtered_conflict = _fetch_and_filter([_raw_item()], cfg=conflict_game_cfg)
    assert filtered_conflict == []

    empty_exec_cfg = _cfg(pipeline={"execution_platform": ""})
    _, filtered_empty_exec = _fetch_and_filter([_raw_item()], cfg=empty_exec_cfg)
    assert filtered_empty_exec == []

    cs2_alias_cfg = _cfg(buff={"game": "cs2"})
    _, filtered_cs2 = _fetch_and_filter([_raw_item()], cfg=cs2_alias_cfg)
    assert len(filtered_cs2) == 1
    assert filtered_cs2[0]["app_id"] == 730
    assert filtered_cs2[0]["game"] == "csgo"


def test_internal_fixtures_reject_explicit_game_mismatches_and_conflicts():
    base = dict(
        name="Fixture",
        min_price="10.00",
        sell_ratio="0.75",
        buy_ratio="0.75",
        platform="https://buff.163.com/goods/12345",
        steam_link="",
        volume="100",
    )
    assert steps.filter_iflow_rows([SimpleNamespace(**base, app_id=570)], _cfg()) == []
    assert steps.filter_iflow_rows([SimpleNamespace(**base, appId=570)], _cfg()) == []
    assert steps.filter_iflow_rows([SimpleNamespace(**base, game="dota2")], _cfg()) == []
    assert steps.filter_iflow_rows(
        [SimpleNamespace(**{**base, "steam_link": "https://steamcommunity.com/market/listings/570/Fixture"}, app_id=730)],
        _cfg(),
    ) == []
    assert steps.filter_iflow_rows(
        [SimpleNamespace(**{**base, "platform": "https://buff.163.com/goods/12345?game=dota2"}, app_id=730)],
        _cfg(),
    ) == []
    verified = steps.filter_iflow_rows(
        [SimpleNamespace(**{**base, "steam_link": "https://steamcommunity.com/market/listings/730/Fixture"})],
        _cfg(),
    )
    assert len(verified) == 1
    assert verified[0]["game_identity_source"] == "external_verified"
    assert verified[0]["app_id"] == 730
    assert verified[0]["game"] == "csgo"
