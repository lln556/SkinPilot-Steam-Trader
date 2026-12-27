"""Offline cuts only. No database, platform clients, credentials or real report."""
import copy
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from app.services import delivery_observation as obs
from scripts import observe_deliveries as script
from tests.test_delivery_observation import ACCOUNT, NOW, fixture, received_row

RUN = "a1" * 16
CONTRACT = dict(run_id=RUN, owner=hashlib.sha256(ACCOUNT.encode()).hexdigest(),
                budget_minor=500, legacy_count=2, legacy_max_id=8, legacy_cost_minor=430)
FACTS = {"101": dict(transferred_at=1010, settles_at=25000, classid="123")}


@pytest.fixture
def cut(tmp_path):
    directory = tmp_path / "observations"
    directory.mkdir()
    path = directory / "buy-contract.json"
    path.write_text(json.dumps(CONTRACT))
    path.chmod(0o444)
    old, orders = fixture()
    old["purchases"].append(received_row())
    snap = obs.report(old, ACCOUNT, obs.discover(old, orders, ACCOUNT, NOW), FACTS, NOW)
    report = directory / "delivery.json"
    report.write_text(json.dumps(snap))
    raw = copy.deepcopy(old)
    raw.update(runs=1, run=dict(id=1, run_id=RUN, account_id=ACCOUNT, started_at=1500,
                                budget_minor=500, spent_minor=215, count=1, completed=False))
    raw["purchases"].append(dict(old["purchases"][0], _db_id=10, buff_order_id="bill10",
        buff_sell_order_id="listing10", run_id=RUN, platform="BUFF", app_id=730, at=1600.1,
        fulfillment="pending_receipt", assetid=None, batch_id=None, bill_order_id=None))
    raw["events"].insert(0, dict(purchase_id=10, occurred_at=1600.1, kind="purchased",
        id="ab"*16, recorded_at=1600.2, source="application", precision="exact", dedupe_key="purchase:10",
        details=dict(name="Challengers", order_id="bill10", buff_sell_order_id="listing10",
                     cost_minor=215, run_id=RUN, buff_pay_method=49)))
    orders.append(dict(orders[0], id="bill10", sell_order_id="listing10", pay_method=49,
        price_with_pay_fee="2.15", state="TO_DELIVER", created_at=1598, buyer_pay_time=1600,
        pay_expire_timeout=-1, asset_info=dict(orders[0]["asset_info"], assetid="202")))
    return SimpleNamespace(path=path, old=old, raw=raw, orders=orders, snap=snap, report=report,
                           active=tmp_path)


def test_no_run_keeps_exact_original_shape_without_grant(cut):
    cut.path.unlink()
    for data in (cut.old, dict(cut.old, run=None)):
        assert obs.continuation_view(data, path=cut.path) == cut.old
    with pytest.raises(ValueError):
        obs.continuation_view(cut.raw, path=cut.path)


@pytest.mark.parametrize("change", [
    {"run_id": "g"*32}, {"run_id": "a"*31}, {"run_id": "a"*32}, {"owner": ACCOUNT},
    {"owner": "0"*64}, {"budget_minor": 501}, {"budget_minor": 500.0},
    {"legacy_count": True}, {"legacy_max_id": 9}, {"legacy_count": 3},
    {"legacy_cost_minor": 429}, {"legacy_cost_minor": 430.0}, {"extra": 1},
    {"legacy_count": -1}, {"budget_minor": 0},
])
def test_grant_is_exact_and_typed(cut, change):
    cut.path.unlink()
    cut.path.write_text(json.dumps({**CONTRACT, **change}))
    cut.path.chmod(0o444)
    with pytest.raises(ValueError):
        obs.continuation_view(cut.raw, path=cut.path)


