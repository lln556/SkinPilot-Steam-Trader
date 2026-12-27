"""One managed CS2 Alipay checkout. No background callbacks or payment links.

The normal BUFF single-item client asks the cashier *after* creating a PAYING
bill. Despite its GET spelling, that step may debit the account. No execution
path below calls it twice, even across a crash. Rechecks read only bill/info.
"""
import json
import re
import time

from app.services import buff_checkout_guard as guard
from buff.alipay_preview import alipay_preview
from buff.bill_status import classify_bill, read_bill
from buff.buyer import API_BUY, API_ALIPAY_CASHIER, _created_order_matches, _CancelledBeforeSend
from buff.order_identity import matches_charge, valid_order_id
from utils.money import buy_amount_minor


class NotSent(RuntimeError):
    """Local cancellation before the order request, never derived from a reply."""


class Unresolved(RuntimeError):
    """Keep the durable intent closed to new orders."""


def _check(value, stage):
    if not value:
        raise Unresolved(stage)


def shape(row):
    """Only fixed protocol indicators. No identifiers, message text or links."""
    if not isinstance(row, dict):
        return {"invalid": True}
    result = {k: type(row[k]).__name__ for k in (
        "id", "goods_id", "buyer_steamid", "sell_order_id", "seller_id", "price", "real_price",
        "price_with_pay_fee", "pay_channel_fee", "pay_expire_timeout", "buyer_pay_time", "error",
        "passback_params", "pay_expire_time", "elements", "elements_v2", "url", "pay_url",
        "qr_code", "auto_pay", "buff_pay_channel") if k in row}
    for key, allowed in (("state", ("PAYING", "TO_DELIVER", "DELIVERING", "SUCCESS", "FAIL")),
                         ("pay_method", (49, 50)), ("buff_pay_channel", ("alipay",))):
        if row.get(key) in allowed:
            result[key] = row[key]
    if type(row.get("progress")) is int and 0 < row["progress"] < 1000:
        result["progress"] = row["progress"]
    if type(row.get("auto_pay")) is bool:
        result["auto_pay"] = row["auto_pay"]
    if type(row.get("pay_expire_timeout")) is int:
        result["window_open"] = row["pay_expire_timeout"] > 0
    if type(row.get("buyer_pay_time")) is int:
        result["has_time"] = row["buyer_pay_time"] > 0
    return result


def listing_key(row):
    if not isinstance(row, dict):
        raise ValueError("listing")
    asset = row.get("asset_info")
    gid = row.get("goods_id")
    if (not isinstance(asset, dict) or row.get("mode") != 5 or row.get("game") != "csgo"
            or row.get("appid") != 730 or type(gid) is not int or gid <= 0
            or type(row.get("state")) is not int or row["state"] != 1
            or row.get("order_type", 1) != 1 or row.get("fold_asset_count") not in (None, 1)
            or not valid_order_id(row.get("id")) or not valid_order_id(row.get("user_id"))
            or not isinstance(row.get("supported_pay_channels"), list)
            or "alipay" not in row["supported_pay_channels"]
            or not isinstance(row.get("price"), str) or not matches_charge(row, row["price"])
            or asset.get("appid") != 730 or asset.get("goods_id") != gid
            or asset.get("contextid") != 2 or asset.get("has_tradable_cooldown") is not False
            or not isinstance(asset.get("assetid"), str) or not re.fullmatch("[1-9][0-9]*",asset["assetid"])):
        raise ValueError("listing")
    return gid, row["id"], row["user_id"], asset["assetid"], row["price"]


