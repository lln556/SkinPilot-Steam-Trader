"""History is evidence of delivery, not a substitute for a charge or an asset ID."""
import copy
import hashlib
import json

import pytest

from app.services import receipt_reconciliation as receipts
from app.services import steam_receipt_evidence as steam
from tests.test_steam_receipt_evidence import (
    ACCOUNT, API_KEY_URL, COMMUNITY_HISTORY_URL, TRADE_HISTORY_URL, FakeResponse,
    FakeSession, asset, community_html, history_response, trade,
)

NOW = 20000


def fixture():
    row = dict(_db_id=7, buff_order_id="bill7", buff_sell_order_id="listing7", at=999,
               goods_id=34457, name="Challengers", account_id=ACCOUNT, price=2.15,
               pending_receipt=True)
    event = dict(purchase_id=7, occurred_at=999, kind="purchased",
                 details=dict(order_id="bill7", name="Challengers", cost_minor=215))
    order = dict(id="bill7", buyer_steamid=ACCOUNT, game="csgo", appid=730, goods_id=34457,
                 _market_hash_name="Challengers", asset_info=dict(
                     goods_id=34457, appid=730, contextid="2", classid="123", assetid="101"),
                 price="2.15", pay_channel_fee="0", price_with_pay_fee=None,
                 sell_order_id=None, pay_method=50, state="SUCCESS", created_at=990, buyer_pay_time=1000)
    return {"purchases": [row], "events": [event], "runs": 0}, [order]


def history(trades, calls):
    def handler(url, kw):
        if url == COMMUNITY_HISTORY_URL:
            return FakeResponse(text=community_html())
        assert url == TRADE_HISTORY_URL
        return FakeResponse(payload=history_response(trades))
    return steam.read_transfer_history({"steam_id": ACCOUNT, "cookies": "test"}, ["101"],
                                       session_factory=lambda *a, **kw: FakeSession(handler, calls),
                                       now=NOW)


def received(end=25000, **changes):
    return dict(trade(300, time_init=1010, time_settlement=end,
                      received=[asset("101", classid="123")]), **changes)


@pytest.mark.parametrize("end", [25000, 15000])
def test_history_only_preserves_settlement_without_reading_key_or_authorizing_receipt(end):
    calls = []
    facts = history([received(end)], calls)
    assert [x[0] for x in calls] == [COMMUNITY_HISTORY_URL, TRADE_HISTORY_URL]
    assert API_KEY_URL not in str(calls)
    assert facts == {"101": {"classid": "123", "transferred_at": 1010, "settles_at": end}}
    db, orders = fixture()
    assert not receipts.owned_orders(db["purchases"], orders, ACCOUNT)
    assert receipts.build_reconciliation_plan(db["purchases"], orders, [], ACCOUNT) == ([], [])


@pytest.mark.parametrize("rows", [
    [received(assets_given=[asset("102")])], [received(rollback=True)], [received(status=2)],
    [received(), received(tradeid="301")], [received(0)], [received(time_init=99999)],
    [received(assets_received=[asset("101", amount=2)])],
])
def test_history_rejects_ambiguous_or_incomplete_transfers(rows):
    with pytest.raises(steam._Failure):
        history(rows, [])


def sample():
    from app.services import delivery_observation as obs
    db, orders = fixture()
    targets = obs.discover(db, orders, ACCOUNT, NOW)
    facts = history([received()], [])
    return obs, db, orders, targets, facts


def test_snapshot_is_minimal_pinned_and_not_a_purchase_or_receipt():
    obs, db, orders, targets, facts = sample()
    assert list(targets) == ["101"]
    before = copy.deepcopy((db, orders, facts))
    report = obs.report(db, ACCOUNT, targets, facts, NOW)
    assert (db, orders, facts) == before
    assert set(report) == {"v", "revision", "checked_at", "items"}
    assert report["items"] == [{"id": 7, "transferred_at": 1010, "settles_at": 25000}]
    for private in (ACCOUNT, "listing7", "bill7", "Challengers", "classid", "assetid", "pay_method"):
        assert private not in json.dumps(report)
    assert not receipts.owned_orders(db["purchases"], orders, ACCOUNT)
    view = obs.present(report, db, ACCOUNT, NOW+2)
    assert view == {"checked_at": NOW, "items": report["items"]}
    assert obs.present(report, db, "other", NOW) is None
    assert obs.present(report, db, ACCOUNT, NOW-1) is None
    assert obs.present(report, db, ACCOUNT, NOW+86401) is None
    assert obs.present(report, dict(db, runs=1), ACCOUNT, NOW) is None
    db["purchases"][0]["buff_order_id"] = "replacement"
    assert obs.present(report, db, ACCOUNT, NOW) is None


