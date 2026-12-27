import hashlib
import time
import json

import pytest
from sqlmodel import create_engine, Session, select

from app import database
from app.trading_models import TradeEvent
from app.services.continuation_ledger import check_continuation

OWNER="76561198000000000"
RUN="e"*32
CONTRACT=dict(owner=hashlib.sha256(OWNER.encode()).hexdigest(), run_id=RUN, budget_minor=21000,
              legacy_count=1, legacy_max_id=1, legacy_cost_minor=215)
CHARGE=dict(account_id=OWNER,run_id=RUN,name="Challengers",goods_id=12,price=1.11,market_price=2.14,
            at=time.time(),platform="BUFF",app_id=730,pending_receipt=True,fulfillment="pending_offer",
            buff_order_id="new",buff_sell_order_id="sell-new",buff_pay_method=49,
            actual_method=50,fee_minor=0,checkout_id="b"*32,paid_at=int(time.time()))

pytestmark = pytest.mark.usefixtures("reviewed_terms")


@pytest.fixture
def db(monkeypatch,tmp_path):
    e=create_engine(f"sqlite:///{tmp_path/'store.db'}")
    monkeypatch.setattr(database,"_engine",e)
    database.init_db()
    with Session(e) as s:
        s.add(database.Purchase(id=1,account_id=OWNER,name="Legacy",price=2.15,at=1,
                                buff_order_id="legacy",buff_sell_order_id="old"))
        s.add(database.BuyRun(id=1,run_id=RUN,account_id=OWNER,started_at=2,budget_minor=21000))
        s.commit()
    yield e
    e.dispose()


def test_charge_is_atomic_and_has_separate_request_and_payment_evidence(db):
    from app.services.continuation_store import record_payment, status
    record_payment(CHARGE, CONTRACT)
    with db.connect() as c:
        assert status(c,OWNER,CONTRACT)==dict(spent_minor=111,remaining_minor=20889,completed=False,count=1)
        with pytest.raises(ValueError):
            status(c,"other",CONTRACT)
    with Session(db) as s:
        assert len(s.exec(select(database.Purchase)).all())==2
        events={e.kind:json.loads(e.details) for e in s.exec(select(TradeEvent)).all()}
        assert events["purchased"]["buff_pay_method"]==49
        assert events["cashier_verified"]["actual_method"]==50
        assert events["cashier_verified"]["fee_minor"]==0
        assert events["cashier_verified"]["cost_minor"]==111
    with pytest.raises(ValueError):
        record_payment(dict(CHARGE,buff_order_id="duplicate"),CONTRACT)
    with db.connect() as c:
        assert status(c,OWNER,CONTRACT)["count"]==1


@pytest.mark.parametrize('bad',[
    {"run_id":"a"*32},{"account_id":"wrong"},{"buff_pay_method":50},{"actual_method":51},
    {"price":210.01},{"price":1.112},{"fee_minor":True},{"fee_minor":1},{"paid_at":0},
    {"buff_sell_order_id":"old"},{"buff_order_id":"legacy"},{"platform":"OTHER"},
])
def test_invalid_or_excess_never_commits(db,bad):
    from app.services.continuation_store import record_payment
    with pytest.raises(ValueError):
        record_payment({**CHARGE,**bad},CONTRACT)
    with Session(db) as s:
        assert s.get(database.BuyRun,1).spent_minor==0
        assert len(s.exec(select(database.Purchase)).all())==1
        assert not s.exec(select(TradeEvent)).all()


def test_completed_does_not_reopen(db):
    from app.services.continuation_store import record_payment
    with Session(db) as s:
        r=s.get(database.BuyRun,1)
        r.completed=True
        s.add(r); s.commit()
    with pytest.raises(ValueError):
        record_payment(CHARGE,CONTRACT)


def test_contract_cannot_use_a_fresh_saved_limit(db):
    from app.services.continuation_store import status
    with db.connect() as c:
        for change in (dict(budget_minor=50000),dict(legacy_count=0),dict(run_id="e"*30),dict(extra=True)):
            with pytest.raises(ValueError):
                status(c,OWNER,{**CONTRACT,**change})


def test_history_pins_observed_channel_only_for_new_charges(db):
    from app.services.continuation_store import record_payment, expected_orders
    record_payment(CHARGE, CONTRACT)
    assert expected_orders(OWNER,0)["new"]["actual_method"]==50
    assert "actual_method" not in expected_orders(OWNER,0)["legacy"]
    with Session(db) as s:
        ev=s.exec(select(TradeEvent).where(TradeEvent.kind=="cashier_verified")).one()
        s.delete(ev)
        s.commit()
    with pytest.raises(ValueError):
        expected_orders(OWNER,0)
