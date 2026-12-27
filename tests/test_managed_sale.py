"""Isolated managed-sale boundary: real strategy, ledger and simulated Steam."""
import base64
import copy
import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlmodel import SQLModel, create_engine, select

from app import accounts, config_loader, database as db, sell_pipeline as sale, strategy_engine
from app.config_schema import DEFAULTS
from app.state import State
from app.trading_models import MarketListing, RepriceJob, TradeEvent, TradeSettlement, TradingPolicy
from steam import inventory, market_orders
from steam.request_policy import MarketCooldown
from utils.money import list_price_display_to_cents


OWNER = "7" * 17
NAME = "Challengers | Test Case"


def result(owned=0, eligible=0, submitted=0, *, blocked=False):
    return dict(ok=not blocked, owned=owned, eligible=eligible, submitted=submitted, blocked=blocked)


def purchase(aid="41", **overrides):
    return db.Purchase(**{**dict(name=NAME, goods_id=1, assetid=aid, account_id=OWNER,
                                pending_receipt=False, price=1.0, at=100, buff_order_id="B" + aid), **overrides})


def insert(*rows):
    with db.get_session() as s:
        s.add_all(rows)
        s.commit()


def change(**fields):
    with db.get_session() as s:
        p = s.get(db.Purchase, 1)
        for k, v in fields.items():
            setattr(p, k, v)
        s.commit()


@pytest.fixture
def env(monkeypatch, tmp_path):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected network, confirmation, cache or configuration write")

    monkeypatch.setattr("httpx.Client.send", forbidden)
    for name in ("sync_listing_confirmations", "_auto_confirm_listings", "refresh_account_region_currency",
                 "scan_cs2_inventory", "_capture_sell_decision", "get_sell_orders_cny"):
        monkeypatch.setattr(sale, name, forbidden)
    monkeypatch.setattr(strategy_engine, "STRATEGY_STORE_PATH", tmp_path / "strategies.json")
    monkeypatch.setattr(strategy_engine, "USER_MODULE_STORE_PATH", tmp_path / "modules.json")
    url = f"sqlite:///{tmp_path / 'isolated.db'}"
    engine = create_engine(url)
    monkeypatch.setattr(db, "_engine", engine)
    SQLModel.metadata.create_all(engine)
    insert(purchase())
    cfg = copy.deepcopy(DEFAULTS)
    cfg["strategies"]["active_sell_strategy_id"] = "system.sell.immediate"
    cfg["steam_confirm"]["enabled"] = True
    account = dict(id="selected", steam_id=OWNER, currency_code="CNY")
    body = base64.urlsafe_b64encode(json.dumps(dict(sub=OWNER, exp=time.time() + 3600)).encode()).decode()
    cookies = f"sessionid=local; steamLoginSecure={OWNER}%7C%7Cx.{body}.test"
    cred = dict(steam_id=OWNER, session_id="local", cookies=cookies)
    monkeypatch.setattr(sale, "get_current_account", lambda: dict(account))
    monkeypatch.setattr(accounts, "get_current_id", lambda: "selected")
    monkeypatch.setattr(sale, "get_steam_credentials", lambda: dict(cred))
    monkeypatch.setattr(sale, "load_app_config_validated", lambda: copy.deepcopy(cfg))
    monkeypatch.setattr(sale, "_listing_cooldown", MarketCooldown())
    state = State()
    monkeypatch.setattr(sale, "get_state", lambda: state)
    monkeypatch.setattr(sale, "jittered_sleep", lambda *_: None)
    page = SimpleNamespace(status_code=200, text=f'g_steamID = "{OWNER}";')
    monkeypatch.setattr("utils.http_client.Client.get", lambda *a, **kw: page)
    wallet = Mock(return_value={"currency_code": "CNY"})
    monkeypatch.setattr("app.gift_engine.get_wallet_balance", wallet)
    asset = dict(appid=730, contextid="2", assetid="41", classid="10", instanceid="0", amount="1")
    desc = dict(appid=730, classid="10", instanceid="0", market_hash_name=NAME, tradable=1, marketable=1)
    contexts = {2: ([asset], [desc]), 16: ([], [])}
    fetch = Mock(side_effect=lambda sess, owner, app, context, **kw: copy.deepcopy(contexts[context]))
    monkeypatch.setattr(inventory, "_fetch_full_context", fetch)
    snapshot = Mock(return_value=(True, {}, ""))
    monkeypatch.setattr("app.steam_listings.fetch_listing_snapshot", snapshot)
    quote = Mock(return_value=({"sell_orders": [(3.0, 100)]}, None))
    monkeypatch.setattr(market_orders, "_fetch_action_orderbook_cny", quote)
    post = Mock(return_value=dict(request_sent=True, status_code=200, text='{"success":true}'))
    monkeypatch.setattr(sale, "list_item", post)
    yield SimpleNamespace(**locals())
    db._engine.dispose()


