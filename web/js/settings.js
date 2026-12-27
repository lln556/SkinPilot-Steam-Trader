
let inventoryRefreshSeconds = 600;
let inventoryTimer = null;
let currentPriceRefreshMinutes = 10;
let currentPriceTimer = null;
function detectBrowserTimezone() {
  let name = "";
  try {
    name = Intl.DateTimeFormat().resolvedOptions().timeZone || "";
  } catch (_err) {
    name = "";
  }
  const offsetMinutes = -new Date().getTimezoneOffset();
  return {
    name,
    offsetMinutes: Number.isFinite(offsetMinutes)
      ? Math.trunc(offsetMinutes)
      : undefined,
  };
}
function browserTimezoneLabel(timezone = detectBrowserTimezone()) {
  const offset = timezone.offsetMinutes;
  const offsetLabel = Number.isFinite(offset)
    ? `UTC${offset >= 0 ? "+" : "-"}${String(Math.floor(Math.abs(offset) / 60)).padStart(2, "0")}:${String(Math.abs(offset) % 60).padStart(2, "0")}`
    : "UTC offset unavailable";
  return timezone.name ? `${timezone.name} (${offsetLabel})` : offsetLabel;
}
function _secretSentinel() {
  return typeof REDACTED_SECRET_SENTINEL !== "undefined" ? REDACTED_SECRET_SENTINEL : "••••••••";
}

function _applySecretInput(id, rawValue) {
  const node = el(id);
  if (!node) return;
  if (!node.dataset.defaultPlaceholder) {
    node.dataset.defaultPlaceholder = node.placeholder || "";
  }
  if (rawValue === _secretSentinel()) {
    node.value = "";
    node.dataset.configured = "1";
    node.placeholder = "已配置，留空保持不变";
  } else {
    node.value = rawValue ?? "";
    node.dataset.configured = "0";
    node.placeholder = node.dataset.defaultPlaceholder;
  }
}

function _readSecretInput(id) {
  const node = el(id);
  if (!node) return undefined;
  const val = node.value.trim();
  if (val === _secretSentinel()) return undefined;
  if (val === "" && node.dataset.configured === "1") return undefined;
  return val;
}

let settingsRevision = "";
const savedInputs = new Map();
let savedForm = null;
let savedPolicy = {};
let taskTimezone;
let configReadId = 0;

function managedSettings() {
  return document.documentElement?.hasAttribute?.("data-settings-editable");
}
function settingsReadOnly() {
  return !managedSettings() && inConsole();
}
function inConsole() {
  return document.documentElement?.hasAttribute?.("data-console");
}

// Use native disclosures, not a disabled picker or a second editable draft.
// Build the rows from the original options so business and console labels agree.
function showSavedChoices(select, savedValue) {
  if (!select || !settingsReadOnly()) return;
  const label = select.labels[0];
  const id = select.id + "-choices";
  let details = el(id);
  if (!details) {
    select.hidden = label.hidden = true;
    details = document.createElement("details");
    details.className = "saved-choices";
    details.id = id;
    const summary = document.createElement("summary");
    summary.append(label.textContent, document.createElement("strong"));
    details.append(summary, document.createElement("ul"));
    select.after(details);
  }
  const current = Array.from(select.options).find(option => option.value === savedValue);
  details.querySelector("strong").textContent = current?.textContent || "未确认";
  const list = details.querySelector("ul");
  list.replaceChildren();
  for (const option of select.options) {
    const item = document.createElement("li");
    item.textContent = option.textContent;
    if (option === current) {
      item.setAttribute("aria-current", "true");
      const badge = document.createElement("span");
      badge.textContent = "已保存";
      item.append(badge);
    }
    list.append(item);
  }
}

function configAvailability(ready) {
  el("config-warning")?.classList.toggle("hidden", ready);
  const save = el("btn-save-config");
  const readOnly = settingsReadOnly();
  if (save) save.disabled = readOnly || !ready;
  if (inConsole()) el("panel-settings")?.classList.toggle("settings-ready", ready);
  const synced = managedSettings() ? "默认设置已同步" : readOnly ? "以下为已保存设置 · 只读，可展开查看选项" : "设置已同步 · 预算在策略页管理";
  Dashboard.setText("settings-state", ready ? synced : "读取失败，请回任务页重新加载");
  Dashboard.renderButtons();
}

async function loadConfig({ preserveEdits = false } = {}) {
  const readId = ++configReadId;
  const originalRevision = settingsRevision;
  if (!preserveEdits) settingsRevision = "";
  Dashboard.renderButtons();
  try {
    const data = await fetchJson(API + "/config");
    if (readId !== configReadId) return;
    if (!data?.config || !data.revision || data.ok === false) {
      throw new Error(data?.error || "服务未提供有效配置版本，请刷新后重试");
    }
    if (preserveEdits && (settingsRevision !== originalRevision || hasConfigChanges())) {
      if (settingsRevision === originalRevision) {
        Dashboard.setText("settings-state", data.revision === originalRevision
          ? "有未保存的更改" : "其他页面已更新设置，请核对修改后重新加载。");
      }
      return;
    }
    applyConfig(data.config);
    savedForm = formToConfig();
    if (managedSettings()) document.querySelectorAll("#panel-settings input[type=number]")
      .forEach(n => savedInputs.set(n.id, n.value));
    savedPolicy = data.buy_policy || data.config.pipeline || {};
    settingsRevision = data.revision;
    configAvailability(true);
    if (Dashboard.lastStatus) Dashboard.renderRun(Dashboard.lastStatus);
  } catch (error) {
    if (readId === configReadId && !(preserveEdits && hasConfigChanges())) {
      settingsRevision = "";
      configAvailability(false);
    }
    throw error;
  }
}