@pytest.mark.parametrize("issue", ["link", "writable", "duplicate", "huge", "missing", "bad"])
def test_untrusted_contract_files(cut, issue):
    cut.path.rename(source := cut.path.with_suffix(".original"))
    if issue == "link":
        cut.path.symlink_to(source)
    else:
        value = source.read_text()
        value = {"huge": value + " "*4096, "duplicate": '{"legacy_count":2,' + value[1:],
                 "bad": "null", "missing": "{}"}.get(issue, value)
        cut.path.write_text(value)
        if issue != "writable":
            cut.path.chmod(0o444)
    with pytest.raises(ValueError):
        obs.continuation_view(cut.raw, path=cut.path)


@pytest.mark.parametrize("mode", ["empty", "pending", "received"])
def test_projection_is_nondestructive_and_new_rows_never_own_legacy_transfers(cut, mode):
    if mode == "empty":
        cut.raw["run"].update(count=0, spent_minor=0)
        cut.raw["purchases"].pop()
        cut.raw["events"].pop(0)
    elif mode == "received":
        cut.raw["purchases"][-1].update(fulfillment="received", assetid="999", pending_receipt=False)
    before = copy.deepcopy(cut.raw)
    view = obs.continuation_view(cut.raw, path=cut.path)
    assert cut.raw == before and view == cut.old
    assert obs.present(cut.snap, view, ACCOUNT, NOW)["items"] == cut.snap["items"]
    assert obs.discover(view, cut.orders, ACCOUNT, NOW) == {"101": (7, "123", 1000)}
    cut.orders[1]["asset_info"]["assetid"] = "101"
    assert not obs.discover(view, cut.orders, ACCOUNT, NOW)


@pytest.mark.parametrize("key,change", [
    ("raw", {"runs": 2}), ("raw", {"runs": True}), ("raw", {"runs": 0}), ("raw", {"run": None}),
    ("run", {"id": 2}), ("run", {"run_id": "1"*32}), ("run", {"account_id": "1"}),
    ("run", {"count": True}), ("run", {"spent_minor": 214}), ("run", {"budget_minor": 499}),
    ("run", {"count": 2}), ("run", {"started_at": 1700}), ("run", {"completed": 1}),
    ("old", {"account_id": "1"}), ("old", {"run_id": RUN}), ("old", {"price": 3}),
    ("old", {"_db_id": 8}), ("old", {"bill_order_id": "bill10"}),
    ("old", {"buff_sell_order_id": "listing10"}), ("old", {"buff_order_id": "bill10"}),
    ("p", {"_db_id": 8}), ("p", {"_db_id": 6}), ("p", {"run_id": None}),
    ("p", {"run_id": "2"*32}), ("p", {"account_id": "2"}), ("p", {"platform": "Steam"}),
    ("p", {"buff_order_id": "bill7"}), ("p", {"buff_sell_order_id": "listing8"}),
    ("p", {"app_id": 570}), ("p", {"price": 2.151}), ("p", {"batch_id": "group"}),
    ("p", {"bill_order_id": "other"}), ("p", {"quantity": 2}), ("p", {"assetid": "888"}),
    ("p", {"fulfillment": "identity_conflict"}), ("p", {"pending_receipt": False}),
    ("e", {"purchase_id": 7}), ("e", {"occurred_at": 1600}), ("e", {"kind": "received"}),
    ("e", {"id": ""}), ("e", {"recorded_at": 1599}), ("e", {"recorded_at": True}),
    ("e", {"source": "legacy"}), ("e", {"dedupe_key": "purchase:7"}), ("e", {"precision": "day"}),
    ("d", {"buff_pay_method": 6}), ("d", {"buff_pay_method": 49.0}), ("d", {"cost_minor": 215.0}),
    ("d", {"buff_sell_order_id": "listing9"}), ("d", {"run_id": "2"*32}), ("d", {"name": "other"}),
    ("d", {"order_id": "other"}), ("d", {"cost_minor": 216}), ("d", {"unexpected": 1}),
])
def test_bad_increment_is_not_hidden(cut, key, change):
    raw = cut.raw
    event = raw["events"][0]
    {"raw": raw, "run": raw["run"], "old": raw["purchases"][0], "p": raw["purchases"][-1],
     "e": event, "d": event["details"]}[key].update(change)
    with pytest.raises(ValueError):
        obs.continuation_view(raw, path=cut.path)