def test_original_strategy_live_refresh_and_single_durable_sale(env):
    def send(*args):
        with db.get_session() as s:
            assert s.get(db.Purchase, 1).listing
            assert s.exec(select(MarketListing)).one().status == "submitted"
            assert s.exec(select(db.Sale)).all() == []
        return dict(request_sent=True, status_code=200, text='{"success":true,"needs_mobile_confirmation":true}')

    env.post.side_effect = send
    assert sale.run_managed_sale() == result(1, 1, 1)
    assert env.fetch.call_count >= 2
    # System strategy 1 undercuts the single 3.00 wall by exactly one cent.
    assert env.post.call_args.args[1:] == ("local", 730, "2", "41", list_price_display_to_cents(2.99))
    with db.get_session() as s:
        assert s.exec(select(db.Sale)).one().assetid == "41"
        assert s.exec(select(MarketListing)).one().legacy_sale_id is not None
        assert not s.exec(select(RepriceJob)).all()
    env.snapshot.return_value = True, {"41": dict(name=NAME, status="pending_confirmation", listing_id="3")}, ""
    assert sale.run_managed_sale() == result()
    env.post.assert_called_once()


@pytest.mark.parametrize("mutation", [
    dict(pending_receipt=True), dict(archived_at=1), dict(sold_at=1), dict(sale_price=0),
    dict(account_id=""), dict(account_id="other"), dict(name="different"), dict(assetid="42"),
    dict(app_id=570), dict(fulfillment="pending_offer"), dict(listing=True), dict(listing_status="active"),
])
def test_never_claims_unowned_or_finished_asset(env, mutation):
    change(**mutation)
    assert sale.run_managed_sale()["owned"] == 0
    env.post.assert_not_called()


@pytest.mark.parametrize("case", ["duplicate_purchase", "duplicate_asset", "settled", "remote", "job",
                                   "listing", "other_app", "quantity", "description"])
def test_reject_collisions_and_local_or_remote_reservations(env, case):
    if case == "duplicate_purchase":
        insert(purchase(account_id="other", archived_at=5))
    elif case == "duplicate_asset":
        env.contexts[2][0].append(dict(env.asset))
    elif case == "settled":
        insert(TradeSettlement(purchase_id=1, assetid="41"))
    elif case == "remote":
        env.snapshot.return_value = True, {"41": dict(name=NAME, listing_id="22", status="active")}, ""
    elif case == "job":
        insert(RepriceJob(purchase_id=1, account_id=OWNER, assetid="41", old_assetid="42", listing_id="L",
                          old_steam_listing_id="33", old_buyer_minor=200, target_buyer_minor=190,
                          target_seller_minor=160, floor_seller_minor=125, status="ready"))
    elif case == "listing":
        insert(MarketListing(purchase_id=1, account_id=OWNER, assetid="41", status="unknown"))
    elif case == "other_app":
        env.asset["appid"] = 570
    elif case == "quantity":
        env.asset["amount"] = "2"
    else:
        env.desc["market_hash_name"] = ""
    assert sale.run_managed_sale()["owned"] == 0
    env.post.assert_not_called()


