"""In-memory managed inventory handoff; no live files, Steam, BUFF or PostgreSQL."""
from contextlib import contextmanager, nullcontext
from hashlib import sha256
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlmodel import Session

from app import accounts, config_loader, managed
from app.database import BuyRun, Purchase
from app.services import buff_checkout_guard as guard, steam_auth, steam_receipt_evidence
from app.trading_ledger import audit_purchase
from app.trading_models import TradeEvent

pytestmark = pytest.mark.usefixtures("reviewed_terms")


OWNER = "account-fixture"
RUN = "ab" * 16
PIN = sha256(OWNER.encode()).hexdigest()
CONTRACT = dict(owner=PIN, run_id=RUN, budget_minor=21000, legacy_count=50,
                legacy_max_id=56, legacy_cost_minor=13500)


def digest(data):
    return sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class Files(dict):
    def __truediv__(self, key):
        return SimpleNamespace(exists=lambda: key in self, read_bytes=lambda: json.dumps(self[key]).encode())


@pytest.fixture
def setup(monkeypatch):
    account = dict(id="local", steam_id=OWNER, currency_code="CNY")
    steam = dict(steam_id=OWNER, cookies="fixture")
    offers = {f"old-{i}": dict(state="submitted", steam_id=OWNER, at=i + .5) for i in range(8)}
    journal = dict(version=1, intent_id="x", kind="single", stage="resolved", unresolved=False,
                   created_at=1, updated_at=2, resolved_at=2, goods_id=123, quantity=1)
    files = Files({
        "app_config.json": {}, "strategies.json": {}, "__init__.py": {},
        "accounts.json": dict(accounts=[account.copy()], current_id="local"),
        "credentials.json": dict(steam=steam.copy(), buff=dict(generation=12)),
        "buff_checkout_guard.json": journal,
        "buff_request_policy.json": dict(accounts={}),
        "buff_session_status.json": dict(status="valid", observed_auth_flags={"risk": False}),
        "buff_buyer_offers.json": offers,
    })
    plan = dict(continuation=CONTRACT.copy(), owner=PIN, generation=12, offers=8,
                offers_digest=digest(offers), purchases=50, market_interval=600,
                entry=.78, final=.8, strategy_id="strategy", sell_id="sell", sell_strategy=1,
                scope="existing-cs2-inventory")
    for key in ("app_config.json", "strategies.json", "__init__.py"):
        plan[key] = sha256((files / key).read_bytes()).hexdigest()
    monkeypatch.setattr(managed, "CONFIG", files)
    monkeypatch.setattr(accounts, "get_current_account", lambda: account)
    monkeypatch.setattr(config_loader, "get_steam_credentials", lambda: steam)
    monkeypatch.setattr(steam_auth, "steam_id_from_cookie_str", lambda _: OWNER)
    monkeypatch.setattr(steam_receipt_evidence, "_jwt_subject", lambda _: OWNER)
    monkeypatch.setattr(steam_receipt_evidence, "_session_token", lambda *_: "fixture")
    return SimpleNamespace(plan=plan, files=files, offers=offers, journal=journal)


class Inventory:
    """Replace only the PG permission/lock query, not the continuation audit SQL."""
    def __init__(self, db):
        self.db = db
        self.dialect = db.dialect
        self.closed = self.invalidated = False
        self.grants = True
        self.due = 0
        self.commits = 0
        self.rollbacks = 0
        self.privilege_sql = ""

    def execute(self, clause, params=None):
        if "pg_locks" in str(clause):
            self.privilege_sql = str(clause)
            assert params["owner"] == OWNER
            count, runs = self.db.execute(text(
                "SELECT (SELECT count(*) FROM purchase), (SELECT count(*) FROM buyrun)")).one()
            zero_only = "NOT EXISTS (SELECT FROM buyrun)" in str(clause) and not params.get("continuing")
            allowed = self.grants and not (zero_only and runs)
            return SimpleNamespace(one=lambda: (allowed, count, 600, self.due, runs))
        return self.db.execute(clause, params or {})

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


