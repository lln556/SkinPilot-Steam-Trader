"""Behavior tests for issues 08 (settlement integrity), 19 (archive semantics), and 20 (sale date precision)."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlmodel import create_engine, select

LOCAL_TZ = ZoneInfo("Asia/Shanghai")


@pytest.fixture
def ledger_db(tmp_path, monkeypatch):
    from app import database

    engine = create_engine(f"sqlite:///{tmp_path / 'ledger_integrity.db'}")
    monkeypatch.setattr(database, "_engine", engine)
    database.init_db()
    monkeypatch.setattr(
        "app.config_loader.get_steam_credentials",
        lambda: {"steam_id": "steam-acc-1", "cookies": "sessionid=test"},
    )
    monkeypatch.setattr(
        "app.routes.transactions.get_steam_credentials",
        lambda: {"steam_id": "steam-acc-1", "cookies": "sessionid=test"},
    )
    monkeypatch.setattr(
        "app.routes.transactions.load_app_config_validated",
        lambda: {"pipeline": {"resell_ratio": 0.85}},
    )
    yield database
    engine.dispose()


def _seed_verified_sale(
    ledger_db,
    *,
    name="AK-47 | Redline",
    cost=50.0,
    assetid="asset-fx-1",
    external_id="steam-ext-1",
    currency="USD",
    proceeds_minor=1234,
    sold_at=None,
    sold_day="2026-12-27",
    date_label="Sold: 27 Dec",
    account_id="steam-acc-1",
):
    from app.trading_ledger import record_settlements

    ledger_db.db_append_purchase(
        {"name": name, "price": cost, "at": 1700000000.0, "assetid": assetid, "account_id": account_id}
    )
    rec = {
        "external_id": external_id,
        "assetid": assetid,
        "proceeds_minor": proceeds_minor,
        "currency": currency,
        "sold_day": sold_day,
        "date_label": date_label,
    }
    if sold_at is not None:
        rec["sold_at"] = sold_at
    assert record_settlements([rec], account_id) == 1
    with ledger_db.get_session() as s:
        p = s.exec(select(ledger_db.Purchase).where(ledger_db.Purchase.assetid == assetid)).one()
        return p.id


# --- Issue 08: Settlement integrity & multi-currency truth ---


@pytest.mark.parametrize(
    "currency,proceeds_minor",
    [
        ("USD", 1234),
        ("CNY", 8210),
        ("UNKNOWN", 500),
        ("USD", None),
    ],
)
def test_transactions_api_reports_ledger_sold_state_for_all_currencies(ledger_db, currency, proceeds_minor):
    from app.routes.transactions import api_transactions
    from app.trading_models import TradeSettlement

    ledger_db.db_append_purchase(
        {"name": "Item", "price": 50.0, "at": 1700000000.0, "assetid": "a1", "account_id": "steam-acc-1"}
    )
    with ledger_db.get_session() as s:
        s.add(
            TradeSettlement(
                purchase_id=1,
                external_id="ext-1",
                assetid="a1",
                proceeds_minor=proceeds_minor,
                currency=currency,
                amount_source="steam_history",
                sold_day="2026-12-26",
                sold_day_local="2026-12-27",
                time_precision="day",
            )
        )
        s.commit()

    payload = api_transactions(enrich_current_price=False)
    row = next(r for r in payload["transactions"] if r["type"] == "purchase" and r["db_id"] == 1)
    assert row["sold"] is True
    assert row["state"] == "sold"
    assert row["settlement"]["currency"] == currency
    assert row["settlement"]["proceeds_minor"] == proceeds_minor
    assert row["settlement"]["amount_source"] == "steam_history"
    assert row["settlement"]["verified"] is True


def test_transactions_api_treats_stale_sale_price_without_settlement_as_holding(ledger_db):
    from app.routes.transactions import api_transactions
    from app.trading_models import TradeSettlement

    ledger_db.db_append_purchase({"name": "Stale", "price": 10.0, "at": 1700000000.0, "sale_price": 23.0})
    with ledger_db.get_session() as s:
        s.delete(s.get(TradeSettlement, 1))
        s.commit()

    payload = api_transactions(enrich_current_price=False)
    row = next(r for r in payload["transactions"] if r["type"] == "purchase" and r["db_id"] == 1)
    assert row["sold"] is False
    assert row["state"] == "holding"
    assert row.get("settlement") is None


@pytest.mark.parametrize(
    "payload_kwargs",
    [
        {"sale_proceeds": 22.0},
        {"sale_proceeds": 0.0},
        {"sale_price": 25.3},
        {"sale_price": 0.0},
        {"listing": True},
        {"pending_receipt": True},
    ],
)
@pytest.mark.parametrize("currency", ["USD", "CNY", "UNKNOWN"])
def test_ordinary_edit_cannot_overwrite_or_clear_verified_settlement(ledger_db, currency, payload_kwargs):
    from app.routes.transactions import TransactionUpdateBody, api_update_transaction
    from app.trading_models import TradeEvent, TradeSettlement

    sold_at = datetime(2026, 12, 27, 9, 15, tzinfo=LOCAL_TZ).timestamp()
    pid = _seed_verified_sale(
        ledger_db,
        assetid=f"asset-{currency}",
        external_id=f"ext-{currency}",
        currency=currency,
        proceeds_minor=1234,
        sold_at=sold_at,
        sold_day="2026-12-26",
    )

    with ledger_db.get_session() as s:
        before_settlement = s.get(TradeSettlement, pid).model_dump()
        before_purchase = s.get(ledger_db.Purchase, pid).model_dump()
        before_event_count = len(s.exec(select(TradeEvent).where(TradeEvent.purchase_id == pid)).all())

    res = api_update_transaction(TransactionUpdateBody(type="purchase", idx=0, db_id=pid, **payload_kwargs))
    assert res["ok"] is False
    assert res["error"]

    # Also test legacy positional idx path without db_id
    res_idx = api_update_transaction(TransactionUpdateBody(type="purchase", idx=0, **payload_kwargs))
    assert res_idx["ok"] is False

    with ledger_db.get_session() as s:
        after_settlement = s.get(TradeSettlement, pid).model_dump()
        after_purchase = s.get(ledger_db.Purchase, pid).model_dump()
        after_event_count = len(s.exec(select(TradeEvent).where(TradeEvent.purchase_id == pid)).all())

    assert after_settlement == before_settlement
    assert after_purchase["sale_price"] == before_purchase["sale_price"]
    assert after_purchase["sold_at"] == before_purchase["sold_at"]
    assert after_purchase["listing"] == before_purchase["listing"]
    assert after_purchase["pending_receipt"] == before_purchase["pending_receipt"]
    assert after_event_count == before_event_count


def test_non_settlement_metadata_edit_still_works_on_verified_settlement_and_manual_sale_stays_editable(ledger_db):
    from app.routes.transactions import TransactionUpdateBody, api_update_transaction
    from app.trading_models import TradeSettlement

    pid_verified = _seed_verified_sale(ledger_db, assetid="a-v", external_id="ext-v", currency="USD", proceeds_minor=1234)
    res = api_update_transaction(
        TransactionUpdateBody(type="purchase", db_id=pid_verified, name="Renamed Item", price=55.5)
    )
    assert res["ok"] is True
    with ledger_db.get_session() as s:
        assert s.get(ledger_db.Purchase, pid_verified).name == "Renamed Item"
        settlement = s.get(TradeSettlement, pid_verified)
        assert settlement.amount_source == "steam_history"
        assert settlement.currency == "USD"
        assert settlement.proceeds_minor == 1234
        assert settlement.external_id == "ext-v"

    # Manual (user_reported) sale can still be recorded, updated, and cleared.
    ledger_db.db_append_purchase({"name": "Manual Item", "price": 20.0, "at": 1700000001.0, "assetid": "a-m"})
    with ledger_db.get_session() as s:
        pid_manual = s.exec(select(ledger_db.Purchase).where(ledger_db.Purchase.assetid == "a-m")).one().id

    assert api_update_transaction(TransactionUpdateBody(type="purchase", db_id=pid_manual, sale_proceeds=30.0))["ok"] is True
    assert api_update_transaction(TransactionUpdateBody(type="purchase", db_id=pid_manual, sale_proceeds=25.5))["ok"] is True
    with ledger_db.get_session() as s:
        ms = s.get(TradeSettlement, pid_manual)
        assert ms.amount_source == "user_reported"
        assert ms.proceeds_minor == 2550
        assert ms.currency == "CNY"
    assert api_update_transaction(TransactionUpdateBody(type="purchase", db_id=pid_manual, sale_proceeds=0))["ok"] is True
    with ledger_db.get_session() as s:
        assert s.get(TradeSettlement, pid_manual) is None


def test_today_summary_groups_proceeds_by_currency_without_showing_zero_cny_for_usd_only(ledger_db):
    from app.trading_ledger import trading_overview

    today_ts = datetime.now(LOCAL_TZ).replace(hour=9, minute=10, second=0, microsecond=0).timestamp()
    _seed_verified_sale(
        ledger_db,
        assetid="usd-1",
        external_id="ext-usd-1",
        currency="USD",
        proceeds_minor=1234,
        sold_at=today_ts,
        sold_day="2026-12-26",
    )

    summary = trading_overview(days=1)["summary"]
    assert summary["today_sold"] == 1
    assert "CNY" not in summary["today_proceeds_by_currency"]
    assert summary["today_proceeds_by_currency"]["USD"] == {
        "count": 1,
        "proceeds_minor": 1234,
        "estimated_count": 0,
        "unknown_count": 0,
    }
    assert summary["today_proceeds_minor"] is None

    # Adding a CNY sale groups both currencies separately.
    _seed_verified_sale(
        ledger_db,
        assetid="cny-1",
        external_id="ext-cny-1",
        currency="CNY",
        proceeds_minor=821,
        sold_at=today_ts + 60,
        sold_day="2026-12-26",
    )
    summary2 = trading_overview(days=1)["summary"]
    assert summary2["today_sold"] == 2
    assert summary2["today_proceeds_minor"] == 821
    assert summary2["today_proceeds_by_currency"]["CNY"]["proceeds_minor"] == 821
    assert summary2["today_proceeds_by_currency"]["CNY"]["count"] == 1
    assert summary2["today_proceeds_by_currency"]["USD"]["proceeds_minor"] == 1234


# --- Issue 19: Archive endpoint idempotency & partial outcomes ---


def test_delete_transaction_reports_archived_failed_and_idempotent_skipped(ledger_db):
    from app.routes.transactions import api_delete_transaction
    from app.trading_models import TradeEvent

    ledger_db.db_append_purchase({"name": "Archivable", "price": 10.0, "at": 100.0, "assetid": "a1"})
    ledger_db.db_append_purchase({"name": "Listed", "price": 20.0, "at": 200.0, "assetid": "a2", "listing": True})

    # Active listed item cannot be archived -> failed
    r_fail = api_delete_transaction(type="purchase", idx=1, db_id=2)
    assert r_fail["ok"] is False
    assert r_fail["status"] == "failed"

    # Normal holding archives cleanly
    r_ok = api_delete_transaction(type="purchase", idx=0, db_id=1)
    assert r_ok["ok"] is True
    assert r_ok["status"] == "archived"

    with ledger_db.get_session() as s:
        events_once = len(s.exec(select(TradeEvent).where(TradeEvent.purchase_id == 1, TradeEvent.kind == "archived")).all())
    assert events_once == 1

    # Retrying archive on already-archived item is idempotently skipped (no duplicate event!)
    r_skip = api_delete_transaction(type="purchase", idx=0, db_id=1)
    assert r_skip["ok"] is True
    assert r_skip["status"] == "skipped"
    with ledger_db.get_session() as s:
        events_twice = len(s.exec(select(TradeEvent).where(TradeEvent.purchase_id == 1, TradeEvent.kind == "archived")).all())
    assert events_twice == 1

    # Non-existent id fails cleanly
    r_missing = api_delete_transaction(type="purchase", idx=0, db_id=9999)
    assert r_missing["ok"] is False
    assert r_missing["status"] == "failed"


# --- Issue 20: Sale date precision, filtering, and summary/list consistency ---


def test_five_sale_date_categories_filter_and_summary_agree(ledger_db, monkeypatch):
    from app.trading_ledger import trading_overview
    from app.trading_models import MarketListing, TradeSettlement

    # Fix "now" to 2026-12-27 10:00 Asia/Shanghai (which is 2026-12-26 18:00 America/Los_Angeles).
    fixed_now = datetime(2026, 12, 27, 10, 0, tzinfo=LOCAL_TZ)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is None else fixed_now.astimezone(tz)

    monkeypatch.setattr("app.trading_ledger.datetime", FixedDatetime)

    def add_case(name, *, listed_at, settlement_kwargs):
        ledger_db.db_append_purchase({"name": name, "price": 10.0, "at": listed_at - 60, "assetid": name})
        with ledger_db.get_session() as s:
            pid = s.exec(select(ledger_db.Purchase).where(ledger_db.Purchase.name == name)).one().id
            if listed_at is not None:
                s.add(MarketListing(purchase_id=pid, account_id="steam-acc-1", assetid=name, submitted_at=listed_at, status="sold"))
            s.add(TradeSettlement(purchase_id=pid, assetid=name, currency="CNY", amount_source="steam_history", **settlement_kwargs))
            s.commit()
            return pid

    # 1a. Exact timestamp today (2026-12-27 09:00 CST)
    exact_today_ts = datetime(2026, 12, 27, 9, 0, tzinfo=LOCAL_TZ).timestamp()
    add_case(
        "exact_today",
        listed_at=exact_today_ts - 3600,
        settlement_kwargs=dict(
            external_id="e1",
            proceeds_minor=1000,
            sold_at=exact_today_ts,
            sold_day="2026-12-26",
            sold_day_local="2026-12-27",
            time_precision="exact",
            detected_at=exact_today_ts + 30,
        ),
    )

    # 1b. Exact timestamp yesterday (2026-12-26 23:30 CST) - even though Pacific sold_day is 2026-12-26!
    exact_yest_ts = datetime(2026, 12, 26, 23, 30, tzinfo=LOCAL_TZ).timestamp()
    add_case(
        "exact_yesterday",
        listed_at=exact_yest_ts - 3600,
        settlement_kwargs=dict(
            external_id="e2",
            proceeds_minor=2000,
            sold_at=exact_yest_ts,
            sold_day="2026-12-26",
            sold_day_local="2026-12-26",
            time_precision="exact",
            detected_at=exact_yest_ts + 30,
        ),
    )

    # 2a. Local day only today (no sold_at, no sold_day)
    add_case(
        "local_only_today",
        listed_at=exact_today_ts - 1800,
        settlement_kwargs=dict(
            external_id="e3",
            proceeds_minor=500,
            sold_at=None,
            sold_day=None,
            sold_day_local="2026-12-27",
            time_precision="day",
            detected_at=exact_today_ts + 60,
        ),
    )

    # 2b. Local day only yesterday (no sold_day) - MUST NOT enter "today"!
    add_case(
        "local_only_yesterday",
        listed_at=exact_yest_ts - 1800,
        settlement_kwargs=dict(
            external_id="e4",
            proceeds_minor=600,
            sold_at=None,
            sold_day=None,
            sold_day_local="2026-12-26",
            time_precision="day",
            detected_at=exact_today_ts,
        ),
    )

    # 3. Platform day only, old (2026-12-25 Pacific => 2026-12-25..2026-12-26 CST, cannot be 12-27)
    old_listed = datetime(2026, 12, 25, 17, 0, tzinfo=LOCAL_TZ).timestamp()
    add_case(
        "platform_only_old",
        listed_at=old_listed,
        settlement_kwargs=dict(
            external_id="e5",
            proceeds_minor=700,
            sold_at=None,
            sold_day="2026-12-25",
            sold_day_local=None,
            time_precision="day",
            detected_at=exact_today_ts,
        ),
    )

    # 4. Cross-day ambiguous overlapping today (listed 12-26 20:00 CST, found 12-27 09:00 CST, Pacific 2026-12-26)
    cross_listed = datetime(2026, 12, 26, 20, 0, tzinfo=LOCAL_TZ).timestamp()
    add_case(
        "cross_day_ambiguous",
        listed_at=cross_listed,
        settlement_kwargs=dict(
            external_id="e6",
            proceeds_minor=900,
            sold_at=None,
            sold_day="2026-12-26",
            sold_day_local=None,
            time_precision="day",
            detected_at=exact_today_ts,
        ),
    )

    # 5. Completely unknown (no sold_at, no sold_day, no sold_day_local)
    add_case(
        "all_unknown",
        listed_at=old_listed,
        settlement_kwargs=dict(
            external_id="e7",
            proceeds_minor=1100,
            sold_at=None,
            sold_day=None,
            sold_day_local=None,
            time_precision="unknown",
            detected_at=exact_today_ts,
        ),
    )

    today_view = trading_overview(days=1)
    today_names = {r["name"] for r in today_view["settlements"]}
    # Confirmed today (exact_today, local_only_today) + conservatively kept cross_day_ambiguous!
    # NEVER exact_yesterday, local_only_yesterday, platform_only_old, or all_unknown!
    assert today_names == {"exact_today", "local_only_today", "cross_day_ambiguous"}

    cross_row = next(r for r in today_view["settlements"] if r["name"] == "cross_day_ambiguous")
    assert cross_row["settlement"]["date_status"] == "ambiguous"
    assert cross_row["settlement"]["possible_local_days"] == ["2026-12-26", "2026-12-27"]
    assert cross_row["settlement"]["sold_day"] == "2026-12-26"

    # Confirmed summary includes ONLY exact_today (1000) + local_only_today (500) = 1500, NOT ambiguous (900) or unknown (1100)!
    summary = today_view["summary"]
    assert summary["today_sold"] == 2
    assert summary["today_proceeds_minor"] == 1500
    assert summary["today_proceeds_by_currency"]["CNY"]["proceeds_minor"] == 1500
    assert summary["today_ambiguous_sold"] == 1
    assert summary["unknown_date_sold"] == 1

    # 7-day view keeps confirmed + platform_only_old + cross_day_ambiguous, still excludes all_unknown.
    week_names = {r["name"] for r in trading_overview(days=7)["settlements"]}
    assert week_names == {
        "exact_today",
        "exact_yesterday",
        "local_only_today",
        "local_only_yesterday",
        "platform_only_old",
        "cross_day_ambiguous",
    }

    # Unfiltered ("all", days=0) preserves every record including all_unknown!
    all_view = trading_overview(days=0)
    all_names = {r["name"] for r in all_view["settlements"]}
    assert all_names == {
        "exact_today",
        "exact_yesterday",
        "local_only_today",
        "local_only_yesterday",
        "platform_only_old",
        "cross_day_ambiguous",
        "all_unknown",
    }
    unknown_row = next(r for r in all_view["settlements"] if r["name"] == "all_unknown")
    assert unknown_row["settlement"]["date_status"] == "unknown"
    assert unknown_row["settlement"]["possible_local_days"] is None


# --- Frontend JS behavior tests executed in Node ---


def test_trading_js_renders_exact_dates_ambiguous_ranges_and_multicurrency_summary():
    import json
    import subprocess
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    trading_js = (root / "web" / "js" / "trading.js").read_text(encoding="utf-8")
    exact_ts = int(datetime(2026, 12, 27, 9, 30, 15, tzinfo=LOCAL_TZ).timestamp())

    script = f"""