function applyConfig(c) {
  const i = c.iflow || {};
  const b = c.buff || {};
  const p = c.pipeline || {};
  const s = c.stability || {};
  const inv = c.inventory || {};
  const sys = c.system || {};
  const gGames = el("cfg-games");
  if (gGames) gGames.value = i.type || i.games || "";
  const gPlatforms = el("cfg-platforms");
  if (gPlatforms) gPlatforms.value = i.platforms || "";
  const gSort = el("cfg-sort_by");
  if (gSort) gSort.value = i.sort_by || "";
  const gMinPrice = el("cfg-min_price");
  if (gMinPrice) gMinPrice.value = i.min_price ?? "";
  const gMaxPrice = el("cfg-max_price");
  if (gMaxPrice) gMaxPrice.value = i.max_price ?? "";
  const gMinVolume = el("cfg-min_volume");
  if (gMinVolume) gMinVolume.value = i.min_volume ?? "";
  const steamMinVolume = el("cfg-steam_min_volume_24h");
  if (steamMinVolume) steamMinVolume.value = i.steam_min_volume_24h ?? "";
  const gPay = el("cfg-pay_method");
  const payMethod = typeof b.pay_method === "string" ? b.pay_method.toLowerCase() : "";
  if (gPay) gPay.value = payMethod || (settingsReadOnly() ? "" : "wechat");
  showSavedChoices(gSort, i.sort_by);
  showSavedChoices(gPay, payMethod);
  const gTarget = el("cfg-target_balance");
  if (gTarget) gTarget.value = p.target_balance ?? "";
  const gMaxDisc = el("cfg-max_discount");
  if (gMaxDisc) gMaxDisc.value = p.max_discount ?? 0.8;
  const gHugeProfitOffset = el("cfg-huge_profit_offset");
  if (gHugeProfitOffset) gHugeProfitOffset.value = p.huge_profit_offset ?? "";
  const gIflowTopN = el("cfg-iflow_top_n");
  if (gIflowTopN) gIflowTopN.value = p.iflow_top_n ?? "";
  const gExclude = el("cfg-exclude_keywords");
  if (gExclude) gExclude.value = (p.exclude_keywords && p.exclude_keywords.length > 0 ? p.exclude_keywords : ["印花"]).join("\n");
  const gCv = el("cfg-cv_threshold");
  if (gCv) gCv.value = s.cv_threshold ?? "";
  const gR2 = el("cfg-r2_threshold");
  if (gR2) gR2.value = s.r2_threshold ?? "";
  const gPpCeil = el("cfg-price_percentile_ceil");
  if (gPpCeil) gPpCeil.value = s.price_percentile_ceil ?? "";
  const gR2Rising = el("cfg-r2_rising_threshold");
  if (gR2Rising) gR2Rising.value = s.r2_rising_threshold ?? "";
  const gSlopeCeil = el("cfg-slope_pct_ceil");
  if (gSlopeCeil) gSlopeCeil.value = s.slope_pct_ceil ?? "";
  const gMaCeil = el("cfg-ma_deviation_ceil");
  if (gMaCeil) gMaCeil.value = s.ma_deviation_ceil ?? "";
  const gLpMa30Ceil = el("cfg-last_price_ma30_ceil");
  if (gLpMa30Ceil) gLpMa30Ceil.value = s.last_price_ma30_ceil ?? "";
  const gSlopeFloor = el("cfg-slope_stable_floor");
  if (gSlopeFloor) gSlopeFloor.value = s.slope_stable_floor ?? "";
  const gPpRising = el("cfg-price_percentile_ceil_rising");
  if (gPpRising) gPpRising.value = s.price_percentile_ceil_rising ?? "";
  const gUseVwap = el("cfg-use_vwap");
  if (gUseVwap) gUseVwap.checked = s.use_vwap !== false;
  const gRetrySec = el("cfg-retry_interval_seconds");
  if (gRetrySec) gRetrySec.value = p.retry_interval_seconds ?? "";
  const verboseCb = el("cfg-verbose-debug");
  if (verboseCb) verboseCb.checked = !!p.verbose_debug;
  const steamListingsDebugCb = el("cfg-steam-listings-debug");
  if (steamListingsDebugCb) steamListingsDebugCb.checked = !!p.steam_listings_debug;
  const sellStrategy = el("cfg-sell_strategy");
  if (sellStrategy) sellStrategy.value = String(p.sell_strategy ?? 1);
  const sellOffset = el("cfg-sell_price_offset");
  if (sellOffset) sellOffset.value = p.sell_price_offset ?? "";
  const wallVol = el("cfg-sell_price_wall_volume");
  if (wallVol) wallVol.value = p.sell_price_wall_volume ?? "";
  const maxIgnore = el("cfg-sell_price_max_ignore_volume");
  if (maxIgnore) maxIgnore.value = p.sell_price_max_ignore_volume ?? "";
  const sellTrendDays = el("cfg-sell_trend_days");
  if (sellTrendDays) sellTrendDays.value = p.sell_trend_days ?? "";
  const maxListingsPerItem = el("cfg-max_listings_per_item");
  if (maxListingsPerItem) maxListingsPerItem.value = p.max_listings_per_item ?? "";
  const listingDelayEl = el("cfg-listing_delay_seconds");
  if (listingDelayEl) listingDelayEl.value = p.listing_delay_seconds ?? "";
  const resellRatioEl = el("cfg-resell_ratio");
  if (resellRatioEl) resellRatioEl.value = p.resell_ratio ?? "";
  const safeHardCap = el("cfg-safe_purchase_hard_qty_cap");
  if (safeHardCap) safeHardCap.value = p.safe_purchase_hard_qty_cap ?? "";
  const safeLiqRatio = el("cfg-safe_purchase_liquidity_ratio");
  if (safeLiqRatio) safeLiqRatio.value = p.safe_purchase_liquidity_ratio ?? "";
  const safeLowPriceThresh = el("cfg-safe_purchase_low_price_threshold");
  if (safeLowPriceThresh) safeLowPriceThresh.value = p.safe_purchase_low_price_threshold ?? "";
  const safeLowPricePenalty = el("cfg-safe_purchase_low_price_penalty");
  if (safeLowPricePenalty) safeLowPricePenalty.value = p.safe_purchase_low_price_penalty ?? "";
  const safeLowPriceCap = el("cfg-safe_purchase_low_price_hard_cap");
  if (safeLowPriceCap) safeLowPriceCap.value = p.safe_purchase_low_price_hard_cap ?? "";
  const sellPressureN = el("cfg-sell_pressure_orders_n");
  if (sellPressureN) sellPressureN.value = p.sell_pressure_orders_n ?? "";
  const sellPressureThresh = el("cfg-sell_pressure_threshold");
  if (sellPressureThresh) sellPressureThresh.value = p.sell_pressure_threshold ?? "";
  const currentPriceRefreshEl = el("cfg-current-price-refresh-minutes");
  if (currentPriceRefreshEl) currentPriceRefreshEl.value = p.current_price_refresh_minutes ?? "";
  currentPriceRefreshMinutes = parseInt(p.current_price_refresh_minutes, 10) || currentPriceRefreshMinutes || 10;
  const gStartTimeLimitEnabled = el("cfg-start-time-limit-enabled");
  if (gStartTimeLimitEnabled) gStartTimeLimitEnabled.checked = !!p.start_time_limit_enabled;
  const gStartTimeHour = el("cfg-start-time-hour");
  if (gStartTimeHour) gStartTimeHour.value = p.start_time_hour ?? "";
  const gEndTimeHour = el("cfg-end-time-hour");
  if (gEndTimeHour) gEndTimeHour.value = p.end_time_hour ?? "";
  taskTimezone = { name: sys.timezone, offsetMinutes: sys.timezone_offset_minutes };
  const timezoneDisplay = el("cfg-timezone-display");
  if (timezoneDisplay) {
    timezoneDisplay.textContent = `任务时区：${browserTimezoneLabel(taskTimezone)}`;
  }
  const invInput = el("cfg-inv-refresh");
  if (invInput) invInput.value = inv.refresh_seconds ?? "";
  inventoryRefreshSeconds = parseInt(inv.refresh_seconds, 10) || inventoryRefreshSeconds || 600;
  const n = c.notify || {};
  _applySecretInput("cfg-pushplus_token", n.pushplus_token);
  const gHoldingsReport = el("cfg-holdings_report_interval_hours");
  if (gHoldingsReport) gHoldingsReport.value = n.holdings_report_interval_hours ?? "";
  const gHoldingsThreshold = el("cfg-holdings_report_change_threshold_pct");
  if (gHoldingsThreshold) gHoldingsThreshold.value = n.holdings_report_change_threshold_pct ?? "";
  const gHoldingsDropEnabled = el("cfg-holdings-drop-enabled");
  if (gHoldingsDropEnabled) gHoldingsDropEnabled.checked = n.holdings_report_drop_enabled !== false;
  const sg = c.steam_guard || {};
  _applySecretInput("cfg-steam-shared-secret", sg.shared_secret);
  const sc = c.steam_confirm || {};
  const gAutoConfirm = el("cfg-steam-auto-confirm");
  if (gAutoConfirm) gAutoConfirm.checked = !!sc.enabled;
  _applySecretInput("cfg-steam-identity-secret", sc.identity_secret);
  _applySecretInput("cfg-steam-device-id", sc.device_id);
  const gFx = el("cfg-exchange-refresh-hours");
  if (gFx) gFx.value = sys.exchange_rate_refresh_hours ?? "";
  const gBuffKeepalive = el("cfg-buff-session-keepalive-enabled");
  if (gBuffKeepalive) gBuffKeepalive.checked = sys.buff_session_keepalive_enabled === true;
  const gKeepaliveHours = el("cfg-session-keepalive-hours");
  if (gKeepaliveHours) gKeepaliveHours.value = sys.session_keepalive_hours ?? 4;
  const gBuffCheckMinutes = el("cfg-buff-session-check-interval-minutes");
  if (gBuffCheckMinutes) gBuffCheckMinutes.value = sys.buff_session_check_interval_minutes ?? 60;
  const gUiScale = el("cfg-ui_scale");
  if (gUiScale) {
    gUiScale.value = Number(sys.ui_scale || 1).toFixed(1);
    Dashboard.applyScale();
    gUiScale.onchange = (e) => {
      Dashboard.applyScale();
    };
  }
  const sd = c.steam_deals || {};
  const gSdEnabled = el("cfg-steam-deals-enabled");
  if (gSdEnabled) gSdEnabled.checked = !!sd.enabled;
  const gSdRefresh = el("cfg-steam-deals-auto-refresh-days");
  if (gSdRefresh) gSdRefresh.value = sd.auto_refresh_days ?? "";
  const gSdGameThreads = el("cfg-steam-deals-game-threads");
  if (gSdGameThreads) gSdGameThreads.value = sd.max_game_threads ?? "";
  const gSdRegionThreads = el("cfg-steam-deals-region-threads");
  if (gSdRegionThreads) gSdRegionThreads.value = sd.max_region_threads ?? "";
  // 加载完成后刷新 UX 状态组件
  updateUXStatus(c);
}

