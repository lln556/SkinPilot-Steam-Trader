import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app import database, gift_engine as engine
from app.routes import gift

OWNER = "76561198000000001"
FRIEND = "76561198000000002"


@pytest.fixture
def sender(tmp_path, monkeypatch):
    monkeypatch.delenv("AETHERSWAP_DATABASE_URL", raising=False)
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "gifts.db")
    monkeypatch.setattr(database, "_engine", None)
    database.init_db()
    monkeypatch.setattr(gift, "get_current_account", lambda: {"steam_id": OWNER})
    monkeypatch.setattr(gift, "get_steam_credentials", lambda: {
        "steam_id": OWNER, "cookies": f"steamLoginSecure={OWNER}%7C%7Ctest; sessionid=s"
    })
    yield
    database.get_engine().dispose()


def intent(**overrides):
    body = dict(intent_id=str(uuid4()), account_id=OWNER, friend_steamid=FRIEND, item_id="55", item_type="subid")
    return gift.GiftBody(**{**body, **overrides})


@pytest.mark.parametrize("failure", ["inittransaction", "finalizetransaction"])
def test_timeout_never_restarts_a_wallet_write(monkeypatch, failure):
    calls = []
    def post(url, **kw):
        op = url.rstrip("/").split("/")[-1]
        calls.append(op)
        if op == failure:
            raise TimeoutError("private-token")
        return SimpleNamespace(status_code=200, json=lambda: {"success": 1, "transid": "123"})

    monkeypatch.setattr(engine.http, "post", post)
    monkeypatch.setattr("utils.proxy_manager.get_proxy_manager", lambda: SimpleNamespace(
        get_proxies_for_request=lambda **kw: None))
    with pytest.raises(RuntimeError, match="待核"):
        engine._do_checkout("sessionid=test", "CN", 42)
    assert calls == (["inittransaction"] if failure == "inittransaction" else
                     ["inittransaction", "finalizetransaction"])