@pytest.mark.parametrize("issue", ["duplicate", "missing", "over", "asset", "no-channel"])
def test_no_incomplete_or_unbounded_evidence(cut, issue):
    events, row = cut.raw["events"], cut.raw["purchases"][-1]
    if issue == "duplicate":
        events.append(events[0])
    elif issue == "missing":
        events.pop(0)
    elif issue == "asset":
        row.update(pending_receipt=False, fulfillment="received", assetid="888")
    elif issue == "over":
        row["price"] = 5.01
        events[0]["details"]["cost_minor"] = cut.raw["run"]["spent_minor"] = 501
    else:
        events[0]["details"].pop("buff_pay_method")
    with pytest.raises(ValueError):
        obs.continuation_view(cut.raw, path=cut.path)


def test_console_reuses_sealed_v2_but_v1_requires_the_exact_whole_ledger(cut, monkeypatch):
    from app import accounts, database, operation_mode
    monkeypatch.setattr(operation_mode, "is_console", lambda: True)
    monkeypatch.setattr(accounts, "get_current_account", lambda: {"steam_id": ACCOUNT})
    monkeypatch.setattr(obs, "REPORT", cut.report)
    monkeypatch.setattr(obs.time, "time", lambda: NOW + 1)
    session = MagicMock()
    monkeypatch.setattr(database, "get_session", lambda: session)
    sql = session.__enter__.return_value.connection.return_value.exec_driver_sql
    result = sql.return_value.scalar_one
    result.return_value = json.dumps(cut.raw)
    assert obs.read_console_snapshot() == dict(items=cut.snap["items"], checked_at=NOW)
    sql.assert_called_once_with(obs.LEDGER_SQL)
    cut.raw["purchases"][1].update(listing=True, sale_price=2.62)
    result.return_value = json.dumps(cut.raw)
    assert obs.read_console_snapshot()
    cut.raw["purchases"][0]["name"] = "replaced"
    result.return_value = json.dumps(cut.raw)
    assert obs.read_console_snapshot() is None
    cut.report.write_text(json.dumps(dict(cut.snap, v=1, revision=obs._revision(cut.old, ACCOUNT))))
    result.return_value = json.dumps(dict(cut.old, run=None))
    assert obs.read_console_snapshot()
    cut.raw["purchases"][:2] = cut.old["purchases"]
    result.return_value = json.dumps(cut.raw)
    assert obs.read_console_snapshot() is None


@pytest.fixture
def collector(cut, monkeypatch):
    # Stub the entire transport boundary, including the local UDS and psql.
    monkeypatch.setattr(script.httpx, "HTTPTransport", Mock())
    local = MagicMock()
    monkeypatch.setattr(script.httpx, "Client", local)
    local.return_value.__enter__.return_value.get.return_value.raise_for_status.return_value.json.return_value = {
        "operation_mode": "console", "read_only": True, "pipeline_active": False,
        "trading_enabled": False, "tasks_active": 0}
    cut.after = copy.deepcopy(cut.raw)
    cuts = iter([cut.raw, cut.after])
    def psql(*args, **kwargs):
        assert kwargs["input"].count(obs.LEDGER_SQL) == 1
        assert "REPEATABLE READ READ ONLY" in kwargs["input"]
        return SimpleNamespace(stdout="on\n" + json.dumps(next(cuts)))
    monkeypatch.setattr(script.subprocess, "run", psql)
    for name in ("buff_checkout_guard.json.lock", "buff_buyer_offers.lock"):
        (cut.active / name).touch()
    config = {"accounts": {"current_id": "a", "accounts": [{"id": "a", "steam_id": ACCOUNT}]},
              "credentials": {"steam": {"cookies": "test", "steam_id": ACCOUNT},
                              "buff": {"cookies": "test", "user_agent": "test"}},
              "buff_checkout_guard": {"stage": "resolved", "unresolved": False},
              "buff_session_status": {"status": "valid", "observed_auth_flags": {}},
              "buff_request_policy": {"accounts": {}}, "buff_buyer_offers": {},
              "app_config": {"buff": {"game": "csgo"}}}
    monkeypatch.setattr(script, "configuration", lambda _: config)
    monkeypatch.setattr(script.guard, "_journal_is_valid", lambda _: True)
    monkeypatch.setattr(script.steam, "_session_token", lambda *_: "test")
    monkeypatch.setattr(script.steam, "_jwt_subject", lambda _: ACCOUNT)
    monkeypatch.setattr(script.time, "sleep", lambda _: None)
    monkeypatch.setattr(script.time, "time", lambda: NOW)
    monkeypatch.setattr(script, "BuffReads", MagicMock())
    monkeypatch.setattr(script.buff, "BuffRequestPolicy", Mock())
    buyer = Mock(steam_id=ACCOUNT)
    buyer.verify_session.return_value = True
    buyer._make_request.return_value = dict(code="OK", data={
        "items": cut.orders, "total_page": 1, "goods_infos": {"34457": {"market_hash_name": "Challengers"}}})
    monkeypatch.setattr(script.buff, "BuffBuyer", Mock(return_value=buyer))
    cut.steam = Mock(return_value=FACTS)
    monkeypatch.setattr(script.steam, "read_transfer_history", cut.steam)
    return cut