function formToConfig() {
  const readNumberInput = (id) => {
    const node = el(id);
    if (!node) return undefined;
    const raw = String(node.value ?? "").trim();
    if (raw === "") return undefined;
    const value = Number(raw);
    return Number.isFinite(value) ? value : undefined;
  };
  const readIntInput = (id) => {
    const value = readNumberInput(id);
    return value === undefined ? undefined : Math.trunc(value);
  };
  return compactConfig({
    iflow: {
      type: el("cfg-games") ? el("cfg-games").value.trim() : undefined,
      platforms: el("cfg-platforms") ? el("cfg-platforms").value.trim() : undefined,
      sort_by: el("cfg-sort_by") ? el("cfg-sort_by").value.trim() : undefined,
      min_price: readNumberInput("cfg-min_price"),
      max_price: readNumberInput("cfg-max_price"),
      min_volume: readIntInput("cfg-min_volume"),
      steam_min_volume_24h: readIntInput("cfg-steam_min_volume_24h"),
    },
    buff: {
      pay_method: el("cfg-pay_method") ? el("cfg-pay_method").value : undefined,
    },
    pipeline: {
      target_balance: readNumberInput("cfg-target_balance"),
      max_discount: el("cfg-max_discount") ? parseFloat(el("cfg-max_discount").value) || undefined : undefined,
      huge_profit_offset: el("cfg-huge_profit_offset") ? parseFloat(el("cfg-huge_profit_offset").value) : undefined,
      iflow_top_n: el("cfg-iflow_top_n") ? parseInt(el("cfg-iflow_top_n").value, 10) || undefined : undefined,
      retry_interval_seconds: el("cfg-retry_interval_seconds") ? parseInt(el("cfg-retry_interval_seconds").value, 10) || undefined : undefined,
      exclude_keywords: el("cfg-exclude_keywords") ? Array.from(
        new Set(
          (el("cfg-exclude_keywords").value || "")
            .split(/\n/)
            .map((s) => s.trim())
            .filter(Boolean)
        )
      ) : undefined,
      verbose_debug: el("cfg-verbose-debug") ? el("cfg-verbose-debug").checked : false,
      steam_listings_debug: el("cfg-steam-listings-debug") ? el("cfg-steam-listings-debug").checked : false,
      sell_strategy: el("cfg-sell_strategy") ? parseInt(el("cfg-sell_strategy").value, 10) || 1 : undefined,
      sell_price_offset: el("cfg-sell_price_offset") ? parseFloat(el("cfg-sell_price_offset").value) || 0 : undefined,
      sell_price_wall_volume: el("cfg-sell_price_wall_volume") ? parseInt(el("cfg-sell_price_wall_volume").value, 10) : undefined,
      sell_price_max_ignore_volume: el("cfg-sell_price_max_ignore_volume") ? parseInt(el("cfg-sell_price_max_ignore_volume").value, 10) : undefined,
      sell_trend_days: el("cfg-sell_trend_days") ? parseInt(el("cfg-sell_trend_days").value, 10) || undefined : undefined,
      max_listings_per_item: el("cfg-max_listings_per_item") ? parseInt(el("cfg-max_listings_per_item").value, 10) || undefined : undefined,
      listing_delay_seconds: el("cfg-listing_delay_seconds") ? parseInt(el("cfg-listing_delay_seconds").value, 10) || undefined : undefined,
      resell_ratio: el("cfg-resell_ratio") ? parseFloat(el("cfg-resell_ratio").value) || undefined : undefined,
      safe_purchase_hard_qty_cap: el("cfg-safe_purchase_hard_qty_cap") ? parseInt(el("cfg-safe_purchase_hard_qty_cap").value, 10) : undefined,
      safe_purchase_liquidity_ratio: el("cfg-safe_purchase_liquidity_ratio") ? parseFloat(el("cfg-safe_purchase_liquidity_ratio").value) : undefined,
      safe_purchase_low_price_threshold: el("cfg-safe_purchase_low_price_threshold") ? parseFloat(el("cfg-safe_purchase_low_price_threshold").value) : undefined,
      safe_purchase_low_price_penalty: el("cfg-safe_purchase_low_price_penalty") ? parseFloat(el("cfg-safe_purchase_low_price_penalty").value) : undefined,
      safe_purchase_low_price_hard_cap: el("cfg-safe_purchase_low_price_hard_cap") ? parseInt(el("cfg-safe_purchase_low_price_hard_cap").value, 10) : undefined,
      sell_pressure_orders_n: el("cfg-sell_pressure_orders_n") ? parseInt(el("cfg-sell_pressure_orders_n").value, 10) : undefined,
      sell_pressure_threshold: el("cfg-sell_pressure_threshold") ? parseFloat(el("cfg-sell_pressure_threshold").value) : undefined,
      current_price_refresh_minutes: el("cfg-current-price-refresh-minutes") ? parseInt(el("cfg-current-price-refresh-minutes").value, 10) || undefined : undefined,
      start_time_limit_enabled: !!el("cfg-start-time-limit-enabled")?.checked,
      start_time_hour: el("cfg-start-time-hour") ? (parseInt(el("cfg-start-time-hour").value, 10) >= 0 && parseInt(el("cfg-start-time-hour").value, 10) <= 23 ? parseInt(el("cfg-start-time-hour").value, 10) : undefined) : undefined,
      end_time_hour: el("cfg-end-time-hour") ? (parseInt(el("cfg-end-time-hour").value, 10) >= 0 && parseInt(el("cfg-end-time-hour").value, 10) <= 23 ? parseInt(el("cfg-end-time-hour").value, 10) : undefined) : undefined,
    },
    stability: {
      cv_threshold: el("cfg-cv_threshold") ? parseFloat(el("cfg-cv_threshold").value) || undefined : undefined,
      r2_threshold: el("cfg-r2_threshold") ? parseFloat(el("cfg-r2_threshold").value) || undefined : undefined,
      price_percentile_ceil: el("cfg-price_percentile_ceil") ? parseFloat(el("cfg-price_percentile_ceil").value) : undefined,
      r2_rising_threshold: el("cfg-r2_rising_threshold") ? parseFloat(el("cfg-r2_rising_threshold").value) : undefined,
      slope_pct_ceil: el("cfg-slope_pct_ceil") ? parseFloat(el("cfg-slope_pct_ceil").value) : undefined,
      ma_deviation_ceil: el("cfg-ma_deviation_ceil") ? parseFloat(el("cfg-ma_deviation_ceil").value) : undefined,
      last_price_ma30_ceil: el("cfg-last_price_ma30_ceil") ? parseFloat(el("cfg-last_price_ma30_ceil").value) : undefined,
      slope_stable_floor: el("cfg-slope_stable_floor") ? parseFloat(el("cfg-slope_stable_floor").value) : undefined,
      price_percentile_ceil_rising: el("cfg-price_percentile_ceil_rising") ? parseFloat(el("cfg-price_percentile_ceil_rising").value) : undefined,
      use_vwap: el("cfg-use_vwap") ? el("cfg-use_vwap").checked : undefined,
    },
    inventory: {
      refresh_seconds: el("cfg-inv-refresh") ? parseInt(el("cfg-inv-refresh").value, 10) || undefined : undefined,
    },
    notify: {
      pushplus_token: _readSecretInput("cfg-pushplus_token"),
      holdings_report_interval_hours: el("cfg-holdings_report_interval_hours") ? parseInt(el("cfg-holdings_report_interval_hours").value, 10) : undefined,
      holdings_report_change_threshold_pct: el("cfg-holdings_report_change_threshold_pct") ? parseFloat(el("cfg-holdings_report_change_threshold_pct").value) : undefined,
      holdings_report_drop_enabled: el("cfg-holdings-drop-enabled") ? !!el("cfg-holdings-drop-enabled").checked : undefined,
    },
    steam_guard: {
      shared_secret: _readSecretInput("cfg-steam-shared-secret"),
    },
    steam_confirm: {
      enabled: !!el("cfg-steam-auto-confirm")?.checked,
      identity_secret: _readSecretInput("cfg-steam-identity-secret"),
      device_id: _readSecretInput("cfg-steam-device-id"),
    },
    system: {
      exchange_rate_refresh_hours: el("cfg-exchange-refresh-hours") ? readNumberInput("cfg-exchange-refresh-hours") : undefined,
      buff_session_keepalive_enabled: !!el("cfg-buff-session-keepalive-enabled")?.checked,
      session_keepalive_hours: readNumberInput("cfg-session-keepalive-hours"),
      buff_session_check_interval_minutes: readIntInput("cfg-buff-session-check-interval-minutes"),
      timezone: taskTimezone?.name,
      timezone_offset_minutes: taskTimezone?.offsetMinutes,
      ui_scale: el("cfg-ui_scale") ? el("cfg-ui_scale").value : undefined,
    },
    steam_deals: {
      enabled: !!el("cfg-steam-deals-enabled")?.checked,
      auto_refresh_days: el("cfg-steam-deals-auto-refresh-days") ? readIntInput("cfg-steam-deals-auto-refresh-days") : undefined,
      max_game_threads: el("cfg-steam-deals-game-threads") ? parseInt(el("cfg-steam-deals-game-threads").value, 10) || undefined : undefined,
      max_region_threads: el("cfg-steam-deals-region-threads") ? parseInt(el("cfg-steam-deals-region-threads").value, 10) || undefined : undefined,
    },
  });
}
function compactConfig(value) {
  if (Array.isArray(value)) return value.map(compactConfig);
  if (value && typeof value === "object") {
    const out = {};
    Object.entries(value).forEach(([key, val]) => {
      if (val === undefined) return;
      const cleaned = compactConfig(val);
      if (cleaned && typeof cleaned === "object" && !Array.isArray(cleaned) && Object.keys(cleaned).length === 0) return;
      out[key] = cleaned;
    });
    return out;
  }
  return value;
}
function changedSettings(form) {
  const patch = {};
  for (const [section, values] of Object.entries(form)) {
    for (const [key, value] of Object.entries(values)) {
      if (JSON.stringify(value) !== JSON.stringify(savedForm?.[section]?.[key])) {
        (patch[section] ??= {})[key] = value;
      }
    }
  }
  return patch;
}

