"""One explicit administrator grant for the reviewed continuation. No entry point."""
from hashlib import sha256
import re
import time

from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, func, select

from app.services import continuation_terms
from app.database import BuyRun, Purchase
from app.services import buy_run, continuation_budget, continuation_store
from app.trading_models import TradeEvent


def _require(ok):
    if not ok:
        raise ValueError("continuation_grant_blocked")


def _pin(owner, contract):
    _require(type(owner) is str and owner and owner.isprintable() and owner == owner.strip()
             and type(contract) is dict)
    boundary = continuation_terms.load().boundary()
    pin = contract.copy()
    _require(pin.keys() == boundary.keys() | {"run_id", "owner"}
             and type(pin["run_id"]) is str and re.fullmatch(r"[0-9a-f]{32}", pin["run_id"])
             and type(pin["owner"]) is str and pin["owner"] == sha256(owner.encode()).hexdigest()
             and all(type(pin[k]) is int and pin[k] == value for k, value in boundary.items()))
    return pin


def _lock_ledger(connection):
    driver = connection.connection.driver_connection
    if connection.dialect.name == "sqlite":
        # Only the offline in-memory fixture. An outermost SQLite SAVEPOINT
        # would commit on RELEASE unless a real transaction was opened first.
        _require(connection.engine.url.database in (None, "", ":memory:"))
        if not driver.in_transaction:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        _require(connection.exec_driver_sql(
            "SELECT 1 FROM sqlite_temp_master WHERE lower(name) IN ('buyrun','purchase','tradeevent')"
        ).first() is None)
        return

    _require(connection.dialect.name == "postgresql" and driver.autocommit is False)
    # No singleton exists yet. A row lock alone cannot exclude another grant
    # or an edit to a purchase/original. Do not queue behind an active writer.
    connection.exec_driver_sql(
        "LOCK TABLE public.buyrun, public.purchase, public.tradeevent IN SHARE ROW EXCLUSIVE MODE NOWAIT"
    )
    # The ORM reads unqualified tables; status reads public.*. Require the same
    # unfiltered relations and fresh post-lock reads, not an older MVCC snapshot.
    _require(connection.exec_driver_sql("""
        SELECT pg_catalog.current_setting('transaction_isolation') = 'read committed'
           AND pg_catalog.bool_and(pg_catalog.pg_table_is_visible(rel)
                                   AND NOT pg_catalog.row_security_active(rel))
        FROM (VALUES ('public.buyrun'::pg_catalog.regclass),
                     ('public.purchase'::pg_catalog.regclass),
                     ('public.tradeevent'::pg_catalog.regclass)) AS ledger(rel)
    """).scalar_one() is True)


def _clean(session):
    _require(session.is_active and not (session.new or session.dirty or session.deleted))


def _review(session, owner, pin, since, history_revision):
    # Also proves that the entire BuyRun table is empty, including completed,
    # partial and non-singleton rows. Never use the ordinary new-round path.
    terms = continuation_terms.load()
    _require(since == terms.since)
    amount = continuation_budget.continuation_budget(
        session, owner=owner, since=since, history_revision=history_revision,
        budget_minor=terms.original_minor, spent_minor=terms.spent_minor, count=terms.count,
    )
    _require(type(amount) is int and amount == pin["budget_minor"])
    # The reviewed debits are only a subset. Check the whole cut before issuing
    # even a provisional INSERT, without summing floating-point prices in SQL.
    history = buy_run._read_state(session, None)
    _require(history and history["history_revision"] == history_revision
             and history["history_count"] == pin["legacy_count"]
             and history["history_total_minor"] == pin["legacy_cost_minor"]
             and session.exec(select(func.max(Purchase.id))).one() == pin["legacy_max_id"])
    return amount


def open_continuation(session: Session, *, owner, contract, history_revision, since, verify) -> dict:
    """Stage the one fixed grant on the administrator's clean, single-bind session.

    Use a PostgreSQL READ COMMITTED session and keep the external guard held
    through the caller's commit or rollback. The verifier must be read-only.
    """
    pin = _pin(owner, contract)
    _require(callable(verify))
    _clean(session)
    try:
        with session.no_autoflush:
            bind = session.get_bind()
            _require(all(session.get_bind(mapper=m) is bind for m in (BuyRun, Purchase, TradeEvent)))
            connection = session.connection()
            _require(not connection.invalidated and not connection.closed)
            _lock_ledger(connection)
            tx = connection.get_transaction()
            _require(tx is not None and tx.is_active and verify() is True and _pin(owner, contract) == pin)
            _clean(session)
            _require(connection.get_transaction() is tx and tx.is_active)
            amount = _review(session, owner, pin, since, history_revision)
            _clean(session)
            _require(connection.get_transaction() is tx and tx.is_active)
            # begin_nested flushes unconditionally: never enter with pending
            # caller writes. A failed postcheck must not leave a committable row.
            with session.begin_nested():
                session.add(BuyRun(id=1, run_id=pin["run_id"], account_id=owner, started_at=time.time(),
                                   budget_minor=amount, spent_minor=0, count=0, completed=False))
                session.flush()
                state = continuation_store.status(connection, owner, pin)
                _require(type(state) is dict and state.get("completed") is False
                         and all(type(state.get(k)) is int and state[k] == value for k, value in
                                 (("count", 0), ("spent_minor", 0), ("remaining_minor", amount))))
                _require(verify() is True and _pin(owner, contract) == pin)
                _clean(session)
                # Recompute the purchase-only digest, including the stop revision,
                # even though the new singleton is now visible in this transaction.
                history = buy_run._read_state(session, None)
                _require(history and history["history_revision"] == history_revision
                         and connection.get_transaction() is tx and tx.is_active)
            return state
    except SQLAlchemyError:
        # Do not leak database identifiers or INSERT parameters to the caller.
        raise ValueError("continuation_grant_blocked") from None
