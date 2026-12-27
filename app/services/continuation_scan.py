"""One ranked scan for a caller-fenced, managed single purchase."""
import re

from app.services import continuation_terms
from app.pipeline_steps import (
    POLICY_CHANGED, SKIP_NO_FAILED, SKIP_PAYMENT_UNAVAILABLE, SKIP_VERIFICATION_FAILED,
    TARGET_REACHED, TIME_WINDOW_CLOSED, filter_iflow_rows, lock_and_confirm_payment,
    pick_stable_item,
)
from app.services.analysis_client import StabilityAnalyzer
from app.services.iflow_client import fetch_iflow_rows
from app.services.steam_client import SteamClient
from app.strategy_engine import BUY_REQUIRED_MODULES
from buff.payment_capability import configured_channel
from steamdt.routing import (
    CS2_APP_ID, is_auto_execution_allowed, parse_buff_goods_id, parse_positive_float,
    parse_source_platforms, resolve_configured_execution_platform, resolve_configured_game,
)
from utils.money import MAX_FINAL_COST_RATIO, USD_TO_CNY_DEFAULT, buy_amount_minor


_NO_ORDER = (None, TARGET_REACHED, SKIP_NO_FAILED, SKIP_PAYMENT_UNAVAILABLE, SKIP_VERIFICATION_FAILED)


def _reject_append(*args, **kwargs):
    raise RuntimeError("受管单件只允许由收银台核实后记账")


def _scan_config(cfg, client):
    budget_minor = continuation_terms.load().budget_minor
    run = cfg.get("_buy_run") or {}
    owner, run_id = run.get("account_id"), run.get("run_id")
    spent, count = run.get("spent_minor"), run.get("count")
    counters = ("budget_minor", "spent_minor", "remaining_minor", "count")
    if (type(run_id) is not str or not re.fullmatch("[0-9a-f]{32}", run_id)
            or type(owner) is not str or not owner or owner != owner.strip() or not owner.isprintable()
            or run.get("requires_authorization") or run.get("completed") is not False
            or any(type(run.get(k)) is not int for k in counters)
            or run["budget_minor"] != budget_minor or not 0 <= count <= spent < budget_minor
            or bool(count) != bool(spent) or run["remaining_minor"] != budget_minor - spent):
        raise ValueError("续跑轮次或剩余预算无效")

    platform, route_error = resolve_configured_execution_platform(cfg)
    app_id, game, game_error = resolve_configured_game(cfg)
    source = cfg.get("steamdt") or cfg["iflow"]
    if (route_error or game_error or platform != "BUFF" or app_id != CS2_APP_ID or game != "csgo"
            or not is_auto_execution_allowed(platform, app_id, "single")
            or "BUFF" not in parse_source_platforms(source.get("platforms", source.get("platform_list")))
            or configured_channel(cfg["buff"].get("pay_method")) != 49
            or getattr(client, "single_pay_method", None) != 49):
        raise ValueError("续跑仅支持 BUFF CS2 支付宝单件")

    pipe = cfg["pipeline"]
    runtime = cfg.get("_strategy_runtime", {}).get("buy", {})
    enabled = set(runtime.get("enabled_modules", ()))
    discount = parse_positive_float(pipe.get("max_discount"))
    cap = parse_positive_float(pipe.get("max_final_cost_ratio"))
    if (not runtime.get("active_strategy_id") or not set(BUY_REQUIRED_MODULES) <= enabled
            or not {"guard.max_discount", "guard.sell_pressure"} <= enabled
            or not enabled.intersection({"guard.safe_purchase_limit", "guard.held_same_item_guard"})
            or parse_positive_float(pipe.get("sell_pressure_threshold")) is None
            or buy_amount_minor(pipe.get("target_balance")) < budget_minor
            or discount is None or discount > 1 or cap is None or cap > MAX_FINAL_COST_RATIO):
        raise ValueError("续跑买入策略或成本率无效")

    # Preserve the hydrated strategy (including custom modules), never reload the active one.
    return {**cfg, "pipeline": {**pipe, "target_balance": budget_minor / 100},
            "_decision_accumulated_spend": spent / 100}


def _goods_id(item):
    gid = item.get("goods_id")
    if (type(gid) is not int or gid <= 0 or item.get("app_id") != CS2_APP_ID
            or item.get("game") != "csgo" or item.get("execution_platform") != "BUFF"
            or item.get("external_id") != str(gid) or parse_buff_goods_id(item.get("execution_link")) != gid):
        raise ValueError("候选商品身份不一致")
    return gid


def scan_one(cfg, client, *, stopping, verify, report, checkout, excluded) -> bool:
    """Return True only for one confirmed charge; never retry a pending checkout.

    Progress counts distinct filtered goods, checks in this scan and passes of
    the full picker (not purchases). Only the caller advances the run or clears
    the batch exclusions. A closed gate stops the scan; exceptions propagate.
    """
    if not callable(checkout) or not isinstance(excluded, set):
        raise ValueError("缺少受管单件结算或批次排除集")

    def current():
        return verify() is True

    if stopping() or not current():
        return False
    cfg = _scan_config(cfg, client)
    rows = fetch_iflow_rows(cfg)
    if not isinstance(rows, list):
        raise ValueError("SteamDT 行情格式无效")
    # Apply top N before exclusions. Retain original positions on subsequent picks
    # so the picker still enforces its inter-request and failure delays.
    ranked = {}
    for item in filter_iflow_rows(rows, cfg):
        ranked.setdefault(_goods_id(item), item)
    items = list(ranked.values())
    candidates = len(items)
    checked = passed = 0
    report(candidates, checked, passed)
    available = ranked.keys() - excluded
    if not available:
        return False

    steam = SteamClient()
    analyzer = StabilityAnalyzer(usd_to_cny=USD_TO_CNY_DEFAULT)
    while available:
        if stopping() or not current():
            return False
        chosen, failed = pick_stable_item(
            items, cfg, steam, analyzer, stopping, exclude_goods_ids=excluded.copy(),
            buff_client=client, is_policy_current=current, capture_decisions=False,
        )
        if not failed <= available:
            raise ValueError("候选排除集不一致")
        available.difference_update(failed)
        excluded.update(failed)
        checked += len(failed)
        if chosen is None:
            report(candidates, checked, passed)
            return False
        gid = _goods_id(chosen)
        if gid not in available or ranked[gid] is not chosen:
            raise ValueError("重复或未知候选商品")
        checked += 1
        passed += 1
        report(candidates, checked, passed)
        if stopping() or not current():
            return False
        paid = lock_and_confirm_payment(
            client, chosen, cfg, cfg["pipeline"]["target_balance"], cfg["_decision_accumulated_spend"],
            stopping, _reject_append, is_policy_current=current, managed_single=checkout,
        )
        if paid is TIME_WINDOW_CLOSED or paid is POLICY_CHANGED:
            return False
        if any(paid is status for status in _NO_ORDER):
            excluded.add(gid)
            available.remove(gid)
            continue
        if type(paid) not in (float, int) or buy_amount_minor(paid) > cfg["_buy_run"]["remaining_minor"]:
            raise ValueError("受管单件结算结果无效")
        return True
    return False