const vm = require("node:vm");
const elements = new Map();
function makeEl(id, value = "") {{
  const node = {{
    id,
    value,
    checked: false,
    disabled: false,
    textContent: "",
    innerHTML: "",
    dataset: {{}},
    listeners: {{}},
    addEventListener(ev, fn) {{ this.listeners[ev] = fn; }},
    close() {{}},
    showModal() {{}},
  }};
  elements.set(id, node);
  return node;
}}
for (const id of [
  "trading-view", "trading-days", "trading-status", "trading-query",
  "trading-policy-state", "trading-sync-status", "trading-enabled",
  "trading-age", "trading-loss", "trading-delta-pct", "trading-delta-amount",
  "trading-summary", "trading-head", "trading-body", "trading-filter-note",
  "trading-page", "trading-prev", "trading-next", "trading-sales-body",
]) makeEl(id);
elements.get("trading-view").value = "settlements";
elements.get("trading-days").value = "1";

const responses = [
  {{
    policy: {{ enabled: false, age_hours: 24, max_loss_percent: 30, min_change_percent: 1, min_change_minor: 10, last_check_at: null, next_check_at: null, last_error: "", mutation_retry_at: 0 }},
    summary: {{
      today_bought: 0, today_cost_minor: 0,
      today_sold: 1, today_proceeds_minor: null,
      today_proceeds_by_currency: {{ USD: {{ count: 1, proceeds_minor: 1234, estimated_count: 0, unknown_count: 0 }} }},
      today_ambiguous_sold: 1, unknown_date_sold: 1,
      active: 0, pending_confirmation: 0, attention: 0, repricing: 0,
    }},
    items: [], total: 0, listings: [], settlements_total: 5,
    settlements: [
      {{ id: 1, name: "ExactFX", assetid: "a1", cost_minor: 5000, settlement: {{ proceeds_minor: 1234, currency: "USD", amount_source: "steam_history", time_precision: "exact", sold_at: {exact_ts}, sold_day: "2026-12-26", sold_day_local: "2026-12-27", date_status: "confirmed", effective_local_day: "2026-12-27", possible_local_days: null, detected_at: {exact_ts} }} }},
      {{ id: 2, name: "LocalOnly", assetid: "a2", cost_minor: 500, settlement: {{ proceeds_minor: 821, currency: "CNY", amount_source: "steam_history", time_precision: "day", sold_at: null, sold_day: null, sold_day_local: "2026-12-27", date_status: "confirmed", effective_local_day: "2026-12-27", possible_local_days: null, detected_at: {exact_ts} }} }},
      {{ id: 3, name: "CrossDay", assetid: "a3", cost_minor: 500, settlement: {{ proceeds_minor: 900, currency: "CNY", amount_source: "steam_history", time_precision: "day", sold_at: null, sold_day: "2026-12-26", sold_day_local: null, date_status: "ambiguous", effective_local_day: null, possible_local_days: ["2026-12-26", "2026-12-27"], detected_at: {exact_ts} }} }},
      {{ id: 4, name: "AllUnknown", assetid: "a4", cost_minor: 500, settlement: {{ proceeds_minor: 500, currency: "UNKNOWN", amount_source: "user_reported", time_precision: "unknown", sold_at: null, sold_day: null, sold_day_local: null, date_status: "unknown", effective_local_day: null, possible_local_days: null, detected_at: {exact_ts} }} }},
    ],
  }},
  {{
    policy: {{ enabled: false, age_hours: 24, max_loss_percent: 30, min_change_percent: 1, min_change_minor: 10, last_check_at: null, next_check_at: null, last_error: "", mutation_retry_at: 0 }},
    summary: {{
      today_bought: 0, today_cost_minor: 0,
      today_sold: 2, today_proceeds_minor: 821,
      today_proceeds_by_currency: {{
        CNY: {{ count: 1, proceeds_minor: 821, estimated_count: 0, unknown_count: 0 }},
        USD: {{ count: 1, proceeds_minor: 1234, estimated_count: 0, unknown_count: 0 }},
      }},
      today_ambiguous_sold: 0, unknown_date_sold: 0,
      active: 0, pending_confirmation: 0, attention: 0, repricing: 0,
    }},
    items: [], total: 0, listings: [], settlements_total: 0, settlements: [],
  }},
];
let callIndex = 0;

