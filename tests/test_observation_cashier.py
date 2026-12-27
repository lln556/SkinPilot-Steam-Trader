"""Synthetic, two-cut observer tests. No real SQL, BUFF or Steam transport."""
from copy import deepcopy
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts import observe_deliveries as script
from tests.test_delivery_continuation import ACCOUNT, NOW, collector, cut  # noqa: F401


def receipt(channel=50):
    return dict(id="cd" * 16, purchase_id=10, kind="cashier_verified", occurred_at=1600.1,
                recorded_at=1600.3, source="application", precision="exact",
                dedupe_key="cashier:" + "ef" * 16,
                details=dict(requested_method=49, actual_method=channel, paid_at=1600,
                             cost_minor=215, fee_minor=0))


@pytest.fixture
def verified(collector):
    c = collector
    for ledger in (c.raw, c.after):
        ledger["cashier_verified"] = [receipt()]
    c.orders[-1].update(pay_method=50, pay_method_text="支付宝支付", real_price="2.15",
                        sell_order_id=None, price_with_pay_fee=None)
    return c


def blocked(c):
    before = c.report.read_bytes()
    with pytest.raises(ValueError):
        script.collect(c.active, c.active)
    c.steam.assert_not_called()
    assert c.report.read_bytes() == before


@pytest.mark.parametrize("channel", [49, 50])
@pytest.mark.parametrize("sale", [None, "listing10"])
@pytest.mark.parametrize("total", [None, "2.15"])
def test_cashier_is_only_for_excluding_the_paid_increment(verified, channel, sale, total):
    c = verified
    for ledger in (c.raw, c.after):
        ledger["cashier_verified"] = [receipt(channel)]
    c.orders[-1].update(pay_method=channel, sell_order_id=sale, price_with_pay_fee=total)
    before = deepcopy((c.raw, c.after, c.orders))
    assert script.collect(c.active, c.active) == c.snap
    assert (c.raw, c.after, c.orders) == before
    assert c.steam.call_args.args[1] == ["101"]
    buyer = script.buff.BuffBuyer.return_value
    assert [(args[0], args[1]) for args, _ in buyer._make_request.call_args_list] == [
        ("GET", script.buff.API_HISTORY)]


@pytest.mark.parametrize("state,progress,text", [
    ("TO_DELIVER", 305, "等待卖家交付"), ("PAYING", 309, "等待你发起报价"),
    ("SUCCESS", 109, "购买成功"),
])
def test_paid_fulfilment_is_not_an_outstanding_payment(verified, state, progress, text):
    c = verified
    c.orders[-1].update(state=state, progress=progress, state_text=text)
    assert script.collect(c.active, c.active) == c.snap


def test_one_read_only_sql_cut_preserves_both_ledger_shapes(verified, monkeypatch):
    c = verified
    sql = Mock(wraps=script.subprocess.run)
    monkeypatch.setattr(script.subprocess, "run", sql)
    full = {}
    assert script.read_ledger(c.active, full=full) == c.old
    assert full == {k: v for k, v in c.raw.items() if k != "cashier_verified"}
    sql.assert_called_once()
    statement = sql.call_args.kwargs["input"]
    assert statement.count(script.LEDGER_SQL) == 1 and "cashier_verified" in statement
    assert statement.index("REPEATABLE READ READ ONLY") < statement.index("cashier_verified")
    assert statement.index("cashier_verified") < statement.index("ROLLBACK")
    assert "jsonb" not in statement.lower()  # do not collapse duplicate keys before decode


@pytest.mark.parametrize("change", [
    {"sell_order_id": None}, {"price_with_pay_fee": None}, {"pay_method": 50},
    {"sell_order_id": None, "price_with_pay_fee": None, "pay_method": 50},
])
def test_history_or_purchase_cannot_supply_its_own_proof(collector, change):
    c = collector
    c.orders[-1].update(**change, cashier_verified=receipt(), auto_pay=True, free_pay=True)
    c.raw["purchases"][-1].update(cashier_verified=receipt(), actual_method=50)
    blocked(c)


def test_raw_json_is_not_an_already_checked_local_proof(verified):
    c = verified
    with pytest.raises(ValueError):
        script._paid_increment(c.orders[-1], c.raw["purchases"][-1], ACCOUNT, 1500, cashier=receipt())