@pytest.fixture
def inventory():
    engine = create_engine("sqlite://")
    for table in (BuyRun, Purchase, TradeEvent):
        table.__table__.create(engine)
    with Session(engine) as session:
        for i in range(1, 51):
            session.add(Purchase(id=56 if i == 50 else i, account_id=OWNER, at=5,
                                 price=2.70, goods_id=i,
                                 buff_order_id=f"old-{i}", name="fixture"))
        session.flush()
        yield Inventory(session.connection())
    engine.dispose()


def start(inventory, *, purchase=True):
    db = inventory.db
    db.execute(BuyRun.__table__.insert(), dict(id=1, account_id=OWNER, run_id=RUN, started_at=10,
               budget_minor=21000, spent_minor=99 if purchase else 0, count=int(purchase)))
    if purchase:
        with Session(bind=db, join_transaction_mode="create_savepoint") as session:
            row = Purchase(id=58, account_id=OWNER, run_id=RUN, name="Challengers", goods_id=50,
                           price=.99, at=15, platform="BUFF", app_id=730, pending_receipt=True,
                           fulfillment="pending_offer", buff_order_id="bill-1", buff_sell_order_id="sale-1")
            session.add(row)
            session.flush()
            audit_purchase(session, row, None, buff_pay_method=49)
            session.commit()


def test_identity_is_not_checkout_authorization(setup):
    for name in ("buff_checkout_guard.json", "buff_request_policy.json",
                 "buff_session_status.json", "buff_buyer_offers.json"):
        del setup.files[name]
    assert managed.identity_owner(setup.plan) == OWNER
    for change in ({"owner": "other"}, {"generation": 99}, {"strategies.json": "other"}):
        with pytest.raises(RuntimeError):
            managed.identity_owner({**setup.plan, **change})
    setup.files["accounts.json"]["current_id"] = "other"
    with pytest.raises(RuntimeError):
        managed.identity_owner(setup.plan)


def test_buy_worker_bootstraps_owner_before_its_first_locked_offer_audit(setup, inventory):
    start(inventory)
    setup.offers["bill-1"] = dict(state="submitted", steam_id=OWNER)
    owner = managed.current_owner(setup.plan)
    assert owner == OWNER and managed.check_offers(inventory, setup.plan, owner)
    pending(setup)
    assert managed.identity_owner(setup.plan) == owner
    with pytest.raises(RuntimeError):
        managed.current_owner(setup.plan)


def test_legacy_digest_and_new_offer_are_both_required(setup, inventory):
    start(inventory)
    offers = setup.offers
    check = lambda: managed.check_offers(inventory, setup.plan, OWNER)
    assert check() is True  # Not all purchases need a buyer-originated offer.
    offers["bill-1"] = dict(state="submitted", steam_id=OWNER)
    assert check() is True
    assert inventory.commits == 0
    for change in (dict(state="sending_or_unknown"), dict(state="rejected"), dict(steam_id="other")):
        offers["bill-1"] = dict({"state": "submitted", "steam_id": OWNER}, **change)
        with pytest.raises(RuntimeError):
            check()
    offers["bill-1"] = dict(state="submitted", steam_id=OWNER)
    offers["old-0"]["at"] = 123
    with pytest.raises(RuntimeError):
        check()
    offers["old-0"]["at"] = .5
    offers["not-a-purchase"] = offers.pop("bill-1")
    with pytest.raises(RuntimeError):
        check()
    offers["bill-1"] = offers.pop("not-a-purchase")
    for key, value in (("account_id", "other"), ("run_id", "c" * 32), ("platform", "other")):
        inventory.db.execute(Purchase.__table__.update().where(Purchase.id == 58).values(
            account_id=OWNER, run_id=RUN, platform="BUFF"))
        inventory.db.execute(Purchase.__table__.update().where(Purchase.id == 58).values(**{key: value}))
        with pytest.raises(RuntimeError):
            check()


def test_offer_cannot_alias_the_legacy_journal_or_a_second_run(setup, inventory):
    start(inventory)
    with pytest.raises(RuntimeError):
        managed.check_offers(inventory, dict(setup.plan, owner="other"), OWNER)
    inventory.db.execute(text("UPDATE purchase SET buff_order_id='old-0' WHERE id=58"))
    with pytest.raises(RuntimeError):
        managed.check_offers(inventory, setup.plan, OWNER)
    inventory.db.execute(text("UPDATE purchase SET buff_order_id='bill-1' WHERE id=58"))
    setup.offers["bill-1"] = dict(state="submitted", steam_id=OWNER)
    inventory.db.execute(BuyRun.__table__.insert().values(id=2))
    with pytest.raises(RuntimeError):
        managed.check_offers(inventory, setup.plan, OWNER)
    assert not inventory.commits and not inventory.rollbacks


