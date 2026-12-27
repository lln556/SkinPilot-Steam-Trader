"""The buy loop must not undo a checkout decision while handling its exception."""
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import database, pipeline
from app.services import buff_checkout_guard as guard, buff_reconciliation as recovery
from buff import BuffRateLimited
from buff.buyer import API_BUY
from test_payment_ownership import PAID, purchase  # noqa: F401
from test_pipeline_rate_limit import runtime  # noqa: F401
from test_unattended_run import ledger  # noqa: F401


@pytest.fixture
def halt(monkeypatch, runtime, ledger):
    monkeypatch.setattr(pipeline, "get_unresolved_checkout", guard.get_unresolved_checkout)
    monkeypatch.setattr(pipeline, "pick_stable_item", lambda rows, *a, **kw: (rows[0], set()))
    monkeypatch.setattr(pipeline.PipelineContext, "wait_retry",
                        lambda *a, **kw: pytest.fail("must not resume with an unresolved checkout"))

    def run(effect, step):
        checkout = Mock(side_effect=effect)
        monkeypatch.setattr(pipeline, "lock_and_confirm_payment", checkout)
        pipeline._run_pipeline({})
        checkout.assert_called_once()
        assert runtime.status == ("error", step)
        assert not runtime.purchases and not database.db_get_purchases()
        return guard.get_unresolved_checkout()

    return run


def test_channel_conflict_stays_ineligible_for_background_checks(halt, purchase):
    row = dict(PAID, sell_order_id="sell", pay_method=50, price_with_pay_fee="10.00")
    held = halt(lambda *a, **kw: purchase.check("immediate", row), "BUFF_ORDER_CREATED_PENDING")
    assert held["stage"] == "identity_conflict" and held["review_code"] == "PAY_CHANNEL_CONFLICT"
    assert held["pay_method"] == 49 and not recovery.can_auto_check(held)
    assert purchase.posts() == [API_BUY]


@pytest.mark.parametrize("stage,auto", [
    ("write_result_unknown", False), ("manual_offer_required", False),
    ("payment_verified", True), ("purchase_recorded", True), ("order_created_pending", True),
])
def test_pending_exception_cannot_rewrite_the_saved_bill(halt, purchase, stage, auto):
    intent = purchase.pending(pay_method=49)
    before = guard.update_checkout(expected_intent_id=intent, stage=stage, reason="original",
                                   review_code="SELL_LINK_UNVERIFIED", require_channel_echo=True,
                                   next_check_at=time.time() + 300)
    held = halt(pipeline.PurchaseOrderCreatedPending("pending", order_id="bill"),
                "BUFF_ORDER_CREATED_PENDING")
    assert held == before
    assert recovery.can_auto_check(held) is auto


def test_stale_pending_cannot_supply_an_unknown_order_or_log_its_details(halt, runtime):
    before = guard.begin_checkout("single", 123, sell_order_id="sell", price=10,
                                  run_id="run", account_id="1" * 17, pay_method=49)
    exc = pipeline.PurchaseOrderCreatedPending("private-message", order_id="private-bill",
                                               batch_id="private-batch")
    held = halt(exc, "BUFF_ORDER_CREATED_PENDING")
    assert held == before and not recovery.can_auto_check(held)
    assert "private-" not in str(runtime.logs)


def test_cooling_down_keeps_the_inner_unknown_write_gate(halt, purchase, runtime):
    intent = purchase.pending(pay_method=49)
    before = guard.update_checkout(expected_intent_id=intent, stage="write_result_unknown",
                                   reason="original", next_check_at=time.time() + 300)
    held = halt(pipeline.PurchaseCoolingDown("private-message"), "BUFF_COOLING_DOWN")
    assert held == before and not recovery.can_auto_check(held)
    assert "private-" not in str(runtime.logs)


def test_short_429_during_payment_lookup_keeps_the_full_minute(halt, purchase, monkeypatch, runtime):
    lookup = Mock(side_effect=BuffRateLimited(2.1, "private-message"))
    monkeypatch.setattr(purchase.client, "get_order_payment", lookup)
    start = time.time()
    held = halt(lambda *a, **kw: purchase.check("immediate"), "BUFF_RATE_LIMITED")
    assert held["next_check_at"] >= start + 60
    assert held["stage"] == "order_created_pending" and held["order_id"] == "bill"
    assert purchase.posts() == [API_BUY] and lookup.call_count == 1
    assert "private-" not in str(runtime.logs)


@pytest.mark.parametrize("existing,retry,expected", [
    ({"next_check_at": 1400}, 2, 1400), ({}, 2, 1060), ({"next_check_at": 1060}, 120.5, 1120.5),
])
def test_429_can_only_extend_the_same_intent(halt, purchase, monkeypatch, existing, retry, expected):
    monkeypatch.setattr(pipeline, "time", SimpleNamespace(time=lambda: 1000))
    intent = purchase.pending(pay_method=49)
    before = guard.update_checkout(expected_intent_id=intent, **existing)
    updates = Mock(wraps=guard.update_checkout)
    monkeypatch.setattr(pipeline, "update_checkout", updates)
    held = halt(BuffRateLimited(retry), "BUFF_RATE_LIMITED")
    assert held == dict(before, next_check_at=expected, updated_at=held["updated_at"])
    if existing.get("next_check_at") == expected:
        updates.assert_not_called()
    else:
        updates.assert_called_once_with(expected_intent_id=intent, next_check_at=expected)


@pytest.mark.parametrize("invalid", [None, False, -1, "0"])
def test_429_must_not_make_an_invalid_deadline_readable(halt, purchase, invalid):
    intent = purchase.pending(pay_method=49)
    before = guard.update_checkout(expected_intent_id=intent, next_check_at=invalid)
    held = halt(BuffRateLimited(120), "BUFF_RATE_LIMITED")
    assert held == before and not recovery.can_auto_check(held)


def test_429_leaves_damaged_journal_intact(halt):
    guard._GUARD_PATH.write_text("{broken", encoding="utf-8")
    held = halt(BuffRateLimited(120), "BUFF_RATE_LIMITED")
    assert held["stage"] == "journal_unreadable"
    assert guard._GUARD_PATH.read_text(encoding="utf-8") == "{broken"


def test_429_before_checkout_waits_without_logging_the_response(monkeypatch, runtime, ledger):
    wait = Mock(return_value=True)
    monkeypatch.setattr(pipeline.PipelineContext, "wait_retry", wait)
    monkeypatch.setattr(pipeline, "_process_deals_for_target",
                        Mock(side_effect=BuffRateLimited(2.1, "private-message")))
    pipeline._run_pipeline({})
    wait.assert_called_once_with(3, step="BUFF_RATE_LIMIT_WAIT", interrupt_on_policy_change=False)
    assert "private-" not in str(runtime.logs)


def test_outer_unknown_write_never_replaces_the_confirmed_intent_or_logs_wire_text(halt, purchase, runtime):
    intent = purchase.pending(pay_method=49)
    before = guard.update_checkout(expected_intent_id=intent, stage="write_result_unknown",
                                   reason="original", next_check_at=time.time() + 300)
    exc = pipeline.PurchaseWriteResultUnknown("private-message", order_id="private-bill")
    assert halt(exc, "BUFF_WRITE_RESULT_UNKNOWN") == before
    assert "private-" not in str(runtime.logs)
