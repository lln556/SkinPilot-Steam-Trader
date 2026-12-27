"""Only upstream evidence can resolve checkout. Browsers cannot attest a charge."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routes import status
from app.services import buff_checkout_guard as guard, buff_reconciliation as recovery


@pytest.mark.parametrize("method, path", [
    ("POST", "/api/confirm_payment"), ("GET", "/api/pending_payment"),
])
def test_manual_payment_routes_cannot_release_a_checkout(tmp_path, monkeypatch, method, path):
    monkeypatch.setattr(guard, "_GUARD_PATH", tmp_path / "guard.json")
    intent = guard.begin_checkout("single", 42, price=5)
    app = FastAPI()
    app.include_router(status.router)
    response = TestClient(app).request(method, path, json={"confirmed": True, "generation": 1})
    assert response.status_code == 404
    assert guard.get_unresolved_checkout()["intent_id"] == intent["intent_id"]


@pytest.mark.parametrize("changes", [
    {"kind": "batch"}, {"quantity": 2}, {"order_id": ""}, {"account_id": ""},
    {"run_id": ""}, {"app_id": 570}, {"platform": "OTHER"},
    {"sell_order_id": ""}, {"price": None}, {"goods_id": None}, {"account_id": "A"},
    {"stage": "write_result_unknown"}, {"stage": "shipping_reminder_unknown"},
    {"stage": "batch_partial"}, {"stage": "intent"},
])
def test_unverified_or_unknown_writes_are_never_replayed(tmp_path, monkeypatch, changes):
    from app import pipeline, state
    monkeypatch.setattr(guard, "_GUARD_PATH", tmp_path / "guard.json")
    monkeypatch.setattr(pipeline, "is_pipeline_running", lambda: False)
    monkeypatch.setattr(pipeline, "is_shutdown_pending", lambda: False)
    monkeypatch.setattr(state, "get_status", lambda: {})
    checkout = dict(kind="single", quantity=1, order_id="test", run_id="r",
                    account_id="76561198000000001", sell_order_id="sell", goods_id=42, price=5,
                    app_id=730, platform="BUFF", stage="order_created_pending", intent_id="intent")
    assert recovery.can_auto_check(checkout)
    checkout.update(changes)
    monkeypatch.setattr(recovery, "get_unresolved_checkout", lambda: checkout)
    monkeypatch.setattr(recovery, "reconcile_single_payment", lambda *_: pytest.fail("must remain frozen"))
    recovery.reconcile_pending_once()
