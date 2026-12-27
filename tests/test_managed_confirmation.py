"""Real local journal, listing reader and SteamConfirmer, simulated network only."""
import base64
import copy
import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlmodel import SQLModel, create_engine, select

from app import accounts, config_loader, database as db, steam_confirm, steam_listings
from app import trading_ledger as ledger
from app.trading_models import MarketListing, RepriceJob, TradeEvent, TradeSettlement, TradingPolicy
from tests.test_managed_sale import env as managed_sale_env
from utils import http_client
from utils.money import list_price_display_to_cents

OWNER, AID, LID = "7" * 17, "41", "12345"
NAME = "Challengers | Test Case"
BUYER, SELLER = 299, list_price_display_to_cents(2.99)
PENDING = "pending_confirmation"
BLOCKED = dict(confirmed=0, blocked=True)
ACCEPTED = dict(confirmed=1, blocked=False)
IDLE = dict(confirmed=0, blocked=False)


def run(env):
    from app.services.managed_confirmation import confirm_managed_listings
    return confirm_managed_listings(verify=env.verify)


def insert(row):
    with db.get_session() as s:
        s.add(row)
        s.commit()


def update(model, **kwargs):
    with db.get_session() as s:
        row = s.exec(select(model)).one()
        for key, value in kwargs.items():
            setattr(row, key, value)
        s.commit()


def setup_listing(aid=AID, lid=LID):
    insert(db.Purchase(name=NAME, price=1, goods_id=7, at=100, pending_receipt=False,
                       assetid=aid, account_id=OWNER))
    with db.get_session() as s:
        remote = {l.assetid: {} for l in s.exec(select(MarketListing))}
        p = ledger.managed_sale_candidates(s, OWNER, remote)[0][aid]
    ledger.begin_listing_attempt(p["_db_id"], aid, BUYER, SELLER, "CNY",
                                 max_final_cost_ratio=0.8, managed_purchase=p, remote=remote)
    db.db_append_sale(dict(name=NAME, price=2.99, at=time.time(), assetid=aid))
    ledger.record_snapshot({aid: dict(listing_id=lid, status=PENDING, name=NAME,
                                      buyer_minor=BUYER, seller_minor=SELLER, currency="CNY")},
                           OWNER, purchase_ids={p["_db_id"]})


def claims():
    with db.get_session() as s:
        return s.exec(select(TradeEvent).where(TradeEvent.source == "managed_confirmation")).all()