const ctx = {{
  window: {{}},
  document: {{
    hidden: false,
    querySelector: () => null,
    addEventListener: () => {{}},
  }},
  API: "/api",
  URLSearchParams,
  el: id => elements.get(id) || null,
  escapeHtml: s => String(s ?? "").replaceAll("&","&amp;").replaceAll("<","&lt;").replaceAll(">","&gt;").replaceAll('"',"&quot;"),
  fetchJson: async () => responses[callIndex++],
  toast: () => {{}},
  setInterval: () => 0,
  setTimeout,
  clearTimeout,
  Date,
  Number,
  Math,
  Array,
  Object,
  String,
  encodeURIComponent,
}};
vm.runInNewContext({json.dumps(trading_js)}, ctx);
(async () => {{
  await ctx.window.refreshTrading();
  const usdSummary = elements.get("trading-summary").innerHTML;
  const bodyHtml = elements.get("trading-body").innerHTML;
  await ctx.window.refreshTrading();
  const mixedSummary = elements.get("trading-summary").innerHTML;
  console.log(JSON.stringify({{ usdSummary, bodyHtml, mixedSummary }}));
}})();
"""
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    out = json.loads(proc.stdout)

    # USD-only summary: the 今日成交 card MUST NOT display ¥0 and MUST display USD 12.34 + ambiguous note.
    sold_card_usd = out["usdSummary"].split("今日成交", 1)[1].split("</article>", 1)[0]
    assert "USD 12.34" in sold_card_usd
    assert "¥0" not in sold_card_usd
    assert "另有 1 笔跨日待确认" in sold_card_usd

    # Mixed CNY + USD summary MUST label CNY currency & scope separately from USD.
    sold_card_mixed = out["mixedSummary"].split("今日成交", 1)[1].split("</article>", 1)[0]
    assert "CNY ¥8.21" in sold_card_mixed
    assert "仅 CNY 1 笔" in sold_card_mixed
    assert "USD 12.34" in sold_card_mixed

    # Date rows: exact time shows Beijing exact time (NOT 时间待核实), cross-day shows range + Steam label, unknown shows 成交日期未知.
    assert "精确时间（北京时间）" in out["bodyHtml"]
    assert "时间待核实" not in out["bodyHtml"]
    assert "2026-12-27" in out["bodyHtml"]
    assert "仅本地日期（北京时间）" in out["bodyHtml"]
    assert "2026-12-26 ~ 2026-12-27" in out["bodyHtml"]
    assert "Steam 标为 2026-12-26" in out["bodyHtml"]
    assert "成交日期未知" in out["bodyHtml"]
    assert "未知币种 5.00" in out["bodyHtml"]


def test_holdings_selection_price_refresh_account_switch_and_partial_batch_archive():
    import json
    import subprocess
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    transactions_js = (root / "web" / "js" / "transactions.js").read_text(encoding="utf-8")
    main_js = (root / "web" / "js" / "main.js").read_text(encoding="utf-8")
    main_js_no_init = main_js.rsplit("init();", 1)[0]

    script = f"""
