// Loaded before the real workspace. The static document also forbids all
// connections via CSP; this mock has no network fallback, even for a GET.
(() => {
  "use strict";
  const storage = new Map();
  Object.defineProperty(window, "localStorage", { value: {
    getItem: key => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, String(value)),
    removeItem: key => storage.delete(key),
  }});
  const now = Math.floor(Date.now() / 1000);
  const owner = "demo-01";
  const policy = {strategy_name: "稳健买入", target_balance: 300, max_discount: 0.78};
  const run = {account_id: owner, run_id: "sample", history_revision: "sample-v1", budget_minor: 30000,
    spent_minor: 9630, remaining_minor: 20370, count: 3, completed: false};
  const unknown = "未能确认该渠道的自动扣款资格，本次不创建订单";
  const previous = {state: "history_only", run_id: "", requires_authorization: true,
    history_revision: "demo-only", history_count: 4, history_archived_count: 0, history_total_minor: 13430};
  let scene = "scan";

  function status() {
    const active = scene === "scan" || scene === "preflight";
    return {
      operation_mode: "preview", read_only: true,
      status: active ? "running" : scene === "checkout" ? "error" : "stopped",
      step: active ? "STABILITY_CHECK" : "", pipeline_active: active,
      account_name: "示例账号 A", account_id: owner,
      account_region: {currency_code: "CNY", region_code: "CN", region_check_ok: true},
      steam_keepalive_enabled: true, steam_session_expires_at: now + 604800,
      buff_no_cookie: false, buy_run: scene === "legacy" ? previous : run,
      checkout: scene === "checkout" ? {order_tail: "000042", auto_check: true} : null,
      progress_done: 38, progress_total: 60, progress_item: "AK-47 | 青花瓷（略有磨损）",
      next_progress_item: "M4A1 消音型 | 氮化处理（崭新出厂）",
      scan_summary: scene === "legacy" ? {} : {
        started_at: now - 780, candidates: 60, checked: 38, passed: 6,
        reasons: {discount: 17, steam_volume: 8, stability: 5, sell_pressure: 2},
        payment_notice: scene === "preflight" ? unknown : "",
      },
    };
  }

  const items = [
    {id: 4, name: "USP 消音版 | 蓝图", state: "pending_receipt", cost_minor: 2340, purchased_at: now - 240},
    {id: 3, name: "格洛克 18 型 | 水灵", state: "holding", cost_minor: 1860, purchased_at: now - 360},
    {id: 2, name: "AK-47 | 墨岩", state: "active", cost_minor: 5430, purchased_at: now - 670,
      listing: {buyer_minor: 7400, seller_minor: 6435, activated_at: now - 180}},
    {id: 1, name: "AWP | 浮生如梦", state: "sold", cost_minor: 3800, purchased_at: now - 86400,
      settlement: {time_precision: "exact", sold_at: now - 900, detected_at: now - 840,
        amount_source: "steam_history", currency: "CNY", proceeds_minor: 4870}},
  ].map(row => ({...row, listing_count: row.listing || row.settlement ? 1 : 0,
                 assetid: row.state === "pending_receipt" ? "" : "demo-" + row.id}));
  const proceeds = {CNY: {proceeds_minor: 4870, count: 1}};
  const transactions = items.map((row, idx) => ({
    idx, db_id: row.id, account_id: owner, name: row.name, type: "purchase", assetid: row.assetid,
    state: row.state, price: row.cost_minor / 100, at: row.purchased_at, sold: !!row.settlement,
    pending_receipt: row.state === "pending_receipt", listing: !!row.listing,
    market_price: [32.5, 24.8, 74, 56][idx], current_market_price: [31, 24.9, 74, 56][idx],
  }));
  const buySteps = [
    ["buy.basic_candidate_filter", "成交量过滤", "steam_min_volume_24h", "最低日成交量", 200],
    ["guard.max_discount", "入场成本率", "max_discount", "入场成本率上限", 0.78],
    ["guard.target_balance", "预算保护", "target_balance", "买入预算（元）", 300],
  ];
  function trading(q) {
    const visible = items.filter(row => row.name.toLowerCase().includes((q.get("query") || "").toLowerCase()));
    const inRange = row => q.get("days") !== "1" || row.purchased_at > now - 86400;
    const matches = visible.filter(row => inRange(row) && (!q.get("status") || row.state === q.get("status")));
    const settlements = visible.filter(row => row.settlement);
    return {
      summary: {today_bought: 3, today_sold: 1, active: 1, repricing: 0, pending_confirmation: 0,
        attention: 0, today_cost_minor: 9630, today_proceeds_by_currency: proceeds},
      items: matches, total: matches.length, listings: visible.filter(row => row.listing),
      settlements, settlements_total: settlements.length,
      policy: {enabled: false, age_hours: 48, max_loss_percent: 5, min_change_percent: 3,
        min_change_minor: 30, last_check_at: now - 120, next_check_at: now + 480},
    };
  }
  const reads = {
    "runtime": {operation_mode: "preview", read_only: true, runtime: {can_launch_headful_browser: false}},
    "accounts": {current_id: "demo", accounts: [{id: "demo", display_name: "示例账号 A", steam_id: owner}]},
    "config": {revision: "demo-v1", buy_policy: policy, config: {
      iflow: {type: "swap", platforms: "BUFF", steam_min_volume_24h: 200},
      buff: {pay_method: "alipay"}, pipeline: {...policy, start_time_limit_enabled: true,
        start_time_hour: 8, end_time_hour: 22},
      system: {timezone: "Asia/Shanghai", timezone_offset_minutes: 480}, inventory: {refresh_seconds: 600},
    }},
    "stats": {holding_cost: 96.30, holding_count: 3, total_purchased: 38, sold_count: 1,
      proceeds_by_currency: proceeds, total_profit: 10.7, discount_ratio: 3800 / 4870,
      recent_purchases: transactions.slice(0, 3), last_purchase_at: now - 240},
    "auth/buff/session": {ok: true, session: {status: "valid", can_replace: false, checked_at: now - 120}},
    "proxy/config": {proxy_pool: {proxies: []}},
    "transactions": {current_account_id: owner, transactions, resell_ratio: 0.85},
    "market-prices": {prices: Object.fromEntries(transactions.map(t => [t.name, t.current_market_price]))},
    "inventory": {items: [], source: "cache"},
    "strategies": {active: {buy: "demo"}, templates: [], strategies: [
      {id: "demo", name: policy.strategy_name, strategy_type: "buy", origin: "system", readonly: true,
       description: "先核验成交量和成本率，买入不得超过本轮预算。",
       steps: buySteps.map(([module_id, , key, , value]) => ({module_id, enabled: true, params: {[key]: value}}))},
    ], modules: buySteps.map(([id, name, key, label, value]) =>
      ({id, name, strategy_type: "buy", params: [{key, label, type: "number", default: value}]}))},
    "strategy-decisions": {items: [], total: 0},
    "gift/current": {ok: true, account_id: owner, task: null},
    "gift/balance": {ok: true, balance_display: "¥48.70", balance_raw: 4870, currency_id: 23},
    "gift/friends": {ok: true, friends: []},
    "steam-deals": {games: [], items: [], total: 0},
    "steam-deals/status": {running: false},
    "steam_guard": {ok: false, error: "离线预览不读取令牌"},
    "log": {lines: [
      {id: 1, level: "info", t: now - 780, msg: "示例 · 开始扫描，共 60 件候选。"},
      {id: 2, level: "info", t: now - 240, msg: "示例 · 3 件已记账，1 件等待核实收货。"},
    ]},
  };
  const blocked = {ok: false, code: "PREVIEW_READ_ONLY", error: "离线预览不执行实际操作，也不会保存更改。"};
  const reply = (data, status = 200) => new Response(JSON.stringify(data),
    {status, headers: {"Content-Type": "application/json"}});
  async function mock(input, options = {}) {
    if ((options.method || "GET").toUpperCase() !== "GET" || typeof input !== "string" || !input.startsWith("/api/")) {
      return reply(blocked, 403);
    }
    const [path, query] = input.slice(5).split("?");
    if (path === "status") return reply(status());
    if (path === "strategies/runtime") return reply({pipeline_active: status().pipeline_active});
    if (path === "trading") return reply(trading(new URLSearchParams(query)));
    const row = items.find(r => path === "trading/items/" + r.id);
    if (row) {
      const events = [{occurred_at: row.purchased_at, message: "已核实付款", details: {cost_minor: row.cost_minor}}];
      if (row.settlement) events.push({occurred_at: row.settlement.sold_at, message: "已核实到账", details: row.settlement});
      if (row.listing) events.push({occurred_at: row.listing.activated_at, message: "已上架", details: row.listing});
      return reply({item: row, events});
    }
    return Object.hasOwn(reads, path) ? reply(reads[path]) : reply(blocked, 403);
  }
  Object.defineProperty(window, "fetch", {value: mock, writable: false, configurable: false});

  function block(event) {
    event.preventDefault();
    event.stopImmediatePropagation();
  }
  function explain(event) {
    block(event);
    window.toast?.("离线预览", blocked.error);
  }
  const sensitive = 'input[type=password],input[type=file],#buff-manual-form input,textarea,#account-form-overlay input,#proxy-add-user';
  const restricted = [
    'a:not([href^="#"])', '#btn-quit', '#btn-save-config', '#btn-add-purchase',
    '#btn-sync-sold', '#btn-repair-error', '#btn-data-init', '#btn-add-account', '[id^=btn-acc-]',
    '[id^=btn-buff-]', '[id^=btn-proxy-]', '#steam-token-circle', '#trading-sync', '#btn-gift-send',
    '[id*=import]', '[id*=export]', '#btn-clear-log', '[id^=steam-deals-][id$="-btn"]',
    '#strategy-btn-save', '#strategy-btn-activate', '#strategy-btn-delete', '[data-trading-verify]',
  ].join(",");
  const picker = () => document.getElementById("preview-scene");
  async function switchScene(next) {
    if (!await tabSwitch("auto")) {
      picker().value = scene;
      return;
    }
    scene = next;
    picker().value = next;
    // Suppress real task-transition notifications while switching sample data.
    lastStatus = status().status;
    await refreshStatus();
    document.getElementById("panel-auto").scrollTop = 0;
  }
  window.open = () => null;
  for (const event of ["drop", "dragover", "auxclick"]) window.addEventListener(event, block, true);
  window.addEventListener("submit", event => {
    if (event.target.id !== "decision-filters") explain(event);
  }, true);
  window.addEventListener("click", event => {
    const button = event.target.closest("#btn-start,#btn-stop");
    if (button) {
      block(event);
      if (scene === "scan" || scene === "preflight" || scene === "paused") {
        switchScene(button.id === "btn-stop" ? "paused" : "scan");
      }
    } else if (event.target.closest(restricted)) {
      explain(event);
    }
  }, true);
  document.addEventListener("DOMContentLoaded", () => {
    picker().addEventListener("change", e => switchScene(e.target.value));
    for (const field of document.querySelectorAll(sensitive)) {
      field.disabled = true;
      field.autocomplete = "off";
      field.placeholder = "离线预览不接收凭据或文件";
    }
    for (const link of document.querySelectorAll('a:not([href^="#"])')) link.removeAttribute("href");
  });
})();