def test_missing_total_cannot_clear_even_the_original_channel(collector):
    del collector.orders[-1]["price_with_pay_fee"]
    blocked(collector)


@pytest.mark.parametrize("change", [
    {"purchase_id": 7}, {"purchase_id": 10.0}, {"purchase_id": 11}, {"id": ""},
    {"kind": "purchased"}, {"source": "legacy"}, {"precision": "day"},
    {"occurred_at": 1600}, {"occurred_at": True}, {"recorded_at": 1600},
    {"recorded_at": NOW + 1}, {"recorded_at": None}, {"dedupe_key": None},
    {"dedupe_key": "cashier:" + "a" * 31}, {"dedupe_key": "purchase:" + "a" * 32},
    {"dedupe_key": "cashier:" + "G" * 32}, {"dedupe_key": "cashier:" + "a" * 32 + " "},
    {"details": None}, {"details": []},
])
def test_receipt_must_be_from_this_purchase_and_exact(verified, change):
    verified.raw["cashier_verified"][0].update(change)
    blocked(verified)


@pytest.mark.parametrize("change", [
    {"requested_method": 50}, {"requested_method": 49.0}, {"actual_method": 49},
    {"actual_method": 50.0}, {"actual_method": 51}, {"cost_minor": 214},
    {"cost_minor": 215.0}, {"fee_minor": False}, {"fee_minor": 1}, {"extra": 1},
    {"paid_at": 1600.0}, {"paid_at": 1599}, {"paid_at": 0}, {"paid_at": 1601},
])
def test_exact_five_integer_fields_must_match_recorded_debit_and_history(verified, change):
    verified.raw["cashier_verified"][0]["details"].update(change)
    blocked(verified)


@pytest.mark.parametrize("key", list(receipt()["details"]))
def test_missing_proof_detail_is_fatal(verified, key):
    del verified.raw["cashier_verified"][0]["details"][key]
    blocked(verified)


@pytest.mark.parametrize("bad", [None, {}, [None], [receipt(), receipt()]])
def test_malformed_or_multiple_proofs_never_fall_back_to_strict_49(collector, bad):
    collector.raw["cashier_verified"] = deepcopy(bad)
    blocked(collector)


def test_even_a_full_49_echo_cannot_override_a_different_actual_method(collector):
    collector.raw["cashier_verified"] = [receipt(50)]
    blocked(collector)


@pytest.mark.parametrize("issue", ["none", "swapped", "key", "id", "missing"])
def test_two_same_cost_orders_need_separate_proofs_not_positional_matches(verified, issue):
    c = verified
    for ledger in (c.raw, c.after):
        ledger["run"].update(count=2, spent_minor=430)
        ledger["purchases"].append(dict(ledger["purchases"][-1], _db_id=11,
                                        buff_order_id="bill11", buff_sell_order_id="listing11"))
        event = deepcopy(ledger["events"][0])
        event.update(purchase_id=11, id="ac"*16, dedupe_key="purchase:11")
        event["details"].update(order_id="bill11", buff_sell_order_id="listing11")
        ledger["events"].append(event)
        second = dict(receipt(49), purchase_id=11, id="ca"*16, dedupe_key="cashier:" + "bc"*16)
        first = ledger["cashier_verified"][0]
        if issue == "swapped":
            first["purchase_id"], second["purchase_id"] = 11, 10
        elif issue == "key":
            second["dedupe_key"] = first["dedupe_key"]
        elif issue == "id":
            second["id"] = first["id"]
        if issue != "missing":
            ledger["cashier_verified"].insert(0, second)
    row = deepcopy(c.orders[-1])
    row.update(id="bill11", pay_method=49)
    row["asset_info"]["assetid"] = "203"
    c.orders.append(row)
    if issue == "none":
        assert script.collect(c.active, c.active) == c.snap
        assert c.steam.call_args.args[1] == ["101"]
    else:
        blocked(c)


def test_pre_run_debit_is_rejected_before_any_platform_read(verified):
    verified.raw["cashier_verified"][0]["details"]["paid_at"] = 1499
    blocked(verified)
    script.buff.BuffBuyer.assert_not_called()


@pytest.mark.parametrize("key", [
    "id", "sell_order_id", "price", "price_with_pay_fee", "pay_channel_fee", "pay_method",
    "buyer_pay_time", "created_at", "buyer_steamid", "real_price", "pay_method_text",
    "pay_expire_timeout",
])
def test_missing_history_evidence_is_not_explicit_null(verified, key):
    del verified.orders[-1][key]
    blocked(verified)


