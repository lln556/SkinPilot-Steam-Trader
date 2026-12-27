"""Single-item preview evidence, reduced to the keys observed on the selected channel."""
import pytest

from buff.buyer import BuffBuyer, PAY_METHOD_ALIPAY


def preview(*choices):
    client = object.__new__(BuffBuyer)
    client.pay_method = PAY_METHOD_ALIPAY
    return client._preview_payment_error({"pay_methods": list(choices)})


BASE = {"value": 49, "btn_clickable": True, "pay_fee_rate": 0}
AUTHORIZED = {**BASE, "free_password": True}


@pytest.mark.parametrize("extra", [{}, {"free_pay": True}, {"free_password": None},
                                    {"free_password": 1}, {"free_password": "False"}])
def test_clickable_zero_fee_is_not_proof_and_other_channels_are_irrelevant(extra):
    reason = preview({**BASE, **extra}, {**AUTHORIZED, "value": 10})
    assert "未能确认" in reason and "未开启" not in reason


@pytest.mark.parametrize("denied", [False, "false"])
def test_explicit_disabled_is_distinct_from_missing(denied):
    assert "未开启" in preview({**BASE, "free_password": denied})


@pytest.mark.parametrize("other", [AUTHORIZED, {**BASE, "value": "49"}])
def test_conflicting_or_duplicate_channel_never_picks_first(other):
    assert "重复" in preview(AUTHORIZED, other)


@pytest.mark.parametrize("bad", [
    {"sub_pay": True}, {"ejzb_auth": True}, {"pay_fee_rate": 0.01},
    {"pay_fee_rate": "NaN"}, {"pay_fee_rate": None}, {"pay_fee_rate": False},
    {"pay_fee_rate": "0_0"}, {"pay_fee_rate": " 0"}, {"pay_fee_rate": "0e+999"},
    {"btn_clickable": "true"}, {"sub_pay": []}, {"ejzb_auth": {}},
])
def test_no_malformed_channel_can_pass(bad):
    assert preview({**AUTHORIZED, **bad})


def test_valid_selection_is_not_confused_with_others():
    assert preview({**BASE, "value": 10}, AUTHORIZED) == ""
    assert preview({**AUTHORIZED, "value": "49", "free_password": "true", "pay_fee_rate": "0.00"}) == ""


@pytest.mark.parametrize("extra,description", [
    ({"free_pay": True}, "免人工扣款"), ({}, "未能确认"), ({"free_password": False}, "未开启"),
    ({"free_password": True, "btn_clickable": False, "error": "private fixture"}, "不可用"),
])
def test_failure_reaches_operator_before_any_intent_and_clears_next_scan(
        extra, description, tmp_path, monkeypatch):
    from app import pipeline_steps as steps
    from app.state import State
    from app.services import buff_checkout_guard as gate
    from app.services.buff_client import BuffClient
    from test_buff_purchase_flow_safety import _checkout_args, _config, _item

    state, logs = State(), []
    state.begin_scan()
    monkeypatch.setattr(steps, "get_state", lambda: state)
    monkeypatch.setattr(gate, "_GUARD_PATH", tmp_path / "gate.json")
    buyer = object.__new__(BuffBuyer)
    buyer.pay_method = PAY_METHOD_ALIPAY
    buyer.preview_buy = lambda *_: {"code": "OK", "data": {"pay_methods": [{**BASE, **extra}]}}
    client = BuffClient("fixture")
    monkeypatch.setattr(client, "_run", lambda action: action(buyer))
    monkeypatch.setattr(client, "verify_session", lambda *a, **kw: True)
    monkeypatch.setattr(steps, "begin_checkout", lambda *a, **kw: pytest.fail("wrote intent"))
    kwargs, _, purchases = _checkout_args()
    assert steps.lock_and_confirm_payment(
        client, _item([{"id": "offer", "price": "10.00"}]), _config(),
        log_fn=lambda message, *_a: logs.append(message), **kwargs,
    ) is None
    assert not gate.get_unresolved_checkout() and not purchases
    notice = state.get_status()["scan_summary"]["payment_notice"]
    assert description in notice and notice in " ".join(logs)
    assert "private fixture" not in str(logs) + notice
    state.begin_scan()
    assert not state.get_status()["scan_summary"]["payment_notice"]