def _uncontested(reply, order_id, payload):
    data = reply.get("data") if isinstance(reply, dict) else None
    if not isinstance(data, dict) or reply.get("code") != "OK":
        return False
    for part in (reply, data):
        if (not _created_order_matches(part, order_id, payload)
                or any(part.get(k) not in (None, "", False) for k in (
                    "error", "msg", "message", "error_text", "confirm_entry", "pay_confirm", "sub_pay",
                    "qr_code", "url", "pay_url", "ejzb_auth", "redirect", "captcha", "requires_action",
                    "qr", "qrcode", "redirect_url", "need_password", "need_verify", "need_captcha",
                    "confirmation", "auth_url", "verify_url", "risk_control", "need_confirm"))
                or part.get("id", order_id) != order_id):
            return False
    return True


def _confirmed(reply, order_id, payload):
    if not _uncontested(reply, order_id, payload):
        return False
    data = reply["data"]
    # Only the outer envelope may contain a response code or a nested payload.
    if "code" in data or "data" in data:
        return False
    known = {"code", "data", "msg", "error", "message", "auto_pay", "buff_pay_channel",
             "order_id", "id", "bill_order_id", "sell_order_id", "goods_id", "price",
             "real_price", "price_with_pay_fee", "pay_method", "pay_channel_fee",
             "buyer_steamid", "success", "elements", "elements_v2", "url", "pay_url",
             "qrcode", "qr_code", "redirect_url", "payment_url", "auth_url"}
    if any(not part.keys() <= known or part.get("buff_pay_channel", "alipay") != "alipay"
           or ("real_price" in part and not matches_charge({"price":part["real_price"]}, payload["price"]))
           for part in (reply, data)):
        return False
    if (data.get("auto_pay") is not True or data.get("buff_pay_channel") != "alipay"
            or reply.get("auto_pay", True) is not True):
        return False
    # Never navigate to or expose a cashier link. Non-empty payment elements
    # imply an additional interaction, not authority to start one.
    return all(part.get(k) in (None, {}, "") for part in (reply, data) for k in (
        "elements", "elements_v2", "qrcode", "redirect_url", "payment_url", "auth_url"))