def test_transition_then_exactly_one_verified_run(setup, inventory):
    plan = setup.plan
    assert managed.check_ledger(inventory, plan) == (600, 0)
    for required in ("pg_backend_pid()", "classid=427184", "objid=2", "objsubid=2",
                     "has_any_column_privilege", "has_column_privilege", "has_table_privilege",
                     "giftintent", "repricejob", "aether_inventory"):
        assert required in inventory.privilege_sql
    start(inventory)
    setup.offers["bill-1"] = dict(state="submitted", steam_id=OWNER)
    assert managed.check_ledger(inventory, plan) == (600, 0)
    inventory.grants = False
    with pytest.raises(RuntimeError):
        managed.check_ledger(inventory, plan)
    inventory.grants = True
    inventory.db.execute(text("UPDATE buyrun SET spent_minor=1"))
    with pytest.raises((ValueError, RuntimeError)):
        managed.check_ledger(inventory, plan)
    inventory.db.execute(text("UPDATE buyrun SET spent_minor=99"))
    inventory.db.execute(BuyRun.__table__.insert().values(id=2))
    with pytest.raises(RuntimeError):
        managed.check_ledger(inventory, plan)


def test_pre_run_never_accepts_a_changed_boundary_or_ambiguous_contract(setup, inventory):
    for contract in (None, {}, dict(CONTRACT, extra=0), dict(CONTRACT, budget_minor=22500),
                     dict(CONTRACT, owner="other"), dict(CONTRACT, legacy_count=50.0),
                     dict(CONTRACT, run_id="not-a-run"), dict(CONTRACT, legacy_max_id=57)):
        with pytest.raises(RuntimeError):
            managed.check_ledger(inventory, dict(setup.plan, continuation=contract))
    for change in (dict(offers_digest=None), dict(offers_digest="a"*64), dict(offers=9), dict(purchases=51)):
        with pytest.raises(RuntimeError):
            managed.check_ledger(inventory, {**setup.plan, **change})
    inventory.db.execute(text("UPDATE purchase SET price=8 WHERE id=56"))
    with pytest.raises(RuntimeError):
        managed.check_ledger(inventory, setup.plan)


def test_no_contract_keeps_all_hard_stops(setup, inventory):
    plan = setup.plan
    del plan["continuation"], plan["offers_digest"]
    assert managed.check_ledger(inventory, plan) == (600, 0)
    setup.offers["new"] = dict(state="submitted", steam_id=OWNER)
    with pytest.raises(RuntimeError):
        managed.check_ledger(inventory, plan)
    del setup.offers["new"]
    setup.files["buff_request_policy.json"]["accounts"] = {"fixture": {}}
    with pytest.raises(RuntimeError):
        managed.check_ledger(inventory, plan)
    setup.files["buff_request_policy.json"]["accounts"] = {}
    setup.files["buff_session_status.json"]["status"] = "verification"
    with pytest.raises(RuntimeError):
        managed.check_ledger(inventory, plan)
    setup.files["buff_session_status.json"]["status"] = "valid"
    pending(setup)
    with pytest.raises(RuntimeError):
        managed.check_ledger(inventory, plan)
    setup.journal.update(stage="resolved", unresolved=False)
    start(inventory, purchase=False)
    with pytest.raises(RuntimeError):
        managed.check_ledger(inventory, plan)


def test_never_restore_a_watch_from_the_previous_publisher(setup, monkeypatch):
    watch = dict(started_at=80, max_discount=.78, max_final_cost_ratio=.8, retry_interval=900)
    last = dict(managed.INITIAL, market_at=50, phase="stopped", watch=watch)
    monkeypatch.setattr(managed, "project", lambda *a, **kw: last)
    state, due = managed.restart_view(OWNER, setup.plan, 650, now=100)
    assert state["watch"] is None and not due
    assert state["market_at"] == 50