function hasConfigChanges() {
  return savedForm && Object.keys(changedSettings(formToConfig())).length > 0;
}

function reloadCleanConfig() {
  if (!hasConfigChanges()) {
    return loadConfig({ preserveEdits: true }).catch(e => toast("配置暂不可用", e.message));
  }
}

async function saveConfigFromForm() {
  if (settingsReadOnly()) throw new Error("当前控制台仅可查看已保存设置");
  if (!settingsRevision || !savedForm) throw new Error("请重新加载设置");
  if (managedSettings()) {
    for (const field of document.querySelectorAll('#panel-settings input:not(:disabled)')) {
      if (!field.reportValidity()) throw new Error("请检查标记的设置");
      if (field.type === "number" && !field.value && savedInputs.get(field.id)) {
        field.focus();
        throw new Error("请填写数值，不能留空");
      }
    }
  }
  const snapshot = formToConfig();
  const patch = changedSettings(snapshot);
  if (!Object.keys(patch).length) return false;
  const button = el("btn-save-config");
  if (button) button.disabled = true;
  try {
    const saved = await fetchJson(API + "/config", {
      method: "POST",
      headers: managedSettings() ? {"X-Workspace-Action": "settings"} : {},
      body: JSON.stringify({ config: patch, revision: settingsRevision }),
    });
    if (!saved.ok || !saved.revision) throw new Error(saved.error || "配置写入失败");
    settingsRevision = saved.revision;
    savedForm = snapshot;
    if (!hasConfigChanges()) await loadConfig({ preserveEdits: true });
    if (!inConsole()) setupInventoryAutoRefresh();
  } finally {
    if (button) button.disabled = !settingsRevision;
  }
}