def settle(buyer, *, run, identity, listing, refreshed, name, preview, market_price,
           can_create, verify, on_phase, record, offer, observe=None):
    """Called only under the auth + cross-process activity locks after final pricing."""
    gid, sale, seller, asset, price = listing_key(listing)
    if listing_key(refreshed) != (gid, sale, seller, asset, price):
        raise ValueError("listing_changed")
    owner = run["account_id"]
    if (not re.fullmatch("[0-9a-f]{32}", run["run_id"]) or buyer.steam_id != owner
            or buyer.pay_method != 49 or not name or not name.strip() == name):
        raise ValueError("binding")
    params = alipay_preview(preview, goods_id=gid, sell_order_id=sale, steam_id=owner, price=price)
    amount = buy_amount_minor(price) / 100
    payload = dict(game="csgo", goods_id=str(gid), sell_order_id=sale, price=price, pay_method=49,
                   passback_params=params, steamid=owner, allow_tradable_cooldown=0,
                   token="", cdkey_id="", hide_non_epay=True)
    _check(can_create() and verify(), "stopped")
    intent = guard.begin_checkout("single", gid, sell_order_id=sale, price=amount, run_id=run["run_id"],
                                  account_id=owner, item_name=name, seller_id=seller, pay_method=49, **identity)

    def current():
        return buyer.steam_id == owner and buyer.pay_method == 49 and guard.get_unresolved_checkout() == intent

    def advance(stage, **fields):
        nonlocal intent
        _check(current(), "journal")
        intent = guard.update_checkout(expected_intent_id=intent["intent_id"], stage=stage, **fields)
        _check(intent and intent["stage"] == stage and current(), "journal")

    on_phase("ordering")
    advance("managed_creating", seller_asset_id=asset, require_charge_echo=True, require_channel_echo=True)
    def send_allowed():
        return current() and verify() and can_create()
    try:
        reply = buyer._make_request("POST", API_BUY, data=json.dumps(payload), with_cashier_trace_id=True,
                                    headers={"Referer": f"https://buff.163.com/goods/{gid}?from=market"},
                                    can_create=send_allowed)
    except _CancelledBeforeSend:
        _check(current(), "journal")
        resolved = guard.resolve_checkout("managed_not_sent", expected_intent_id=intent["intent_id"])
        _check(resolved and not resolved["unresolved"], "journal")
        raise NotSent from None
    created = reply.get("data") if isinstance(reply, dict) else None
    oid = created.get("id") if isinstance(created, dict) else None
    if observe:
        observe("create", shape(created))
    _check(valid_order_id(oid), "creation")
    advance("managed_created", order_id=oid)
    _check(_uncontested(reply, oid, payload)
           and all(r.get("auto_pay", False) is False for r in (reply, created)), "creation_echo")
    _check(created.get("state") == "PAYING" and type(created.get("pay_expire_timeout")) is int
           and created["pay_expire_timeout"] > 0 and created.get("buyer_pay_time") in (None, 0), "creation_state")

    def detail(confirmed):
        _check(current(), "journal")
        row = read_bill(buyer, oid, expected_name=name)
        status = classify_bill(row, order_id=oid, sell_order_id=sale, owner=owner, seller_id=seller,
                               goods_id=gid, price=price, asset_id=asset, now=time.time(),
                               created_after=int(intent["created_at"]) - 5, cashier_confirmed=confirmed)
        if observe:
            observe("bill", dict(shape(row), classification=status))
        return row, status

    row, status = detail(False)
    _check(status == "payable", "original_bill")
    _check(verify(), "stopped")
    # Persist BEFORE the dispatch. A timeout or malformed response is a
    # permanent stop for writes, not a reason to refresh the cashier.
    advance("managed_debit_pending")

    def debit_allowed():
        return (current() and verify() and intent["stage"] == "managed_debit_pending"
                and time.time() < row["pay_expire_time"] - 2 and time.time() - intent["created_at"] < 45)
    receipt = buyer._make_request("GET", API_ALIPAY_CASHIER, params={"bill_order_id": oid},
                                  headers={"Referer":"https://buff.163.com/market/buy_order/history?game=csgo"},
                                  can_create=debit_allowed)
    if observe:
        observe("cashier", shape(receipt.get("data") if isinstance(receipt, dict) else None))
    _check(_confirmed(receipt, oid, payload), "cashier")
    advance("managed_debit_accepted", cashier_confirmed=True)
    on_phase("reconciling")
    paid, status = detail(True)
    _check(status == "paid" and paid["created_at"] == row["created_at"], "paid_bill")
    advance("managed_verified")
    started = (paid.get("has_sent_offer") is True or paid.get("is_seller_asked_to_send_offer") is True
               or paid["state"] in ("DELIVERING", "SUCCESS"))
    purchase = dict(name=name, price=amount, goods_id=gid, market_price=market_price,
                    at=time.time(), platform="BUFF", app_id=730, pending_receipt=True,
                    fulfillment="pending_receipt" if started else "pending_offer",
                    run_id=run["run_id"], account_id=owner, buff_order_id=oid, buff_sell_order_id=sale,
                    buff_pay_method=49, actual_method=paid["pay_method"], paid_at=paid["buyer_pay_time"],
                    fee_minor=0, checkout_id=intent["intent_id"])
    _check(current(), "journal")
    record(purchase)
    advance("managed_recorded")
    if not started:
        _check(verify(), "stopped")
        refreshed_bill, status = detail(True)
        _check(status == "paid" and refreshed_bill["created_at"] == paid["created_at"]
               and refreshed_bill["buyer_pay_time"] == paid["buyer_pay_time"]
               and refreshed_bill["pay_method"] == paid["pay_method"], "offer_bill")
        advance("managed_offering")
        _check(offer(purchase, refreshed_bill, lambda: current() and verify()), "offer")
    _check(current(), "journal")
    resolved = guard.resolve_checkout("managed_single_verified", expected_intent_id=intent["intent_id"])
    _check(resolved and not resolved["unresolved"], "journal")
    return amount
