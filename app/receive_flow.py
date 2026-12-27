"""Accept only complete, independently verified incoming BUFF orders."""

from collections import Counter
import json
import logging
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from sqlalchemy.exc import IntegrityError

from app import accounts
from app.operation_mode import require_business
from app.database import get_session
from app.services import receipt_reconciliation as receipt
from app.services.buff_auth import get_buff_auth_lock
from app.services.buff_checkout_guard import buff_activity_guard
from app.trading_models import TradeEvent
from buff import BuffAuthExpired, BuffRequestBlocked
from buff.order_identity import matches_channel, matches_charge, sell_link_status
from utils import http_client as http
from utils.cookies import cookies_str_to_dict
from utils.delay import jittered_sleep

STEAM_OFFER_URL = "https://api.steampowered.com/IEconService/GetTradeOffer/v1/"
STEAM_ACCEPT_REFERER = "https://steamcommunity.com/tradeoffer/{trade_offer_id}/"
STEAM_ACCEPT_URL = "https://steamcommunity.com/tradeoffer/{trade_offer_id}/accept"
INVENTORY_SETTLE_ATTEMPTS = 5
INVENTORY_SETTLE_DELAY_SECONDS = 2


def _hide_steam_trade_query(record):
    # HTTPX includes full query strings in its INFO messages.
    message = record.getMessage()
    return not ("https://api.steampowered.com/IEconService/GetTrade" in message
                and ("access_token=" in message or "key=" in message))


logging.getLogger("httpx").addFilter(_hide_steam_trade_query)


def _trade_fields(row):
    # Keep explicit scope and order hints so the projection never hides a conflict.
    return {k: row[k] for k in ("order_id", "buff_order_id", "bill_order_id", "buyer_steamid",
                                "sell_order_id", "buff_sell_order_id", "pay_method", "buyer_pay_time",
                                "price", "price_with_pay_fee", "pay_channel_fee", "error_text",
                                "game", "platform", "app_id", "appid", "classid", "amount",
                                "quantity", "contextid", "items_to_give", "is_our_offer") if k in row}


def fetch_buff_steam_trade(buff_client: Any) -> Tuple[bool, List[Dict[str, Any]], str]:
    """Fetch pending BUFF trades through the shared authenticated client.

    BUFF must not use the Steam proxy pool or a second hard-coded browser
    identity.  The supplied client owns the stable Session, UA, account lock,
    request pacing and circuit breaker used by the purchase pipeline.
    """

    try:
        if buff_client is None or not callable(getattr(buff_client, "get_steam_trades", None)):
            return False, [], "Buff 统一会话客户端不可用"
        from app.services.workers import _buff_background_request_is_safe

        # Re-check while holding the same activity slot used by pipeline
        # acknowledgement/start.  This closes the old check-then-GET race.
        with get_buff_auth_lock():
            with buff_activity_guard():
                if not _buff_background_request_is_safe():
                    return False, [], "Buff 流水线或对账门禁已启用"
                raw = buff_client.get_steam_trades()
        if raw is None:
            return False, [], "Buff 待收货接口请求失败"
        if not isinstance(raw, list):
            return False, [], "数据格式异常"
        pending = []
        for x in raw:
            if type(x.get("state")) is not int or x["state"] != 1 or not x.get("tradeofferid"):
                continue
            created_at = int(x.get("created_at", 0)) if x.get("created_at") is not None else 0
            goods_list = x.get("items_to_trade") or []
            if not goods_list:
                continue
            items_in_trade = []
            for g in goods_list:
                asset_id = receipt.identifier(g.get("assetid"))
                gid = receipt.positive_id(g.get("goods_id"))
                goods_id_buff = None
                if gid and gid != "0":
                    try:
                        goods_id_buff = int(gid)
                    except (ValueError, TypeError):
                        pass
                info = (x.get("goods_infos") or {}).get(gid) or {}
                if isinstance(info, dict):
                    item_name = info.get("name", "未知物品") or "未知物品"
                    market_hash_name = (info.get("market_hash_name") or "").strip()
                else:
                    item_name = "未知物品"
                    market_hash_name = ""
                items_in_trade.append({
                    **_trade_fields(g),
                    "assetid": asset_id,
                    "name": item_name,
                    "market_hash_name": market_hash_name,
                    "goods_id": goods_id_buff,
                })
            pending.append({
                **_trade_fields(x),
                "tradeofferid": x.get("tradeofferid"),
                "created_at": created_at,
                "items": items_in_trade,
            })
        return True, pending, ""
    except (BuffAuthExpired, BuffRequestBlocked):
        raise
    except Exception:
        return False, [], "Buff 待收货数据异常"


