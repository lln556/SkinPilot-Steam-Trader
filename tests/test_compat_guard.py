"""A partial BUFF receipt is a reason to check the same bill, not a second charge."""
import json
from types import SimpleNamespace

import pytest

from app import database, pipeline_steps as steps
from app.routes.status import api_status
from app.services import buff_checkout_guard as guard, buff_reconciliation as recovery, buy_run
from buff.buyer import API_BUY, API_HISTORY
from test_buff_request_policy import user_info_response
from test_payment_ownership import PAID, CLOSED, REFUND, STEAM_ID, history, purchase  # noqa: F401
from test_unattended_run import ledger  # noqa: F401


REVIEW = "CHARGE_UNVERIFIED"
TOTAL = {"price_with_pay_fee": "10.00", "pay_channel_fee": "0.00"}
LINK = {"sell_order_id": "sell", "pay_method": 49}


@pytest.mark.parametrize("terminal", [PAID, REFUND, CLOSED])
@pytest.mark.parametrize("channel", [49, 50])
def test_incomplete_amount_preserves_one_intent_without_order_replay(purchase, terminal, channel):
    row = dict(terminal, price_with_pay_fee=None, pay_channel_fee="0", pay_method=channel,
               sell_order_id=None, error_text="private fixture" if terminal is REFUND else "")
    with pytest.raises(steps.PurchaseOrderCreatedPending, match="含费总价"):
        purchase.check("immediate", row)
    held = guard.get_unresolved_checkout()
    assert held["stage"] == "order_created_pending" and held["review_code"] == REVIEW
    assert held["require_charge_echo"] is True
    assert bool(held.get("require_channel_echo")) is (channel != 49)
    assert held["pay_method"] == 49 and held["order_id"] == "bill"
    status = api_status()["checkout"]
    assert status["auto_check"] and status["review_code"] == REVIEW
    assert "private fixture" not in str(status) + str(held)
    assert not set(status) & {"pay_method", "require_channel_echo", "require_charge_echo", "order_id"}
    assert purchase.posts() == [API_BUY] and purchase.session.calls[-1][1] == API_HISTORY
    assert buy_run.current_run()["spent_minor"] == 0 and not database.db_get_purchases()


@pytest.mark.parametrize("terminal", [PAID, REFUND, CLOSED])
def test_null_total_is_sticky_through_missing_fields_cooldown_and_restart(purchase, monkeypatch, terminal):
    clock = [1700000000]
    monkeypatch.setattr(recovery, "time", SimpleNamespace(time=lambda: clock[0]))
    intent = purchase.pending(pay_method=49)
    steps_in_order = [
        (dict(terminal, price_with_pay_fee=None, pay_method=50, sell_order_id=None), REVIEW),
        (dict(terminal, **TOTAL, pay_method=49), "SELL_LINK_UNVERIFIED"),
        (dict(terminal, **TOTAL, sell_order_id="sell"), "PAY_CHANNEL_UNVERIFIED"),
        (dict(terminal, **LINK), REVIEW),  # missing total is not a correction
    ]
    for i, (row, expected) in enumerate(steps_in_order):
        if i:
            purchase.session.responses.append(user_info_response())
        purchase.session.responses.append(history(row))
        result = recovery.reconcile_single_payment(intent)
        assert not result["ok"] and not purchase.posts() and not database.db_get_purchases()
        held = guard.get_unresolved_checkout()
        assert held["review_code"] == expected and held["intent_id"] == intent
        assert held["require_charge_echo"] is held["require_channel_echo"] is True
        guard.update_checkout(expected_intent_id=intent, require_charge_echo=False, require_channel_echo=False)
        assert guard.get_unresolved_checkout()["require_charge_echo"] is True
        calls = len(purchase.session.calls)
        assert not recovery.reconcile_single_payment(intent)["ok"] and len(purchase.session.calls) == calls
        database.get_engine().dispose()
        clock[0] += 61

    purchase.session.responses.extend([user_info_response(),
        history(dict(terminal, **LINK, **TOTAL, has_sent_offer=True))])
    assert recovery.reconcile_single_payment(intent)["ok"]
    assert not guard.get_unresolved_checkout() and not purchase.posts()
    assert not recovery.reconcile_single_payment(intent)["ok"]
    assert buy_run.current_run()["spent_minor"] == (1000 if terminal is PAID else 0)
    assert len(database.db_get_purchases()) == int(terminal is PAID)


