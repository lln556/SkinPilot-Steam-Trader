"""Recover a verified paid single checkout without buying it a second time."""

import re
import time

from buff import BuffAuthExpired, BuffRateLimited
from buff.order_identity import (
    CHARGE_UNVERIFIED, PAY_CHANNEL_CONFLICT, PAY_CHANNEL_UNVERIFIED, REVIEW_CODES, SELL_LINK_UNVERIFIED,
    charge_unverified, matches_channel, matches_charge, matches_cs2_order, sell_link_status, valid_order_id,
)
from app import accounts
from app.services.buy_run import verify_buyer
from app.config_loader import get_buff_credentials, load_app_config_validated
from app.services.buff_auth import get_buff_auth_lock
from app.services.buff_checkout_guard import (
    buff_activity_guard, get_unresolved_checkout, resolve_checkout, update_checkout,
)
from app.services.buff_client import create_buff_client_from_config
from app.state import get_purchases, get_state, log
from utils.money import buy_amount_minor


_READABLE = {"order_created", "order_created_pending", "payment_verified", "purchase_recorded", "offer_deferred"}


def verify_payment_buyer(client, identity, *, price=None):
    # Selecting a different local account need not replace the Steam cookies.
    selected = accounts.get_current_account() or {}
    if not identity.get("account_id") or selected.get("steam_id") != identity["account_id"]:
        raise ValueError("当前 Steam 账号未核实或已切换，保留订单待核")
    verify_buyer(client, identity, price=price)


def payment_checkout_ready(checkout, game):
    if not isinstance(checkout, dict) or game != "csgo" or checkout.get("batch_id"):
        return False
    # A legacy checkout without a recorded request channel can never
    # satisfy a required channel echo. Do not poll it indefinitely.
    if checkout.get("require_channel_echo") is True and "pay_method" not in checkout:
        return False
    cooldown = checkout.get("next_check_at", 0)
    if (checkout.get("unresolved", True) is not True or type(cooldown) not in (int, float)
            or not 0 <= cooldown < float("inf")):
        return False
    try:
        buy_amount_minor(checkout.get("price"))
    except ValueError:
        return False
    return (checkout.get("kind") == "single" and checkout.get("platform") == "BUFF"
            and isinstance(checkout.get("stage"), str)
            and checkout["stage"] in _READABLE | {"manual_offer_required"}
            and type(checkout.get("quantity")) is int and checkout["quantity"] == 1
            and type(checkout.get("app_id")) is int and checkout["app_id"] == 730
            and type(checkout.get("goods_id")) is int and checkout["goods_id"] > 0
            and all(valid_order_id(checkout.get(k)) for k in (
                "intent_id", "run_id", "sell_order_id"))
            and matches_cs2_order(checkout, checkout.get("order_id"), checkout.get("account_id"))
            and bool(re.fullmatch(r"[1-9][0-9]{16}", checkout["account_id"])))


def recorded_purchase_matches(checkout, records):
    if len(records) != 1:
        return False
    prior = records[0]
    if "buff_pay_method" in prior:
        method = prior["buff_pay_method"]
        if (type(method) is not int or method not in (6, 49)
                or type(checkout.get("pay_method")) is not int or method != checkout["pay_method"]):
            return False
    try:
        return (prior.get("buff_order_id") == checkout["order_id"] and not prior.get("batch_id")
                and matches_cs2_order(prior, checkout["order_id"], checkout["account_id"], recorded=True)
                and prior.get("buff_sell_order_id") == checkout["sell_order_id"]
                and all(prior.get(k) == checkout[k] for k in (
                    "account_id", "run_id", "goods_id", "app_id", "platform"))
                and buy_amount_minor(prior.get("price")) == buy_amount_minor(checkout["price"]))
    except ValueError:
        return False


def channel_conflict(checkout, proof):
    """Never translate an echoed channel, or use today's settings to interpret an old bill."""
    if not isinstance(proof, dict) or not isinstance(checkout, dict):
        return False
    if "pay_method" not in proof:
        return checkout.get("require_channel_echo") is True
    return not matches_channel(proof, checkout.get("pay_method"))


def _needs_charge_echo(checkout):
    return checkout.get("require_charge_echo") is True or checkout.get("review_code") == CHARGE_UNVERIFIED