@pytest.mark.parametrize("patch", [
    {"pay_method": 49}, {"pay_method": 51}, {"pay_method": 50.0}, {"pay_method": "50"},
    {"pay_method_text": "微信支付"}, {"buyer_pay_time": 1599}, {"buyer_pay_time": 1601},
    {"buyer_pay_time": True}, {"price": "2.14"}, {"price_with_pay_fee": "2.16"},
    {"pay_channel_fee": "0.01"}, {"pay_channel_fee": None}, {"pay_channel_fee": False},
    {"real_price": "2.16"}, {"sell_price": "2.14"}, {"list_page_price": "2.151"},
    {"sell_order_id": ""}, {"sell_order_id": "other"}, {"buff_sell_order_id": "other"},
    {"asset_info": {"sell_order_id": "other"}}, {"bill_order_id": "other"},
    {"buyer_steamid": "other"}, {"goods_id": 123}, {"quantity": 2}, {"game": "dota2"},
    {"state": "REFUNDED"}, {"state": "FAIL"}, {"state_text": "购买失败-已退款"},
    {"refunded": True}, {"paid": False}, {"state_text": "待买家付款"}, {"state_text": "PENDING_PAYMENT"},
    {"state": "PAYING", "pay_expire_timeout": 20}, {"need_pay": True},
    {"progress": 102}, {"progress": 105}, {"progress": 106}, {"risk": True},
    {"error_text": "captcha"}, {"buyer_cookie_invalid": True},
])
def test_proof_never_hides_contradictory_history(verified, patch):
    verified.orders[-1].update(patch)
    blocked(verified)


@pytest.mark.parametrize("issue", ["asset", "duplicate", "reserved", "unseen", "legacy"])
def test_cashier_does_not_weaken_legacy_ownership_or_uniqueness(verified, issue):
    c = verified
    if issue == "asset":
        c.orders[-1]["asset_info"]["assetid"] = "101"
    elif issue == "duplicate":
        c.orders.append(deepcopy(c.orders[-1]))
    elif issue == "reserved":
        c.orders.append(dict(c.orders[0], id="other", sell_order_id="listing10"))
    elif issue == "unseen":
        c.orders.pop()
    else:
        c.orders[0]["price_with_pay_fee"] = "2.15"
    blocked(c)


@pytest.mark.parametrize("drift", ["removed", "key", "id", "time"])
def test_proof_drift_cannot_publish_even_if_legacy_view_identical(verified, drift):
    c = verified
    proof = c.after["cashier_verified"][0]
    if drift == "removed":
        c.after["cashier_verified"].clear()
    elif drift == "key":
        proof["dedupe_key"] = "cashier:" + "ab" * 16
    elif drift == "id":
        proof["id"] = "dc" * 16
    else:
        proof["recorded_at"] += 1
    before = c.report.read_bytes()
    with pytest.raises(ValueError):
        script.publish(c.active, c.active, c.report)
    c.steam.assert_called_once()
    assert c.report.read_bytes() == before


def test_duplicate_json_detail_keys_are_not_last_wins(verified, monkeypatch):
    data = json.dumps(verified.raw).replace('"actual_method": 50', '"actual_method": 51, "actual_method": 50')
    monkeypatch.setattr(script.subprocess, "run", Mock(return_value=SimpleNamespace(stdout="on\n" + data)))
    blocked(verified)


@pytest.mark.parametrize("pages", [15, 16])
def test_page_limit_and_managed_order_on_last_page(verified, pages):
    c = verified
    buyer = script.buff.BuffBuyer.return_value
    def page(verb, url, *, params, headers):
        assert verb == "GET" and url == script.buff.API_HISTORY
        n = int(params["page_num"])
        rows = (c.orders if n == pages else
                [dict(c.orders[0], id=f"old-{n}-{i}", asset_info={}) for i in range(30)])
        return dict(code="OK", data=dict(items=rows, total_page=pages, page_num=n,
                    goods_infos={"34457": {"market_hash_name": "Challengers"}}))
    buyer._make_request.side_effect = page
    if pages == 15:
        assert script.collect(c.active, c.active) == c.snap
        assert buyer._make_request.call_count == 15
    else:
        blocked(c)
        buyer._make_request.assert_called_once()