@pytest.mark.parametrize("key,change", [
    ("p", {"account_id": "wrong"}), ("p", {"run_id": "run"}), ("p", {"price": 2.16}),
    ("p", {"archived_at": 1}), ("p", {"pending_receipt": False}), ("p", {"batch_id": "b"}),
    ("p", {"buff_sell_order_id": ""}), ("p", {"assetid": "111"}), ("p", {"buff_pay_method": 49}),
    ("o", {"buyer_steamid": "wrong"}), ("o", {"game": "dota2"}), ("o", {"appid": 570}),
    ("o", {"_market_hash_name": "other"}), ("o", {"goods_id": 123}),
    ("o", {"price_with_pay_fee": "2.16"}), ("o", {"pay_channel_fee": "0.01"}),
    ("o", {"sell_order_id": "wrong"}), ("o", {"error_text": "failure"}),
    ("o", {"buyer_pay_time": 0}), ("o", {"buyer_pay_time": 30000}),
    ("o", {"state": "FAIL"}), ("o", {"state": "PAYING"}), ("o", {"state": "REFUNDED"}),
    ("e", {"cost_minor": 214}), ("e", {"order_id": "wrong"}), ("e", {"buff_pay_method": 49}),
    ("a", {"goods_id": 2}), ("a", {"amount": 2}), ("a", {"appid": 570}),
    ("a", {"assetid": "0"}), ("a", {"classid": None}), ("a", {"contextid": 16}),
])
def test_unmatched_suppressed(key, change):
    obs, db, orders, _, _ = sample()
    {"p": db["purchases"][0], "o": orders[0], "a": orders[0]["asset_info"],
     "e": db["events"][0]["details"]}[key].update(change)
    assert not obs.discover(db, orders, ACCOUNT, NOW)


@pytest.mark.parametrize("key", ["purchases", "events", "orders", "asset"])
def test_collisions_even_outside_target_set(key):
    obs, db, orders, _, _ = sample()
    if key == "asset":
        orders.append(dict(orders[0], id="other"))
    else:
        rows = orders if key == "orders" else db[key]
        rows.append(dict(rows[0]))
    assert not obs.discover(db, orders, ACCOUNT, NOW)


@pytest.mark.parametrize("change", [{"classid": "other"}, {"transferred_at": 999},
                                     {"transferred_at": True}, {"settles_at": 1009}])
def test_no_ambiguous_join(change):
    obs, db, _, targets, facts = sample()
    facts["101"].update(change)
    assert not obs.report(db, ACCOUNT, targets, facts, NOW)["items"]


@pytest.mark.parametrize("mutate", [
    lambda r: r.update(raw="sensitive"), lambda r: r["items"][0].update(extra="unsafe"),
    lambda r: r["items"][0].update(id=True), lambda r: r["items"][0].update(id=999),
    lambda r: r["items"].append(dict(r["items"][0])), lambda r: r.update(v=True),
    lambda r: r["items"][0].update(settles_at=True), lambda r: r.update(checked_at="now"),
])
def test_bad_report_not_served(mutate):
    obs, db, _, targets, facts = sample()
    report = obs.report(db, ACCOUNT, targets, facts, NOW)
    mutate(report)
    assert obs.present(report, db, ACCOUNT, NOW) is None


def received_row(**changes):
    row = dict(_db_id=8, buff_order_id="bill8", buff_sell_order_id="listing8", at=980,
               goods_id=34457, name="Challengers", account_id=ACCOUNT, price=2.15, assetid="888",
               pending_receipt=False, archived_at=None, listing=False, sale_price=None, sold_at=None)
    return {**row, **changes}


def test_twenty_pending_observations_survive_an_unrelated_listing_and_sale():
    from app.services import delivery_observation as obs

    db, orders = fixture()
    facts = history([received()], [])
    for i in range(9, 28):
        db["purchases"].append(dict(db["purchases"][0], _db_id=i, buff_order_id=f"bill{i}",
                                    buff_sell_order_id=f"listing{i}"))
        db["events"].append(dict(db["events"][0], purchase_id=i,
                                 details=dict(db["events"][0]["details"], order_id=f"bill{i}")))
        old = str(100+i)
        orders.append(dict(orders[0], id=f"bill{i}", asset_info=dict(orders[0]["asset_info"], assetid=old)))
        facts[old] = facts["101"]
    db["purchases"].insert(1, received_row())
    targets = obs.discover(db, orders, ACCOUNT, NOW)
    before = copy.deepcopy(db)
    snap = obs.report(db, ACCOUNT, targets, facts, NOW)
    assert len(snap["items"]) == 20 and db == before
    view = obs.present(snap, db, ACCOUNT, NOW)
    assert view and all(item["id"] != 8 for item in view["items"])
    original = copy.deepcopy(snap)
    for change in (dict(listing=True), dict(sale_price=2.51), dict(sold_at=NOW+1, listing=False)):
        db["purchases"][1].update(change)
        current = copy.deepcopy(db)
        assert obs.present(snap, db, ACCOUNT, NOW+2) == view
        assert db == current and snap == original
    assert snap["v"] == 2
    assert obs.present(snap, db, ACCOUNT, NOW+obs.MAX_AGE+1) is None


def test_lifecycle_exemption_requires_an_explicit_owner():
    obs, db, _, targets, facts = sample()
    owner = "0"
    db["purchases"][0]["account_id"] = owner
    db["purchases"].append(received_row(account_id=owner))
    snap = obs.report(db, owner, targets, facts, NOW)
    db["purchases"][1]["listing"] = True
    assert obs.present(snap, db, owner, NOW) is None