def test_script_reads_only_legacy_view_by_default(collector):
    assert script.read_ledger(collector.active) == collector.old


@pytest.mark.parametrize("state", ["TO_DELIVER", "DELIVERING", "RECEIVING", "SUCCESS"])
def test_verified_new_delivery_is_never_a_steam_target(collector, state):
    c = collector
    c.orders[-1]["state"] = state
    assert script.collect(c.active, c.active) == c.snap
    assert c.steam.call_args.args[1] == ["101"]


@pytest.mark.parametrize("change", [
    {"state": "PAYING", "pay_expire_timeout": 20}, {"state": "RISK"}, {"state": "FAIL"},
    {"state": "REFUNDED"}, {"state": "UNEXPECTED"}, {"buyer_pay_time": 0},
    {"buyer_pay_time": None}, {"buyer_pay_time": True}, {"buyer_pay_time": NOW + 1},
    {"created_at": 1700}, {"pay_method": 6}, {"sell_order_id": "different"},
    {"price_with_pay_fee": "2.16"}, {"quantity": 2}, {"buyer_steamid": "123"},
    {"goods_id": 34458}, {"id": "unknown"}, {"error_text": "captcha"}, {"risk": True},
])
def test_never_ignore_a_pending_or_conflicting_order(collector, change):
    c = collector
    c.orders[-1].update(change)
    with pytest.raises(ValueError):
        script.collect(c.active, c.active)
    c.steam.assert_not_called()


@pytest.mark.parametrize("issue", ["pending", "untracked", "duplicate", "missing", "legacy", "asset"])
def test_other_history_or_legacy_conflict_stops_before_steam(collector, issue):
    c = collector
    if issue == "missing":
        c.orders.pop()
    elif issue == "legacy":
        c.raw["purchases"][0].update(name="same total, different order")
    elif issue == "asset":
        c.orders[1]["asset_info"]["assetid"] = "101"
    else:
        extra = dict(c.orders[-1])
        if issue != "duplicate":
            extra.update(id="other", state="PAYING" if issue == "pending" else "TO_DELIVER")
        c.orders.append(extra)
    with pytest.raises(ValueError):
        script.collect(c.active, c.active)
    c.steam.assert_not_called()


@pytest.mark.parametrize("change", ["completed", "new", "event", "legacy sale"])
def test_collector_rechecks_entire_cut_even_when_view_digest_would_match(collector, change):
    c = collector
    if change == "completed":
        c.after["run"]["completed"] = True
    elif change == "new":
        c.after["purchases"][-1]["fulfillment"] = "pending_offer"
    elif change == "event":
        c.after["events"][0]["id"] = "ef"*16
    else:
        c.after["purchases"][1]["listing"] = True
    before = c.report.read_bytes()
    with pytest.raises(ValueError):
        script.publish(c.active, c.active, c.report)
    c.steam.assert_called_once()
    assert c.report.read_bytes() == before