async function confirmNewRound(status, limit) {
  const run = status.buy_run;
  const account = status.account_name ? status.account_name + "（Steam " + status.account_id + "）" : "Steam " + status.account_id;
  const strategy = savedPolicy.strategy_name || savedPolicy.strategy_id || "当前策略";
  const amount = "¥" + Dashboard.money(limit / 100);
  const grant = account + " 将按「" + strategy + "」启动新一轮，新增买入上限 " + amount + "，不抵扣历史支出。";
  if (!run.requires_authorization) {
    return appConfirm(
      "上轮已购 ¥" + Dashboard.money(run.spent_minor / 100) + "。历史交易记录保留。\n" + grant,
      { title: "确认重新授权预算？", danger: true, confirmText: "开启并运行" },
    );
  }

  const typed = await appModal({
    title: "单独授权新一轮买入？",
    variant: "warning",
    message: "全部账号历史记录 " + run.history_count + " 笔（含归档 " + run.history_archived_count +
      " 笔），账面 " + Dashboard.historyTotal(run) + "。旧轮剩余额度未知，这不是续跑。\n" +
      grant + "\n存在重复买入风险。请先核账，确认旧任务已停止且没有未决订单。如需降低上限，请取消并修改策略。",
    input: { label: "输入新一轮上限（元，须与策略一致）" },
    actions: [
      { label: "取消", value: false, kind: "secondary" },
      { label: "授权并启动", value: true, kind: "danger" },
    ],
    onOpen(dialog) {
      const field = dialog.querySelector(".app-modal-input");
      const confirm = dialog.querySelector(".btn-danger");
      field.inputMode = "decimal";
      confirm.disabled = true;
      field.addEventListener("input", () => { confirm.disabled = Dashboard.budgetMinor(field.value) !== limit; });
      // Enter in the amount field alone is not authorization to start buying.
      field.addEventListener("keydown", e => { if (e.key === "Enter") e.stopPropagation(); });
    },
  });
  return Dashboard.budgetMinor(typed) === limit;
}

