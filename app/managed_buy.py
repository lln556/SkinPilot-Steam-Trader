"""One explicitly started, budget-fenced continuation. No scheduler, HTTP or grant API."""
from contextlib import contextmanager
from copy import deepcopy
import fcntl
import json
import logging
import os
from pathlib import Path
import signal
import sys
import time
import traceback

from app.services import continuation_terms
from app import managed
from app.config_loader import get_buff_credentials, get_steam_credentials
from app.database import get_engine, mark_offer_started
from app.managed import CONFIG, PLAN, require
from app.operation_mode import require_business
from app.services import buff_checkout_guard as guard, buy_run
from app.services import continuation_checkout as checkout, continuation_store as store
from app.services.buff_auth import get_buff_auth_lock
from app.services.buff_client import BuffClient, BUFF_ACCOUNT_ID
from app.services.buff_offer_support import buyer_offer_available
from app.services.buff_session import _account, _identity
from app.services.continuation_status import publish, REPORT
from app.services.lifecycle import begin_shutdown, is_shutting_down, wait_for_shutdown
from app.services.market_watch import _watch_config, _in_window
from app.state import get_state
from buff import buyer as api
from buff.alipay_preview import alipay_preview
from buff.bill_status import _BILL_INFO
from buff.buyer_offer import awaits_buyer_offer, buyer_session
from buff.continuation_history import require_clear_history
from utils.http_client import Client
from utils.money import buy_amount_minor


DATABASE = "postgresql+psycopg://aether_buyer@aetherswap-db:5432/aetherswap"
READS = {api.API_USER_INFO, api.API_SELL_ORDER, api.API_HISTORY, api.API_BUY_PREVIEW, _BILL_INFO}
WRITES = {api.API_BUY, api.API_BUYER_SEND_OFFER, api.API_ASK_SELLER_SEND}
INTERVAL = 2.65


def event(action, **fields):
    print(json.dumps(dict(event=action, at=int(time.time()), **fields)), flush=True)


def effective(plan, run):
    """Apply the original policy snapshot, not the saved default strategy."""
    terms = continuation_terms.load()
    contract = plan["continuation"]
    require(plan["strategy_id"] == terms.strategy_id
            and contract["run_id"] == run["run_id"]
            and contract["budget_minor"] == run["budget_minor"] == terms.budget_minor
            and run["completed"] is False and 0 <= run["spent_minor"] < run["budget_minor"]
            and run["remaining_minor"] == run["budget_minor"] - run["spent_minor"])
    cfg = deepcopy(_watch_config(plan["strategy_id"]))
    pipe, buff = cfg["pipeline"], cfg["buff"]
    require(pipe["max_discount"] == plan["entry"] == terms.entry
            and pipe["max_final_cost_ratio"] == plan["final"] == terms.final
            and pipe["retry_interval_seconds"] == 900 and pipe["start_time_limit_enabled"] is False
            and buy_amount_minor(pipe["target_balance"]) == terms.original_minor
            and buff["game"] == "csgo" and buff["pay_method"] == "alipay"
            and buff["auto_send_buyer_offer"] is True)
    pipe["target_balance"] = run["budget_minor"] / 100
    cfg["_buy_run"] = run.copy()
    return cfg


class BuffTransport(Client):
    def __init__(self):
        super().__init__(verify=True, trust_env=False, follow_redirects=False)

    def request(self, method, url, **kwargs):
        require((method == "GET" and url in READS | {api.API_ALIPAY_CASHIER}
                 or method == "POST" and url in WRITES)
                and kwargs.get("verify") is True and not kwargs.get("allow_redirects")
                and not kwargs.get("follow_redirects") and not kwargs.get("proxies"))
        return super().request(method, url, **kwargs)


