"""Exercise business boundaries directly, without the preview app or a server."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock, patch

import pytest


OWNER = "76561198000000001"


def _blocked(fn, *args, **kwargs):
    from app.operation_mode import PreviewBlocked
    pytest.raises(PreviewBlocked, fn, *args, **kwargs)


def _queue():
    from app.services.task_queue import TaskInfo, get_task_queue

    queue = get_task_queue()
    os.environ["AETHERSWAP_OPERATION_MODE"] = "business"  # Startup mode must remain latched.
    action = Mock()
    with patch.object(queue._executor, "submit") as schedule:
        def submit(i):
            _blocked(queue.submit, action, name=f"trade-{i}", max_retries=3)

        with ThreadPoolExecutor(max_workers=4) as callers:
            list(callers.map(submit, range(16)))
        schedule.assert_not_called()
    assert queue.active_count() == 0 and queue.list_tasks() == []
    info = TaskInfo("old", "trade", max_retries=3)
    _blocked(queue._run_with_retries, info, action, (), {}, 0)
    assert info.attempts == 0
    action.assert_not_called()


def _database():
    from app import database as db

    db._TRANSACTIONS_JSON = Path("transactions.json")
    _blocked(db.get_engine)
    _blocked(db.init_db)
    _blocked(db.migrate_from_json)
    _blocked(db.db_append_purchase, {"name": "not allowed"})
    db._engine = Mock()  # A cached engine must not skip the check.
    _blocked(db.get_session)
    db._engine.connect.assert_not_called()


def _buy():
    from app import pipeline
    from app.services import buff_checkout_guard, buff_reconciliation

    buff_checkout_guard._GUARD_PATH = Path("checkout.json")
    with patch.object(buff_reconciliation, "create_buff_client_from_config") as buyer:
        _blocked(buff_reconciliation.reconcile_pending_once)
        _blocked(buff_reconciliation.reconcile_single_payment, "test")
        buyer.assert_not_called()
    with patch("threading.Thread.start") as start, patch.object(pipeline, "get_state") as state:
        _blocked(pipeline.start_pipeline, {})
        _blocked(pipeline.get_pipeline_start_blocker)
        _blocked(pipeline.exclusive_pipeline_maintenance("restore").__enter__)
        _blocked(pipeline._run_pipeline_guarded, {})
        _blocked(pipeline._run_pipeline, {})
        start.assert_not_called()
        state.assert_not_called()

    ctx = Mock()
    ctx.is_stop_requested.return_value = False
    ctx.buff_auth_block_reason.return_value = None
    item = {"name": "item", "goods_id": 1, "min_price": 1}
    with (
        patch.object(pipeline, "pick_stable_item", return_value=(item, set())),
        patch.object(pipeline, "lock_and_confirm_payment", side_effect=AssertionError("checkout attempted")),
    ):
        _blocked(pipeline._process_deals_for_target, ctx, [item], {}, 1, 0, 0,
                 Mock(), Mock(), Mock(), set(), set(), set())


def _market():
    from app import database, sell_pipeline as sell
    from app.services import trading_worker as market
    from app.services.repricing import resume_jobs

    with (
        patch("threading.Thread.start") as start,
        patch.object(database, "get_engine") as engine,
        patch.object(market, "wait_for_shutdown", return_value=True) as wait,
    ):
        _blocked(market.run_trading_cycle)
        _blocked(market.trading_worker)
        _blocked(sell.run_sell_phase_on_inventory_update, [{"assetid": "1"}])
        _blocked(sell._run_sell_phase, {}, Mock(), "inventory")
        engine.assert_not_called()
        start.assert_not_called()
        wait.assert_not_called()
    # A ready re-list can run even with automatic selling paused.
    _blocked(resume_jobs, {}, {"steam_id": OWNER, "cookies": "sessionid=test"},
             {"pipeline": {"sell_strategy": 4}})
    with patch.object(sell, "list_item") as submit:
        ctx = Mock()
        ctx.is_stop_requested.return_value = False
        listing = {"it": {"assetid": "1"}, "aid": "1", "price_cents": 120,
                   "list_price": 1.2, "reason": "test", "name": "item"}
        _blocked(sell._submit_listings, ctx, [listing], Mock(), "test", 0)
        submit.assert_not_called()
    with patch.object(sell, "sync_listing_confirmations") as confirm:
        _blocked(sell._auto_confirm_listings, Mock(), {}, "owner", "", ["1"])
        confirm.assert_not_called()


def _http():
    from app.steam_transport import post_market
    from utils import http_client as http

    url = "https://example.invalid/trade"
    _blocked(http.get, url)
    _blocked(http.post, url)
    with http.Client() as session:
        _blocked(session.request, "DELETE", url)
        _blocked(session.build_request, "POST", url, data={"assetid": "1"})
        outcome = {}
        _blocked(post_market, session, url, data={}, headers={}, timeout=1, outcome=outcome)
        assert not outcome.get("request_sent") and not session._clients


def _injected():
    from app.services.buff_client import BuffClient
    from app.services import buff_offer_support
    from app.steam_transport import post_market

    # Neither a supplied HTTP adapter nor a callback may escape the boundary.
    session = Mock()
    session.build_request.return_value.headers = {}
    outcome = {}
    _blocked(post_market, session, "https://example.invalid", data={}, headers={}, timeout=1, outcome=outcome)
    assert not outcome.get("request_sent") and not session.mock_calls
    buyer = Mock()
    reader, writer, action = Mock(return_value={}), Mock(), Mock()
    with patch.object(BuffClient, "_new_buyer", return_value=buyer):
        client = BuffClient("", credentials_provider=reader, credentials_update_callback=writer)
        _blocked(client._run, action)
        _blocked(client.get_credential_identity)
        _blocked(lambda: client.verified_steam_id)
    assert not any(call.called for call in (reader, writer, action))
    assert not buyer.mock_calls
    _blocked(buff_offer_support.remember_app_only_seller, "1", "bill", "不接受卖家发报价")
    _blocked(buff_offer_support.try_send_buyer_offer, client, {}, {}, "等待你发起报价")


def _steam():
    from steam import inventory, market, market_orders
    from steam.client import fetch_history, resolve_market_hash_name_from_listing_url

    # The caller can supply a session that doesn't use utils.http_client.
    session = Mock()
    _blocked(market.list_item, session, "test", 730, "2", "1", 100)
    _blocked(market.list_item_by_name, session, OWNER, "test", "item", 100)
    _blocked(inventory.fetch_inventory, session, OWNER)
    with patch("threading.Thread.start", side_effect=AssertionError("scheduled inventory scan")) as start:
        _blocked(inventory.fetch_cs2_inventory, session, OWNER)
        start.assert_not_called()
    _blocked(inventory._fetch_full_context, session, OWNER, 730, 2)
    _blocked(market_orders.get_sell_orders_cny, session, "item")
    _blocked(market_orders._fetch_action_orderbook_cny, session, "item", 730)
    _blocked(market_orders.get_item_nameid, session, "item")
    _blocked(market_orders.fetch_item_orders_histogram, session, "1")
    _blocked(resolve_market_hash_name_from_listing_url,
             "https://steamcommunity.com/market/listings/730/G123456789", session=session)
    assert not session.mock_calls
    _blocked(fetch_history, "item")


def _offers():
    from buff import BuffBuyer, BuffRequestPolicy, buyer_offer
    from utils.http_client import Client

    buyer_offer._JOURNAL_PATH = Path("offers.json")
    _blocked(buyer_offer.claim_buyer_offer, "new", OWNER)
    _blocked(buyer_offer.finish_buyer_offer, "old", "submitted")
    _blocked(buyer_offer._save_journal, {})
    with Client() as session, patch.object(session, "request") as request:
        buyer = BuffBuyer("csrf_token=test", session=session, request_policy=BuffRequestPolicy(persist=False))
        _blocked(buyer._make_request, "POST", "https://example.invalid/offer")
        request.assert_not_called()


def _pending_steam_actions():
    from app.receive_flow import accept_steam_trade_offer
    from app.steam_confirm import SteamConfirmer

    with patch("utils.proxy_manager.get_proxy_manager") as manager:
        _blocked(accept_steam_trade_offer, "42", {"sessionid": "test"})
        manager.assert_not_called()
    _blocked(lambda: SteamConfirmer("dGVzdA==", "device", OWNER, {}).accept_all(
        [{"id": "1", "nonce": "2"}]))


def _gift():
    from app import gift_engine as gift

    with patch.object(gift, "get_base_auth_status") as login, patch.object(gift.http, "post") as post:
        _blocked(next, gift.run_gift_flow("", "76561198000000002", "12", "subid"))
        _blocked(gift._grpc_request, "test", "AddItemsToCart/v1", "")
        _blocked(gift._do_checkout, "sessionid=test", "CN", 42)
        login.assert_not_called()
        post.assert_not_called()


def _invalid():
    with pytest.raises(RuntimeError, match="AETHERSWAP_OPERATION_MODE"):
        from app.database import init_db
        init_db()
    with pytest.raises(RuntimeError, match="AETHERSWAP_OPERATION_MODE"):
        from utils.http_client import get
        get("https://example.invalid/trade")


def _deny_io(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "sqlite3.connect", "subprocess.Popen",
                 "os.mkdir", "os.remove", "os.rename"}:
        pytest.fail(f"unexpected {event}")
    if event == "open" and args[2] & (os.O_CREAT | os.O_RDWR | os.O_WRONLY | os.O_TRUNC):
        pytest.fail("unexpected filesystem write")


_PROBES = {fn.__name__: fn for fn in (
    _queue, _database, _buy, _market, _http, _injected, _steam, _offers, _pending_steam_actions, _gift, _invalid,
)}


@pytest.fixture(scope="module")
def pending(tmp_path_factory):
    # Seed synthetic work in the parent, before any preview process starts.
    from sqlmodel import SQLModel, Session, create_engine
    from app.database import Purchase
    from app.trading_models import RepriceJob

    root = tmp_path_factory.mktemp("pending")
    engine = create_engine(f"sqlite:///{root / 'ledger.db'}")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Purchase(id=1, account_id=OWNER, assetid="1", name="item", price=1))
        session.add(RepriceJob(listing_id="old", purchase_id=1, account_id=OWNER,
                               old_assetid="1", assetid="1", old_steam_listing_id="2", status="ready",
                               old_buyer_minor=150, target_buyer_minor=140, target_seller_minor=120,
                               floor_seller_minor=100))
        session.commit()
    engine.dispose()
    (root / "checkout.json").write_text(json.dumps(dict(
        version=1, unresolved=True, intent_id="test", kind="single", stage="order_created_pending",
        goods_id=1, quantity=1, price=1, order_id="old", sell_order_id="sell", created_at=1, updated_at=1,
        run_id="run", account_id=OWNER, platform="BUFF", app_id=730,
    )))
    (root / "offers.json").write_text(json.dumps({"old": {"steam_id": OWNER, "state": "sending_or_unknown"}}))
    (root / "transactions.json").write_text('{"purchases":[{"name":"item"}]}')
    return root


@pytest.mark.parametrize("mode,probe",
                         [(mode, probe) for mode in ("preview", "readonly") for probe in _PROBES
                          if mode == "preview" or probe != "_invalid"])
def test_restricted_modes_deny_direct_business_calls(pending, mode, probe):
    def snapshot():
        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in pending.iterdir()}

    before = snapshot()
    result = subprocess.run(
        [sys.executable, "-IB", str(Path(__file__).resolve()), probe], cwd=pending,
        env={"AETHERSWAP_OPERATION_MODE": "invalid" if probe == "_invalid" else mode,
             **({"AETHERSWAP_DATABASE_URL": f"sqlite:///{pending / 'ledger.db'}"} if mode == "preview" else {}),
             "HOME": str(pending), "TMPDIR": str(pending)},
        capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert snapshot() == before


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.addaudithook(_deny_io)
    with patch("httpx.Client.send", side_effect=AssertionError("unexpected API request")) as send:
        _PROBES[sys.argv[1]]()
        send.assert_not_called()