def hold_unconfirmed_payment(checkout, proof):
    """With the activity guard held, change only the exact intent just queried."""
    if isinstance(checkout, dict) and isinstance(proof, dict) and checkout == get_unresolved_checkout():
        intent_id = checkout["intent_id"]
        mismatch = "pay_method" in proof and channel_conflict(checkout, proof)
        # Don't treat "not found yet" as a statement about the channel.
        terminal = (proof.get("paid") is True or proof.get("closed") is True)
        same_bill = proof.get("order_id") == checkout.get("order_id")
        original = (same_bill and terminal and not proof.get("identity_conflict")
                    and proof.get("buyer_steamid") == checkout.get("account_id")
                    and proof.get("goods_id") == checkout.get("goods_id"))
        # A null total is not an omitted field. Once observed, require a positive
        # correction in the same response as the sale link and channel.
        missing_total = _needs_charge_echo(checkout) and "price_with_pay_fee" not in proof
        if ((same_bill and proof.get("review_code") == CHARGE_UNVERIFIED)
                or (original and (missing_total or charge_unverified(proof, checkout["price"])))):
            extra = {"require_channel_echo": True} if mismatch else {}
            update_checkout(expected_intent_id=intent_id, review_code=CHARGE_UNVERIFIED,
                            require_charge_echo=True, **extra)
            return "平台未提供可核验的含费总价，保留原订单，不重复下单"
        channel_bound = original and "pay_method" in checkout
        if proof.get("review_code") == SELL_LINK_UNVERIFIED or (
                channel_bound and proof.get("sell_order_id") is None and not mismatch):
            # Record both facts: a later omission must not hide an earlier contradiction.
            extra = {"require_channel_echo": True} if mismatch else {}
            update_checkout(expected_intent_id=intent_id, review_code=SELL_LINK_UNVERIFIED, **extra)
            return "平台未提供可核验的卖单号，保留原订单，不重复下单"
        if mismatch:
            reason = "实际支付渠道与原请求不符或缺少依据，保留原订单，不重复下单"
            update_checkout(expected_intent_id=intent_id, stage="identity_conflict",
                            review_code=PAY_CHANNEL_CONFLICT, reason=reason)
            return reason
        if (channel_bound and "pay_method" not in proof
                and sell_link_status(proof, checkout["sell_order_id"]) == "matched"):
            update_checkout(expected_intent_id=intent_id, review_code=PAY_CHANNEL_UNVERIFIED)
            return "平台未提供可核验的支付渠道，保留原订单，不重复下单"
    return ""


def payment_matches(client, checkout, proof, game):
    """A terminal flag is usable only for the original, still pending checkout."""
    if (not isinstance(proof, dict) or proof.get("identity_conflict")
            or proof.get("review_code") in REVIEW_CODES
            or not payment_checkout_ready(checkout, game)
            or channel_conflict(checkout, proof)
            or (_needs_charge_echo(checkout) and "price_with_pay_fee" not in proof)
            or ("pay_method" in checkout and "pay_method" not in proof)
            or get_unresolved_checkout() != checkout
            or proof.get("buyer_steamid") != checkout["account_id"]
            or proof.get("order_id") != checkout["order_id"]
            or type(proof.get("goods_id")) is not int or proof["goods_id"] != checkout["goods_id"]
            or str(proof.get("id", checkout["order_id"])) != checkout["order_id"]
            or not matches_cs2_order(proof, checkout["order_id"], checkout["account_id"])
            or (proof.get("paid") is True) == (proof.get("closed") is True)
            or (proof.get("refunded") and proof.get("closed") is not True)):
        return False
    link = sell_link_status(proof, checkout["sell_order_id"])
    if link == "missing":
        # Legacy checkouts predate the request channel. For a new checkout
        # require both echoes in ONE history row, even after a restart.
        if "pay_method" in checkout or _needs_charge_echo(checkout) or checkout.get("review_code") == SELL_LINK_UNVERIFIED:
            return False
    elif link != "matched" or not isinstance(proof["sell_order_id"], str):
        return False
    try:
        verify_payment_buyer(client, checkout)
        if not matches_charge(proof, checkout["price"]):
            return False
    except ValueError:
        return False
    if proof.get("closed") is True:
        prior = [p for p in get_purchases() if p.get("buff_order_id") == checkout["order_id"]]
        if prior or checkout["stage"] in {"purchase_recorded", "offer_deferred"}:
            return proof.get("refunded") is True and recorded_purchase_matches(checkout, prior)
        if checkout["stage"] == "payment_verified":
            return proof.get("refunded") is True
    return True


def can_auto_check(checkout):
    return payment_checkout_ready(checkout, "csgo") and checkout["stage"] in _READABLE