@pytest.mark.parametrize("terminal", [dict(paid=True), dict(closed=True), dict(closed=True, refunded=True)])
def test_projected_review_or_unconfirmed_charge_cannot_settle(purchase, terminal):
    intent = purchase.pending(pay_method=49)
    assert purchase.client.verify_session()
    held = guard.get_unresolved_checkout()
    proof = dict(order_id="bill", goods_id=123, buyer_steamid=STEAM_ID, price="10", **terminal, **LINK)
    assert not recovery.payment_matches(purchase.client, held, dict(proof, review_code=REVIEW), "csgo")
    assert "含费总价" in recovery.hold_unconfirmed_payment(held, dict(proof, price_with_pay_fee=None))
    held = guard.get_unresolved_checkout()
    assert held["require_charge_echo"] is True
    assert not recovery.payment_matches(purchase.client, held, proof, "csgo")
    for bad in (None, "", True, 0, "10.01", "10.0001"):
        assert not recovery.payment_matches(purchase.client, held, dict(proof, price_with_pay_fee=bad), "csgo")
    assert recovery.payment_matches(purchase.client, held, dict(proof, **TOTAL), "csgo")
    guard.update_checkout(expected_intent_id=intent, stage="write_result_unknown")
    assert not recovery.hold_unconfirmed_payment(held, dict(proof, review_code=REVIEW))
    assert not recovery.can_auto_check(guard.get_unresolved_checkout())


def test_legacy_null_sale_cannot_disappear_behind_missing_total(purchase):
    intent = purchase.pending()
    purchase.session.responses.append(history(dict(PAID, sell_order_id=None, price_with_pay_fee=None)))
    assert not recovery.reconcile_single_payment(intent)["ok"]
    held = guard.get_unresolved_checkout()
    proof = dict(order_id="bill", goods_id=123, buyer_steamid=STEAM_ID, price=10, paid=True, **TOTAL)
    assert not recovery.payment_matches(purchase.client, held, proof, "csgo")
    assert recovery.payment_matches(purchase.client, held, dict(proof, sell_order_id="sell"), "csgo")


@pytest.mark.parametrize("bad", [False, None, 1, "true"])
def test_damaged_charge_marker_is_fail_closed(purchase, bad):
    purchase.pending(pay_method=49)
    raw = dict(guard.get_unresolved_checkout(), require_charge_echo=bad)
    guard._GUARD_PATH.write_text(json.dumps(raw))
    held = guard.get_unresolved_checkout()
    assert held["stage"] == "journal_invalid" and not recovery.can_auto_check(held)


def test_missing_original_channel_cannot_be_reconstructed_by_polling(purchase):
    intent = purchase.pending()
    purchase.session.responses.append(history(dict(PAID, sell_order_id=None, pay_method=50, price_with_pay_fee=None)))
    assert not recovery.reconcile_single_payment(intent)["ok"]
    held = guard.get_unresolved_checkout()
    assert "pay_method" not in held and held["require_channel_echo"] is True
    assert not recovery.can_auto_check(held) and not api_status()["checkout"]["auto_check"]
    assert not purchase.posts() and not database.db_get_purchases()


def test_later_unreadable_history_page_cannot_erase_a_null_total(purchase, monkeypatch):
    from test_buff_request_policy import FakeResponse
    clock = [1700000000]
    monkeypatch.setattr(recovery, "time", SimpleNamespace(time=lambda: clock[0]))
    intent = purchase.pending(pay_method=49)
    purchase.session.responses.extend([history(dict(PAID, price_with_pay_fee=None, **LINK), pages=2),
                                       FakeResponse({"code": "OK", "data": {"items": None}})])
    assert not recovery.reconcile_single_payment(intent)["ok"]
    held = guard.get_unresolved_checkout()
    assert held["require_charge_echo"] is True
    # There is nothing a second page can add to turn the veto into a charge.
    assert [url for _, url, _ in purchase.session.calls].count(API_HISTORY) == 1
    clock[0] += 61
    purchase.session.responses[:] = [user_info_response(), history(dict(PAID, has_sent_offer=True, **LINK))]
    assert not recovery.reconcile_single_payment(intent)["ok"]
    assert not database.db_get_purchases() and guard.get_unresolved_checkout()["require_charge_echo"]
