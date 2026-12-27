const MAX_LOG_LINES = 2000;
let logLines = [];
let debugPaused = false;
let logRefreshInFlight = false;
let autoScroll = (localStorage.getItem('autoScroll') || '1') === '1';

function hasLogFilter() {
  const q = (el("log-search")?.value || "").trim();
  const lv = el("log-level")?.value || "all";
  return !!q || lv !== "all";
}

function _levelClass(level) {
  if (level === "error") return "log-line-error";
  if (level === "warn") return "log-line-warn";
  if (level === "debug") return "log-line-debug";
  return "log-line-info";
}

function _fmtTime(t) {
  if (t == null) return "";
  const d = new Date(t * 1000);
  return d.toTimeString().slice(0, 8);
}

function _lineToHtml(x) {
  const cls = _levelClass(x.level || "info");
  const time = _fmtTime(x.t);
  const txt = `${time} [${x.level || "info"}] ${x.msg || ""}`;
  return `<span class="${cls}">${escapeHtml(txt)}</span>`;
}

function renderLogFull() {
  const out = el("log-output");
  if (!out) return;
  const q = (el("log-search")?.value || "").trim().toLowerCase();
  const lv = el("log-level")?.value || "all";
  const filtered = logLines.filter((x) => {
    if (lv !== "all" && (x.level || "info") !== lv) return false;
    if (!q) return true;
    const s = `[${x.level || "info"}] ${x.msg || ""}`.toLowerCase();
    return s.includes(q);
  });
  out.innerHTML = filtered.map(_lineToHtml).join("\n") + (filtered.length ? "\n" : "");
  if (autoScroll) out.scrollTop = out.scrollHeight;
}

async function refreshLog() {
  if (document.documentElement.hasAttribute("data-operations")) return loadEvents();
  if (debugPaused || logRefreshInFlight) return;
  const out = el("log-output");
  if (!out) return;
  logRefreshInFlight = true;
  const since = (out.dataset.lastIndex || "0") | 0;
  try {
    const d = await fetchJson(API + "/log?since=" + since);
    const rawLines = d.lines || [];
    const currentSince = (out.dataset.lastIndex || "0") | 0;
    const lines = rawLines.filter((l) => !l.id || l.id > currentSince);
    if (!lines.length) return;
    lines.forEach((l) => {
      logLines.push({ t: l.t, level: l.level || "info", msg: l.msg || "", id: l.id });
    });
    const trimmed = logLines.length > MAX_LOG_LINES;
    if (trimmed) {
      logLines = logLines.slice(-MAX_LOG_LINES);
    }
    const nextSince = Math.max(currentSince, ...lines.map((l) => l.id || 0));
    out.dataset.lastIndex = String(nextSince);
    _updateBadge();
    if (hasLogFilter() || trimmed) {
      renderLogFull();
    } else {
      const frag = document.createDocumentFragment();
      lines.forEach((l, i) => {
        if (i > 0) frag.appendChild(document.createTextNode("\n"));
        const span = document.createElement("span");
        span.className = _levelClass(l.level || "info");
        span.textContent = `${_fmtTime(l.t)} [${l.level || "info"}] ${l.msg || ""}`;
        frag.appendChild(span);
      });
      frag.appendChild(document.createTextNode("\n"));
      out.appendChild(frag);
      if (autoScroll) out.scrollTop = out.scrollHeight;
    }
  } catch {
  } finally {
    logRefreshInFlight = false;
  }
}

async function clearLog() {
  try {
    await fetch(API + "/log/clear", { method: "POST" });
    logLines = [];
    const out = el("log-output");
    if (out) {
      out.replaceChildren();
      out.dataset.lastIndex = "0";
    }
    _updateBadge();
    toast("日志已清空");
  } catch (e) {
    toast("清空失败", e.message || "请稍后再试", 3500, "error");
  }
}

function _updatePauseBtn() {
  const b = el("btn-toggle-pause");
  if (!b) return;
  const svgHtml = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" aria-hidden="true"><rect x="6" y="4" width="4" height="16"/><rect x="14" y="4" width="4" height="16"/></svg>';
  const playHtml = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" aria-hidden="true"><polygon points="5 3 19 12 5 21 5 3"/></svg>';
  b.innerHTML = `${debugPaused ? playHtml : svgHtml} ${debugPaused ? '继续' : '暂停'}`;
}