@pytest.fixture
def env(monkeypatch, tmp_path):
    def forbidden(*a, **kw):
        pytest.fail("network or unrelated action")

    monkeypatch.setattr("httpx.Client.send", forbidden)
    monkeypatch.setattr(steam_confirm, "auto_confirm_once", forbidden)
    monkeypatch.setattr(steam_listings, "get_proxy_manager", forbidden)
    url = f"sqlite:///{tmp_path / 'ledger.db'}"
    engine = create_engine(url)
    monkeypatch.setattr(db, "_engine", engine)
    tables = [m.__table__ for m in (db.Purchase, db.Sale, TradeSettlement, MarketListing,
                                     RepriceJob, TradeEvent, TradingPolicy)]
    SQLModel.metadata.create_all(engine, tables=tables)
    setup_listing()
    account = dict(id="selected", steam_id=OWNER, currency_code="CNY")
    body = base64.urlsafe_b64encode(json.dumps(dict(sub=OWNER, exp=time.time()+3600)).encode()).decode()
    cred = dict(steam_id=OWNER, cookies=f"sessionid=test; steamLoginSecure={OWNER}%7C%7Cx.{body}.test",
                session_id="test")
    cfg = dict(steam_confirm=dict(enabled=True, identity_secret="a2V5", device_id=""),
               pipeline=dict(max_final_cost_ratio=0.8, app_id=730))
    monkeypatch.setattr(config_loader, "get_steam_credentials", lambda: dict(cred))
    monkeypatch.setattr(config_loader, "load_app_config", lambda: copy.deepcopy(cfg))
    monkeypatch.setattr(config_loader, "load_app_config_validated", lambda: copy.deepcopy(cfg))
    monkeypatch.setattr(accounts, "get_current_account", lambda: dict(account))
    monkeypatch.setattr(accounts, "get_current_id", lambda: "selected")
    row = dict(listing=dict(listingid=LID, price=SELLER, fee=BUYER-SELLER, currencyid=2023,
                            asset=dict(id=AID, classid="11", appid=730, contextid="2")),
               description=dict(market_hash_name=NAME))
    target = dict(id="91", nonce="81", type=3, creator_id=LID)
    personal = dict(id="92", nonce="82", type=3, creator_id="997")
    trade = dict(id="93", nonce="83", type=2, creator_id=LID)
    data = SimpleNamespace(cfg=cfg, account=account, cred=cred, row=row, pending=[row], active=[],
                           verify=Mock(return_value=True), url=url, target=target,
                           confs=[personal, trade, target], reads=[], writes=[], hooks={},
                           statuses={}, success=True, total=None)

    def response(stage, payload):
        if stage in data.hooks:
            data.hooks[stage]()
        return SimpleNamespace(status_code=data.statuses.get(stage, 200),
                               json=lambda: copy.deepcopy(payload))

    def get(session, url, **kw):
        assert kw.get("follow_redirects", session.follow_redirects) is False and session.verify is True
        data.read_session = session
        if url == steam_listings.MARKET_ACTIONS_URL:
            category = json.loads(kw["params"]["qp"])[2]["category"]
            rows = data.active if category == "active" else data.pending
            count = len(rows) if data.total is None else data.total
            data.reads.append(category)
            return response(category, dict(data=dict(eResult=1, cTotal=count, rgItems=rows)))
        assert url.endswith("/mobileconf/getlist")
        data.reads.append("mobile")
        return response("mobile", dict(success=True, conf=data.confs))

    def post(session, url, **kw):
        assert url.endswith("/mobileconf/multiajaxop")
        assert kw.get("follow_redirects", session.follow_redirects) is False and session.verify is True
        assert len(claims()) == 1
        data.writes.append(kw["files"])
        return response("submit", dict(success=data.success))

    monkeypatch.setattr(http_client.Client, "get", get)
    monkeypatch.setattr(http_client.Client, "post", post)
    yield data
    db._engine.dispose()


def test_confirm_one_managed_only_without_marking_active(env):
    assert run(env) == ACCEPTED
    assert env.writes == [[("cid[]", (None, "91")), ("ck[]", (None, "81"))]]
    assert env.verify.call_count >= 2
    with db.get_session() as s:
        assert s.get(db.Purchase, 1).listing_status == PENDING
        assert s.exec(select(MarketListing)).one().status == PENDING
        assert not s.exec(select(RepriceJob)).all()
    assert run(env)["confirmed"] == 0
    assert len(env.writes) == 1
    update(MarketListing, status="active")
    update(db.Purchase, listing_status="active")
    assert run(env) == IDLE


@pytest.mark.parametrize("case", ["disabled", "coerced", "missing", "secret", "masked",
                                   "owner", "cookie", "account", "currency", "game", "verify", "mode"])
def test_must_be_explicitly_authorized_before_reads_or_claim(env, case, monkeypatch):
    config = env.cfg["steam_confirm"]
    if case == "disabled":
        config["enabled"] = False
    elif case == "coerced":
        config["enabled"] = "true"
    elif case == "missing":
        del config["enabled"]
    elif case == "secret":
        config["identity_secret"] = " "
    elif case == "masked":
        config["identity_secret"] = config_loader.REDACTED_SECRET
    elif case == "owner":
        env.account["steam_id"] = "8" * 17
    elif case == "account":
        env.account["id"] = "different"
    elif case == "currency":
        env.account["currency_code"] = "USD"
    elif case == "game":
        env.cfg["pipeline"]["app_id"] = 570
    elif case == "cookie":
        env.cred["cookies"] = env.cred["cookies"].replace(OWNER, "8" * 17)
    elif case == "verify":
        env.verify.return_value = False
    else:
        monkeypatch.setattr("app.operation_mode._MODE", "console")
        assert run(env) == BLOCKED
        assert not env.reads and not env.writes
        return
    assert run(env) == BLOCKED
    assert not env.reads and not env.writes and not claims()