const vm = require("node:vm");
const toasts = [];
const confirms = [];
const deleteCalls = [];
let currentAccountApi = "steam-acc-1";
let serverRows = [
  {{ type: "purchase", idx: 0, db_id: 101, name: "Holding A", price: 10, market_price: 12, at: 1000, sold: false, state: "holding" }},
  {{ type: "purchase", idx: 1, db_id: 102, name: "Holding B", price: 20, market_price: 25, at: 2000, sold: false, state: "holding", listing: true }},
  {{ type: "purchase", idx: 2, db_id: 103, name: "USD Settled", price: 30, market_price: 35, at: 3000, sold: true, state: "sold", settlement: {{ currency: "USD", proceeds_minor: 1234, verified: true }} }},
  {{ type: "purchase", idx: 3, db_id: 104, name: "Stale Price Holding", price: 15, sale_price: 22, at: 4000, sold: false, state: "holding" }},
];
let marketPricesPayload = {{ prices: {{ "Holding A": 14.5, "Holding B": 26.0 }}, source: "live", updated_at: 1700000000 }};

function makeClassList() {{
  const set = new Set();
  return {{
    add: (...c) => c.forEach(x => set.add(x)),
    remove: (...c) => c.forEach(x => set.delete(x)),
    toggle: (c, f) => (f === undefined ? (set.has(c) ? set.delete(c) : set.add(c)) : (f ? set.add(c) : set.delete(c))),
    contains: c => set.has(c),
  }};
}}