@pytest.fixture
def worker(setup, inventory, monkeypatch):
    from app.services import market_watch
    from app import strategy_engine

    start(inventory)
    events, reports = [], []
    state = SimpleNamespace(locked=False, stop=False, events=events, reports=reports, expiry=1001)

    @contextmanager
    def exclusive():
        assert not state.locked, "nested BUFF activity guard"
        state.locked = True
        try:
            yield
        finally:
            state.locked = False

    def renew(*, force):
        assert state.locked and force
        events.append("renew")
        state.expiry = 10000
        return (True,)

    def assess(verify, **kw):
        assert state.locked and verify()
        events.append("assess")
        if getattr(state, "on_assess", None):
            state.on_assess()
        assert verify()
        return dict(market_at=1000, market_ok=True, sale_blocked=False)

    def schedule(connection, result, interval):
        assert state.locked and interval == 600
        events.append("schedule")
        inventory.due = result["market_at"] + interval
        return inventory.due

    def wait(seconds):
        assert not state.locked and seconds == 12
        state.stop = True

    cfg = dict(system=dict(steam_session_keepalive_minutes=15),
               pipeline=dict(listing_check_interval_seconds=600, retry_interval_seconds=900,
                             max_discount=.78, max_final_cost_ratio=.8, sell_strategy=1),
               _strategy_runtime=dict(sell=dict(active_strategy_id="sell")))
    monkeypatch.setattr(config_loader, "load_app_config_validated", lambda: cfg)
    monkeypatch.setattr(strategy_engine, "apply_strategy_to_config", lambda *_: cfg)
    monkeypatch.setattr(market_watch, "_watch_config", lambda *_: pytest.fail("legacy strategy lookup"))
    monkeypatch.setattr(market_watch, "scan_market", lambda *a: pytest.fail("legacy watch"))
    monkeypatch.setattr(managed, "time", SimpleNamespace(time=lambda: 1000))
    monkeypatch.setattr(managed, "is_shutting_down", lambda: state.stop)
    monkeypatch.setattr(managed, "wait_for_shutdown", wait)
    monkeypatch.setattr(managed, "publish", lambda owner, data: reports.append(dict(data)))
    monkeypatch.setattr(managed, "schedule", schedule)
    monkeypatch.setattr(managed, "assess_assets", assess)
    monkeypatch.setattr(guard, "buff_activity_guard", exclusive)
    monkeypatch.setattr(steam_auth, "try_steam_auto_relogin", renew)
    monkeypatch.setattr(steam_auth, "steam_cookie_expiry", lambda _: state.expiry)
    return state


def pending(setup):
    setup.journal.update(stage="managed_debit_pending", unresolved=True, account_id=OWNER,
                         run_id=RUN, pay_method=49, platform="BUFF", app_id=730)


def test_locked_pending_and_risk_wait_until_a_clean_iteration(setup, inventory, worker, monkeypatch):
    pending(setup)
    setup.offers["bill-1"] = dict(state="sending_or_unknown", steam_id=OWNER)
    policy = setup.files["buff_request_policy.json"]
    auth = setup.files["buff_session_status.json"]

    def wait(seconds):
        assert not worker.locked
        n = len(worker.reports)
        if n < 4:
            assert worker.reports[-1]["phase"] == "blocked" and not worker.events
        if n == 1:
            setup.journal.update(stage="resolved", unresolved=False)
            setup.offers["bill-1"]["state"] = "submitted"
            policy["accounts"] = {"fixture": {"reason": "risk_control"}}
        elif n == 2:
            policy["accounts"] = {}
            auth["observed_auth_flags"]["risk"] = True
        elif n == 3:
            auth["observed_auth_flags"]["risk"] = False
        else:
            worker.stop = True

    monkeypatch.setattr(managed, "wait_for_shutdown", wait)
    managed.serve(inventory, OWNER, setup.plan, dict(managed.INITIAL, watch={"legacy": 1}), 0)
    assert [s["phase"] for s in worker.reports] == ["blocked"] * 3 + ["running"]
    assert all(s["watch"] is None for s in worker.reports)
    assert inventory.rollbacks == 3
    assert worker.events == ["renew", "assess", "schedule"] and inventory.due == 1600