@pytest.mark.parametrize("model,fields", [
    (db.Purchase, dict(archived_at=1)), (db.Purchase, dict(sale_price=0)), (db.Purchase, dict(sold_at=1)),
    (db.Purchase, dict(account_id="")), (db.Purchase, dict(assetid="55")), (db.Purchase, dict(name="Other")),
    (db.Purchase, dict(listing=False)), (db.Purchase, dict(pending_receipt=True)),
    (db.Purchase, dict(fulfillment="pending_receipt")), (db.Purchase, dict(app_id=570)),
    (db.Purchase, dict(price=8)), (db.Sale, dict(price=2.98)), (db.Sale, dict(name="Other")),
    (db.Sale, dict(assetid="22")), (MarketListing, dict(legacy_sale_id=None)),
    (MarketListing, dict(account_id="other")), (MarketListing, dict(status="unknown")),
    (MarketListing, dict(ended_at=1)), (MarketListing, dict(steam_listing_id="25")),
    (MarketListing, dict(seller_minor=SELLER+1)), (MarketListing, dict(buyer_minor=BUYER+1)),
    (MarketListing, dict(currency="USD")), (MarketListing, dict(last_reason="uncertain")),
])
def test_changed_ledger_never_sends(env, model, fields):
    update(model, **fields)
    assert run(env) == BLOCKED
    assert not env.writes


@pytest.mark.parametrize("key", ["managed-sale:" + AID, "listing-action:1"])
@pytest.mark.parametrize("case", ["missing", "other_purchase", "source", "kind", "price", "duplicate_field"])
def test_journal_must_prove_this_exact_accepted_sale(env, key, case):
    with db.get_session() as s:
        ev = s.exec(select(TradeEvent).where(TradeEvent.dedupe_key == key)).one()
        if case == "missing":
            s.delete(ev)
        elif case == "other_purchase":
            ev.purchase_id = 2
        elif case == "source":
            ev.source = "manual"
        elif case == "kind":
            ev.kind = "listing_unknown"
        elif case == "price":
            ev.details = json.dumps(dict(json.loads(ev.details), buyer_minor=BUYER+1))
        else:
            ev.details = '{"buyer_minor":299,' + ev.details[1:]
        s.commit()
    assert run(env) == BLOCKED
    assert not env.writes and not claims()


@pytest.mark.parametrize("case", ["duplicate", "multiple", "unknown", "sold", "job", "cooldown", "sale"])
def test_exclude_ambiguous_sales_and_reservations(env, case):
    if case == "duplicate":
        insert(db.Purchase(assetid=AID, account_id="other", archived_at=2))
    elif case == "multiple":
        setup_listing("42", "5555")
    elif case == "unknown":
        insert(TradeEvent(purchase_id=1, kind="listing_unknown", message="unknown"))
    elif case == "sold":
        insert(TradeSettlement(purchase_id=1, assetid=AID))
    elif case == "job":
        insert(RepriceJob(purchase_id=1, listing_id="job", account_id=OWNER, assetid="42", old_assetid=AID,
                          old_steam_listing_id=LID, old_buyer_minor=299, target_buyer_minor=292,
                          target_seller_minor=248, floor_seller_minor=130))
    elif case == "cooldown":
        insert(TradingPolicy(mutation_retry_at=time.time()+60))
    else:
        insert(db.Sale(assetid=AID, price=2.99, name=NAME))
    assert run(env) == BLOCKED
    assert not env.writes and not claims()


@pytest.mark.parametrize("case", ["name", "listing", "asset", "seller", "buyer", "currency", "duplicate",
                                   "active", "missing", "partial", "wrong_game", "context", "no_currency"])
