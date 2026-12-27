"""One independent, read-only BUFF → Steam delivery pass during guarded deployment.

Run in a sealed copy, not via the web service. Requires an isolated authenticated
console, a SELECT-only ledger connection and the original account/activity locks.
No worker startup, checkout, offer submission, API key request or inventory claim.
"""
import argparse
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import NamedTuple

import httpx

from app.services import buff_checkout_guard as guard
from app.services import steam_receipt_evidence as steam
from app.services.delivery_observation import (
    LEDGER_SQL, _display_revision, _revision, continuation_view, discover, report,
)
from buff import buyer as buff
from buff import continuation_history as history
from buff.order_identity import (
    charge_unverified, matches_channel, matches_charge, matches_cs2_order, sell_link_status, valid_order_id,
)
from steam.session import MARKET_HEADERS, parse_cookies
from utils.http_client import Client
from utils.money import buy_amount_minor


# Keep the shared ledger statement and its purchased events intact. Use json,
# not jsonb: duplicate keys in event details must reach the strict decoder.
_OBSERVATION_SQL = f"""
SELECT json_object_agg(field, entry)::text FROM (
  SELECT * FROM json_each(({LEDGER_SQL})::json)
  UNION ALL
  SELECT 'cashier_verified', COALESCE(json_agg(json_build_object(
    'id', e.id, 'purchase_id', e.purchase_id, 'kind', e.kind, 'dedupe_key', e.dedupe_key,
    'occurred_at', e.occurred_at, 'recorded_at', e.recorded_at, 'source', e.source,
    'precision', e.precision, 'details', e.details::json
  ) ORDER BY e.id), '[]'::json)
  FROM public.tradeevent e JOIN public.purchase p ON p.id=e.purchase_id
  WHERE e.kind='cashier_verified' AND p.run_id IS NOT NULL AND EXISTS (SELECT FROM public.buyrun)
) AS observation(field, entry)
"""


class _VerifiedDebit(NamedTuple):
    """Local only. Pin the complete event for the second cut without forwarding its identifiers."""
    purchase_id: int
    actual_method: int
    cost_minor: int
    paid_at: int
    event_revision: str


def check(condition):
    if not condition:
        raise ValueError("Observation precondition not met")


def decode(data):
    return json.loads(data, object_pairs_hook=guard._reject_duplicate_json_keys,
                      parse_constant=guard._reject_non_finite_json)


class BuffReads(Client):
    def __init__(self):
        super().__init__(verify=True, trust_env=False, follow_redirects=False)

    def request(self, method, url, **kwargs):
        check(method == "GET" and url in (buff.API_USER_INFO, buff.API_HISTORY)
              and kwargs.get("verify") is True and set(kwargs) <= {"headers","params","verify","timeout"})
        return super().request(method, url, follow_redirects=False, **kwargs)


def _safe_history(data):
    # Only protocol fields, never product descriptions or search terms.
    signals = {"message": " ".join(str(data.get(k) or "") for k in
                                   ("code", "message", "msg", "error", "error_text", "state_text"))}
    check(not buff._is_verification_required(signals) and not buff._is_rate_limited(200, signals)
          and data.get("state_text") not in ("等待付款", "等待支付", "待付款", "待支付")
          and not any(data.get(k) for k in ("risk", "is_risk", "risk_control", "need_verify",
                                            "captcha", "need_captcha", "need_pay", "pending_payment")))