def accept_steam_trade_offer(
    trade_offer_id: str,
    steam_cookies: Dict[str, str],
) -> Optional[bool]:
    """Accept one Steam offer.

    ``None`` means the POST may have reached Steam but no definitive response
    was received.  Callers must reconcile inventory instead of resending the
    non-idempotent POST immediately.
    """
    require_business()
    from utils.proxy_manager import get_proxy_manager
    try:
        pm = get_proxy_manager()
        url = STEAM_ACCEPT_URL.format(trade_offer_id=trade_offer_id)
        referer = STEAM_ACCEPT_REFERER.format(trade_offer_id=trade_offer_id)
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/116.0.0.0 Safari/537.36",
            "Origin": "https://steamcommunity.com",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Referer": referer,
        }
        session_id = steam_cookies.get("sessionid", "").strip()
        data = {
            "sessionid": session_id,
            "serverid": "1",
            "tradeofferid": str(trade_offer_id),
            "partner": "",
            "captcha": "",
        }
        proxies = pm.get_proxies_for_request(failed=False)
        r = http.post(
            url,
            headers=headers,
            allow_redirects=False,
            cookies=steam_cookies,
            proxies=proxies,
            data=data,
            timeout=15,
        )
        if r.status_code != 200:
            return None
        raw_text = (r.text or "").strip()
        if not raw_text:
            return None
        try:
            body = r.json()
        except Exception:
            return None
        if not isinstance(body, dict):
            return None
        if body.get("tradeid"):
            return True
        if body.get("strError"):
            return False
        if body.get("success") == 1:
            return True
        return None
    except Exception:
        return None


def _match_purchase_for_item(item, pending_purchases, assigned_db_ids):
    """Check goods within the candidate order, never resolve ties by time or name."""
    goods = receipt.positive_id(item.get("goods_id"))
    matches = [p for p in pending_purchases if goods and p.get("_db_id") and not p.get("assetid")
               and receipt.positive_id(p.get("goods_id")) == goods
               and item.get("market_hash_name") == p.get("name")]
    if len(matches) == 1 and matches[0]["_db_id"] not in assigned_db_ids:
        return matches[0]
    return None


def _consistent(row, purchase, order, steam_id):
    asset = order["asset_info"]
    sale = purchase.get("buff_sell_order_id") or receipt.identifier(order.get("sell_order_id"))
    return (receipt.same_order(row, purchase["buff_order_id"], steam_id) and not row.get("error_text")
            and sell_link_status(row, sale or None) in ("matched", "missing")
            and ("buff_pay_method" not in purchase or matches_channel(row, purchase["buff_pay_method"]))
            and matches_charge(row, purchase["price"], require_price=False)
            and ("buyer_pay_time" not in row
                 or receipt._finite(row["buyer_pay_time"]) == receipt._finite(order["buyer_pay_time"]))
            and str(row.get("contextid", 2)) == "2" and str(row.get("amount", 1)) == "1"
            and str(row.get("classid", asset.get("classid"))) == str(asset.get("classid"))
            and row.get("items_to_give", []) == [] and row.get("is_our_offer", False) is False)


def _offer_orders(task, owned, task_counts, steam_id):
    """Join BUFF steam_trade to the buyer's paid history by *seller* asset.

    steam_trade items need not include the bill ID. A matching goods ID or
    even an explicit bill ID alone cannot stand in for the seller asset.
    """
    offer_id = receipt.positive_id(task["tradeofferid"])
    assigned = set()
    pairs = {}
    for item in task["items"]:
        old_id = receipt.positive_id(item.get("assetid"))
        if not old_id or task_counts[old_id] != 1:
            return {}
        candidates = [p for p, o in owned.values() if receipt.seller_asset_id(o) == old_id]
        purchase = _match_purchase_for_item(item, candidates, assigned)
        if purchase is None:
            return {}
        oid = receipt.identifier(purchase.get("buff_order_id"))
        if oid not in owned or owned[oid][0] is not purchase:
            return {}
        order = owned[oid][1]
        asset = order["asset_info"]
        if (order.get("state") not in ("TO_DELIVER", "DELIVERING", "TO_RECEIVE", "RECEIVING")
                or order.get("error_text")
                or "has_sent_offer" in order and order["has_sent_offer"] is not True
                or order.get("tradeofferid") and receipt.positive_id(order["tradeofferid"]) != offer_id
                or not order.get("tradeofferid") and order.get("has_sent_offer") is not True
                or str(asset.get("appid")) != "730" or str(asset.get("contextid")) != "2"
                or not receipt.identifier(asset.get("classid"))
                or not all(_consistent(r, purchase, order, steam_id) for r in (task, item, asset))):
            return {}
        assigned.add(purchase["_db_id"])
        pairs[oid] = (purchase, order)
    if any(oid not in pairs and receipt.positive_id(order.get("tradeofferid")) == offer_id
           for oid, (_, order) in owned.items()):
        return {}
    return pairs