def test_live_snapshot_fail_closed(env, case):
    listing = env.row["listing"]
    if case == "name":
        env.row["description"]["market_hash_name"] += " altered"
    elif case == "listing":
        listing["listingid"] = "222"
    elif case == "asset":
        listing["asset"]["id"] = "42"
    elif case == "seller":
        listing["price"] += 1
        listing["fee"] -= 1
    elif case == "buyer":
        listing["fee"] += 1
    elif case == "currency":
        listing["currencyid"] = 2001
    elif case == "duplicate":
        env.pending.append(dict(env.row, listing=dict(listing, listingid="55")))
    elif case == "active":
        env.active, env.pending = env.pending, []
    elif case == "missing":
        env.pending.clear()
    elif case == "partial":
        env.total = 4
    elif case == "wrong_game":
        listing["asset"]["appid"] = 570
    elif case == "context":
        listing["asset"]["contextid"] = 16
    else:
        del listing["currencyid"]
    assert run(env) == BLOCKED
    assert not env.writes and "mobile" not in env.reads


@pytest.mark.parametrize("case", ["not_market", "wrong_creator", "multiple", "no_id", "no_nonce",
                                   "same_id", "invalid_creator", "empty", "nonce_bool"])
def test_unique_market_confirmation_only(env, case):
    if case == "not_market":
        env.target["type"] = 2
    elif case == "wrong_creator":
        env.target["creator_id"] = str(int(LID)+1)
    elif case == "multiple":
        env.confs.append(dict(env.target, id="44"))
    elif case == "no_id":
        del env.target["id"]
    elif case == "no_nonce":
        env.target["nonce"] = ""
    elif case == "same_id":
        env.confs[0]["id"] = env.target["id"]
    elif case == "invalid_creator":
        env.target["creator_id"] = LID + " "
    elif case == "empty":
        env.confs.clear()
    else:
        env.target["nonce"] = True
    assert run(env) == BLOCKED
    assert not env.writes


@pytest.mark.parametrize("stage", ["active", "pendingconfirmation", "mobile", "submit"])
@pytest.mark.parametrize("failure", ["redirect", "timeout", "rate_limit"])
def test_never_retry_failure_across_restarts(env, stage, failure):
    def fail():
        raise TimeoutError("private " + env.cred["cookies"])

    if failure == "timeout":
        env.hooks[stage] = fail
    else:
        env.statuses[stage] = 302 if failure == "redirect" else 429
    assert run(env) == BLOCKED
    assert len(env.writes) == (1 if stage == "submit" else 0)
    assert len(claims()) == 1
    db._engine.dispose()
    db._engine = create_engine(env.url)
    env.hooks.clear()
    env.statuses.clear()
    before = list(env.reads)
    assert run(env) == BLOCKED
    assert before == env.reads and len(env.writes) == (1 if stage == "submit" else 0)


@pytest.mark.parametrize("case", ["verify", "config", "account", "ledger", "snapshot"])
def test_recheck_after_mobile_list_and_before_post(env, case):
    def change():
        if case == "verify":
            env.verify.return_value = False
        elif case == "config":
            env.cfg["steam_confirm"]["enabled"] = False
        elif case == "account":
            env.account["id"] = "new"
        elif case == "ledger":
            update(db.Purchase, archived_at=1)
        else:
            env.row["listing"]["fee"] += 1
    env.hooks["mobile"] = change
    assert run(env) == BLOCKED
    assert not env.writes


def test_claim_write_failure_does_not_contact_steam(env, monkeypatch):
    monkeypatch.setattr(ledger, "add_event", Mock(side_effect=RuntimeError("private")))
    assert run(env) == BLOCKED
    assert not env.reads and not env.writes and not claims()


def test_does_not_count_negative_acknowledgement_or_retry(env):
    env.success = False
    assert run(env) == BLOCKED
    env.success = True
    assert run(env) == BLOCKED
    assert len(env.writes) == 1


