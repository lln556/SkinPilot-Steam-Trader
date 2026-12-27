"""Offline budget handoff: old purchase rows are evidence, never an authorization."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier

import pytest
from pydantic import ValidationError
from sqlalchemy import event
from sqlmodel import delete, select

from app import accounts, config_loader, database as db
from app.routes import pipeline as routes, status
from app.services import buff_checkout_guard as guard, buy_run


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.delenv("AETHERSWAP_DATABASE_URL", raising=False)
    monkeypatch.setattr(db, "_engine", None)
    monkeypatch.setattr(db, "_DB_PATH", tmp_path / "handoff.db")
    monkeypatch.setattr(guard, "_GUARD_PATH", tmp_path / "checkout.json")
    db.init_db()
    yield
    db.get_engine().dispose()


def add_history():
    with db.get_session() as session:
        session.add_all([
            db.Purchase(account_id="A", price=15.50, at=100, buff_order_id="private-order"),
            db.Purchase(account_id="B", price=3.00, at=1, buff_order_id="other-account"),
            db.Purchase(price=2.00, at=4, archived_at=5, archive_reason="order_closed"),
        ])
        session.commit()


def test_history_only_is_neither_first_start_nor_finished_round(ledger):
    assert buy_run.current_run() is None
    add_history()
    state = buy_run.current_run()
    assert state["requires_authorization"] and not state.get("completed")
    assert state["state"] == "history_only" and not state["run_id"]
    assert "remaining_minor" not in state and "spent_minor" not in state
    assert state["history_count"] == 3 and state["history_archived_count"] == 1
    assert state["history_total_minor"] == 2050
    assert state["history_revision"] and state == buy_run.current_run()
    assert "private-order" not in str(state) and "other-account" not in str(state)
    with db.get_session() as session:
        assert session.get(db.BuyRun, 1) is None
        assert session.exec(select(db.Purchase.run_id)).all() == [None] * 3


@pytest.mark.parametrize("new_round", [False, True])
def test_history_alone_never_authorizes_the_saved_budget(ledger, new_round):
    add_history()
    with pytest.raises(ValueError, match="新一轮"):
        buy_run.open_run("A", 500, "", new_round)
    with db.get_session() as session:
        assert session.get(db.BuyRun, 1) is None


def test_unverifiable_historical_price_is_not_rounded_or_shown_as_zero(ledger):
    with db.get_session() as session:
        session.add(db.Purchase(price=1.234, archived_at=1))
        session.commit()
    state = buy_run.current_run()
    assert state["history_count"] == 1
    assert state["history_total_minor"] is None
    with pytest.raises(ValueError):
        buy_run.open_run("A", 500, "", True)


def test_empty_legacy_id_is_not_a_valid_buyer_identity(ledger):
    add_history()
    with pytest.raises(ValueError, match="阻止交易"):
        buy_run.verify_buyer(None, {"account_id": "A", "run_id": ""})


@pytest.fixture
def launch(ledger, monkeypatch):
    """Use the real route and budget transaction, never start a worker."""
    live = dict(revision="v1", account="A", credentials="A", budget=225.00, calls=[])
    for mod in (accounts, routes):
        monkeypatch.setattr(mod, "get_current_account", lambda: {"steam_id": live["account"]})
    for mod in (config_loader, routes):
        monkeypatch.setattr(mod, "config_revision", lambda: live["revision"])
    monkeypatch.setattr(config_loader, "get_steam_credentials", lambda: {"steam_id": live["credentials"]})
    monkeypatch.setattr(status, "get_status", lambda: {"status": "stopped"})
    monkeypatch.setattr(status, "get_buff", lambda: {"cookies": "fixture"})
    monkeypatch.setattr(status, "get_steam", lambda: {})
    monkeypatch.setattr(status, "load_app_config_validated", lambda: {})
    monkeypatch.setattr(routes, "get_pipeline_start_blocker", lambda: {})
    monkeypatch.setattr(routes, "load_app_config_validated", lambda: {"pipeline": {"target_balance": 500}})
    monkeypatch.setattr(routes, "apply_strategy_to_config", lambda *_: {"pipeline": {"target_balance": live["budget"]}})

    def start(config, *, authorization):
        live["calls"].append(authorization)
        if "before_open" in live:
            live["before_open"](authorization)
        buy_run.open_run(**authorization)
        return True

    monkeypatch.setattr(routes, "start_pipeline", start)
    return live


def start(**fields):
    body = {"account_id": "A", "revision": "v1", **fields}
    return routes.api_pipeline_start(routes.StartBody(**body))


def confirmation():
    snapshot = status.api_status()["buy_run"]
    return dict(new_round=True, expected_run_id=snapshot["run_id"], confirmed_budget_minor=22500,
                expected_history_revision=snapshot["history_revision"])


@pytest.mark.parametrize("fields", [{}, {"new_round": True}, {"new_round": True, "confirmed_budget_minor": 22500}])
def test_old_client_or_missing_confirmations_stop_before_pipeline(launch, fields):
    add_history()
    assert not start(**fields)["ok"]
    assert launch["calls"] == []


@pytest.mark.parametrize("amount", [True, False, 22500.0, 225.00, "22500"])
def test_confirmation_is_strict_integer_cents(amount):
    with pytest.raises(ValidationError):
        routes.StartBody(account_id="A", revision="v1", new_round=True, confirmed_budget_minor=amount)


@pytest.mark.parametrize("wrong", [
    {"confirmed_budget_minor": None}, {"confirmed_budget_minor": 0}, {"confirmed_budget_minor": -1},
    {"confirmed_budget_minor": 50000}, {"confirmed_budget_minor": 22499}, {"expected_history_revision": "stale"},
    {"account_id": "B"}, {"revision": "v0"}, {"new_round": False}, {"expected_run_id": "guessed"},
])
def test_invalid_authorization_cannot_even_clear_a_manual_stop(launch, wrong):
    add_history()
    assert not start(**(confirmation() | wrong))["ok"]
    assert not launch["calls"]
    assert buy_run.current_run()["requires_authorization"]


def test_explicit_authorization_is_a_new_capped_round_not_a_history_import(launch):
    add_history()
    request = confirmation()
    assert start(**request)["ok"]
    run = buy_run.current_run()
    assert run["run_id"] and run["account_id"] == "A" and not run["completed"]
    assert run["remaining_minor"] == run["budget_minor"] == 22500
    assert run["spent_minor"] == run["count"] == 0
    assert not start(**request)["ok"]
    assert buy_run.current_run() == run
    with db.get_session() as session:
        assert session.exec(select(db.Purchase.run_id)).all() == [None] * 3


@pytest.mark.parametrize("change", [
    "account", "credentials", "revision", "budget", "checkout", "new_purchase",
    "history_gone", "order_replaced", "owner_changed", "archived", "price_changed", "sold",
])
def test_confirmation_rechecked_inside_open_after_route_validation(launch, change):
    add_history()
    request = confirmation()

    def change_state(authorization):
        if change in ("account", "credentials", "revision"):
            launch[change] = "changed"
        elif change == "budget":
            authorization["budget"] = 500
        elif change == "checkout":
            guard.begin_checkout("single", 1, price=3)
        else:
            with db.get_session() as session:
                if change == "new_purchase":
                    session.add(db.Purchase(price=1.1))
                elif change == "history_gone":
                    session.exec(delete(db.Purchase))
                else:
                    row = session.get(db.Purchase, 1)
                    if change == "order_replaced":
                        row.buff_order_id = "replacement"
                    elif change == "owner_changed":
                        row.account_id = "B"
                    elif change == "price_changed":
                        row.price = 25.02
                    elif change == "sold":
                        row.sold_at = 102
                        row.sale_price = 31.05
                    else:
                        row.archived_at = 101
                session.commit()

    launch["before_open"] = change_state
    assert not start(**request)["ok"]
    assert len(launch["calls"]) == 1
    with db.get_session() as session:
        assert session.get(db.BuyRun, 1) is None


def test_first_start_resume_budget_cut_finished_round_and_explicit_reset(launch):
    assert start()["ok"]
    run_id = buy_run.current_run()["run_id"]
    stale = confirmation()
    db.db_append_purchase(dict(price=10, buff_order_id="charged", run_id=run_id, account_id="A",
                               platform="BUFF", app_id=730))
    assert not start(**stale)["ok"]  # Same run ID, but a late charge changed the amount shown.
    launch["budget"] = 80.01
    assert start(expected_run_id=run_id)["ok"]
    assert buy_run.current_run()["remaining_minor"] == 7001
    launch["budget"] = 10
    assert not start(expected_run_id=run_id)["ok"]
    launch["budget"] = 225.00
    assert start(expected_run_id=run_id)["ok"]
    assert buy_run.current_run()["remaining_minor"] == 7001
    stale = confirmation()
    buy_run.finish_run(run_id)
    assert not start(**stale)["ok"]
    assert not start(expected_run_id=run_id)["ok"]
    assert not start(expected_run_id=run_id, new_round=True)["ok"]
    assert buy_run.current_run()["completed"]
    assert start(**confirmation())["ok"]
    new = buy_run.current_run()
    assert new["run_id"] != run_id and new["remaining_minor"] == 22500


@pytest.mark.parametrize("defect", ["no_id", "cross_account", "completed", "exhausted"])
def test_invalid_resume_does_not_request_startup(launch, defect):
    with db.get_session() as session:
        session.add(db.BuyRun(id=1, account_id="B" if defect == "cross_account" else "A",
                              run_id="" if defect == "no_id" else "run", completed=defect == "completed",
                              budget_minor=200, spent_minor=200 if defect == "exhausted" else 0))
        session.commit()
    current = buy_run.current_run()
    assert not start(expected_run_id=current["run_id"])["ok"]
    assert not launch["calls"]
    assert current == buy_run.current_run()


def test_first_start_fails_closed_if_ledger_appears_after_validation(launch):
    launch["before_open"] = lambda _: add_history()
    assert not start()["ok"]
    assert len(launch["calls"]) == 1 and buy_run.current_run()["requires_authorization"]


def test_concurrent_authorizations_can_only_open_one_round(launch):
    add_history()
    request = confirmation()
    barrier = Barrier(2, timeout=5)

    def open_once():
        barrier.wait()
        try:
            return buy_run.open_run("A", 225.00, revision="v1", **request)["run_id"]
        except ValueError:
            return None

    with ThreadPoolExecutor(2) as pool:
        attempts = [pool.submit(open_once) for _ in range(2)]
        results = [task.result(timeout=10) for task in attempts]
    assert results.count(None) == 1
    assert buy_run.current_run()["run_id"] in results


@pytest.mark.parametrize("when", ["reading_history", "before_open"])
def test_later_stop_cancels_the_pending_grant_not_the_next_explicit_attempt(launch, monkeypatch, when):
    from app import state

    local = state.State()
    monkeypatch.setattr(state, "_instance", local)
    local.request_stop()
    add_history()
    request = confirmation()
    read = routes.current_run

    def stop_while_reading():
        snapshot = read()
        local.request_stop()
        return snapshot

    if when == "reading_history":
        monkeypatch.setattr(routes, "current_run", stop_while_reading)
    else:
        launch["before_open"] = lambda _: local.request_stop()
    assert not start(**request)["ok"]
    assert local.is_stop_requested()
    assert buy_run.current_run()["requires_authorization"]

    monkeypatch.setattr(routes, "current_run", read)
    launch.pop("before_open", None)
    assert start(**confirmation())["ok"]


@pytest.mark.parametrize("when", [
    "dialog_open", "reading_config", "checking_account", "inserting_run", "already_running",
])
def test_real_start_path_keeps_a_stop_or_existing_worker_ahead_of_authorization(launch, monkeypatch, when):
    from types import SimpleNamespace

    from app import pipeline, state

    local = state.State()
    monkeypatch.setattr(state, "_instance", local)
    monkeypatch.setattr(routes, "start_pipeline", pipeline.start_pipeline)
    monkeypatch.setattr(pipeline, "get_pipeline_start_blocker", lambda: {})
    monkeypatch.setattr(pipeline, "get_buff_credentials", lambda: {"cookies": "fixture"})
    monkeypatch.setattr(pipeline, "_pipeline_thread", None)
    monkeypatch.setattr(pipeline, "threading", SimpleNamespace(Thread=lambda **_: pytest.fail("unexpected worker")))
    local.request_stop()
    if when == "reading_config":
        request = {}  # Even first start, which has no prior history revision, must respect stop.
    else:
        add_history()
        request = confirmation()

    if when == "dialog_open":
        # A second stop in another tab supersedes the still-open confirmation.
        local.request_stop()
    elif when == "reading_config":
        def read_config():
            local.request_stop()
            return {}

        monkeypatch.setattr(routes, "load_app_config_validated", read_config)
    elif when == "checking_account":
        def read_account():
            local.request_stop()
            return {"steam_id": "A"}

        monkeypatch.setattr(accounts, "get_current_account", read_account)
    elif when == "inserting_run":
        @event.listens_for(db.get_engine(), "after_cursor_execute")
        def stop_after_insert(conn, cursor, statement, parameters, context, executemany):
            if context.isinsert:
                local.request_stop()
    else:
        monkeypatch.setattr(pipeline, "_pipeline_thread", SimpleNamespace(is_alive=lambda: True))

    assert not start(**request)["ok"]
    assert local.is_stop_requested()
    with db.get_session() as session:
        assert session.get(db.BuyRun, 1) is None


def test_approval_waits_for_account_bound_receipt_writes_before_locking_history(launch, monkeypatch):
    add_history()
    request = confirmation()
    account_guard = accounts.current_account_guard

    @contextmanager
    def finish_receipt_first():
        # Simulate a receipt writer holding the account guard while it archives a purchase.
        # Taking the database lock before this guard would deadlock the two writers.
        with account_guard():
            with db.get_engine().begin() as conn:
                conn.exec_driver_sql("PRAGMA busy_timeout=0")
                conn.exec_driver_sql("UPDATE purchase SET archived_at=6 WHERE id=1")
            yield

    monkeypatch.setattr(accounts, "current_account_guard", finish_receipt_first)
    assert not start(**request)["ok"]
    assert buy_run.current_run()["history_archived_count"] == 2


def test_incomplete_run_without_an_id_is_not_a_resumable_budget(launch):
    add_history()
    with db.get_session() as session:
        session.add(db.BuyRun(id=1, account_id="A", budget_minor=50000))
        session.commit()
    snapshot = status.api_status()["buy_run"]
    assert snapshot["requires_authorization"] and "remaining_minor" not in snapshot
    assert snapshot["history_count"] == 3 and snapshot["history_total_minor"] == 2050
    request = confirmation()
    with db.get_session() as session:
        row = session.get(db.BuyRun, 1)
        row.spent_minor = 200
        session.commit()
    assert not start(**request)["ok"]
    assert not launch["calls"]