def _read_steam_offer(offer_id, credentials):
    """Do not authorize a Steam POST from a BUFF task alone.

    Read the exact offer as the recipient, without forwarding community
    cookies, following redirects, or logging a token-bearing request URL.
    """
    from app.services.steam_receipt_evidence import _jwt_subject, _session_token

    try:
        owner = str(credentials["steam_id"])
        token = _session_token(credentials["cookies"], owner)
        if _jwt_subject(token) != owner:
            return None
        response = http.get(STEAM_OFFER_URL, timeout=15, allow_redirects=False, params={
            "access_token": token, "tradeofferid": offer_id, "get_descriptions": 0,
        })
        if response.status_code != 200:
            return None
        return response.json()["response"]["offer"]
    except Exception:
        return None


def _verified_steam_offer(offer_id, offer, pairs):
    """Recheck the same response locally, including expiry during verification."""
    try:
        if (receipt.positive_id(offer.get("tradeofferid")) != offer_id
                or offer.get("is_our_offer") is not False
                or str(offer.get("trade_offer_state")) != "2"
                or "expiration_time" in offer and (receipt._finite(offer["expiration_time"]) or 0) <= time.time()
                or offer.get("items_to_give", []) != []):
            return False
        expected = {receipt.seller_asset_id(o): str(o["asset_info"]["classid"]) for _, o in pairs.values()}
        incoming = offer.get("items_to_receive")
        if not isinstance(incoming, list) or len(incoming) != len(expected):
            return False
        for asset in incoming:
            old_id = receipt.positive_id(asset.get("assetid"))
            if (old_id not in expected or str(asset.get("classid")) != expected.pop(old_id)
                    or str(asset.get("amount")) != "1" or str(asset.get("appid")) != "730"
                    or str(asset.get("contextid")) != "2" or asset.get("missing")):
                return False
        return not expected
    except Exception:
        return False


def _claim_accept(offer_id, steam_id, pairs, baseline):
    """Atomically reserve both the offer and every order before the one POST.

    A timeout, crash, delayed inventory or replacement offer must not cause a
    second attempt. Only read-only reconciliation may finish these receipts.
    """
    with get_session() as db:
        db.add(TradeEvent(purchase_id=0, kind="steam_accept_attempt", source="steam_trade_offer",
                          dedupe_key=f"steam-accept-offer:{offer_id}", message="Steam 收货报价已占用，禁止重发",
                          details=receipt.accept_snapshot(steam_id, offer_id, baseline)))
        for oid, (purchase, order) in pairs.items():
            db.add(TradeEvent(
                purchase_id=purchase["_db_id"], kind="steam_accept_attempt", source="steam_trade_offer",
                dedupe_key=f"steam-accept-order:{oid}", message="Steam 报价接受请求已占用，等待核对",
                details=json.dumps(receipt.accept_identity(purchase, order, offer_id)),
            ))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return False
        return True


def _settle_offer(client, session, offer_id, pairs, baseline, scan_inventory, get_purchases, update_by_id, current):
    # The POST result (including a tradeid) is not recipient asset evidence.
    # Require SUCCESS for the very same seller asset as before the accept.
    pending = receipt.pending_by_order(get_purchases(), session.steam_id)
    if not pairs.keys() <= pending.keys():
        return 0
    orders = client.get_purchase_history_orders("csgo", list(pending))
    if not isinstance(orders, list) or not current():
        return 0
    purchases = get_purchases()
    snapshot = receipt.ReceiptSnapshot(purchases, orders, session.steam_id)
    targets = {}
    for oid, (purchase, original) in pairs.items():
        if oid not in snapshot.owned:
            continue
        order = snapshot.owned[oid][1]
        if (order.get("state") == "SUCCESS" and not order.get("error_text")
                and receipt.matches_accept(receipt.accept_identity(purchase, original, offer_id), purchase, order)
                and receipt.still_pending(purchase, purchases, session.steam_id)):
            targets[oid] = purchase
    if not targets:
        return 0

    received = []
    for _ in range(INVENTORY_SETTLE_ATTEMPTS):
        jittered_sleep(INVENTORY_SETTLE_DELAY_SECONDS)
        if not current():
            return 0
        ok, items, _ = scan_inventory()
        if not current():
            return 0
        if not ok:
            continue
        # Never merge snapshots or sort by asset ID: partial visibility is
        # useful only for rows which already have their own unique proof.
        rows, _ = receipt.plan_with_evidence(purchases, snapshot.owned, items, session, {})
        received = [r for r in rows if r["assetid"] not in baseline
                    and receipt.identifier(r["purchase"]["buff_order_id"]) in targets]
        if len(received) == len(targets):
            break

    count = 0
    for row in received:
        with accounts.current_account_guard():
            latest = get_purchases()
            if not current() or not session.binding_current(client):
                break
            purchase, aid = row["purchase"], row["assetid"]
            if (purchase["buff_order_id"] not in snapshot.current(latest)
                    or any(receipt.identifier(p.get("assetid")) == aid for p in latest)):
                continue
            if update_by_id:
                count += bool(update_by_id(purchase["_db_id"], {"assetid": aid, "pending_receipt": False}))
            else:
                count += receipt.apply_receipt(row)
    return count