function _updateScrollBtn() {
  const b = el("btn-toggle-scroll");
  if (!b) return;
  const svgHtml = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" aria-hidden="true"><polyline points="17 11 12 6 7 11"/><polyline points="17 18 12 13 7 18"/></svg>';
  b.innerHTML = `${svgHtml} 自动滚动：${autoScroll ? '开' : '关'}`;
}

function _updateBadge() {
  const badge = el("log-count-badge");
  if (badge) badge.textContent = logLines.length + ' 行';
}

function togglePause() {
  debugPaused = !debugPaused;
  _updatePauseBtn();
  toast(debugPaused ? "已暂停刷新" : "已继续刷新");
}

function toggleAutoScroll() {
  autoScroll = !autoScroll;
  localStorage.setItem("autoScroll", autoScroll ? "1" : "0");
  _updateScrollBtn();
  toast("自动滚动", autoScroll ? "开启" : "关闭");
}

function downloadLog() {
  const blob = new Blob([
    logLines.map((x) => `${_fmtTime(x.t)} [${x.level || "info"}] ${x.msg || ""}`).join("\n") + "\n",
  ], { type: "text/plain;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `log_${new Date().toISOString().replace(/[:.]/g, "-").slice(0, 19)}.txt`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
  toast("已下载日志");
}

async function exportLog() {
  try {
    const r = await fetch(API + "/log/export", { method: "POST" });
    const d = await r.json();
    if (d.ok) {
      toast("日志已导出", `已保存 ${d.lines} 行 → ${d.path}`, 3500, "success");
    } else {
      toast("导出失败", d.error || "请稍后再试", 3500, "error");
    }
  } catch (e) {
    toast("导出失败", e.message || "请稍后再试", 3500, "error");
  }
}

// Managed observations use their own cursor. Never mix them with local debug messages.
const eventView = { request: 0, paused: false, rows: [], filter: "" };
let operatorBusy = false;

function renderManagedActions(info, buy, connected) {
  const tools = el("managed-tools");
  if (!tools) return;
  tools.hidden = !buy && !info?.paused;
  const button = el("operator-task");
  const resume = !!info?.paused;
  const action = resume ? "resume" : "stop";
  const available = connected && info?.action === action && !!info.token &&
    (resume ? ["stale", "stopped"].includes(buy?.phase) :
      ["scanning", "waiting"].includes(buy?.phase) && info.remaining_minor === buy.remaining_minor);
  button.disabled = operatorBusy || !available;
  button.textContent = operatorBusy ? "正在处理…" : resume ? "继续本轮买入" : "停止本轮买入";
  button.dataset.action = action;
  if (connected && resume && ["stale", "stopped"].includes(buy?.phase)) {
    Dashboard.setText("task-stage", "本轮买入已停止");
    Dashboard.setText("task-hint", "仅可按原策略继续，剩余额度 ¥" + Dashboard.money(info.remaining_minor / 100));
    Dashboard.releaseNotice("托管任务", "买入已停止，存量资产独立管理。");
  }
  const note = available ? (resume ? "不会开启新预算。" : "仅停止买入，保留本轮剩余额度。")
    : !connected ? "连接中断，请等待状态恢复。"
    : resume && info.not_before > Date.now()/1000 ? "最早可继续：" + Dashboard.date(info.not_before)
    : ["ordering", "reconciling"].includes(buy?.phase) ? "订单处理中，核对完成前不可操作。"
    : "当前不可操作，请查看运行日志。";
  Dashboard.setText("operator-note", note);
}

async function requestManagedAction() {
  const info = Dashboard.lastStatus?.operator;
  const button = el("operator-task");
  if (!info?.token || operatorBusy || button.disabled || info.action !== button.dataset.action) return;
  const resume = info.action === "resume";
  const remaining = "¥" + Dashboard.money(info.remaining_minor / 100);
  const accepted = await appConfirm(resume
    ? "本轮将继续按原策略和支付宝自动扣款，最多使用剩余 " + remaining + "，不增加预算。保存的默认设置不会替换本轮参数。"
    : "停止新增买入，保留本轮剩余 " + remaining + "。已提交的订单不会撤销，收货与资产管理不受影响。",
    {title: resume ? "继续本轮买入？" : "停止本轮买入？", danger: true,
     confirmText: resume ? "确认继续" : "确认停止"});
  if (!accepted || operatorBusy) return;
  if (button.disabled || info.token !== Dashboard.lastStatus?.operator?.token) {
    toast("状态已更新，请重新确认");
    return;
  }
  operatorBusy = true;
  button.disabled = true;
  button.textContent = "正在处理…";
  try {
    const result = await fetchJson(API + "/managed/action", {method:"POST",
      headers: {"X-Workspace-Action": "task"}, body: JSON.stringify({action:info.action,token:info.token})});
    if (!result.ok) throw new Error();
    toast(resume ? "已提交继续请求，等待后台核验" : "本轮买入已停止");
  } catch {
    toast("操作未确认", "请先核对最新状态和订单，不要重复提交。", 6000, "error");
  } finally {
    operatorBusy = false;
    await refreshStatus();
  }
}

function eventRow(row) {
  const item = document.createElement("li");
  item.dataset.level = row.level;
  const time = document.createElement("time");
  time.dateTime = new Date(row.t * 1000).toISOString();
  time.textContent = Dashboard.date(row.t);
  const badge = document.createElement("strong");
  badge.textContent = ({info:"信息",warn:"提醒",error:"异常"})[row.level] || "状态";
  const text = document.createElement("p");
  text.textContent = row.msg + (row.next_scan_at && row.phase === "waiting"
    ? " · 下次扫描不早于 " + Dashboard.date(row.next_scan_at) : "");
  item.append(badge, time, text);
  return item;
}

async function loadEvents(mode = "auto") {
  const list = el("event-list");
  if (!list || (mode === "auto" && (eventView.paused || list.parentElement.scrollTop > 8))) return;
  const filter = new URLSearchParams({q:el("event-query").value.trim(),level:el("event-level").value});
  const hours = Number(el("event-period").value);
  const key = filter.toString() + ":" + hours;
  const reset = mode === "reset" || eventView.filter !== key;
  const request = ++eventView.request;
  const previous = eventView.rows;
  if (hours) filter.set("after", Math.floor(Date.now()/1000)-3600*hours);
  if (!reset && previous.length && mode === "more") filter.set("before", previous.at(-1).id);
  if (reset) {
    list.parentElement.scrollTop = 0;
    list.replaceChildren();
    el("event-more").hidden = true;
    Dashboard.setText("event-summary", "正在读取记录…");
  }
  try {
    const result = await fetchJson(API + "/log?" + filter);
    if (request !== eventView.request) return;
    if (!Array.isArray(result.lines)) throw new Error();
    const rows = result.lines;
    const more = mode === "more" && !reset;
    eventView.rows = more ? previous.concat(rows) : rows;
    eventView.filter = key;
    if (more) list.append(...rows.map(eventRow));
    else list.replaceChildren(...rows.map(eventRow));
    el("event-more").hidden = !result.more;
    if (more) setEventPaused(true);
    Dashboard.setText("event-summary", eventView.rows.length ?
      "已显示 " + eventView.rows.length + " 条 · 最新在前" : "没有匹配记录，请调整筛选");
  } catch {
    if (request === eventView.request) Dashboard.setText("event-summary", "读取失败，请点击刷新");
  }
}

function setEventPaused(value) {
  eventView.paused = value;
  Dashboard.setText("event-live", value ? "恢复刷新" : "暂停刷新");
}

if (document.documentElement.hasAttribute("data-operations")) {
  el("run-events").hidden = false;
  el("operator-task").addEventListener("click", requestManagedAction);
  el("event-query").addEventListener("input", debounce(() => loadEvents("reset"), 250));
  for (const key of ["event-period","event-level"]) el(key).addEventListener("change", () => loadEvents("reset"));
  el("event-more").addEventListener("click", () => loadEvents("more"));
  el("event-refresh").addEventListener("click", () => loadEvents("reset"));
  el("event-live").addEventListener("click", () => {
    setEventPaused(!eventView.paused);
    if (!eventView.paused) loadEvents("reset");
  });
}