function makeElement(tag, id = "") {{
  const listeners = new Map();
  const node = {{
    tagName: tag.toUpperCase(),
    id,
    value: "",
    textContent: "",
    title: "",
    disabled: false,
    style: {{}},
    dataset: {{}},
    classList: makeClassList(),
    _innerHTML: "",
    _rows: [],
    children: [],
    append(...items) {{ this.children.push(...items); }},
    closest(selector) {{ return selector === "table" && tag === "tbody" ? table : null; }},
    get rows() {{ return this._rows; }},
    _checkboxes: [],
    addEventListener(ev, fn) {{
      if (!listeners.has(ev)) listeners.set(ev, []);
      listeners.get(ev).push(fn);
    }},
    async click() {{
      for (const fn of listeners.get("click") || []) await fn({{ target: node, currentTarget: node, preventDefault() {{}} }});
    }},
    async dispatchChange() {{
      for (const fn of listeners.get("change") || []) await fn({{ target: node, currentTarget: node }});
    }},
    querySelectorAll(sel) {{
      if (sel === ".holding-checkbox") return this._checkboxes;
      if (sel === ".holding-checkbox:checked") return this._checkboxes.filter(c => c.checked);
      if (sel === "tr[data-row-key]") return this._rows;
      return [];
    }},
    querySelector(sel) {{
      return this.querySelectorAll(sel)[0] || null;
    }},
    replaceChildren() {{ this._innerHTML = ""; this._rows = []; this._checkboxes = []; }},
    focus() {{}},
    close() {{}},
    showModal() {{}},
  }};
  Object.defineProperty(node, "innerHTML", {{
    get() {{ return this._innerHTML; }},
    set(html) {{
      this._innerHTML = String(html);
      this._rows = [];
      this._checkboxes = [];
      const trRe = /<tr([^>]*)>([\\s\\S]*?)<\\/tr>/g;
      let m;
      while ((m = trRe.exec(this._innerHTML))) {{
        const attrs = m[1], inner = m[2];
        const keyMatch = attrs.match(/data-row-key="([^"]+)"/);
        const cells = new Map();
        const tdRe = /<td([^>]*)>([\\s\\S]*?)<\\/td>/g;
        let tm;
        while ((tm = tdRe.exec(inner))) {{
          const colMatch = tm[1].match(/data-col="([^"]+)"/);
          if (colMatch) {{
            cells.set(colMatch[1], {{ textContent: tm[2].replace(/<[^>]+>/g, ""), className: "" }});
          }}
        }}
        const rowObj = {{
          dataset: keyMatch ? {{ rowKey: keyMatch[1] }} : {{}},
          querySelector(sel) {{
            const cm = sel.match(/td\\[data-col="([^"]+)"\\]/);
            return cm ? (cells.get(cm[1]) || null) : null;
          }},
          cells: [...cells.values()].map((item, cellIndex) => Object.assign(item, {{cellIndex, dataset: {{}}}})),
          _cells: cells,
        }};
        this._rows.push(rowObj);
        const cbMatch = inner.match(/<input type="checkbox" class="holding-checkbox"([^>]*)/);
        if (cbMatch) {{
          const cbAttrs = cbMatch[1];
          const cb = makeElement("input");
          cb.dataset.key = (cbAttrs.match(/data-key="([^"]+)"/) || [])[1] || "";
          cb.dataset.idx = (cbAttrs.match(/data-idx="([^"]+)"/) || [])[1] || "0";
          cb.dataset.dbId = (cbAttrs.match(/data-db-id="([^"]+)"/) || [])[1] || "0";
          cb.checked = /\\bchecked\\b/.test(cbAttrs);
          this._checkboxes.push(cb);
        }}
      }}
    }},
  }});
  return node;
}}