@pytest.mark.parametrize("case", ["protected", "not_tradable", "context16", "pause", "floor", "cap"])
def test_normal_wait_is_not_an_error(env, case):
    if case == "protected":
        env.desc["owner_descriptions"] = [{"value": "trade-protected [date]4102444800[/date]"}]
    elif case == "not_tradable":
        env.desc["tradable"] = 0
    elif case == "context16":
        env.asset["contextid"] = "16"
        env.contexts[2], env.contexts[16] = env.contexts[16], env.contexts[2]
    elif case == "pause":
        env.cfg["pipeline"]["sell_strategy"] = 1
        env.cfg["strategies"]["active_sell_strategy_id"] = "system.sell.pause"
    elif case == "floor":
        change(price=3.5)
    else:
        env.cfg["pipeline"]["max_listings_per_item"] = 1
        env.snapshot.return_value = True, {"42": dict(name=NAME, listing_id="22", status="pending_confirmation")}, ""
    assert sale.run_managed_sale() == result(1)
    env.post.assert_not_called()


@pytest.mark.parametrize("case", ["snapshot", "bad_snapshot", "inventory", "cookie", "session", "profile",
                                   "configuration", "identity", "malformed", "wallet", "cooldown", "quote", "stop"])
def test_fail_closed_before_post(env, case):
    if case == "snapshot":
        env.snapshot.return_value = False, {}, "failed"
    elif case == "bad_snapshot":
        env.snapshot.return_value = True, {"42": {"status": "active"}}, ""
    elif case == "inventory":
        env.contexts[2] = None
    elif case == "cookie":
        env.cred["cookies"] = env.cookies.replace(OWNER, "8" * 17)
    elif case == "session":
        env.cred["cookies"] += "; sessionid=another"
    elif case == "profile":
        env.page.text = 'g_steamID = "123";'
    elif case == "identity":
        env.account["steam_id"] = "other"
    elif case == "configuration":
        env.cfg["pipeline"]["app_id"] = 570
    elif case == "malformed":
        env.cfg["strategies"]["active_sell_strategy_id"] = "unavailable"
        env.cfg["pipeline"]["sell_strategy"] = 1
    elif case == "wallet":
        env.wallet.return_value = {"currency_code": "USD"}
    elif case == "cooldown":
        insert(TradingPolicy(mutation_retry_at=time.time() + 60))
    elif case == "quote":
        env.quote.return_value = None, "unavailable"
    elif case == "stop":
        env.state.request_stop()
    outcome = sale.run_managed_sale()
    assert outcome == result(outcome["owned"], outcome["eligible"], blocked=True)
    env.post.assert_not_called()


@pytest.mark.parametrize("response", [
    None, TimeoutError("private"), dict(request_sent=True, status_code=200, text='{"success":1}'),
    dict(request_sent=True, status_code=200, text='{"message":"already have a listing"}'),
    dict(request_sent=True, status_code=200, text='{"message":"previous action completes"}'),
    dict(request_sent=True, status_code=429, text="private"), dict(request_sent=True, status_code=502, text='{"success":true}'),
])
def test_no_replay_after_unknown_across_restarts(env, monkeypatch, response):
    env.post.side_effect = [response]
    assert sale.run_managed_sale() == result(1, 1, blocked=True)
    db._engine.dispose()
    db._engine = create_engine(env.url)
    monkeypatch.setattr(sale, "_listing_cooldown", MarketCooldown())
    monkeypatch.setattr(sale, "get_state", State)
    change(listing=False, listing_status=None)
    assert sale.run_managed_sale() == result(blocked=True)
    env.post.assert_called_once()
    with db.get_session() as s:
        assert s.exec(select(db.Sale)).all() == []
        assert s.exec(select(MarketListing)).one().status in {"submitted", "unknown"}