class SingleClient(BuffClient):
    """Bind a live preview to one checkout, never reuse a response from another scan."""
    def __init__(self, owner, credentials, check_history):
        self.owner = owner
        self.check_history = check_history
        self._fresh = None
        super().__init__(credentials["cookies"], user_agent=credentials["user_agent"],
                         credential_generation=credentials["generation"], pay_method="alipay")

    def _new_buyer(self, cookies, user_agent):
        return api.BuffBuyer(cookies, pay_method=49, user_agent=user_agent, account_id=BUFF_ACCOUNT_ID,
                             session=BuffTransport(), request_timeout=12, request_policy=api.BuffRequestPolicy(
                                 state_path=CONFIG/"buff_request_policy.json", min_interval=INTERVAL))

    def close(self):
        self._buyer.session.close()

    def _run(self, operation):
        with get_buff_auth_lock(), guard.buff_activity_guard():
            return super()._run(operation)

    def prepare_single_buy(self, game, goods_id, sell_order_id, price, *, can_preview=None):
        self._fresh = None
        require(game == "csgo" and self.verified_steam_id == self.owner and not guard.get_unresolved_checkout())
        self.check_history()
        preview = self._run_bound(self.owner, lambda b: b.preview_buy(
            game, goods_id, sell_order_id, price, can_preview=can_preview))
        alipay_preview(preview, goods_id=goods_id, sell_order_id=sell_order_id, steam_id=self.owner, price=price)
        self._fresh = (preview, goods_id, sell_order_id, price, time.monotonic())
        return dict(success=True, created=False, preview=preview)

    def checkout(self, *, run, preview, **kwargs):
        fresh, self._fresh = self._fresh, None
        require(fresh and fresh[0] is preview and 0 <= time.monotonic() - fresh[4] < 15
                and self.owner == run["account_id"] == self.verified_steam_id)
        gid, sale, _, _, price = checkout.listing_key(kwargs["listing"])
        require((gid, sale, price) == fresh[1:4])
        return self._run_bound(self.owner, lambda b: checkout.settle(
            b, run=run, preview=preview, identity=self.get_credential_identity(), **kwargs))

    def history(self, expected):
        return self._run_bound(self.owner, lambda b: require_clear_history(
            b, owner=self.owner, expected_orders=expected, since=continuation_terms.load().since))


def finish_offer(buyer, cfg, payment, row, permitted):
    """Called after a second read of the same paid bill, never on a history alias."""
    owner, oid = payment["account_id"], payment["buff_order_id"]
    if (row.get("id") != oid or row.get("buyer_steamid") != owner
            or row.get("sell_order_id") != payment["buff_sell_order_id"]
            or row.get("goods_id") != payment["goods_id"] or not permitted()):
        return False
    if awaits_buyer_offer(row):
        credentials = get_steam_credentials()
        if credentials["steam_id"] != owner or not buyer_offer_available(cfg):
            return False
        cookie = buyer_session(credentials["cookies"], owner)
        result = buyer._submit_buyer_offer("csgo", oid, owner, cookie, can_send=permitted)
        if not isinstance(result, dict) or result.get("submitted") is not True:
            return False
    elif (row.get("state") == "TO_DELIVER" and row.get("state_text") in ("等待卖家发货", "待卖家发货")
          and row.get("has_sent_offer") is False and row.get("is_seller_asked_to_send_offer") is False):
        if buyer.ask_seller_to_send(oid, can_send=permitted) is not True:
            return False
    elif row.get("has_sent_offer") is not True and row.get("is_seller_asked_to_send_offer") is not True:
        return False
    mark_offer_started(oid, payment["run_id"])
    return True


@contextmanager
def exclusive():
    with (REPORT.parent/"worker.lock").open("a+b") as lock, get_engine().connect() as conn:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        conn.detach()
        require(conn.exec_driver_sql("SELECT pg_try_advisory_lock(427184,3)").scalar_one() is True)
        conn.commit()
        yield conn


def ledger(conn, owner, contract):
    require(not conn.closed and not conn.invalidated)
    require(conn.exec_driver_sql("""
        SELECT current_user='aether_buyer' AND current_database()='aetherswap'
          AND EXISTS (SELECT FROM pg_locks WHERE locktype='advisory' AND granted
                       AND pid=pg_backend_pid() AND classid=427184 AND objid=3 AND objsubid=2)
          AND NOT has_any_column_privilege('buyrun','INSERT')
          AND NOT has_column_privilege('buyrun','budget_minor','UPDATE')
          AND NOT has_column_privilege('purchase','assetid','UPDATE')
          AND NOT has_table_privilege('purchase','DELETE')
          AND NOT has_any_column_privilege('marketlisting','INSERT,UPDATE')
          AND NOT EXISTS (SELECT FROM giftintent)
          AND NOT EXISTS (SELECT FROM repricejob WHERE status NOT IN ('completed','sold','cancelled'))
    """).scalar_one() is True)
    values = store.status(conn, owner, contract)
    conn.commit()
    return values


def stopping():
    return is_shutting_down() or get_state().is_stop_requested()