def test_null_receipt_flag_is_not_false(env):
    update(db.Purchase, pending_receipt=None)
    assert run(env) == BLOCKED
    assert not env.reads and not env.writes and not claims()


@pytest.mark.parametrize("case", ["absent", "wrong_id", "wrong_state", "wrong_key", "wrong_source", "duplicate"])
def test_requires_exact_verified_pending_event(env, case):
    with db.get_session() as s:
        event = s.exec(select(TradeEvent).where(TradeEvent.kind == "listing_verified")).one()
        if case == "absent":
            s.delete(event)
        elif case == "wrong_id":
            event.details = json.dumps(dict(listing_id="44", state=PENDING))
        elif case == "wrong_state":
            event.details = json.dumps(dict(listing_id=LID, state="active"))
        elif case == "wrong_key":
            event.dedupe_key = "listing:44:" + PENDING
        elif case == "wrong_source":
            event.source = "manual"
        else:
            s.add(TradeEvent(purchase_id=1, kind=event.kind, message="duplicate", details=event.details))
        s.commit()
    assert run(env) == BLOCKED
    assert not env.reads and not env.writes and not claims()


def test_diagnostic_only_kind_and_module_line(env, capsys, caplog):
    from app.services import managed_confirmation

    class DiagnosticError(Exception):
        def __str__(self):
            pytest.fail("must not format an exception")

    env.verify.side_effect = DiagnosticError("private " + env.cred["cookies"])
    assert run(env) == BLOCKED
    out, err = capsys.readouterr()
    msg = json.loads(out)
    assert set(msg) == {"kind", "line"} and msg["kind"] == "DiagnosticError"
    assert type(msg["line"]) is int and msg["line"] > 0
    from linecache import getline
    assert "verify()" in getline(managed_confirmation.__file__, msg["line"])
    assert not err and not caplog.text and not env.writes


def test_snapshot_accepts_original_split_fee_fields_and_ignores_unrelated_listings(env):
    listing = env.row["listing"]
    listing["price"] = str(SELLER)
    listing["steam_fee"] = "13"
    listing["publisher_fee"] = str(listing.pop("fee") - 13)
    env.active.append(dict(listing=dict(listingid="24", asset=dict(id="57", appid=730, contextid="2"))))
    assert run(env) == ACCEPTED
    assert len(env.writes) == 1


def test_original_managed_sale_to_pending_ledger_compatibility(managed_sale_env):
    from app.sell_pipeline import run_managed_sale
    from app.services.managed_confirmation import _target

    e = managed_sale_env
    assert run_managed_sale(verify=lambda: True)["submitted"] == 1
    assert e.post.call_args.args[-1] == SELLER
    ledger.record_snapshot({AID: dict(listing_id=LID, status=PENDING, name=NAME, buyer_minor=BUYER,
                                      seller_minor=SELLER, currency="CNY")}, OWNER)
    with db.get_session() as s:
        target = _target(s, OWNER, e.cfg["pipeline"]["max_final_cost_ratio"])
        assert (target.asset, target.lid, target.buyer, target.seller, target.name) == (AID, LID, BUYER, SELLER, NAME)
        assert target.sale == s.exec(select(db.Sale.id)).one()


@pytest.mark.parametrize("stage", ["active", "mobile"])
def test_cookie_replacement_cannot_change_actor(env, stage):
    env.hooks[stage] = lambda: env.read_session.cookies.set("steamLoginSecure", "changed")
    assert run(env) == BLOCKED
    assert not env.writes


def test_missing_raw_cost_limit_uses_verified_effective_limit(env, monkeypatch):
    effective = copy.deepcopy(env.cfg)
    monkeypatch.setattr(config_loader, "load_app_config_validated", lambda: effective)
    del env.cfg["pipeline"]["max_final_cost_ratio"]
    assert run(env) == ACCEPTED
    assert len(env.writes) == 1


def test_one_ambiguous_mobile_id_cannot_be_bound_by_string_conversion(env):
    env.confs[0]["id"] = "0" + env.target["id"]
    assert run(env) == BLOCKED
    assert not env.writes
