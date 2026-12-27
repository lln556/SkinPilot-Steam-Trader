"""Single-process existing-asset service. No HTTP, buyer, migrations or order replay."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import signal
import sys
import time

from app.services import continuation_terms
from app.operation_mode import require_business
from app.services import buff_checkout_guard as guard
from app.services.lifecycle import begin_shutdown, is_shutting_down, wait_for_shutdown
from app.services.managed_status import REPORT, project, publish

CONFIG = Path(__file__).resolve().parents[1] / "config"
PLAN = Path("/run/secrets/managed.json")
DATABASE = "postgresql+psycopg://aether_inventory@aetherswap-db:5432/aetherswap"
INITIAL = dict(phase="checking", market_at=0, market_ok=False, owned=0, eligible=0,
               submitted=0, sale_blocked=True, watch=None, confirmed=0, confirmation_blocked=False)


class _BuyBlocked(RuntimeError):
    """Only a matching pending checkout or BUFF restriction may park the seller."""


def require(condition):
    if not condition:
        raise RuntimeError("managed worker prerequisite not satisfied")


def assess_assets(verify, *, confirmation=None):
    """Accounting never writes to Steam. A verified listing has its own authorization gate."""
    from app.services.trading_worker import run_trading_cycle
    from app.sell_pipeline import run_managed_sale

    market = run_trading_cycle(reconcile_only=True)
    ok = market.get("ok") is True
    sale = dict(owned=0, eligible=0, submitted=0, blocked=True)
    confirmation_result = dict(confirmed=0, blocked=False)
    if ok and not is_shutting_down() and verify():
        if confirmation is not None:
            confirmation_result = confirmation(verify=verify)
        if confirmation_result["blocked"] is False and not is_shutting_down() and verify():
            sale = run_managed_sale(verify=verify)
    confirmed = confirmation_result["confirmed"]
    confirmation_blocked = confirmation_result["blocked"]
    print(json.dumps(dict(event="market", ok=ok, listings=market.get("listings"),
                          sold=market.get("sold"), rate_limited="429" in str(market.get("error")),
                          owned=sale["owned"], eligible=sale["eligible"], submitted=sale["submitted"],
                          blocked=sale["blocked"], confirmed=confirmed,
                          confirmation_blocked=confirmation_blocked)), flush=True)
    return dict(market_ok=ok, market_at=int(time.time()), owned=sale["owned"],
                eligible=sale["eligible"], submitted=sale["submitted"], sale_blocked=sale["blocked"],
                confirmed=confirmed, confirmation_blocked=confirmation_blocked)


def _read(path):
    return json.loads(path.read_bytes(), object_pairs_hook=guard._reject_duplicate_json_keys,
                      parse_constant=guard._reject_non_finite_json)


def identity_owner(plan):
    """Pin the effective strategy store, not the default strategy or a guessed budget."""
    from app.accounts import get_current_account
    from app.config_loader import get_steam_credentials
    from app.services.steam_auth import steam_id_from_cookie_str
    from app.services.steam_receipt_evidence import _jwt_subject, _session_token

    for name in ("app_config.json", "strategies.json", "__init__.py"):
        require(hashlib.sha256((CONFIG/name).read_bytes()).hexdigest() == plan[name])
    require(not (CONFIG/"strategy_modules.json").exists())
    creds, account = _read(CONFIG/"credentials.json"), get_current_account() or {}
    # The normal account/config loaders cache successful reads. Compare the
    # live files too, including between pricing and reserving the asset.
    raw = _read(CONFIG/"accounts.json")
    require(account.get("id") and raw["current_id"] == account["id"]
            and [a for a in raw["accounts"] if a.get("id") == raw["current_id"]] == [account])
    owner = account.get("steam_id", "")
    require(owner and hashlib.sha256(owner.encode()).hexdigest() == plan["owner"])
    require(account.get("currency_code") == "CNY" and creds["buff"]["generation"] == plan["generation"])
    steam = get_steam_credentials()
    require(steam == creds["steam"] and steam["steam_id"] == owner
            and steam_id_from_cookie_str(steam["cookies"]) == owner
            and _jwt_subject(_session_token(steam["cookies"], owner)) == owner)
    return owner


def _contract(plan, owner):
    if "continuation" not in plan:
        return None
    terms = continuation_terms.load()
    boundary = terms.boundary()
    pin = plan["continuation"]
    require(type(pin) is dict and set(pin) == {*boundary, "run_id", "owner"}
            and all(type(pin[k]) is int and pin[k] == v for k, v in boundary.items())
            and isinstance(pin["run_id"], str) and re.fullmatch("[0-9a-f]{32}", pin["run_id"])
            and isinstance(owner, str) and owner and owner.isprintable() and owner == owner.strip()
            and pin["owner"] == hashlib.sha256(owner.encode()).hexdigest() == plan.get("owner", pin["owner"])
            and type(plan.get("offers", terms.offers)) is int and plan.get("offers", terms.offers) == terms.offers)
    return pin


def check_offers(connection, plan, owner):
    """Check the local offer journal without acquiring locks or ending the caller's transaction."""
    pin = _contract(plan, owner)
    offers = _read(CONFIG/"buff_buyer_offers.json")
    require(isinstance(offers, dict) and all(isinstance(v, dict) and v.get("state") == "submitted"
                                             for v in offers.values()))
    if pin is None:
        require(len(offers) == plan["offers"])
        return True

    from sqlalchemy import text
    from buff.order_identity import valid_order_id

    # Partition even when the original count matches: a new order must not
    # reuse an old journal key. Seller-initiated deliveries need no buyer offer.
    require(connection is not None and not connection.closed and not connection.invalidated)
    schema = {"sqlite": "main", "postgresql": "public"}.get(connection.dialect.name)
    require(schema)
    rows = connection.execute(text(f"""
        SELECT p.buff_order_id FROM {schema}.purchase p
        JOIN {schema}.buyrun r ON r.id=1 AND r.run_id=p.run_id AND r.account_id=p.account_id
        WHERE p.id>:cut AND p.run_id=:run AND p.account_id=:owner AND r.budget_minor=:budget
          AND p.platform='BUFF' AND p.app_id=730 AND (SELECT count(*) FROM {schema}.buyrun)=1
    """), dict(cut=pin["legacy_max_id"], run=pin["run_id"], owner=owner, budget=pin["budget_minor"]))
    orders = list(rows.scalars())
    require(all(valid_order_id(oid) for oid in orders) and len(set(orders)) == len(orders))
    legacy = offers.copy()
    for oid in orders:
        if oid in legacy:
            entry = legacy.pop(oid)
            require(entry.get("steam_id") == owner and set(entry) <= {"steam_id", "state", "at", "updated_at"})
    encoded = json.dumps(legacy, sort_keys=True, separators=(",", ":")).encode()
    require(len(legacy) == continuation_terms.load().offers and hashlib.sha256(encoded).hexdigest() == plan.get("offers_digest"))
    return True