@pytest.mark.parametrize("case", ["owner", "cost", "revision", "inventory", "snapshot", "listing"])
def test_recheck_after_pricing(env, monkeypatch, case):
    def quote(*args, **kwargs):
        if case == "owner":
            env.account["steam_id"] = "other"
        elif case == "cost":
            change(price=10.0)
        elif case == "revision":
            monkeypatch.setattr(config_loader, "config_revision", lambda: "changed")
        elif case == "inventory":
            env.desc["market_hash_name"] = "other"
        elif case == "snapshot":
            env.snapshot.return_value = False, {}, "network"
        else:
            insert(MarketListing(purchase_id=1, account_id=OWNER, assetid="41"))
        return {"sell_orders": [(3.0, 100)]}, None

    env.quote.side_effect = quote
    assert sale.run_managed_sale() == result(1, 1, blocked=True)
    env.post.assert_not_called()


@pytest.mark.parametrize("status,target", [
    (301, "/profiles/" + OWNER + "/tradehistory/"),
    (302, "https://steamcommunity.com/id/slug_1-2/tradehistory"),
])
def test_one_strict_owner_redirect(env, monkeypatch, status, target):
    first = SimpleNamespace(status_code=status, headers={"location": target})
    get = Mock(side_effect=[first, env.page])
    monkeypatch.setattr("utils.http_client.Client.get", get)
    assert sale.run_managed_sale() == result(1, 1, 1)
    assert get.call_count == 2
    assert all(c.kwargs["follow_redirects"] is False for c in get.call_args_list)
    assert get.call_args.args[0] == (target if target.startswith("https:") else "https://steamcommunity.com" + target)


@pytest.mark.parametrize("target", [
    "/profiles/123/tradehistory/", "https://steamcommunity.com.evil.test/id/a/tradehistory/",
    "https://steamcommunity.com@evil.test/id/a/tradehistory/", "http://steamcommunity.com/id/a/tradehistory",
    "//evil.test/id/a/tradehistory/", "/id/a/tradehistory/?token=private", "/id/a/tradehistory/#fragment",
    "/id/a%2Fb/tradehistory", "/login", "/id/../tradehistory/", "/id/" + "a" * 101 + "/tradehistory/",
])
def test_refuses_foreign_ambiguous_or_unrelated_redirects(env, monkeypatch, target):
    get = Mock(return_value=SimpleNamespace(status_code=302, headers={"location": target}))
    monkeypatch.setattr("utils.http_client.Client.get", get)
    assert sale.run_managed_sale() == result(blocked=True)
    get.assert_called_once()
    env.fetch.assert_not_called()


@pytest.mark.parametrize("status", [200, 302, 307])
def test_never_follows_second_redirect_or_accepts_other_profile(env, monkeypatch, status):
    first = SimpleNamespace(status_code=302, headers={"location": "/id/example/tradehistory/"})
    second = SimpleNamespace(status_code=status, headers=first.headers, text='g_steamID = "123";')
    get = Mock(side_effect=[first, second])
    monkeypatch.setattr("utils.http_client.Client.get", get)
    assert sale.run_managed_sale() == result(blocked=True)
    assert get.call_count == 2
    env.fetch.assert_not_called()


def test_sanitized_category_and_source_only(env, caplog):
    import re

    env.snapshot.side_effect = TimeoutError("private " + env.cookies)
    assert sale.run_managed_sale() == result(blocked=True)
    messages = [r for r in caplog.records if r.name == sale.__name__]
    assert len(messages) == 1 and not messages[0].exc_info
    assert re.fullmatch(r"managed_sale: TimeoutError sell_pipeline\.py:[0-9]+", messages[0].getMessage())
    assert "private" not in caplog.text and OWNER not in caplog.text