const table = makeElement("table");
const tbody = makeElement("tbody");
const byId = new Map();
for (const id of [
  "purchases-summary", "holding-select-th", "holdings-batch-actions",
  "btn-holdings-multiselect", "btn-holdings-batch-del", "btn-holdings-batch-sell",
  "holdings-price-status", "sell-tx-overlay", "sell-tx-item-name", "sell-tx-price",
  "sell-tx-confirm", "sell-tx-cancel", "edit-tx-overlay", "edit-tx-cancel", "edit-tx-save",
]) byId.set(id, makeElement("div", id));

let networkFailNextDelete = false;

const ctx = vm.createContext({{
  window: {{}},
  accountsCurrentId: "ui-acc-1",
  document: {{
    hidden: false,
    querySelector(sel) {{
      if (sel === "#transactions-table-purchases tbody") return tbody;
      return null;
    }},
    querySelectorAll(sel) {{
      if (sel === "#transactions-table-purchases .holding-checkbox:checked") return tbody.querySelectorAll(".holding-checkbox:checked");
      return [];
    }},
    addEventListener() {{}},
    createElement: tag => makeElement(tag),
  }},
  API: "/api",
  URLSearchParams,
  AbortSignal,
  el: id => byId.get(id) || null,
  escapeHtml: s => String(s ?? "").replaceAll("&","&amp;").replaceAll("<","&lt;").replaceAll(">","&gt;").replaceAll('"',"&quot;"),
  formatDateTime: () => "2026-12-27 09:00",
  buildItemMetaLine: () => "",
  itemThumbCellHtml: () => "<td></td>",
  openNativeDialog: () => {{}},
  closeNativeDialog: () => {{}},
  toast: (title, detail, dur, level) => toasts.push({{ title, detail, level }}),
  appConfirm: async (msg, opts) => {{ confirms.push({{ msg, opts }}); return true; }},
  Dashboard: {{ renderStatus() {{}}, renderStats() {{}}, connection() {{}}, syncNavigation() {{}} }},
  fetchJson: async (url, opts = {{}}) => {{
    if (url.startsWith("/api/transactions")) {{
      return {{ transactions: serverRows.map(r => ({{ ...r }})), resell_ratio: 0.85, current_account_id: currentAccountApi }};
    }}
    if (url.startsWith("/api/market-prices")) {{
      return marketPricesPayload;
    }}
    if (url.startsWith("/api/transaction?") && opts.method === "DELETE") {{
      const params = new URLSearchParams(url.split("?")[1]);
      const dbId = Number(params.get("db_id"));
      deleteCalls.push(dbId);
      if (networkFailNextDelete) {{
        networkFailNextDelete = false;
        serverRows = serverRows.filter(r => r.db_id !== dbId);
        throw new Error("network timeout");
      }}
      if (dbId === 102) {{
        return {{ ok: false, status: "failed", db_id: 102, error: "在售、待收货或调价中的物品暂不能归档" }};
      }}
      serverRows = serverRows.filter(r => r.db_id !== dbId);
      return {{ ok: true, status: "archived", archived: true, db_id: dbId, error: null }};
    }}
    return {{ ok: true }};
  }},
  setTimeout,
  clearTimeout,
  setInterval: () => 0,
  Date,
  Number,
  Math,
  Array,
  Object,
  String,
  Map,
  Set,
  JSON,
  parseInt,
  parseFloat,
  isNaN,
}});

