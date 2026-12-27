"""One extra read of a different listing; never a second purchase attempt."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import database, pipeline, pipeline_steps as steps, state
from app.services import buff_checkout_guard as guard, buy_run
from buff import BuffRateLimited, BuffVerificationRequired
from buff.buyer import API_BUY, API_BUY_PREVIEW, API_HISTORY, API_SELL_ORDER
from test_buff_purchase_flow_safety import _config, _item
from test_buff_request_policy import FakeResponse
from test_payment_ownership import OTHER, PAID, history, purchase  # noqa: F401
from test_unattended_run import ledger  # noqa: F401


A = dict(id="first", price="10.00", user_id="seller1")
B = dict(id="second", price="10.0", user_id="seller2")
C = dict(id="third", price="10", user_id="seller3")
UNAVAILABLE = dict(value=49, btn_clickable=False, enough=True, free_pay=True, pay_fee_rate=0)
ELIGIBLE = dict(UNAVAILABLE, btn_clickable=True, free_password=True)


def preview(sale, choice, **fields):
    data = dict(goods_id=123, sell_order_id=sale["id"], price=sale["price"],
                pay_methods=[dict(ELIGIBLE, value=51), choice])
    return FakeResponse({"code": "OK", "data": {**data, **fields}})


def book(*orders):
    return FakeResponse({"code": "OK", "data": {"items": list(orders)}})


@pytest.fixture
def scan(purchase, monkeypatch):
    local = state.State()
    local.begin_scan()
    monkeypatch.setattr(steps, "get_state", lambda: local)
    cfg = dict(_config(), _buy_run=buy_run.current_run())

    def item(*orders):
        return dict(_item(list(orders)), name="Challengers", steam_market_name="Challengers")

    def check(*responses, orders=(A, B, C), stop=lambda: False, **kw):
        purchase.session.responses.extend(responses)
        return steps.lock_and_confirm_payment(
            purchase.client, item(*orders), cfg, 20, 0, stop, local.append_purchase, **kw)

    def previews():
        return [opts["params"]["sell_order_id"] for _, url, opts in purchase.session.calls
                if url == API_BUY_PREVIEW]

    return SimpleNamespace(check=check, previews=previews, cfg=cfg, item=item, local=local,
                           notice=lambda: local.get_status()["scan_summary"]["payment_notice"])


@pytest.mark.parametrize("first", [UNAVAILABLE, dict(UNAVAILABLE, free_password=True)])
def test_only_second_explicitly_eligible_offer_can_be_purchased_once(scan, purchase, first):
    result = scan.check(preview(A, first), preview(B, ELIGIBLE), book(A, B, C),
                        FakeResponse({"code": "OK", "data": {"id": "bill"}}),
                        history(dict(PAID, sell_order_id=B["id"], pay_method=49, has_sent_offer=True)))
    assert result == 10 and not scan.notice() and not guard.get_unresolved_checkout()
    calls = purchase.session.calls
    assert [url for _, url, _ in calls[1:]] == [API_BUY_PREVIEW, API_BUY_PREVIEW, API_SELL_ORDER, API_BUY, API_HISTORY]
    assert scan.previews() == ["first", "second"] and purchase.posts() == [API_BUY]
    payload = json.loads(calls[-2][2]["data"])
    assert payload["sell_order_id"] == "second" and payload["pay_method"] == 49
    assert payload["price"] == B["price"] and payload["allow_tradable_cooldown"] == 0
    record, = database.db_get_purchases()
    assert record["buff_sell_order_id"] == "second" and record["buff_pay_method"] == 49
    assert buy_run.current_run()["spent_minor"] == 1000


@pytest.mark.parametrize("changes", [
    {"error": "private fixture"}, {"btn_text": "private fixture"}, {"enough": False},
    {"enough": "true"}, {"btn_clickable": True}, {"btn_clickable": 0}, {"free_password": False},
    {"free_password": "TRUE"}, {"sub_pay": True}, {"ejzb_auth": None},
    {"pay_fee_rate": "0.01"}, {"pay_fee_rate": None}, {"price_with_pay_fee": None},
    {"price_with_pay_fee": "10.01"}, {"discounted_price": "9"}, {"pay_channel_fee": "1"},
])
def test_not_every_negative_is_permission_for_another_read(scan, purchase, changes):
    logs = []
    assert scan.check(preview(A, {**UNAVAILABLE, **changes}), log_fn=lambda msg, *_: logs.append(msg)) is None
    assert scan.previews() == ["first"] and not purchase.posts() and not guard.get_unresolved_checkout()
    assert scan.notice() and "private fixture" not in str(logs) + scan.notice()
    if "error" in changes:
        assert "卖单" in scan.notice() and "不可用" in scan.notice() and "未开启" not in scan.notice()


@pytest.mark.parametrize("fields", [
    {"sell_order_id": "second"}, {"goods_id": 999}, {"buyer_steamid": OTHER},
    {"asset_info": {"appid": 570}}, {"price": "10.01"}, {"order_id": "bill"},
    {"error": "private fixture"}, {"created": True},
    {"pay_methods": [UNAVAILABLE, ELIGIBLE]},
])
def test_conflicting_first_preview_cannot_start_another_read(scan, purchase, fields):
    assert scan.check(preview(A, UNAVAILABLE, **fields)) is None
    assert scan.previews() == ["first"] and not purchase.posts()


@pytest.mark.parametrize("orders", [
    (A, A, B), (A, B, B), (A, dict(B, id=True)), (A, dict(B, id=" ")), (A, dict(B, user_id=None)),
    (A, dict(B, price="10.01")), (A, dict(B, price="10.0000001")), (A, dict(B, goods_id="124")),
    (A, dict(B, game="dota2")), (A, dict(B, appid=570)), (A, dict(B, asset_info={"appid": 570})),
])
def test_no_alternative_with_ambiguous_id_or_different_product_or_price(scan, purchase, orders):
    scan.check(preview(A, UNAVAILABLE), orders=orders)
    assert scan.previews() == ["first"] and not purchase.posts() and not guard.get_unresolved_checkout()


@pytest.mark.parametrize("refreshed", [
    (A,), (A, B, B), (A, dict(B, price="10.01")), (A, dict(B, user_id="other")),
    (A, dict(B, goods_id=456)), (A, dict(B, appid=570)), (dict(A, price="9.99"), B),
])
def test_recheck_chosen_offer_after_previews_before_intent(scan, purchase, refreshed):
    scan.check(preview(A, UNAVAILABLE), preview(B, ELIGIBLE), book(*refreshed))
    assert scan.previews() == ["first", "second"] and purchase.session.calls[-1][1] == API_SELL_ORDER
    assert not purchase.posts() and not guard.get_unresolved_checkout()


@pytest.mark.parametrize("choice", [UNAVAILABLE, dict(UNAVAILABLE, btn_clickable=True),
                                   dict(ELIGIBLE, pay_fee_rate=0.1), dict(ELIGIBLE, free_password=False)])
def test_second_listing_must_qualify_independently_no_third_preview(scan, purchase, choice):
    scan.check(preview(A, dict(UNAVAILABLE, free_password=True)), preview(B, choice))
    assert scan.previews() == ["first", "second"] and scan.notice()
    assert not purchase.posts() and not guard.get_unresolved_checkout()


@pytest.mark.parametrize("case", ["stop", "policy", "time", "identity", "budget", "pending"])
def test_before_alternate_check_respect_current_guards(scan, purchase, monkeypatch, case):
    def after_first():
        return bool(scan.previews())

    if case == "identity":
        purchase.selected["steam_id"] = OTHER
    if case == "budget":
        monkeypatch.setattr(buy_run, "current_run", lambda: dict(scan.cfg["_buy_run"], remaining_minor=999))
    if case == "pending":
        purchase.pending(pay_method=49)
    try:
        result = scan.check(preview(A, UNAVAILABLE), stop=lambda: case == "stop" and after_first(),
                            is_policy_current=lambda: case != "policy" or not after_first(),
                            is_time_allowed=lambda: case != "time" or not after_first())
    except ValueError:
        assert case in ("budget", "identity")
    else:
        if case in ("time", "stop", "policy"):
            assert result is (steps.POLICY_CHANGED if case == "policy" else steps.TIME_WINDOW_CLOSED)
    assert scan.previews() == ["first"] and not purchase.posts()
    assert bool(guard.get_unresolved_checkout()) == (case == "pending")


@pytest.mark.parametrize(("response", "error"), [
    (FakeResponse({}, status_code=429), BuffRateLimited),
    (FakeResponse({"code": "Captcha Required"}), BuffVerificationRequired),
    (FakeResponse(None, status_code=302, headers={"Location": "/unexpected"}), BuffVerificationRequired),
])
@pytest.mark.parametrize("second", [False, True])
def test_security_or_limits_never_trigger_another_listing(scan, purchase, response, error, second):
    inputs = [preview(A, UNAVAILABLE)] if second else []
    with pytest.raises(error):
        scan.check(*inputs, response)
    assert scan.previews() == (["first", "second"] if second else ["first"])
    assert not purchase.posts() and not guard.get_unresolved_checkout()


@pytest.mark.parametrize("alternative", [False, True])
def test_lost_purchase_reply_never_restarts_selection(scan, purchase, alternative):
    sales = [preview(A, UNAVAILABLE), preview(B, ELIGIBLE)] if alternative else [preview(A, ELIGIBLE)]
    with pytest.raises(steps.PurchaseWriteResultUnknown):
        scan.check(*sales, book(A, B, C), FakeResponse({"code": "OK", "data": {}}))
    assert len(scan.previews()) == len(sales) and purchase.posts() == [API_BUY]
    assert guard.get_unresolved_checkout()["stage"] == "write_result_unknown"


def test_clean_listing_skip_is_not_product_wide_purchase_failure(scan, purchase, monkeypatch):
    logs, skipped, failed = [], set(), set()
    pick = Mock(side_effect=[(scan.item(A, B, C), set()), (None, set())])
    monkeypatch.setattr(pipeline, "pick_stable_item", pick)
    ctx = SimpleNamespace(state=scan.local, is_stop_requested=lambda: False, set_status=Mock(),
                          log=lambda msg, *_a, **_kw: logs.append(msg))
    purchase.session.responses.extend([preview(A, UNAVAILABLE), preview(B, UNAVAILABLE)])
    result = pipeline._process_deals_for_target(
        ctx, [scan.item(A, B, C)], scan.cfg, 20, 0, 0, None, None, purchase.client, failed, skipped, set())
    assert result == (0, 0, False) and not failed and skipped == {123}
    assert pick.call_args.kwargs["exclude_goods_ids"] == {123}
    assert scan.previews() == ["first", "second"] and not purchase.posts()
    assert "锁单/确认未成功" not in str(logs) and "安全采购上限" not in str(logs)


@pytest.mark.parametrize(("change", "label"), [
    ({"error": "private fixture"}, "渠道返回错误"), ({"enough": False}, "额度不足"),
    ({"sub_pay": True}, "额外授权"), ({"pay_fee_rate": "0.1"}, "手续费"),
    ({"price_with_pay_fee": "10.01"}, "金额"),
])
def test_blocked_previews_have_actionable_but_local_messages(scan, purchase, change, label):
    assert scan.check(preview(A, {**ELIGIBLE, **change})) is None
    assert label in scan.notice() and "private fixture" not in scan.notice()
    assert scan.previews() == ["first"] and not purchase.posts() and not guard.get_unresolved_checkout()


@pytest.mark.parametrize("location", ["envelope", "data"])
@pytest.mark.parametrize("change", [{"created": True}, {"order_id": "previous"},
                                   {"buff_order_id": "previous"}, {"bill_order_id": "previous"}])
def test_even_eligible_alternate_cannot_carry_an_existing_bill(scan, purchase, change, location):
    raw = preview(B, ELIGIBLE).json()
    (raw if location == "envelope" else raw["data"]).update(change)
    scan.check(preview(A, UNAVAILABLE), FakeResponse(raw), book(A, B))
    assert scan.previews() == ["first", "second"] and purchase.session.calls[-1][1] == API_BUY_PREVIEW
    assert not purchase.posts() and not guard.get_unresolved_checkout()


@pytest.mark.parametrize("change", [{"created": True}, {"bill_order_id": "previous"}])
def test_preview_rechecked_for_existing_bill_before_post(scan, purchase, change):
    assert purchase.client.verify_session()
    raw = preview(B, ELIGIBLE).json()
    raw["data"].update(change)
    result = purchase.client.create_order("csgo", 123, B["id"], B["price"], preview=raw)
    assert not result["success"] and not purchase.posts()


@pytest.mark.parametrize("case", ["policy", "time", "stop"])
def test_stop_while_waiting_for_second_read_slot_cancels_that_get(scan, purchase, monkeypatch, case):
    from contextlib import contextmanager
    policy = purchase.client._buyer.request_policy
    request_slot = policy.request_slot
    waiting = []

    @contextmanager
    def slot(key):
        with request_slot(key):
            if scan.previews() == ["first"]:
                waiting.append(True)
            yield

    monkeypatch.setattr(policy, "request_slot", slot)
    result = scan.check(preview(A, UNAVAILABLE), preview(B, ELIGIBLE),
                        is_policy_current=lambda: case != "policy" or not waiting,
                        is_time_allowed=lambda: case != "time" or not waiting,
                        stop=lambda: case == "stop" and bool(waiting))
    assert waiting and scan.previews() == ["first"] and not purchase.posts()
    assert result is (steps.POLICY_CHANGED if case == "policy" else steps.TIME_WINDOW_CLOSED)
    assert not guard.get_unresolved_checkout()


def test_ineligible_seller_never_becomes_an_alternate(scan, purchase, monkeypatch):
    # B remains in the raw order book but is excluded by the existing offer policy.
    monkeypatch.setattr(steps, "filter_automatable_sellers",
                        lambda orders, **kw: [r for r in orders if r["user_id"] != B["user_id"]])
    scan.check(preview(A, UNAVAILABLE), preview(C, ELIGIBLE), book(A, B))
    assert scan.previews() == ["first", "third"]
    assert not purchase.posts() and not guard.get_unresolved_checkout()


def test_both_preview_and_offer_identity_must_still_match(scan, purchase):
    scan.check(preview(A, UNAVAILABLE), preview(B, ELIGIBLE, sell_order_id=A["id"]))
    assert scan.previews() == ["first", "second"] and "不符" in scan.notice()
    assert not purchase.posts() and not guard.get_unresolved_checkout()


@pytest.mark.parametrize("outcome", ["missing_total", "changed_channel"])
def test_alternate_keeps_its_own_guard_even_if_payment_not_verified(scan, purchase, outcome):
    fields = {"pay_method": 50} if outcome == "changed_channel" else {"price_with_pay_fee": None, "pay_method": 49}
    with pytest.raises(steps.PurchaseOrderCreatedPending):
        scan.check(preview(A, UNAVAILABLE), preview(B, ELIGIBLE), book(A, B, C),
                   FakeResponse({"code": "OK", "data": {"id": "bill"}}),
                   history(dict(PAID, sell_order_id=B["id"], **fields)))
    held = guard.get_unresolved_checkout()
    assert held["sell_order_id"] == "second" and held["order_id"] == "bill" and held["pay_method"] == 49
    assert held["review_code"] == ("PAY_CHANNEL_CONFLICT" if outcome == "changed_channel" else "CHARGE_UNVERIFIED")
    assert scan.previews() == ["first", "second"] and purchase.posts() == [API_BUY]
    assert buy_run.current_run()["spent_minor"] == 0 and not database.db_get_purchases()