class Worker:
    def __init__(self, conn, plan):
        self.conn, self.plan = conn, plan
        self.owner = managed.current_owner(plan)
        self.pin = managed._contract(plan, self.owner)
        require(self.pin and plan["scope"] == "existing-cs2-inventory")
        self.credentials = get_buff_credentials()
        self.active = False
        self.last_publish = self.last_history = 0
        self.client = SingleClient(self.owner, self.credentials, self.history)
        self.state = dict(run_id=self.pin["run_id"], phase="checking", reason="none", next_scan_at=0,
                          budget_minor=self.pin["budget_minor"], spent_minor=0, count=0,
                          candidates=0, checked=0, passed=0, max_discount=plan["entry"],
                          max_final_cost_ratio=plan["final"], retry_interval=900)
        self.snapshot()
        require(self.verify())
        self.cfg = effective(self.plan, self.run)
        require(buyer_offer_available(self.cfg))

    def snapshot(self):
        values = ledger(self.conn, self.owner, self.pin)
        run = buy_run.current_run()
        require(run["account_id"] == self.owner and run["run_id"] == self.pin["run_id"]
                and all(run[k] == v for k, v in values.items()))
        self.run = run
        self.state.update(spent_minor=values["spent_minor"], count=values["count"])

    def heartbeat(self, phase=None, *, reason="none", due=0):
        if phase:
            self.state.update(phase=phase, reason=reason, next_scan_at=int(due))
        if phase or time.monotonic() - self.last_publish >= 12:
            publish(self.owner, self.state)
            self.last_publish = time.monotonic()
            if phase:
                event(phase, **{k:self.state[k] for k in ("reason","spent_minor","count","checked",
                                                          "candidates","passed","next_scan_at")})

    def progress(self, candidates, checked, passed):
        if candidates and not self.state["candidates"]:
            get_state().set_scan_candidates(candidates)
            event("ranked", candidates=candidates)
        self.state.update(candidates=candidates, checked=checked, passed=passed)
        self.heartbeat()

    def verify(self):
        if stopping():
            return False
        require(managed._read(PLAN) == self.plan and managed.identity_owner(self.plan) == self.owner
                and managed.session_ready(self.owner, renew=False)
                and managed._read(CONFIG/"credentials.json")["buff"] == self.credentials)
        auth = managed._read(CONFIG/"buff_session_status.json")
        if auth["status"] != "valid" or any(auth["observed_auth_flags"].values()) or (
                auth["identity"] != _identity(self.credentials, _account())):
            raise api.BuffAuthExpired("binding")
        if managed._read(CONFIG/"buff_request_policy.json")["accounts"] != {}:
            raise api.BuffRequestBlocked("circuit")
        journal = managed._read(CONFIG/"buff_checkout_guard.json")
        require(guard._journal_is_valid(journal))
        if journal["unresolved"]:
            # The checkout itself also compares the full intent at every boundary.
            require(self.active and journal["run_id"] == self.pin["run_id"]
                    and journal["account_id"] == self.owner and journal["pay_method"] == 49)
        else:
            require(journal["stage"] == "resolved")
        if journal["stage"] != "managed_offering":
            require(managed.check_offers(self.conn, self.plan, self.owner))
        values = ledger(self.conn, self.owner, self.pin)
        require(not values["completed"] and all(v == self.run[k] for k, v in values.items()))
        return not stopping()

    def history(self):
        require(self.verify() and not self.active and self.client.verified_steam_id == self.owner)
        if time.monotonic() - self.last_history > 15 or not self.last_history:
            orders = store.expected_orders(self.owner, continuation_terms.load().since)
            require(len(orders) == continuation_terms.load().count + self.run["count"])
            self.client.history(orders)
            self.last_history = time.monotonic()
            event("history_clear", recorded=len(orders))
        require(self.verify())

    def record(self, payment):
        # A stop after dispatch must not discard an already verified debit.
        require(self.active and payment["run_id"] == self.pin["run_id"]
                and payment["account_id"] == self.owner)
        store.record_payment(payment, self.pin)
        self.snapshot()
        self.heartbeat("reconciling")
        event("verified_charge", cost_minor=buy_amount_minor(payment["price"]),
              requested=payment["buff_pay_method"], actual=payment["actual_method"],
              count=self.run["count"], remaining_minor=self.run["remaining_minor"])

    def settle(self, **kwargs):
        require(not self.active and self.verify() and not guard.get_unresolved_checkout()
                and _in_window(self.cfg, int(time.time())) and buyer_offer_available(self.cfg)
                and 0 <= time.monotonic() - self.last_history < 45)
        self.active = True
        try:
            return self.client.checkout(
                run=self.run, **kwargs, verify=self.verify, on_phase=self.heartbeat, record=self.record,
                observe=lambda stage, data: event(stage, shape=data),
                offer=lambda *args: finish_offer(self.client._buyer, self.cfg, *args))
        finally:
            self.active = False
            self.last_history = 0

    def wait(self, due):
        while not stopping() and time.time() < due:
            self.heartbeat()
            wait_for_shutdown(min(12, due-time.time()))

    def serve(self):
        from app.services.continuation_scan import scan_one
        excluded = set()
        self.heartbeat("checking")
        wait_for_shutdown(INTERVAL)
        while not stopping():
            self.snapshot()
            if self.run["remaining_minor"] == 0 or self.run["completed"]:
                if not self.run["completed"]:
                    buy_run.finish_run(self.run["run_id"])
                self.heartbeat("completed", reason="budget")
                return
            self.cfg = effective(self.plan, self.run)
            # Give the sealed, one-time delivery observer its own activity slot.
            start, end = self.plan["observe_window"]
            if start - 120 <= time.time() <= end:
                self.heartbeat("waiting", reason="none", due=end+5)
                self.wait(end+5)
                continue
            with get_buff_auth_lock(), guard.buff_activity_guard():
                require(self.verify() and self.client.verify_session() and self.client.verified_steam_id == self.owner)
                self.history()
            get_state().begin_scan()
            self.progress(0, 0, 0)
            self.heartbeat("scanning")
            def current():
                if self.state["phase"] == "scanning":
                    scan = get_state().get_status()["scan_summary"]
                    n = self.state["candidates"]
                    if self.state["checked"] < scan["checked"] <= n:
                        self.progress(n, scan["checked"], scan["passed"])
                self.heartbeat()
                if start - 120 <= time.time() <= end and not self.active:
                    return False
                return self.verify()
            try:
                bought = scan_one(self.cfg, self.client, stopping=stopping, verify=current,
                                  report=self.progress, checkout=self.settle, excluded=excluded)
            except checkout.NotSent:
                require(not guard.get_unresolved_checkout())
                event("quote_expired_before_send")
                bought = False
            if stopping():
                break
            if start - 120 <= time.time() <= end:
                continue
            require(self.verify() and not guard.get_unresolved_checkout())
            if not bought:
                self.heartbeat("waiting", reason="no_match", due=time.time()+900)
                self.wait(self.state["next_scan_at"])
                excluded.clear()
            else:
                self.heartbeat("checking")