vm.runInContext({json.dumps(transactions_js)}, ctx);
vm.runInContext({json.dumps(main_js_no_init)}, ctx);
vm.runInContext("bindEvents();", ctx);

(async () => {{
  await vm.runInContext("refreshTransactions()", ctx);
  const initialHtml = tbody.innerHTML;
  const initialRowKeys = tbody._rows.map(r => r.dataset.rowKey);

  // Enter multi-select and check db:101
  await byId.get("btn-holdings-multiselect").click();
  const cb101 = tbody._checkboxes.find(c => c.dataset.key === "db:101");
  cb101.checked = true;
  await cb101.dispatchChange();

  // Trigger market price refresh -> checkbox MUST stay checked AND price cell updates in place!
  const beforeRowsRef = tbody._rows;
  await vm.runInContext("refreshMarketPrices()", ctx);
  const checkedAfterPriceRefresh = tbody._checkboxes.filter(c => c.checked).map(c => c.dataset.key);
  const sameRowsInPlace = tbody._rows === beforeRowsRef;
  const updatedPriceA = tbody._rows.find(r => r.dataset.rowKey === "db:101")._cells.get("cmp").textContent;

  // Reorder rows (simulating sort) -> db:101 stays selected by stable ID!
  vm.runInContext("lastEnrichData = lastEnrichData.toReversed(); renderTransactionsFromCache();", ctx);
  const checkedAfterReorder = tbody._checkboxes.filter(c => c.checked).map(c => c.dataset.key);

  // Select db:102 as well, then run batch archive (101 succeeds, 102 fails!)
  const cb102 = tbody._checkboxes.find(c => c.dataset.key === "db:102");
  cb102.checked = true;
  await cb102.dispatchChange();
  await byId.get("btn-holdings-batch-del").click();
  const checkedAfterPartial = tbody._checkboxes.filter(c => c.checked).map(c => c.dataset.key);
  const partialToast = toasts[toasts.length - 1];
  const callsAfterFirstBatch = [...deleteCalls];

  // Retry batch archive -> MUST submit ONLY 102, NEVER re-submitting 101!
  await byId.get("btn-holdings-batch-del").click();
  const callsAfterRetry = [...deleteCalls];

  // Test unknown/network error reconciliation: select 104, fail network while server actually archived it!
  const cb104 = tbody._checkboxes.find(c => c.dataset.key === "db:104");
  cb104.checked = true;
  await cb104.dispatchChange();
  const cb102b = tbody._checkboxes.find(c => c.dataset.key === "db:102");
  cb102b.checked = false;
  await cb102b.dispatchChange();
  networkFailNextDelete = true;
  await byId.get("btn-holdings-batch-del").click();
  const checkedAfterAmbiguousReconcile = tbody._checkboxes.filter(c => c.checked).map(c => c.dataset.key);
  const ambiguousToast = toasts[toasts.length - 1];

  // Switch account -> selection MUST NOT be inherited!
  await byId.get("btn-holdings-multiselect").click();
  const cb102c = tbody._checkboxes.find(c => c.dataset.key === "db:102");
  cb102c.checked = true;
  await cb102c.dispatchChange();
  currentAccountApi = "steam-acc-2";
  await vm.runInContext("refreshTransactions()", ctx);
  const selectedAfterAccountSwitch = vm.runInContext("Array.from(selectedHoldingIds)", ctx);

  console.log(JSON.stringify({{
    initialRowKeys,
    initialHasArchiveWord: initialHtml.includes(">归档<") && !initialHtml.includes(">删除<"),
    batchBtnText: byId.get("btn-holdings-batch-del").textContent,
    confirmMsg: confirms[0]?.msg || "",
    checkedAfterPriceRefresh,
    sameRowsInPlace,
    updatedPriceA,
    checkedAfterReorder,
    checkedAfterPartial,
    partialToast,
    callsAfterFirstBatch,
    callsAfterRetry,
    checkedAfterAmbiguousReconcile,
    ambiguousToast,
    selectedAfterAccountSwitch,
  }}));
}})();
"""
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)

    # Issue 08 UI: USD settled (db:103) NOT in holdings, stale sale_price holding (db:104) IS in holdings!
    assert out["initialRowKeys"] == ["db:101", "db:102", "db:104"]
    assert "db:103" not in out["initialRowKeys"]

    # Issue 19 UI: Archive wording unified
    assert out["initialHasArchiveWord"] is True
    assert "归档" in out["batchBtnText"] and "删除" not in out["batchBtnText"]
    assert "归档" in out["confirmMsg"] and "保留历史" in out["confirmMsg"]

    # Issue 19 UI: Price refresh updates price in-place and preserves selection!
    assert out["checkedAfterPriceRefresh"] == ["db:101"]
    assert out["sameRowsInPlace"] is True
    assert out["updatedPriceA"] == "14.50"

    # Issue 19 UI: Reorder preserves selection by stable db_id!
    assert out["checkedAfterReorder"] == ["db:101"]

    # Issue 19 UI: Partial archive retains ONLY failed item (db:102) and retry does NOT repeat db:101!
    assert out["checkedAfterPartial"] == ["db:102"]
    assert "成功 1 项" in out["partialToast"]["detail"]
    assert "失败 1 项" in out["partialToast"]["detail"]
    assert out["callsAfterFirstBatch"] == [102, 101]
    assert out["callsAfterRetry"] == [102, 101, 102]

    # Issue 19 UI: Unknown network outcome reconciles with server truth!
    assert out["checkedAfterAmbiguousReconcile"] == []
    assert "成功 1 项" in out["ambiguousToast"]["detail"]

    # Issue 19 UI: Switching account clears selection!
    assert out["selectedAfterAccountSwitch"] == []