async function startPipeline(newRound = false) {
  const status = Dashboard.lastStatus;
  const button = el(newRound ? "btn-new-round" : "btn-start");
  if (Dashboard.actionPending || button?.disabled || !Dashboard.canStart()) return;
  if (!newRound && status.buy_run?.requires_authorization) return;
  if (hasConfigChanges()) {
    toast("设置尚未保存", "请先保存设置，再启动任务。");
    await tabSwitch("settings");
    return;
  }
  const payload = {
    revision: settingsRevision, account_id: status.account_id,
    expected_run_id: status.buy_run?.run_id || "", new_round: newRound,
  };
  Dashboard.actionPending = true;
  Dashboard.renderButtons();
  try {
    if (newRound) {
      const limit = Dashboard.budgetMinor(savedPolicy.target_balance);
      const historyRevision = status.buy_run?.history_revision;
      if (!historyRevision || !await confirmNewRound(status, limit)) return;
      const latest = Dashboard.lastStatus;
      if (!Dashboard.canStart() || hasConfigChanges() || payload.revision !== settingsRevision ||
          payload.account_id !== latest.account_id || historyRevision !== latest.buy_run?.history_revision ||
          limit !== Dashboard.budgetMinor(savedPolicy.target_balance)) {
        toast("未启动", "账号、策略或买入状态已变化，请核对后重新授权。");
        return;
      }
      payload.confirmed_budget_minor = limit;
      payload.expected_history_revision = historyRevision;
    }
    const result = await fetchJson(API + "/pipeline/start", {
      method: "POST", body: JSON.stringify(payload),
    });
    if (!result.ok) {
      if (result.code === "STALE_CONFIG") await reloadCleanConfig();
      toast("未启动", result.error || "请检查当前账号与任务状态");
    }
  } catch (e) {
    toast("未能确认启动结果", e.message || "请先查看任务状态，不要重复启动");
  } finally {
    Dashboard.actionPending = false;
    await refreshStatus();
    Dashboard.renderButtons();
  }
}
async function stopPipeline() {
  if (Dashboard.actionPending || el("btn-stop")?.disabled) return;
  Dashboard.actionPending = true;
  Dashboard.renderButtons();
  try {
    await fetchJson(API + "/pipeline/stop", { method: "POST" });
    toast("停止请求已发送");
    refreshStatus();
  } catch (e) {
    toast("停止失败", e.message || "请稍后再试");
  } finally {
    Dashboard.actionPending = false;
    await refreshStatus();
    Dashboard.renderButtons();
  }
}
async function exportConfig() {
  try {
    // 优先用后端直接下载（适合内置浏览器，后端设置 Content-Disposition: attachment）
    const a = document.createElement("a");
    a.href = API + "/export_full/download";
    a.target = "_blank";
    document.body.appendChild(a);
    a.click();
    a.remove();
    toast("已导出完整数据", "配置、账号、交易、凭证、操作记录");
  } catch (e) {
    toast("导出失败", e.message || "请稍后再试");
  }
}
function isFullBackup(json) {
  return json && (typeof json.version === "number" || json.app_config != null || json.credentials != null || json.transactions != null || json.accounts != null);
}
async function importConfigFromFile(file) {
  if (!file) return;
  try {
    const text = await file.text();
    const json = JSON.parse(text);
    if (isFullBackup(json)) {
      const r = await fetchJson(API + "/import_full", { method: "POST", body: JSON.stringify(json) });
      if (!r.ok) throw new Error(r.error || "导入失败");
      await loadConfig();
      await refreshTransactions();
      await refreshAccounts();
      logLines = [];
      const out = el("log-output");
      if (out) out.dataset.lastIndex = "0";
      await refreshLog();
      toast("已恢复完整数据", "配置、账号、交易、凭证、操作记录");
    } else {
      if (!settingsRevision) throw new Error("请先重新加载设置");
      const saved = await fetchJson(API + "/config", {
        method: "POST", body: JSON.stringify({ config: json, revision: settingsRevision }),
      });
      if (!saved.ok) throw new Error(saved.error || "配置导入失败");
      await loadConfig();
      toast("已导入配置", "仅应用配置已写入");
    }
  } catch (e) {
    toast("导入失败", e.message || "请确认 JSON 格式正确");
  } finally {
    const input = el("cfg-import-file");
    if (input) input.value = "";
  }
}
function setupInventoryAutoRefresh() {
  if (inventoryTimer) {
    clearInterval(inventoryTimer);
    inventoryTimer = null;
  }
  if (currentPriceTimer) {
    clearInterval(currentPriceTimer);
    currentPriceTimer = null;
  }
  if (inventoryRefreshSeconds && inventoryRefreshSeconds > 0) {
    inventoryTimer = setInterval(() => {
      if (el("panel-inventory")?.classList.contains("active") && !document.hidden) refreshInventory(true);
    }, inventoryRefreshSeconds * 1000);
  }
  if (currentPriceRefreshMinutes && currentPriceRefreshMinutes > 0) {
    currentPriceTimer = setInterval(() => {
      if (el("panel-purchases")?.classList.contains("active") && !document.hidden) refreshMarketPrices();
    }, currentPriceRefreshMinutes * 60 * 1000);
  }
}