def _check_activity(owner, pin):
    journal = _read(CONFIG/"buff_checkout_guard.json")
    require(isinstance(journal, dict) and guard._journal_is_valid(journal))
    if pin and journal["unresolved"]:
        require(journal.get("account_id") == owner and journal.get("run_id") == pin["run_id"])
        raise _BuyBlocked()
    require(journal["stage"] == "resolved" and not journal["unresolved"])
    circuits = _read(CONFIG/"buff_request_policy.json")["accounts"]
    auth = _read(CONFIG/"buff_session_status.json")
    flags = auth["observed_auth_flags"]
    require(isinstance(circuits, dict) and isinstance(flags, dict))
    if circuits or auth["status"] != "valid" or any(flags.values()):
        if pin:
            raise _BuyBlocked()
        require(False)


def current_owner(plan):
    """Bootstrap only. With a continuation, each worker must audit offers on its locked connection."""
    owner = identity_owner(plan)
    pin = _contract(plan, owner)
    _check_activity(owner, pin)
    if pin is None:
        check_offers(None, plan, owner)
    return owner


def check_ledger(connection, plan):
    from sqlalchemy import text
    # Never transparently reconnect after losing the session advisory lock.
    require(not connection.closed and not connection.invalidated)
    owner = identity_owner(plan) if "continuation" in plan else current_owner(plan)
    pin = _contract(plan, owner)
    # SQL privileges cannot create a purchase, open a run or reassign an asset.
    row = connection.execute(text("""
        SELECT current_database()='aetherswap' AND current_user='aether_inventory'
        AND EXISTS (SELECT FROM pg_locks WHERE locktype='advisory' AND granted
                    AND pid=pg_backend_pid() AND classid=427184 AND objid=2 AND objsubid=2)
        AND NOT has_any_column_privilege('purchase','INSERT')
        AND NOT has_column_privilege('purchase','assetid','UPDATE')
        AND NOT has_table_privilege('buyrun','INSERT,UPDATE,DELETE')
        AND (NOT EXISTS (SELECT FROM buyrun) OR :continuing)
        AND NOT EXISTS (SELECT FROM giftintent)
        AND NOT EXISTS (SELECT FROM repricejob WHERE status NOT IN ('completed','sold','cancelled'))
        AND NOT EXISTS (SELECT FROM purchase WHERE account_id IS NULL OR account_id<>:owner),
        (SELECT count(*) FROM purchase),
        (SELECT check_interval_seconds FROM tradingpolicy WHERE id=1),
        (SELECT next_check_at FROM tradingpolicy WHERE id=1),
        (SELECT count(*) FROM buyrun)
    """), {"owner": owner, "continuing": pin is not None}).one()
    require(row[0] and row[1] > 0 and row[2] == plan["market_interval"])
    if pin is None:
        require(row[4] == 0 and row[1] == plan["purchases"])
    else:
        require(row[4] in (0, 1) and plan["purchases"] == pin["legacy_count"] and row[2] == 600)
        if row[4] == 0:
            from utils.money import buy_amount_minor
            require(row[1] == pin["legacy_count"])
            old = list(connection.execute(text("SELECT id, run_id, price FROM purchase ORDER BY id")))
            require(len(old) == row[1] and old[-1][0] == pin["legacy_max_id"]
                    and all(item[1] is None for item in old)
                    and sum(buy_amount_minor(item[2]) for item in old) == pin["legacy_cost_minor"])
        else:
            from app.services.continuation_store import status
            audited = status(connection, owner, pin)
            require(row[1] == pin["legacy_count"] + audited["count"])
        # A pending checkout can have an in-flight offer. It cannot excuse
        # lost session privileges or a different ledger. Never sleep in a DB transaction.
        try:
            _check_activity(owner, pin)
        except _BuyBlocked:
            connection.rollback()
            raise
        check_offers(connection, plan, owner)
    connection.commit()
    return row[2], row[3] or 0