def test_unknown_transaction_survives_tabs_and_restart(sender, monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    submits = []
    def send(**kwargs):
        submits.append(kwargs["item_id"])
        kwargs["on_initialized"]("987654")
        entered.set()
        release.wait(3)
        raise TimeoutError("token")
        yield
    monkeypatch.setattr(engine, "run_gift_flow", send)
    body = intent()
    first = gift.api_gift_send(body)
    try:
        assert entered.wait(1)
        assert gift.api_gift_send(body)["task_id"] == first["task_id"]
        assert gift.api_gift_send(intent())["task_id"] == first["task_id"]
        assert not gift.api_gift_send(intent(intent_id=body.intent_id, item_id="88"))["ok"]
    finally:
        release.set()
    task = wait_for_terminal(first["task_id"])
    assert task["status"] == "unknown"
    assert "token" not in str(task)
    database.get_engine().dispose()
    database.init_db()
    assert gift.api_gift_current()["task"]["transaction_id"] == "987654"
    assert gift.api_gift_send(intent())["task_id"] == first["task_id"]
    assert submits == ["55"]


def wait_for_terminal(task_id):
    for _ in range(200):
        task = gift.api_gift_task(task_id)["task"]
        if task["status"] not in {"running", "pending"}:
            return task
        time.sleep(0.01)
    pytest.fail("gift task did not finish")


def test_success_does_not_replay_after_close_or_stale_tab(sender, monkeypatch):
    writes = []
    def send(**kw):
        writes.append(kw["friend_steamid"])
        kw["on_initialized"]("123")
        yield {"step": 5, "msg": "sent", "ok": True, "done": True}
    monkeypatch.setattr(engine, "run_gift_flow", send)
    body = intent()
    first = gift.api_gift_send(body)
    assert wait_for_terminal(first["task_id"])["status"] == "done"
    assert gift.api_gift_send(body)["task_id"] == first["task_id"]
    assert not gift.api_gift_send(intent())["ok"]
    assert writes == [FRIEND]
    monkeypatch.setattr(gift, "get_current_account", lambda: {"steam_id": FRIEND})
    assert not gift.api_gift_task(first["task_id"])["ok"]
    assert not gift.api_gift_send(intent())["ok"]


def test_existing_cart_is_not_deleted_or_purchased(monkeypatch):
    monkeypatch.setattr(engine, "get_base_auth_status", lambda *_a, **_k: ("jwt", "CN", None))
    monkeypatch.setattr(engine, "_get_cart_items", lambda _: [{"line_item_id": "9", "packageid": 77}])
    monkeypatch.setattr(engine, "_grpc_request", lambda *_: pytest.fail("must not modify existing cart"))
    result = list(engine.run_gift_flow("sessionid=s", FRIEND, "55", "subid"))[-1]
    assert result["done"] and not result["ok"]


@pytest.mark.parametrize("status", ["running", "unknown"])
def test_reset_and_restore_cannot_erase_an_unresolved_gift(sender, monkeypatch, status):
    from app.routes import config
    from app import pipeline
    from contextlib import nullcontext
    monkeypatch.setattr(pipeline, "exclusive_pipeline_maintenance", lambda _: nullcontext())
    monkeypatch.setattr(pipeline, "mark_shutdown_pending", lambda: pytest.fail("must not begin reset"))
    monkeypatch.setattr(config, "load_app_config", lambda: pytest.fail("must not start restoring"))
    with database.get_session() as session:
        session.add(database.GiftIntent(intent_id=str(uuid4()), account_id=OWNER, predecessor=OWNER+":",
                                       friend_steamid=FRIEND, item_id="55", item_type="subid", status=status,
                                       updated_at=time.time()-240))
        session.commit()
    for reply in [config.api_data_init(), config.api_import_full(config.ImportFullBody(transactions={}))]:
        assert not reply["ok"] and "赠礼" in reply["error"]
    assert gift.api_gift_current()["task"]["status"] == "unknown"


@pytest.mark.parametrize("transid", [None, 0, "-1", "not-an-id"])
def test_checkout_without_valid_transaction_id_never_finalizes(monkeypatch, transid):
    calls = []
    def post(url, **kw):
        calls.append(url.rstrip("/").split("/")[-1])
        assert kw["follow_redirects"] is False
        return SimpleNamespace(status_code=200, json=lambda: {"success": 1, "transid": transid})
    monkeypatch.setattr(engine.http, "post", post)
    monkeypatch.setattr("utils.proxy_manager.get_proxy_manager", lambda: SimpleNamespace(
        get_proxies_for_request=lambda **kw: None))
    with pytest.raises(RuntimeError, match="待核"):
        engine._do_checkout("sessionid=test", "CN", 42)
    assert calls == ["inittransaction"]


@pytest.mark.parametrize("which", ["line", "recipient", "item", "valid"])
def test_final_cart_identity_must_match_before_checkout(monkeypatch, which):
    initial = {"line_item_id": "123", "packageid": 55}
    final = dict(initial, gift_info={"accountid_giftee": engine._steamid64_to_accountid(FRIEND)})
    if which == "line":
        final["line_item_id"] = "124"
    elif which == "recipient":
        final["gift_info"] = {"accountid_giftee": 9}
    elif which == "item":
        final["packageid"] = 65
    replies = iter([[], [initial], [final]])
    monkeypatch.setattr(engine, "get_base_auth_status", lambda *_a, **_k: ("jwt", "CN", None))
    monkeypatch.setattr(engine, "_get_cart_items", lambda _: next(replies))
    monkeypatch.setattr(engine, "_grpc_request", lambda *_: True)
    writes = []
    monkeypatch.setattr(engine, "_do_checkout", lambda *a, **kw: writes.append(kw["giftee_account_id"]))
    result = list(engine.run_gift_flow("sessionid=s", FRIEND, "55", "subid"))[-1]
    assert result["done"] and result["ok"] is (which == "valid")
    assert writes == ([engine._steamid64_to_accountid(FRIEND)] if which == "valid" else [])