def _paid_increment(order, purchase, owner, started_at, *, cashier=None):
    oid = purchase["buff_order_id"]
    created, paid = order.get("created_at"), order.get("buyer_pay_time")
    state = order.get("state")
    # BUFF can label a paid offer wait PAYING. Only -1 explicitly rules out
    # a live payment timer; a missing or malformed deadline is not proof.
    check(state in ("TO_DELIVER", "DELIVERING", "RECEIVING", "SUCCESS", "PAYING",
                    "FINISHED", "ACCEPTED", "COMPLETED")
          and (state != "PAYING" and "pay_expire_timeout" not in order
               or str(order.get("pay_expire_timeout")) == "-1")
          and not buff._history_item_is_awaiting_payment(order)
          and not order.get("error_text") and not order.get("error")
          and order.get("batch_id") in (None, "")
          and type(created) is int and type(paid) is int and 0 < created <= paid <= time.time()
          and int(started_at) <= created and paid <= purchase["at"] + 60
          and order.get("buyer_steamid") == owner and order.get("game") == "csgo"
          and str(order.get("id")) == oid and matches_cs2_order(order, oid, owner)
          and str(order.get("goods_id")) == str(purchase["goods_id"])
          and order.get("_market_hash_name") == purchase["name"]
          and "price_with_pay_fee" in order)
    link = sell_link_status(order, purchase["buff_sell_order_id"])
    price = purchase["price"]
    if cashier is None:
        check(matches_channel(order, 49, require_echo=True)
              and matches_charge(order, price) and link == "matched")
        return

    # Only a validated local debit can explain a different actual channel or
    # explicit nulls. Never fill missing fields or rewrite a history row.
    text = order.get("state_text", "")
    check(isinstance(cashier, _VerifiedDebit) and cashier.purchase_id == purchase["_db_id"]
          and paid == cashier.paid_at and buy_amount_minor(price) == cashier.cost_minor
          and order.get("pay_expire_timeout") == -1
          and link in ("matched", "null")
          and (matches_charge(order, price) or charge_unverified(order, price))
          and order.get("paid", True) is True
          and all(order.get(k, False) is False for k in
                  ("buyer_cookie_invalid", "refunded", "is_refund", "is_refunded", "closed"))
          and ("progress" not in order or type(order["progress"]) is int
               and order["progress"] > 0 and order["progress"] not in (102, 105, 106))
          and isinstance(text, str) and not history._PENDING.search(text)
          and not history._NOT_PAID.search(text) and not re.search(r"失败|取消|关闭|unpaid|refund", text, re.I))
    # Same pure channel, real-price, zero-fee and price-echo checks as continuation.
    history._verify_paid(order, cashier.cost_minor, cashier.actual_method)


def read_buff(credentials, owner, policy, *, managed=None, started_at=None, cashier=None):
    managed = managed or {}
    cashier = cashier or {}
    reserved = set(managed) | {p["buff_sell_order_id"] for p in managed.values()}
    seen = set()
    orders = []
    pages = None
    with BuffReads() as session:
        client = buff.BuffBuyer(credentials["cookies"], user_agent=credentials["user_agent"],
                                account_id="default", request_policy=policy, session=session)
        check(client.verify_session() and client.steam_id == owner)
        for page in range(1, history._MAX_PAGES + 1):
            response = client._make_request(
                "GET", buff.API_HISTORY,
                params={"game":"csgo", "page_num":str(page), "page_size":"30"},
                headers={"Referer":"https://buff.163.com/market/buy_order/history?game=csgo"})
            check(response.get("code") == "OK")
            data = response["data"]
            _safe_history(response)
            _safe_history(data)
            pages = buff._history_page_count(data, pages)
            items = data["items"]
            check("total_page" in data and pages and page <= pages <= history._MAX_PAGES
                  and isinstance(items, list) and 0 < len(items) <= 30
                  and (page == pages or len(items) == 30)
                  and str(data.get("page_num", page)) == str(page))
            for item in items:
                check(isinstance(item, dict) and type(item.get("id")) in (int, str))
                _safe_history(item)
                oid = str(item["id"])
                check(valid_order_id(oid))
                info = data["goods_infos"].get(str(item["goods_id"]), {})
                order = dict(item, _market_hash_name=info.get("market_hash_name"))
                if oid in managed:
                    check(oid not in seen)
                    _paid_increment(order, managed[oid], owner, started_at, cashier=cashier.get(oid))
                    seen.add(oid)
                else:
                    check(item["state"] in ("SUCCESS", "FAIL", "REFUNDED"))
                    if reserved:
                        check(oid not in reserved and reserved.isdisjoint(
                            str(part.get(key) or "").strip()
                            for part in (item, item.get("asset_info") or {})
                            for key in ("order_id", "buff_order_id", "bill_order_id",
                                        "sell_order_id", "buff_sell_order_id")))
                # Do not discard managed rows: discover still needs every
                # bill and seller asset to detect ambiguous legacy ownership.
                orders.append(order)
            if page == pages:
                check(seen == managed.keys())
                return orders
    raise ValueError("Incomplete history")