def try_receive_once(
    get_purchases: Callable[[], List[dict]],
    update_purchase: Callable[[int, dict], bool],
    get_buff_client: Callable[[], Any],
    get_steam_credentials: Callable[[], dict],
    scan_inventory: Optional[Callable[[], Tuple[bool, List[dict], str]]] = None,
    update_purchase_by_id: Optional[Callable[[int, dict], bool]] = None,
    *,
    still_current: Optional[Callable[[], bool]] = None,
) -> int:
    """Reconcile incoming Steam offers. Never write by mutable list position.

    Workers use the database compare-and-update (including the evidence
    audit). The existing primary-key callback remains available for adapters.
    """
    require_business()
    from app.services import workers

    with get_buff_auth_lock(), buff_activity_guard():
        purchases = [dict(p) for p in get_purchases()]
        if not scan_inventory or not any(p.get("pending_receipt") for p in purchases):
            return 0
        session = receipt.ReceiptSession(get_steam_credentials)

        def current():
            return (session.current() and workers._buff_background_request_is_safe()
                    and (still_current is None or still_current()))

        pending = receipt.pending_by_order(purchases, session.steam_id)
        if not pending or not current() or not session.can_trade():
            return 0
        client = get_buff_client()
        ok, tasks, _ = fetch_buff_steam_trade(client)
        if not ok or not tasks or not current():
            return 0
        orders = client.get_purchase_history_orders("csgo", list(pending))
        if not isinstance(orders, list) or not current():
            return 0
        snapshot = receipt.ReceiptSnapshot(purchases, orders, session.steam_id)
        offer_counts = Counter(receipt.positive_id(t.get("tradeofferid")) for t in tasks)
        task_counts = Counter(receipt.positive_id(i.get("assetid")) for t in tasks for i in t["items"])
        cookies = cookies_str_to_dict(session.credentials["cookies"])
        steam_cookies = {key: cookies[key] for key in ("steamLoginSecure", "sessionid")}
        received = 0
        for task in tasks:
            offer_id = receipt.positive_id(task.get("tradeofferid"))
            if not offer_id or offer_counts[offer_id] != 1:
                continue
            pairs = _offer_orders(task, snapshot.owned, task_counts, session.steam_id)
            if not pairs or receipt.has_accept_claim(
                    pairs, offer_id, purchase_ids=[p["_db_id"] for p, _ in pairs.values()]):
                continue
            if not current():
                break
            ok, before, _ = scan_inventory()
            if not ok or not current() or not isinstance(before, list):
                break
            # Save every prior ID, even when inspect data isn't visible yet.
            # Missing IDs or a foreign snapshot cannot prove an asset is new.
            if any(not isinstance(i, dict) or not receipt.identifier(i.get("assetid"))
                   or i.get("steam_id", session.steam_id) != session.steam_id for i in before):
                break
            baseline = {receipt.identifier(i["assetid"]) for i in before}
            offer = _read_steam_offer(offer_id, session.credentials)

            def still_bound():
                live = snapshot.current(get_purchases())
                return (_offer_orders(task, live, task_counts, session.steam_id) == pairs
                        and _verified_steam_offer(offer_id, offer, pairs))

            if not still_bound():
                continue
            if not current() or not session.verify_for_write(client):
                break
            with accounts.current_account_guard():
                if not still_bound():
                    continue
                if not current() or not session.binding_current(client):
                    break
                if not _claim_accept(offer_id, session.steam_id, pairs, baseline):
                    continue
                # Reservation is a separate durable commit. If a link changed
                # during it, retain the claim but never send or retry the POST.
                if not still_bound() or not current() or not session.binding_current(client):
                    break
                result = accept_steam_trade_offer(offer_id, steam_cookies)
            if result is False:
                continue
            if not current() or not session.binding_current(client):
                break
            received += _settle_offer(client, session, offer_id, pairs, baseline, scan_inventory,
                                      get_purchases, update_purchase_by_id, current)
            if result is None:
                break
            jittered_sleep(1)
        return received