def _reason(exc):
    if isinstance(exc, api.BuffWriteResultUnknown):
        return "unknown"
    if isinstance(exc, api.BuffRateLimited):
        return "cooldown"
    if isinstance(exc, api.BuffAuthExpired):
        return "auth"
    if isinstance(exc, api.BuffRequestBlocked):
        return "risk"
    if guard.get_unresolved_checkout() or isinstance(exc, checkout.Unresolved):
        return "pending"
    if isinstance(exc, ValueError) and exc.args == ("alipay_preview_invalid",):
        return "preview"
    return "ledger"


def diagnostic(exc):
    frames = [(Path(i.filename).name, i.lineno) for i in traceback.extract_tb(exc.__traceback__)]
    event("halt", kind=type(exc).__name__, frames=frames)


def main(mode):
    require_business()
    require(mode in ("check", "serve") and os.environ.get("AETHERSWAP_OPERATION_MODE") == "business")
    require(os.environ.get("AETHERSWAP_DATABASE_URL") == DATABASE
            and os.environ.get("PGPASSFILE") == "/run/secrets/pgpass"
            and os.statvfs(PLAN).f_flag & os.ST_RDONLY)
    def stop(*_):
        begin_shutdown()
        get_state().request_stop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, stop)
    with exclusive() as conn:
        with get_buff_auth_lock(), guard.buff_activity_guard():
            worker = Worker(conn, managed._read(PLAN))
        try:
            if mode == "check":
                print("OK: pinned continuation, original strategy, ledger; no platform calls")
                return
            worker.serve()
        except Exception as exc:
            diagnostic(exc)
            worker.heartbeat("blocked", reason=_reason(exc))
            # Keep the reason visible. No restart, renewal or replay in this state.
            while not stopping():
                wait_for_shutdown(12)
                worker.heartbeat()
        finally:
            worker.client.close()
            if stopping():
                worker.heartbeat("stopped")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        main(sys.argv[1])
    except Exception as error:
        diagnostic(error)
        sys.exit(1)