// ---- 配置完整性检查 & 新手引导向导 ----
const WIZARD_SKIP_KEY = "aetherswap_onboard_skip";

async function checkAndShowOnboardingWizard() {
  if (inConsole()) return false;
  if (localStorage.getItem(WIZARD_SKIP_KEY) === "1") return false;
  const status = await fetchJson(API + "/status");
  if (!status || status.pipeline_active || status.checkout || (status.account_id && !status.buff_no_cookie)) return false;
  const overlay = el("onboard-wizard-overlay");
  if (!overlay) return false;
  const hasSteam = !!status.account_id;
  el("onboard-steam").classList.toggle("done", hasSteam);
  el("wizard-btn-next").textContent = hasSteam ? "连接 BUFF" : "验证 Steam 账号";
  function closeWizard() {
    if (el("wizard-no-remind").checked) localStorage.setItem(WIZARD_SKIP_KEY, "1");
    closeNativeDialog(overlay);
  }
  el("wizard-btn-next").onclick = async () => {
    closeWizard();
    if (hasSteam) await Dashboard.openConnection();
    else await tabSwitch("accounts");
  };
  el("wizard-btn-skip").onclick = closeWizard;
  openNativeDialog(overlay);
  const wizRestoreBtn = el("wiz-restore-btn");
  const wizRestoreFile = el("wiz-restore-file");
  const wizRestoreStatus = el("wiz-restore-status");
  if (wizRestoreBtn && wizRestoreFile) {
    wizRestoreBtn.onclick = () => wizRestoreFile.click();
    wizRestoreFile.onchange = async () => {
      const file = wizRestoreFile.files && wizRestoreFile.files[0];
      if (!file) return;
      wizRestoreBtn.disabled = true;
      if (wizRestoreStatus) { wizRestoreStatus.style.display = "block"; wizRestoreStatus.textContent = "⏳ 正在导入，请稍候…"; wizRestoreStatus.style.color = "var(--text-muted,#aaa)"; }
      try {
        const text = await file.text();
        const json = JSON.parse(text);
        if (!isFullBackup(json)) throw new Error("所选文件不是完整备份，请确认文件正确");
        if (!await appConfirm("恢复将替换已有设置、账号和交易记录。确认已备份当前数据？", { title: "恢复完整备份", danger: true })) {
          wizRestoreBtn.disabled = false;
          wizRestoreStatus.textContent = "";
          return;
        }
        const r = await fetchJson(API + "/import_full", { method: "POST", body: JSON.stringify(json) });
        if (!r.ok) throw new Error(r.error || "导入失败");
        if (wizRestoreStatus) { wizRestoreStatus.textContent = "数据已恢复！正在刷新…"; wizRestoreStatus.style.color = "var(--success-text)"; }
        await loadConfig();
        try { await refreshTransactions(); } catch { }
        try { await refreshAccounts(); } catch { }
        try { logLines = []; const out = el("log-output"); if (out) out.dataset.lastIndex = "0"; await refreshLog(); } catch { }
        toast("已从备份恢复全部数据", "配置、账号、交易记录均已导入");
        setTimeout(() => closeWizard(null), 900);
      } catch (e) {
        if (wizRestoreStatus) { wizRestoreStatus.textContent = e.message || "导入失败，请确认 JSON 格式正确"; wizRestoreStatus.style.color = "var(--danger-text)"; }
        wizRestoreBtn.disabled = false;
      } finally {
        wizRestoreFile.value = "";
      }
    };
  }

  return true;
}