@pytest.mark.parametrize("change", [
    {"state": "PAYING", "pay_expire_timeout": None},
    {"state": "PAYING", "pay_expire_timeout": 0},
    {"state": "TO_DELIVER", "pay_expire_timeout": 60},
    {"state": "TO_DELIVER", "need_pay": True},
])
def test_no_active_or_ambiguous_deadline(collector, change):
    c = collector
    c.orders[-1].update(change)
    with pytest.raises(ValueError):
        script.collect(c.active, c.active)
    c.steam.assert_not_called()


def test_post_payment_offer_wait_requires_explicit_expired_timer_for_managed_bill(collector):
    c = collector
    c.orders[-1].update(state="PAYING", pay_expire_timeout=-1)
    assert script.collect(c.active, c.active) == c.snap


@pytest.mark.parametrize("field", ["risk", "need_verify", "captcha"])
def test_security_signal_on_another_order_blocks_the_entire_pass(collector, field):
    c = collector
    c.orders.append(dict(c.orders[0], id="other", **{field: True}))
    with pytest.raises(ValueError):
        script.collect(c.active, c.active)
    c.steam.assert_not_called()


def test_a_stray_run_id_with_zero_runs_cannot_enable_history_exceptions(collector):
    c = collector
    c.raw.update(runs=0, run=None)
    c.after.update(runs=0, run=None)
    c.path.unlink()
    with pytest.raises(ValueError):
        script.collect(c.active, c.active)
    c.steam.assert_not_called()


@pytest.mark.parametrize("change", [
    {"batch_id": "batch"}, {"created_at": 100, "buyer_pay_time": 110},
    {"buyer_pay_time": 19000}, {"state_text": "等待付款"},
])
def test_must_be_one_payment_from_this_run(collector, change):
    c = collector
    c.orders[-1].update(change)
    with pytest.raises(ValueError):
        script.collect(c.active, c.active)
    c.steam.assert_not_called()


@pytest.mark.parametrize("change", [
    {"sell_order_id": "listing10"}, {"bill_order_id": "bill10"},
    {"error_text": "人机验证"}, {"state_text": "访问过于频繁"},
])
def test_other_order_cannot_claim_managed_ids_or_hide_a_challenge(collector, change):
    c = collector
    c.orders.append(dict(c.orders[0], id="other", asset_info={}, **change))
    with pytest.raises(ValueError):
        script.collect(c.active, c.active)
    c.steam.assert_not_called()


@pytest.mark.parametrize("collision", ["", "buff_order_id", "buff_sell_order_id"])
def test_full_size_legacy_cut_with_two_interleaved_new_events(cut, collision):
    c = cut
    for i in range(9, 57):
        c.old["purchases"].append(received_row(_db_id=i, buff_order_id=f"old-{i}",
            buff_sell_order_id=f"sale-{i}", assetid=str(1000 + i)))
    c.path.unlink()
    c.path.write_text(json.dumps(dict(CONTRACT, legacy_count=50, legacy_max_id=56,
                                      legacy_cost_minor=50*215)))
    c.path.chmod(0o444)
    row, event = c.raw["purchases"][-1], c.raw["events"][0]
    second = dict(row, _db_id=60, buff_order_id="n2", buff_sell_order_id="s2")
    if collision:
        second[collision] = row[collision]
    c.raw["purchases"] = [*c.old["purchases"], dict(row, _db_id=58), second]
    event.update(purchase_id=58, dedupe_key="purchase:58")
    c.raw["events"].append(dict(event, id="cd"*16, purchase_id=60, dedupe_key="purchase:60",
        details=dict(event["details"], order_id=second["buff_order_id"],
                     buff_sell_order_id=second["buff_sell_order_id"])))
    c.raw["run"].update(count=2, spent_minor=430)
    if collision:
        with pytest.raises(ValueError):
            obs.continuation_view(c.raw, path=c.path)
    else:
        assert obs.continuation_view(c.raw, path=c.path) == c.old