class SteamReads:
    """Separate clients: no community cookie goes to the web API or vice versa."""
    def __init__(self, cookies, owner, *, verify):
        check(verify is True and owner.isascii() and owner.isdecimal())
        self.owner = owner
        self.community = httpx.Client(headers=MARKET_HEADERS, trust_env=False, follow_redirects=False)
        self.api = httpx.Client(trust_env=False, follow_redirects=False)
        for key, value in parse_cookies(cookies).items():
            self.community.cookies.set(key, value, domain="steamcommunity.com", path="/")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.community.close()
        self.api.close()

    def get(self, url, *, params, timeout):
        if url == steam._COMMUNITY:
            check(params is None)
            response = self.community.get(url, timeout=timeout)
            if response.status_code in (301, 302):
                target = str(response.request.url.join(response.headers.get("location", "")))
                check(re.fullmatch(r"https://steamcommunity[.]com/(?:profiles/" + self.owner
                                   + r"|id/[a-zA-Z0-9_-]{1,100})/tradehistory/?", target))
                time.sleep(2.2)
                response = self.community.get(target, timeout=timeout)
            return response
        check(url == steam._HISTORY and set(params) == {"access_token","input_json"}
              and steam._jwt_subject(params["access_token"]) == self.owner)
        self.api.cookies.clear()
        time.sleep(2.2)
        return self.api.get(url, params=params, timeout=timeout)


def _cashier_events(ledger, events):
    """Index independent receipts only after continuation_view verified the purchases."""
    check(isinstance(events, list) and (not events or ledger["runs"] == 1))
    if not events:
        return {}
    managed = {p["_db_id"]: p for p in ledger["purchases"] if p.get("run_id")}
    ids = {e["id"] for e in ledger["events"] if e["purchase_id"] in managed}
    keys, by_order = set(), {}
    started = int(ledger["run"]["started_at"])
    now = time.time()
    for event in events:
        check(isinstance(event, dict) and type(event.get("purchase_id")) is int
              and event["purchase_id"] in managed)
        purchase = managed[event["purchase_id"]]
        oid, at = purchase["buff_order_id"], purchase["at"]
        key, eid = event.get("dedupe_key"), event.get("id")
        check(oid not in by_order and valid_order_id(eid) and eid not in ids
              and isinstance(key, str) and re.fullmatch(r"cashier:[0-9a-f]{32}", key) and key not in keys
              and event.get("kind") == "cashier_verified" and event.get("source") == "application"
              and event.get("precision") == "exact"
              and type(event.get("occurred_at")) in (int, float) and event["occurred_at"] == at
              and type(event.get("recorded_at")) in (int, float) and at <= event["recorded_at"] <= now)
        details = event.get("details")
        check(isinstance(details, dict)
              and set(details) == {"requested_method", "actual_method", "cost_minor", "fee_minor", "paid_at"}
              and all(type(v) is int for v in details.values())
              and details["requested_method"] == 49 and details["actual_method"] in (49, 50)
              and details["cost_minor"] == buy_amount_minor(purchase["price"])
              and details["fee_minor"] == 0 and max(1, started) <= details["paid_at"] <= at)
        ids.add(eid)
        keys.add(key)
        by_order[oid] = _VerifiedDebit(purchase["_db_id"], details["actual_method"], details["cost_minor"],
                                       details["paid_at"], _revision(event, purchase["account_id"]))
    return by_order


def read_ledger(active, *, full=None, cashier=None):
    """Expose only the old view; retain the same complete SQL cut for collect."""
    with httpx.Client(transport=httpx.HTTPTransport(uds=str(active/"http/app.sock")),
                      trust_env=False, follow_redirects=False, timeout=5) as client:
        mode = client.get("http://localhost/api/runtime").raise_for_status().json()
        check(mode["operation_mode"] == "console" and mode["read_only"] is True
              and mode["pipeline_active"] is False and mode["trading_enabled"] is False
              and mode["tasks_active"] == 0)
    result = subprocess.run(
        ["/usr/bin/psql", "-XqAtw", "-v", "ON_ERROR_STOP=1", "-h", str(active/"pg"),
         "-U", "aether_console_ro", "-d", "aetherswap"],
        input="BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SET LOCAL statement_timeout='8s';"
              "SHOW default_transaction_read_only;" + _OBSERVATION_SQL + "; ROLLBACK;",
        text=True, check=True, timeout=12, capture_output=True,
        env={"PGPASSFILE":str(active/"secret/pgpass"), "PGCLIENTENCODING":"UTF8", "PGCONNECT_TIMEOUT":"3"})
    default, data = result.stdout.split("\n", 1)
    check(default == "on")
    ledger = decode(data)
    check(isinstance(ledger, dict))
    events = ledger.pop("cashier_verified", [])
    directory = active / "observations"
    view = continuation_view(ledger, path=directory / "buy-contract.json")
    check(view["purchases"] and view["events"])
    proofs = _cashier_events(ledger, events)
    if ledger["runs"]:
        # The grant pins totals, not every legacy identity. Never issue a
        # fresh revision for a changed prefix. No previous facts are reused.
        prior = directory / "delivery.json"
        check(not prior.is_symlink() and prior.is_file() and prior.stat().st_size <= 65536)
        sealed = decode(prior.read_bytes())
        check(isinstance(sealed, dict) and type(sealed.get("v")) is int and sealed["v"] == 2
              and sealed.get("revision") == _display_revision(view, ledger["run"]["account_id"]))
    if full is not None:
        full.update(ledger)
    if cashier is not None:
        cashier.update(proofs)
    return view