def test_partial_success_stops_on_unknown_and_holds_next_round(env):
    for aid in ("42", "43"):
        insert(purchase(aid))
        env.contexts[2][0].append(dict(env.asset, assetid=aid))
    env.post.side_effect = [env.post.return_value, TimeoutError("private")]
    assert sale.run_managed_sale() == result(3, 3, 1, blocked=True)
    assert sale.run_managed_sale() == result(1, blocked=True)
    assert env.post.call_count == 2
    with db.get_session() as s:
        assert len(s.exec(select(db.Sale)).all()) == 1
        assert len(s.exec(select(MarketListing)).all()) == 2


def test_reservation_failure_never_posts(env, monkeypatch):
    monkeypatch.setattr("app.trading_ledger.add_event", Mock(side_effect=RuntimeError("private")))
    assert sale.run_managed_sale() == result(1, 1, blocked=True)
    env.post.assert_not_called()
    with db.get_session() as s:
        assert not s.get(db.Purchase, 1).listing
        assert not s.exec(select(MarketListing)).all()


def test_sale_bookkeeping_failure_retains_claim_and_count(env, monkeypatch):
    monkeypatch.setattr(sale, "append_sale", Mock(side_effect=RuntimeError("private")))
    assert sale.run_managed_sale() == result(1, 1, 1, blocked=True)
    assert sale.run_managed_sale() == result(blocked=True)
    env.post.assert_called_once()


@pytest.mark.parametrize("case", ["memory", "no_unique_key"])
def test_no_durable_claim_means_screen_only(env, monkeypatch, case):
    if case == "memory":
        db._engine.dispose()
        db._engine = create_engine("sqlite:///:memory:")
        SQLModel.metadata.create_all(db._engine)
        insert(purchase())
    else:
        monkeypatch.setattr("sqlalchemy.engine.reflection.Inspector.get_unique_constraints", lambda *a, **kw: [])
    assert sale.run_managed_sale() == result(1, 1, blocked=True)
    env.post.assert_not_called()
    with db.get_session() as s:
        assert not s.get(db.Purchase, 1).listing
        assert not s.exec(select(TradeEvent)).all()


@pytest.mark.parametrize("status", ["sold", "active", "pending_confirmation", "unknown"])
def test_local_sale_or_unexplained_listing_absence(env, status):
    insert(MarketListing(purchase_id=1, account_id=OWNER, assetid="41", status=status))
    assert sale.run_managed_sale() == result(blocked=status != "sold")
    env.post.assert_not_called()


@pytest.mark.parametrize("remapped", [False, True])
def test_journal_alone_blocks_duplicate_after_local_flags_lost(env, remapped):
    env.post.side_effect = TimeoutError("private")
    assert sale.run_managed_sale() == result(1, 1, blocked=True)
    with db.get_session() as s:
        s.delete(s.exec(select(MarketListing)).one())
        s.commit()
    if remapped:
        env.asset["assetid"] = "42"
    change(listing=False, listing_status=None, assetid=env.asset["assetid"])
    db._engine.dispose()
    db._engine = create_engine(env.url)
    assert sale.run_managed_sale() == result(blocked=True)
    env.post.assert_called_once()


def test_quote_exception_is_never_stringified(env, caplog):
    class QuoteError(Exception):
        def __str__(self):
            pytest.fail("raw exception was formatted")
    env.quote.side_effect = QuoteError()
    assert sale.run_managed_sale() == result(1, blocked=True)
    assert "managed_sale: QuoteError sell_pipeline.py:" in caplog.text
    env.post.assert_not_called()


def test_guard_changed_after_inventory_blocks_before_submit(env):
    verify = Mock(side_effect=lambda: env.fetch.call_count < 4)
    result_now = sale.run_managed_sale(verify=verify)
    assert result_now["blocked"] and result_now["submitted"] == 0
    assert env.fetch.call_count == 4
    env.post.assert_not_called()
    with db.get_session() as s:
        assert not s.exec(select(MarketListing)).all()