def reconcile_pending_once():
    from app.state import get_status
    from app.pipeline import is_pipeline_running, is_shutdown_pending

    if is_pipeline_running() or is_shutdown_pending():
        return
    status = get_status()
    if status.get("buff_auth_expired") or status.get("buff_verification_required"):
        return
    checkout = get_unresolved_checkout()
    if not can_auto_check(checkout):
        return
    return reconcile_single_payment(checkout["intent_id"])


def reconcile_single_payment(intent_id: str) -> dict:
    from app.pipeline import is_pipeline_running, is_shutdown_pending
    from app.pipeline_steps import record_verified_purchase

    with get_buff_auth_lock():
        with buff_activity_guard():
            if is_pipeline_running() or is_shutdown_pending():
                return {"ok": False, "error": "请等待购买任务停止后再核对已付款订单"}
            checkout = get_unresolved_checkout()
            if not checkout or checkout.get("intent_id") != intent_id:
                return {"ok": False, "error": "订单门禁已变化，请刷新后重试"}
            if not isinstance(checkout.get("stage"), str) or checkout["stage"] not in _READABLE | {"manual_offer_required"}:
                return {"ok": False, "error": "原写入结果未知，保留保护，不重试"}
            if not payment_checkout_ready(checkout, "csgo"):
                return {"ok": False, "error": "待核订单身份、金额或冷却时间异常，保留门禁"}
            if time.time() < checkout.get("next_check_at", 0):
                return {"ok": False, "error": "等待请求冷却"}
            cfg = load_app_config_validated()
            game = (cfg.get("buff") or {}).get("game", "csgo")
            if game != "csgo":
                return {"ok": False, "error": "当前游戏与待核订单不符，保留门禁"}
            order_id = checkout["order_id"]
            client = create_buff_client_from_config(get_buff_credentials(), cfg)
            try:
                checkout = update_checkout(expected_intent_id=intent_id, next_check_at=time.time() + 60)
                if not client.verify_session(game):
                    raise BuffAuthExpired("核对自动付款前 BUFF 验证失败")
                verify_payment_buyer(client, checkout)
                proof = client.get_order_payment(game, order_id, checkout["goods_id"], str(checkout["price"]))
                with accounts.current_account_guard():
                    if not payment_matches(client, checkout, proof, game):
                        reason = hold_unconfirmed_payment(checkout, proof)
                        return {"ok": False, "error": reason or "尚未核实原订单付款状态及归属，保留门禁",
                                "order_id": order_id}
                    if proof.get("closed") is True:
                        resolve_checkout("single_order_verified_closed", expected_intent_id=intent_id)
                        get_state().set_status("idle", "ORDER_CLOSED")
                        log(f"[Buff 对账] 已核实订单 {order_id} 已结束: {proof.get('state_text')}",
                            "info", category="buff")
                        return {"ok": True, "order_id": order_id, "closed": True,
                                "state_text": proof.get("state_text"), "recorded": False}
                    if checkout.get("stage") == "purchase_recorded" and proof.get("offer_started") is not True:
                        return {"ok": False, "error": "已记账，原报价结果待核，不重发"}
                    if checkout.get("stage") == "offer_deferred":
                        prior = [p for p in get_purchases() if p.get("buff_order_id") == order_id]
                        if not recorded_purchase_matches(checkout, prior):
                            return {"ok": False, "error": "待履约订单缺少匹配的本地记录"}
                        resolve_checkout("single_paid_offer_deferred", expected_intent_id=intent_id)
                        get_state().set_status("idle", "PAYMENT_RECONCILED")
                        return {"ok": True, "order_id": order_id, "offer_deferred": True}
                    defer_offer = (proof.get("offer_started") is not True
                                   and (checkout.get("stage") == "manual_offer_required"
                                        or proof.get("state_text") == "等待你发起报价"))
                    name = checkout.get("item_name") or proof.get("market_hash_name") or ""
                    if not name:
                        return {"ok": False, "error": "已付款但无法确定物品英文名称，保留门禁"}
                    state = get_state()
                    amount = record_verified_purchase(
                        client, {"name": name, "steam_market_name": name}, cfg,
                        checkout, proof, state.append_purchase,
                        lambda msg, level: log(msg, level, category="buff"), game,
                    )
                    state.set_status("idle", "PAYMENT_RECONCILED")
                    log(f"[Buff 对账] 已核实并记录已付款订单 {order_id}，金额={amount:.2f}",
                        "info", category="buff")
                    return {"ok": True, "order_id": order_id, "amount": amount,
                            "pending_receipt": True, "offer_deferred": defer_offer}
            except BuffRateLimited as exc:
                update_checkout(expected_intent_id=intent_id,
                                next_check_at=time.time() + max(60, exc.retry_after))
                raise
            finally:
                client.close()