def test_foreign_checkout_and_loss_of_lock_still_halt(setup, inventory, worker):
    pending(setup)
    setup.journal["run_id"] = "f"*32
    with pytest.raises(RuntimeError):
        managed.serve(inventory, OWNER, setup.plan, managed.INITIAL.copy(), 0)
    setup.journal["run_id"] = RUN
    inventory.invalidated = True
    with pytest.raises(RuntimeError):
        managed.serve(inventory, OWNER, setup.plan, managed.INITIAL.copy(), 0)
    assert not worker.events and not worker.reports


def test_pending_does_not_mask_bad_grants_or_a_foreign_ledger(setup, inventory, worker):
    pending(setup)
    inventory.grants = False
    with pytest.raises(RuntimeError):
        managed.serve(inventory, OWNER, setup.plan, managed.INITIAL.copy(), 0)
    inventory.grants = True
    inventory.db.execute(text("UPDATE buyrun SET account_id='other'"))
    with pytest.raises(ValueError):
        managed.serve(inventory, OWNER, setup.plan, managed.INITIAL.copy(), 0)
    assert not worker.events and not worker.reports


def test_guard_is_rechecked_before_sale_authorization(setup, inventory, worker):
    worker.on_assess = lambda: pending(setup)
    managed.serve(inventory, OWNER, setup.plan, managed.INITIAL.copy(), 0)
    assert worker.events == ["renew", "assess"] and not inventory.due
    assert worker.reports[-1]["phase"] == "blocked"


def test_sale_catching_a_guard_failure_cannot_authorize_schedule(setup, inventory, worker, monkeypatch):
    def assess(verify, **kw):
        assert worker.locked and verify()
        pending(setup)
        # Managed confirmation and sale convert verification exceptions into blocked results.
        with pytest.raises(RuntimeError):
            verify()
        return dict(market_at=1000, market_ok=True, sale_blocked=True)

    monkeypatch.setattr(managed, "assess_assets", assess)
    managed.serve(inventory, OWNER, setup.plan, managed.INITIAL.copy(), 0)
    assert worker.events == ["renew"] and not inventory.due
    assert worker.reports[-1]["phase"] == "blocked"


def test_market_cooldown_survives_a_temporary_block(setup, inventory, worker, monkeypatch):
    now = [1000]
    monkeypatch.setattr(managed.time, "time", lambda: now[0])

    def wait(seconds):
        assert not worker.locked
        n = len(worker.reports)
        if n == 1:
            pending(setup)
            now[0] = 1012
        elif n == 2:
            setup.journal.update(stage="resolved", unresolved=False)
            now[0] = 1599
        elif n == 3:
            assert worker.events.count("assess") == 1
            now[0] = 1600
        else:
            worker.stop = True

    monkeypatch.setattr(managed, "wait_for_shutdown", wait)
    managed.serve(inventory, OWNER, setup.plan, managed.INITIAL.copy(), 0)
    assert worker.reports[1]["phase"] == "blocked"
    assert worker.events.count("assess") == worker.events.count("schedule") == 2


def test_main_starts_blocked_without_releasing_a_purchase(setup, inventory, worker, monkeypatch):
    pending(setup)
    monkeypatch.setattr(managed, "PLAN", SimpleNamespace(read_bytes=lambda: json.dumps(setup.plan).encode()))
    monkeypatch.setattr(managed, "os", SimpleNamespace(
        environ=dict(AETHERSWAP_OPERATION_MODE="business", AETHERSWAP_DATABASE_URL=managed.DATABASE,
                     PGPASSFILE="/run/secrets/pgpass"), ST_RDONLY=1, statvfs=lambda path: SimpleNamespace(f_flag=1)))
    monkeypatch.setattr(managed, "signal", SimpleNamespace(SIGTERM=15, SIGINT=2, signal=lambda *_: None))
    monkeypatch.setattr(managed, "exclusive_worker", lambda: nullcontext(inventory))
    monkeypatch.setattr(managed, "project", lambda *a, **kw: None)
    managed.main("serve")
    assert [s["phase"] for s in worker.reports][-2:] == ["blocked", "stopped"]
    assert not worker.events and setup.journal["unresolved"]
    with pytest.raises(RuntimeError):
        managed.main("check")