@contextmanager
def exclusive_worker():
    from app.database import get_engine
    with (REPORT.parent/"worker.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Detached connections are closed, not returned to the pool with an advisory lock.
        with get_engine().connect() as conn:
            conn.detach()
            require(conn.exec_driver_sql("SELECT pg_try_advisory_lock(427184, 2)").scalar_one())
            conn.commit()
            yield conn


def session_ready(owner, *, renew):
    """The caller holds the shared activity slot through renewal and the sale checks."""
    from app.config_loader import get_steam_credentials, load_app_config_validated
    from app.services.steam_auth import steam_cookie_expiry, try_steam_auto_relogin
    from app.services.steam_receipt_evidence import _jwt_subject, _session_token

    cred = get_steam_credentials()
    expiry = steam_cookie_expiry(cred["cookies"]) or 0
    minutes = (load_app_config_validated().get("system") or {}).get("steam_session_keepalive_minutes", 0)
    if renew and minutes > 0 and expiry - time.time() <= 3600:
        require(try_steam_auto_relogin(force=True)[0])
        cred = get_steam_credentials()
        expiry = steam_cookie_expiry(cred["cookies"]) or 0
    return (expiry > time.time() + 120 and cred["steam_id"] == owner
            and _jwt_subject(_session_token(cred["cookies"], owner)) == owner)


def schedule(connection, result, interval):
    from sqlalchemy import text
    when = result["market_at"] + interval
    connection.execute(text("""
        UPDATE tradingpolicy SET last_check_at=:at, next_check_at=:due, last_error=:issue WHERE id=1
    """), dict(at=result["market_at"], due=when, issue="" if result["market_ok"] else "市场核对未完成，暂不上架"))
    connection.commit()
    return when


def restart_view(owner, plan, market_due, *, path=REPORT, now=None):
    """Retain only a recent display sample and the read-only watch cooldown.

    The DB schedule and fresh platform checks alone gate market operations.
    Neither a saved status file nor a previous success can authorize a write.
    """
    now = time.time() if now is None else now
    state = INITIAL.copy()
    last = project(owner, path=path, now=now)
    if not last or last["phase"] not in {"running", "stopped"}:
        return state, 0
    if 0 < last["market_at"] <= now < market_due == last["market_at"] + plan["market_interval"]:
        state.update({k: v for k, v in last.items() if k not in {"phase", "watch"}})
    watch = None if "continuation" in plan else last.get("watch")
    if (watch and watch["max_discount"] == plan["entry"] and watch["max_final_cost_ratio"] == plan["final"]
            and now < watch["started_at"] + watch["retry_interval"]):
        state["watch"] = watch
        return state, watch["started_at"] + watch["retry_interval"]
    return state, 0


def _scan_watch(plan, cfg):
    from app.services.market_watch import scan_market
    try:
        scan = scan_market(plan["strategy_id"])
        print(json.dumps({"event":"market_watch", **scan}), flush=True)
        return scan
    except Exception as exc:
        print(json.dumps({"event":"watch_unavailable", "kind":type(exc).__name__}), flush=True)
        retry = max(60, int(cfg["pipeline"]["retry_interval_seconds"]))
        return dict(state="error", started_at=int(time.time()), candidates=0,
                    checked=0, passed=0, retry_interval=retry,
                    max_discount=plan["entry"], max_final_cost_ratio=plan["final"])


def serve(connection, owner, plan, state, watch_due):
    from app.config_loader import load_app_config_validated
    cfg = load_app_config_validated()
    continuing = "continuation" in plan
    if continuing:
        state["watch"] = None
    listing_interval = int(cfg["pipeline"]["listing_check_interval_seconds"])
    market_due = 0
    session_due = 0
    confirmation = None
    if (plan.get("allow_verified_listing_confirmation") is True
            and cfg.get("steam_confirm", {}).get("enabled") is True):
        from app.services.managed_confirmation import confirm_managed_listings
        confirmation = confirm_managed_listings
    keepalive = max(60, int(cfg["system"]["steam_session_keepalive_minutes"] * 60))

    def verify():
        check_ledger(connection, plan)
        return not is_shutting_down() and identity_owner(plan) == owner and session_ready(owner, renew=False)

    while not is_shutting_down():
        try:
            # Keep the slot from the first guard read through every confirmation,
            # listing and schedule write. verify() must not acquire it again.
            with guard.buff_activity_guard():
                if is_shutting_down():
                    break
                interval, due = check_ledger(connection, plan)
                market_due = max(market_due, due)
                if time.time() >= session_due:
                    require(identity_owner(plan) == owner and session_ready(owner, renew=True))
                    session_due = time.time() + keepalive
                if time.time() >= market_due and not is_shutting_down():
                    require(verify())
                    result = assess_assets(verify, confirmation=confirmation)
                    # Confirmation and listing can turn verification failures
                    # into blocked results. Recheck before the schedule write.
                    check_ledger(connection, plan)
                    state.update(result)
                    market_due = schedule(connection, result, max(interval, listing_interval))
                if not continuing and time.time() >= watch_due and not is_shutting_down():
                    require(verify())
                    state["watch"] = _scan_watch(plan, cfg)
                    watch_due = time.time() + state["watch"]["retry_interval"]
                state["phase"] = "running" if state["market_at"] else "checking"
        except _BuyBlocked:
            # No retry, acknowledgment, policy reset or market scheduling while parked.
            state.update(INITIAL, phase="blocked")
            session_due = 0
        publish(owner, state)
        wait_for_shutdown(12)


def main(mode):
    require_business()
    require(mode in ("check", "serve") and os.environ.get("AETHERSWAP_OPERATION_MODE") == "business")
    require(os.environ.get("AETHERSWAP_DATABASE_URL") == DATABASE and os.environ.get("PGPASSFILE") == "/run/secrets/pgpass")
    plan = _read(PLAN)
    require(plan["scope"] == "existing-cs2-inventory" and os.statvfs(PLAN).f_flag & os.ST_RDONLY)
    with guard.buff_activity_guard():
        owner = identity_owner(plan) if "continuation" in plan else current_owner(plan)
    from app.strategy_engine import apply_strategy_to_config
    from app.config_loader import load_app_config_validated
    from app.state import request_stop
    sell = apply_strategy_to_config(load_app_config_validated(), "sell")
    require(sell["_strategy_runtime"]["sell"]["active_strategy_id"] == plan["sell_id"])
    require(sell["pipeline"]["sell_strategy"] == plan["sell_strategy"] == 1
            and sell["pipeline"]["max_final_cost_ratio"] == plan["final"])
    if "continuation" not in plan:
        from app.services.market_watch import _watch_config
        watch = _watch_config(plan["strategy_id"])
        require(watch["pipeline"]["max_discount"] == plan["entry"]
                and watch["pipeline"]["max_final_cost_ratio"] == plan["final"])

    def stop(*_):
        begin_shutdown()
        request_stop()

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, stop)
    with exclusive_worker() as connection:
        try:
            with guard.buff_activity_guard():
                _, market_due = check_ledger(connection, plan)
                require(session_ready(owner, renew=False))
        except _BuyBlocked:
            if mode == "check":
                raise
            state, watch_due = dict(INITIAL, phase="blocked"), 0
        else:
            if mode == "check":
                print("OK: account, grant, strategy, checkout and ledger; no platform calls")
                return
            state, watch_due = restart_view(owner, plan, market_due)
        publish(owner, state)
        try:
            serve(connection, owner, plan, state, watch_due)
        finally:
            state["phase"] = "stopped" if is_shutting_down() else "blocked"
            publish(owner, state)


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        main(sys.argv[1])
    except Exception as exc:
        import traceback
        print(json.dumps(dict(event="halt", kind=type(exc).__name__,
                              frames=[(Path(f.filename).name, f.lineno) for f in traceback.extract_tb(exc.__traceback__)])), flush=True)
        sys.exit(1)
