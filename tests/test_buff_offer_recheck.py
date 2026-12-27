"""Exercise the real receipt history page loop and the final offer read, offline."""

from unittest.mock import Mock

import pytest

from app.services import receipt_reconciliation as receipt
from buff import buyer_offer
from buff.buyer import BuffBuyer
from tests.test_buff_buyer_offer import STEAM_ID, client, order, send
from tests.test_receipt_ownership import env  # noqa: F401
from tests.test_receipt_reconciliation import sample


def history(monkeypatch, *pages):
    buyer = object.__new__(BuffBuyer)
    get = Mock(side_effect=pages)
    monkeypatch.setattr(buyer, "_make_request", get)
    result = buyer.get_purchase_history_orders("csgo", ["bill"])
    assert all(call.args[0] == "GET" for call in get.call_args_list)
    return result, get.call_count


def page(row, total=2):
    return {"code": "OK", "data": {
        "total_page": total, "items": [row],
        "goods_infos": {str(row["goods_id"]): {"market_hash_name": row["_market_hash_name"]}},
    }}


@pytest.mark.parametrize("second", ["bill", " bill "])
def test_first_page_refund_cannot_hide_later_success(monkeypatch, second):
    purchase, paid, asset = sample()
    refunded = dict(paid, state="FAIL", state_text="购买失败-已退款")
    rows, count = history(monkeypatch, page(refunded), page(dict(paid, id=second)))
    assert receipt.build_reconciliation_plan([purchase], rows, [asset], "buyer") == ([], [])
    assert count == 2


@pytest.mark.parametrize("second", [
    {"code": "UNKNOWN"}, {"code": "OK", "data": {"items": None}},
    {"code": "OK", "data": {"items": [], "total_page": "?"}},
    {"code": "OK", "data": {"items": [], "total_page": 1}},
])
def test_partial_history_does_not_prove_uniqueness(monkeypatch, second):
    _, paid, _ = sample()
    rows, count = history(monkeypatch, page(paid), second)
    assert not rows and count == 2


def test_valid_early_match_survives_second_page(monkeypatch):
    _, paid, _ = sample()
    rows, count = history(monkeypatch, page(paid), page(dict(paid, id="another")))
    assert rows == [paid] and count == 2


@pytest.mark.parametrize("change", [
    {"platform": "OTHER"}, {"appid": 570}, {"app_id": 570}, {"quantity": 2},
    {"bill_order_id": "other"}, {"asset_info": {"appid": 570}},
    {"goods_id": 123.5}, {"state_text": "已撤回"}, {"state_text": ""},
    {"has_sent_offer": None}, {"has_sent_offer": 0}, {"is_seller_asked_to_send_offer": 0},
    {"buyer_steamid": int(STEAM_ID)}, {"sell_order_id": True},
    {"pay_expire_timeout": False},
])
def test_ambiguous_last_read_never_claims_or_sends(monkeypatch, tmp_path, change):
    monkeypatch.setattr(buyer_offer, "_JOURNAL_PATH", tmp_path / "claims.json")
    buyer, calls = client(monkeypatch, orders=[order(**change)])
    assert not send(buyer)["submitted"]
    assert not calls and not buyer_offer._JOURNAL_PATH.exists()


@pytest.mark.parametrize("local", ["S1", None])
@pytest.mark.parametrize("latest", ["S2", None, "S1"])
def test_missed_offer_is_bound_to_original_sale_through_both_reads(monkeypatch, env, local, latest):
    rows, *_ = env
    rows[0]["buff_sell_order_id"] = local
    buyer, calls = client(monkeypatch)
    first = order(sell_order_id="S1")
    last = order() if latest is None else order(sell_order_id=latest)
    monkeypatch.setattr(buyer, "get_purchase_history_orders", Mock(side_effect=[[first], [last]]))
    monkeypatch.setattr(buyer, "steam_id", STEAM_ID, raising=False)
    monkeypatch.setattr(buyer, "verify_session", Mock(return_value=True))
    receipt.reconcile_receipts_once(buyer)
    assert buyer.get_purchase_history_orders.call_count == 2
    assert len(calls) == int(latest == "S1")
    assert bool(buyer_offer._JOURNAL_PATH.exists()) == (latest == "S1")


def test_boolean_order_alias_is_never_equal_to_a_bill_name():
    purchase, paid, asset = sample()
    purchase["buff_order_id"] = paid["id"] = "True"
    paid["asset_info"]["bill_order_id"] = True
    assert receipt.build_reconciliation_plan([purchase], [paid], [asset], "buyer") == ([], [])