async function updateUXStatus(cfg) {
  let accounts = [];
  try {
    const d = await fetchJson(API + "/accounts");
    accounts = d.accounts || [];
  } catch (e) { }
  updateNavBadges(cfg, accounts);
}

function updateNavBadges(cfg, accounts) {
  const sg = cfg.steam_guard || {};
  const sc = cfg.steam_confirm || {};
  const n = cfg.notify || {};
  const configOk = !sc.enabled || (sg.shared_secret && sc.identity_secret);
  const accountOk = accounts.length > 0;

  const badgeSettings = el("nav-badge-settings");
  if (badgeSettings) badgeSettings.classList.toggle("hidden", !!configOk);

  const badgeAccounts = el("nav-badge-accounts");
  if (badgeAccounts) badgeAccounts.classList.toggle("hidden", accountOk);
}

function bindUXEvents() {
  if (inConsole()) {
    const protectedFields = managedSettings()
      ? "#panel-settings .protected-setting input"
      : "#panel-settings :is(input, select, textarea):not(#workspace-theme)";
    document.querySelectorAll(protectedFields + ", #trading-policy-form input")
      .forEach(field => { field.disabled = true; });
  }
  el("panel-settings")?.addEventListener("input", event => {
    if (settingsReadOnly() || event.target.id === "workspace-theme") return;
    if (settingsRevision) Dashboard.setText("settings-state", hasConfigChanges() ? "有未保存的更改" : "设置已同步");
  });
  const aguClose = el("btn-agu-close");
  if (aguClose) {
    aguClose.addEventListener("click", () => {
      const callout = el("accounts-guide-callout");
      if (callout) callout.classList.add("hidden");
    });
  }
}