def configuration(config):
    return {name:decode((config/(name+".json")).read_bytes()) for name in (
        "credentials","accounts","app_config","buff_checkout_guard","buff_session_status",
        "buff_request_policy","buff_buyer_offers")}


def collect(config, active):
    with (config/"buff_checkout_guard.json.lock").open("rb") as activity, (
            config/"buff_buyer_offers.lock").open("rb") as offers:
        for stream in (activity, offers):
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        initial = configuration(config)
        auth = initial["buff_session_status"]
        journal = initial["buff_checkout_guard"]
        check(guard._journal_is_valid(journal) and not journal["unresolved"] and journal["stage"] == "resolved"
              and auth["status"] == "valid" and not any(auth["observed_auth_flags"].values())
              and not initial["buff_request_policy"]["accounts"]
              and all(row["state"] == "submitted" for row in initial["buff_buyer_offers"].values())
              and initial["app_config"]["buff"]["game"] == "csgo")
        creds, accounts = initial["credentials"], initial["accounts"]
        owner = creds["steam"]["steam_id"]
        check([a["steam_id"] for a in accounts["accounts"] if a["id"] == accounts["current_id"]] == [owner]
              and steam._jwt_subject(steam._session_token(creds["steam"]["cookies"], owner)) == owner)
        before, after = {}, {}
        proofs, rechecked = {}, {}
        ledger = read_ledger(active, full=before, cashier=proofs)
        check(ledger["runs"] == 0 and all(row["account_id"] == owner for row in ledger["purchases"]))
        managed = {}
        if before.get("runs") == 1:
            managed = {p["buff_order_id"]: p for p in before["purchases"] if p.get("run_id")}
        revision = _revision((before, proofs), owner)
        policy = buff.BuffRequestPolicy(state_path=config/"buff_request_policy.json", min_interval=2.65)
        time.sleep(2.65)
        orders = read_buff(creds["buff"], owner, policy, managed=managed, cashier=proofs,
                           started_at=before["run"]["started_at"] if managed else None)
        checked_at = int(time.time())
        targets = discover(ledger, orders, owner, checked_at)
        check(targets and configuration(config) == initial)
        facts = steam.read_transfer_history(creds["steam"], list(targets), session_factory=SteamReads)
        check(configuration(config) == initial and ledger == read_ledger(active, full=after, cashier=rechecked)
              and revision == _revision((after, rechecked), owner))
        return report(ledger, owner, targets, facts, checked_at)


def publish(config, active, out):
    snapshot = collect(config, active)
    check(snapshot["items"])
    with tempfile.NamedTemporaryFile(dir=out.parent, mode="w", delete=False) as stream:
        tmp = Path(stream.name)
        try:
            json.dump(snapshot, stream, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(tmp, out)
        finally:
            tmp.unlink(missing_ok=True)
    print(json.dumps(dict(checked_at=snapshot["checked_at"], incoming=len(snapshot["items"]),
                          protected=sum(i["settles_at"] > snapshot["checked_at"] for i in snapshot["items"]))))


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--active", required=True, type=Path)
    args = parser.parse_args()
    try:
        check(sys.flags.isolated and sys.dont_write_bytecode and args.active.is_absolute()
              and args.config.is_absolute() and args.active.resolve() == args.active
              and args.config.resolve() == args.config)
        publish(args.config, args.active, args.active/"observations/delivery.json")
    except Exception as error:
        sys.exit("No snapshot published: " + type(error).__name__)