@pytest.mark.parametrize("has_owned", [True, False])
def test_v1_uses_only_the_original_exact_ledger_and_versions_are_not_interchangeable(has_owned):
    obs, db, _, targets, facts = sample()
    if has_owned:
        db["purchases"].append(received_row())
    payload = json.dumps([ACCOUNT, db], sort_keys=True, allow_nan=False, separators=(",", ":"))
    legacy = dict(v=1, revision=hashlib.sha256(payload.encode()).hexdigest(), checked_at=NOW,
                  items=[dict(id=7, transferred_at=1010, settles_at=25000)])
    current = obs.report(db, ACCOUNT, targets, facts, NOW)
    assert obs.present(legacy, db, ACCOUNT, NOW)
    assert obs.present(dict(legacy, v=2), db, ACCOUNT, NOW) is None
    assert obs.present(dict(current, v=1), db, ACCOUNT, NOW) is None
    assert obs.present(dict(current, v=3), db, ACCOUNT, NOW) is None
    db["purchases"][-1]["listing"] = True
    assert obs.present(legacy, db, ACCOUNT, NOW) is None
    assert obs.present(dict(legacy, v=2), db, ACCOUNT, NOW) is None


@pytest.mark.parametrize("change", [
    {"account_id": "other"}, {"account_id": ""}, {"assetid": None}, {"assetid": ""},
    {"assetid": "0"}, {"assetid": " 888"}, {"assetid": "unknown"}, {"assetid": True},
    {"pending_receipt": None}, {"pending_receipt": 0}, {"pending_receipt": True},
    {"archived_at": 0}, {"archived_at": 1200}, {"_db_id": 0}, {"goods_id": 0},
    {"name": ""}, {"buff_order_id": ""}, {"buff_sell_order_id": None}, {"price": 0},
    {"batch_id": "batch"}, {"bill_order_id": "different"}, {"name": " Challengers"},
    {"at": None}, {"at": True}, {"at": 0}, {"platform": "other"}, {"fulfillment": "pending_offer"},
])
def test_ineligible_rows_keep_their_lifecycle_fields_pinned(change):
    obs, db, _, targets, facts = sample()
    db["purchases"].append(received_row(**change))
    snap = obs.report(db, ACCOUNT, targets, facts, NOW)
    db["purchases"][-1].update(listing=True, sale_price=2.51, sold_at=NOW)
    assert obs.present(snap, db, ACCOUNT, NOW) is None


@pytest.mark.parametrize("field", ["assetid", "buff_order_id", "bill_order_id", "buff_sell_order_id", "_db_id"])
def test_even_archived_foreign_collisions_prevent_lifecycle_exemption(field):
    obs, db, _, targets, facts = sample()
    owned = received_row()
    conflict = received_row(_db_id=9, buff_order_id="bill9", buff_sell_order_id="listing9",
                            assetid="999", account_id="other", archived_at=1100)
    conflict[field] = owned["buff_order_id" if field == "bill_order_id" else field]
    db["purchases"].extend([owned, conflict])
    snap = obs.report(db, ACCOUNT, targets, facts, NOW)
    owned["listing"] = True
    assert obs.present(snap, db, ACCOUNT, NOW) is None


@pytest.mark.parametrize("change", [
    {"_db_id": 9}, {"account_id": "other"}, {"buff_order_id": "bill7"},
    {"buff_sell_order_id": "listing7"}, {"buff_order_id": "new"}, {"assetid": "999"},
    {"goods_id": 17}, {"name": "other"}, {"price": 2.16}, {"at": 981}, {"run_id": "r"},
    {"pending_receipt": None}, {"archived_at": 1200}, {"extra": "not a lifecycle field"},
])
def test_non_pending_identity_and_every_other_field_are_still_bound(change):
    obs, db, _, targets, facts = sample()
    db["purchases"].append(received_row())
    snap = obs.report(db, ACCOUNT, targets, facts, NOW)
    db["purchases"][1].update(listing=True, **change)
    assert obs.present(snap, db, ACCOUNT, NOW) is None


@pytest.mark.parametrize("mutate", [
    lambda db: db["purchases"][0].update(listing=True),
    lambda db: db["purchases"][0].update(sale_price=2.51),
    lambda db: db["purchases"][0].update(sold_at=NOW),
    lambda db: db["purchases"][0].update(assetid="888"),
    lambda db: db["purchases"].append(received_row()),
    lambda db: db["purchases"].pop(),
    lambda db: db.update(purchases=None),  # json_agg on an empty ledger
    lambda db: db["events"][0]["details"].update(cost_minor=214),
    lambda db: db["events"].clear(),
    lambda db: db.update(runs=1),
])
def test_display_tolerance_does_not_mask_pending_or_ledger_changes(mutate):
    obs, db, _, targets, facts = sample()
    db["purchases"].append(received_row())
    snap = obs.report(db, ACCOUNT, targets, facts, NOW)
    db["purchases"][1].update(listing=True)
    mutate(db)
    assert obs.present(snap, db, ACCOUNT, NOW) is None
