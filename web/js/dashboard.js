const Dashboard = {
  actionPending: false,
  connected: false,
  lastStatus: null,
  actionTarget: "",
  setText(target, text) {
    const node = typeof target === "string" ? el(target) : target;
    if (node && node.textContent !== text) node.textContent = text;
  },
  money(value) {
    return Number.isFinite(Number(value)) && value != null
      ? Number(value).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : "—";
  },
  date(value) {
    return value ? new Date(Number(value) * 1000).toLocaleString("zh-CN", { hour12: false }) : "暂无记录";
  },
  connection(ok) {
    this.connected = ok;
    el("dashboard-connection")?.classList.toggle("hidden", ok);
    if (!ok) {
      const managed = this.managedStatus(this.lastStatus);
      const buy = this.continuationStatus(this.lastStatus);
      if (managed || buy) {
        this.renderRun(this.lastStatus);
        this.renderManagedSnapshot(managed || {}, buy);
      }
      this.setText("status-text", "连接中断");
      this.setText("status-text-inline", "连接中断");
      const pill = el("status-pill");
      pill?.classList.remove("status-running", "status-idle", "status-stopped");
      pill?.classList.add("status-error");
    }
    this.renderButtons();
  },
  budgetMinor(value) {
    const match = /^(\d+)(?:\.(\d{1,2}))?$/.exec(String(value).trim());
    if (!match) return NaN;
    const minor = Number(match[1] + (match[2] || "").padEnd(2, "0"));
    return Number.isSafeInteger(minor) ? minor : NaN;
  },
  historyTotal(history) {
    const minor = history.history_total_minor;
    return Number.isSafeInteger(minor) && minor >= 0 ? "¥" + this.money(minor / 100) : "金额待核";
  },
  canStart() {
    const d = this.lastStatus;
    return this.connected && d?.operation_mode !== "console" && !!settingsRevision && !!d?.account_id && !d.pipeline_active &&
      d.status !== "running" && !d.config_error && !d.checkout && !d.steam_auth_expired &&
      !d.buff_auth_expired && !d.buff_no_cookie && !d.buff_verification_required &&
      this.budgetMinor(savedPolicy.target_balance) > 0;
  },
  renderButtons() {
    const d = this.lastStatus;
    const active = d && (d.pipeline_active || d.status === "running");
    const stopping = active && d.status === "stopped";
    const start = el("btn-start");
    const stop = el("btn-stop");
    const round = el("btn-new-round");
    const run = d?.buy_run;
    const available = this.canStart() && !this.actionPending;
    const newOnly = run && (!run.run_id || run.requires_authorization || run.completed || run.remaining_minor <= 0 ||
      run.account_id !== d.account_id || this.budgetMinor(savedPolicy.target_balance) <= run.spent_minor);
    if (start) {
      start.disabled = !available || !!newOnly;
      start.classList.toggle("hidden", !!active || !!newOnly);
      this.setTextLabel(start, this.actionPending ? "请稍候…" : run && !newOnly ? "继续本轮" : "启动任务");
    }
    if (round) {
      round.hidden = d?.operation_mode === "console" || !run || !!active || !!d?.checkout;
      round.disabled = !available || !run?.history_revision;
      this.setTextLabel(round, run?.requires_authorization ? "单独授权新一轮 ↗" : "开启新一轮 ↗");
    }
    if (stop) {
      stop.disabled = this.actionPending || !active || stopping;
      stop.classList.toggle("hidden", !active);
      stop.textContent = stopping ? "正在停止…" : "停止运行";
    }
  },
  setTextLabel(button, text) {
    const label = button.querySelector(".btn-label") || button;
    if (label.textContent !== text) label.textContent = text;
  },
  managedStatus(d) {
    const m = d?.managed;
    if (d?.operation_mode !== "console" || !m || typeof m !== "object" || Array.isArray(m)) return null;
    // Losing the console connection tells us nothing about the worker's own heartbeat.
    return this.connected ? m : {};
  },
  buyPhases: {
    checking: "买入核验中", scanning: "买入扫描中", waiting: "买入等待中",
    ordering: "买入下单中", reconciling: "买入对账中", blocked: "买入受阻",
    stopped: "买入已停止", completed: "本轮买入已结束", stale: "买入状态待刷新",
  },
  buyReasons: {
    none: "", auth: "登录或账号绑定待核实", risk: "需要平台安全验证",
    cooldown: "等待限流冷却", pending: "原订单待核对，请勿重复下单",
    unknown: "交易结果未知，请勿重复下单", preview: "下单预检未通过",
    ledger: "账本待核实", unavailable: "数据暂不可用", no_match: "本轮暂无符合条件的物品",
    budget: "已达预算限制",
  },
  continuationStatus(d) {
    if (d?.operation_mode !== "console" || d.continuation == null) return null;
    const b = d.continuation;
    const valid = this.connected && typeof b.phase === "string" && b.phase !== "stale" &&
      Object.hasOwn(this.buyPhases, b.phase) && typeof b.reason === "string" && Object.hasOwn(this.buyReasons, b.reason) &&
      ["budget_minor", "spent_minor", "remaining_minor", "count", "candidates", "checked", "passed",
       "next_scan_at", "retry_interval", "ttl_ms"].every(k => Number.isSafeInteger(b[k]) && b[k] >= 0) &&
      b.budget_minor > 0 && b.remaining_minor === b.budget_minor - b.spent_minor &&
      b.count <= b.spent_minor && !!b.count === !!b.spent_minor &&
      b.passed <= b.checked && b.checked <= b.candidates && b.retry_interval > 0 && b.retry_interval <= 86400 &&
      [b.max_discount, b.max_final_cost_ratio].every(n => Number.isFinite(n) && n > 0 && n <= 1) &&
      b.ttl_ms > 0 && b.ttl_ms <= 90000;
    return valid ? b : {phase: "stale"};
  },
  releaseNotice(title, detail) {
    const notice = el("release-notice");
    this.setText(notice?.querySelector("strong"), title);
    this.setText(notice?.querySelector("span"), detail);
  },
  managedTime(value) {
    return Number.isSafeInteger(value) && value > 0 && value <= 8640000000000 ? this.date(value) : "";
  },
  showProgress(done, total) {
    el("task-progress")?.classList.toggle("hidden", !total);
    if (!total) return;
    this.setText("task-progress-count", `已检查 ${done} / ${total} 件`);
    this.setText("task-progress-percent", Math.floor(done * 100 / total) + "%");
    const bar = el("task-progress-bar");
    if (bar) {
      bar.max = total;
      bar.value = done;
      bar.setAttribute?.("aria-valuetext", `已检查 ${done} 件，共 ${total} 件`);
    }
  },
  renderManagedRun(m, history, buy) {
    const editable = document.documentElement?.hasAttribute?.("data-settings-editable");
    const worker = buy ? "卖出后台" : "独立后台";
    let stage = worker + "状态待核实";
    switch (m.phase) {
      case "checking": stage = worker + "核验中"; break;
      case "running": stage = worker + "运行中"; break;
      case "blocked": stage = worker + "受阻"; break;
      case "stopped": stage = worker + "已停止"; break;
      case "stale": stage = worker + "心跳失联，状态待核实"; break;
    }
    // main.js renders the local buy pipeline first. Its stopped state isn't the worker's status.
    if (this.connected) {
      this.setText("status-text", editable ? "托管" : "只读");
      this.setText("status-text-inline", editable ? "托管" : "只读");
    }
    const details = [];
    const state = el("task-state");
    if (buy) {
      const label = this.buyPhases[buy.phase];
      const saleIssue = m.phase === "running" && (m.confirmation_blocked === true
        ? "卖出上架确认待核实" : m.sale_blocked === true ? "卖出上架受阻" : "");
      this.releaseNotice(editable ? "后台任务" : "工作台只读", label + " · " + (saleIssue || stage));
      this.setText("task-stage", label);
      if (buy.phase === "scanning") details.push(buy.candidates ? "通过筛选 " + buy.passed + " 件" : "正在获取候选物品");
      this.setText("task-state", "受管买入");
      if (state?.dataset) state.dataset.state = ["blocked", "waiting", "stale"].includes(buy.phase)
        ? "waiting" : ["stopped", "completed"].includes(buy.phase) ? "idle" : "running";
      if (buy.phase === "stale") details.push("买入心跳或账本待核实");
      else if (this.buyReasons[buy.reason]) details.push(this.buyReasons[buy.reason]);
      else if (["ordering", "reconciling"].includes(buy.phase)) details.push("扣款结果待核实");
      const next = buy.phase === "waiting" && this.managedTime(buy.next_scan_at);
      if (next) details.push("下次扫描不早于 " + next);
      if (!saleIssue) details.push(stage);
    } else {
      this.releaseNotice(editable ? "后台任务" : "工作台只读", stage + "。存量资产管理与行情初筛独立于工作台，买入和自动调价已关闭。");
      this.setText("task-state", "买入关闭");
      if (state?.dataset) state.dataset.state = "idle";
      this.setText("task-stage", stage);
    }
    if (m.phase === "running") {
      const at = this.managedTime(m.market_at);
      if (m.market_ok === true && at) {
        details.push("上次市场核验通过 · " + at);
        if (Number.isSafeInteger(m.owned) && m.owned >= 0) details.push("本轮匹配 " + m.owned + " 件");
        if (m.sale_blocked === false && m.confirmation_blocked !== true &&
            Number.isSafeInteger(m.eligible) && m.eligible >= 0) {
          details.push(m.eligible ? "可上架 " + m.eligible + " 件" : "暂无可上架资产");
        }
      } else {
        details.push("市场状态未核实");
      }
      if (m.sale_blocked === true) details.push("上架受阻");
      if (Number.isSafeInteger(m.submitted) && m.submitted > 0) {
        details.push("已提交上架 " + m.submitted + " 件，不代表成交");
      }
      if (Number.isSafeInteger(m.confirmed) && m.confirmed > 0) {
        details.push("Steam 已接受 " + m.confirmed + " 件上架确认请求，不代表在售或成交");
      }
      if (m.confirmation_blocked === true) details.push("上架确认待核实，不重试");
    }
    if (!buy) details.push(history ? "旧轮额度未交接，不会自动续买" : "未授权自动买入或调价");
    this.setText("task-hint", details.join("。") + "。");
  },
  renderManagedSnapshot(m, buy) {
    if (buy) this.renderContinuationScan(buy);
    else this.renderManagedScan(m);
    // Only a dated market check is known; neither platform's current login is verified here.
    const running = m.phase === "running";
    const at = running && typeof m.market_ok === "boolean" && this.managedTime(m.market_at);
    this.setText("health-steam", at ? (m.market_ok ? "上次市场核验通过" : "上次市场核验未通过") : "待核实");
    const needsCheck = buy && ["auth", "risk"].includes(buy.reason);
    this.setText("health-buff", needsCheck ? this.buyReasons[buy.reason] : !buy && running ? "未持续核验" : "待核实");
    el("health-steam")?.classList.toggle("text-bad", !!at && !m.market_ok);
    el("health-buff")?.classList.toggle("text-bad", !!needsCheck);
    const steam = at ? "Steam 市场核验时间：" + at + "，不代表当前登录有效。" : "Steam 市场核验结果待核实。";
    this.setText("health-session-note", steam + (buy ? "工作台不检测 BUFF 登录。" : "BUFF 登录未持续核验。"));
  },
  renderContinuationScan(buy) {
    const fresh = buy.phase !== "stale";
    for (const key of ["candidates", "checked", "passed"]) this.setText("scan-" + key, fresh ? String(buy[key]) : "—");
    this.setText("scan-started", !fresh ? "待刷新" : buy.phase === "scanning" ? "扫描中" : "最近上报");
    this.setText("scan-summary-hint", fresh ? "通过筛选不代表已下单或扣款。" : "买入筛选结果待核实。");
    const percent = n => Number((100 * n).toFixed(2)) + "%";
    this.setText("scan-reasons", fresh ? "入场比例上限 " + percent(buy.max_discount) +
      " · 最终成本率上限 " + percent(buy.max_final_cost_ratio) : "");
  },
  renderContinuationBudget(buy) {
    const fresh = buy.phase !== "stale";
    const currency = v => "¥" + this.money(v / 100);
    const pct = fresh ? buy.spent_minor * 100 / buy.budget_minor : 0;
    this.setText("budget-title", "本轮买入 · 已记账");
    this.setText("run-spent", fresh ? currency(buy.spent_minor) : "—");
    this.setText("run-budget", fresh ? "/ " + currency(buy.budget_minor) : "");
    this.setText("run-count", fresh ? buy.count + " 笔" : "—");
    this.setText("run-remaining", fresh ? "账面剩余 " + currency(buy.remaining_minor) : "额度待刷新");
    this.setText("run-percent", fresh ? pct.toFixed(1) + "%" : "");
    this.setText("run-cap", fresh ? "按本轮账本统计，剩余不代表可下单金额" : "等待心跳与账本一致");
    const meter = el("run-meter");
    if (meter) { meter.hidden = !fresh; meter.value = pct; }
  },
  renderManagedScan(m) {
    // Only the worker's own current watch is authoritative, not a copied scan_summary.
    const watch = m.phase === "running" ? m.watch : null;
    const at = this.managedTime(watch?.started_at);
    const keys = ["candidates", "checked", "passed"];
    const valid = at && ["waiting", "filtered", "empty"].includes(watch.state) &&
      keys.every(key => Number.isSafeInteger(watch[key]) && watch[key] >= 0) &&
      watch.passed <= watch.checked && watch.checked <= watch.candidates;
    for (const key of keys) this.setText("scan-" + key, valid ? String(watch[key]) : "—");
    this.setText("scan-started", valid ? at + " 开始" : "暂无有效结果");
    let hint = "初筛结果待核实";
    if (watch?.state === "error") hint = "行情初筛失败";
    else if (watch?.state === "waiting") hint = valid ? "等待下一轮初筛" : "等待行情初筛";
    else if (valid) hint = watch.state === "empty" ? "本轮行情为空" : "本轮行情初筛完成";
    this.setText("scan-summary-hint", hint + "。初筛不代表成交，不会自动买入。");
    const limits = [];
    const percent = n => Number((100 * n).toFixed(2)) + "%";
    const isRatio = n => Number.isFinite(n) && n > 0 && n <= 1;
    if (isRatio(watch?.max_discount)) {
      limits.push("入场比例上限 " + percent(watch.max_discount));
    }
    if (isRatio(watch?.max_final_cost_ratio)) {
      limits.push("最终成本率上限 " + percent(watch.max_final_cost_ratio) + "（初筛未核验）");
    }
    this.setText("scan-reasons", limits.join(" · "));
  },
  renderRun(d) {
    const managed = this.managedStatus(d);
    const buy = this.continuationStatus(d);
    const history = d.buy_run?.requires_authorization ? d.buy_run : null;
    const run = history ? null : d.buy_run;
    const live = d.buy_policy;
    const strategy = live || (managed || buy ? {} : savedPolicy);
    const account = buy ? (buy.phase === "stale" ? "待核实" : "与账本一致") : d.account_name || d.account_id || "未连接";
    this.setText("operator-name", account);
    this.setText("operator-initial", account.slice(0, 1).toUpperCase());
    this.setText("run-account", account);
    this.setText(el("run-strategy")?.closest?.("dd")?.previousElementSibling, managed && !buy ? "行情策略" : "买入策略");
    this.setText(el("run-schedule")?.closest?.("dd")?.previousElementSibling,
      buy ? "扫描间隔" : managed ? "初筛间隔" : "运行时段");
    if (buy) {
      this.setText("run-strategy", buy.phase === "stale" ? "—" : "原策略 · 第2套");
      this.setText("run-schedule", buy.phase === "stale" ? "—" : buy.retry_interval + " 秒");
    } else if (managed) {
      const watch = managed.phase === "running" ? managed.watch : null;
      const name = watch && live?.strategy_name;
      this.setText("run-strategy", typeof name === "string" && name.trim() ? name : "—");
      const interval = watch?.retry_interval;
      this.setText("run-schedule", Number.isSafeInteger(interval) && interval > 0 ? interval + " 秒" : "—");
    } else {
      const strategyName = strategy.strategy_name || strategy.strategy_id || "查看策略";
      this.setText("run-strategy", strategy.pending ? strategyName + " · 待切换" : strategyName);
      const schedule = live?.schedule || savedForm?.pipeline || {};
      const hours = h => String(h ?? 0).padStart(2, "0") + ":00";
      const timezone = schedule.timezone || savedForm?.system?.timezone || "";
      this.setText("run-schedule", schedule.start_time_limit_enabled
        ? hours(schedule.start_time_hour) + "–" + hours(schedule.end_time_hour) + " " + timezone
        : "全天运行");
    }
    const spent = run?.spent_minor ?? 0;
    const configured = this.budgetMinor(strategy.target_balance);
    const meter = el("run-meter");
    if (meter && !buy) meter.hidden = !!history || !!managed;
    if (buy) {
      this.renderContinuationBudget(buy);
    } else if (history) {
      this.setText("budget-title", "账面买入 · 全部账号");
      this.setText("run-spent", this.historyTotal(history));
      this.setText("run-budget", "");
      this.setText("run-count", (history.history_count ?? "—") + " 笔");
      this.setText("run-remaining", "旧轮剩余额度未知");
      this.setText("run-percent", "");
      this.setText("run-cap", "含归档 " + (history.history_archived_count ?? "—") + " 笔，未扣除取消订单");
      if (d.operation_mode !== "console") {
        this.setText("task-stage", d.pipeline_active || d.status === "running"
          ? "任务尚未停止，旧轮无法核实" : "旧轮无法核实，已停买");
        this.setText("task-hint", "旧轮起点和剩余额度无法核实，不能续跑。下方账号、策略和时段是当前设置，不代表旧轮。");
      }
    } else if (managed) {
      this.setText("budget-title", "买入预算");
      this.setText("run-spent", "—");
      this.setText("run-budget", "");
      this.setText("run-count", "买入关闭");
      this.setText("run-remaining", "未授权买入");
      this.setText("run-percent", "");
      this.setText("run-cap", "行情初筛不使用买入预算");
    } else {
      const ceiling = run?.budget_minor ?? configured;
      const budget = Number.isFinite(configured) && !run?.completed && (!run || run.account_id === d.account_id)
        ? Math.min(ceiling, configured) : ceiling;
      const valid = Number.isFinite(budget) && budget >= 0;
      const pct = budget > 0 ? spent * 100 / budget : 0;
      const currency = v => "¥" + this.money(v / 100);
      this.setText("budget-title", run?.completed ? "上轮已购" : run ? "本轮已购" : "买入预算");
      this.setText("run-spent", run ? currency(spent) : valid ? currency(budget) : "—");
      this.setText("run-budget", run && valid ? "/ " + currency(budget) : "");
      this.setText("run-count", run ? run.count + " 笔" : "待启动");
      this.setText("run-remaining", run?.completed ? "上轮已结束" :
        run && run.account_id !== d.account_id ? "不可跨账号续跑" :
        valid ? "可用 " + currency(Math.max(0, budget - spent)) : "尚未读取预算");
      this.setText("run-percent", valid ? pct.toFixed(1) + "%" : "—");
      if (meter) meter.value = Math.min(100, pct);
      const cost = Number(strategy.max_discount);
      this.setText("run-cap", cost > 0 ? "入场成本率 < " + Number((cost * 100).toFixed(2)) + "%" : "未设置入场成本率");
    }
    let reason = "", remedy = "", target = "";
    if (d.operation_mode === "console") {
      const progress = buy?.phase === "scanning" || buy?.phase === "waiting";
      this.showProgress(progress ? buy.checked : 0, progress ? buy.candidates : 0);
      if (managed || buy) {
        this.renderManagedRun(managed || {}, history, buy);
      } else {
        this.releaseNotice("只读模式", "交易与后台同步已暂停。可查看交易、持有记录和历史策略判断。");
        this.setText("task-stage", "交易已暂停");
        this.setText("task-hint", history
          ? "旧轮额度未交接，不会自动续买。下方策略和时段为已保存设置。"
          : "当前只读，不会自动买入、报价、收货、上架或调价。");
        this.setText("task-state", "只读");
        if (!run && !history) {
          this.setText("run-remaining", "未授权买入");
          this.setText("run-count", "已暂停");
        }
      }
      if (document.documentElement?.hasAttribute?.("data-operations")) {
        renderManagedActions(d.operator, buy, this.connected);
      } else {
        reason = "历史记录可在交易中心逐笔核对。"; remedy = "查看交易"; target = "purchase-history";
      }
    } else if (d.checkout) {
      const { order_tail: tail, next_check_at: next, auto_check: auto } = d.checkout;
      const ref = typeof tail === "string" && /^[\w-]{1,6}$/.test(tail) ? " · 尾号 " + tail : "";
      const blocked = d.buff_auth_expired || d.buff_verification_required || d.buff_no_cookie;
      const unknownWrite = ["intent_prepared", "write_result_unknown", "shipping_reminder_unknown"].includes(d.checkout.stage) ||
        ["BUFF_WRITE_RESULT_UNKNOWN", "BUFF_POST_COMMIT_WRITE_UNKNOWN"].includes(d.step);
      const waiting = Number.isFinite(next) && next > Date.now() / 1000;
      const cooling = (waiting || !next) && ["BUFF_RATE_LIMITED", "BUFF_RATE_LIMIT_WAIT", "BUFF_COOLING_DOWN"].includes(d.step);
      const until = waiting ? formatTimeHHMM(new Date(next * 1000)) : "";
      let title = "交易已保护", hint = "写入结果尚未核实，禁止重复下单。";
      reason = waiting ? "核对冷却至 " + until : "已暂停新买入";
      remedy = "查看日志"; target = "debug";
      if (blocked) {
        hint = "请先验证 BUFF 登录和账号绑定。原订单已保留，禁止重复下单。";
        reason = d.buff_verification_required ? "需完成平台安全验证。" : "BUFF 会话不可用。";
        remedy = "检查连接"; target = "buff";
      } else if (d.step === "BUFF_REQUEST_BLOCKED") {
        hint = "BUFF 请求已暂停。原订单已保留，禁止重复下单。";
      } else if (!unknownWrite) {
        const retryable = auto === true && d.checkout.review_code !== "PAY_CHANNEL_CONFLICT";
        if (retryable) {
          title = waiting ? "等待核对原订单" : "核对原订单";
          hint = "后台核实自动扣款。确认前不会创建新订单。";
          if (waiting) reason = "下次核对不早于 " + until;
        }
        if (retryable && cooling) {
          title = "等待 BUFF 冷却";
          hint = "原订单已保留，不会重复下单。";
        } else if (d.checkout.review_code === "CHARGE_UNVERIFIED") {
          const action = retryable ? "后台将自动复查原订单" :
            auto === false ? "复查已停止，保留原订单" : "复查状态未知，保留原订单";
          hint = "历史订单含费总价为空，本地无法核实实扣金额。" + action + "，不会重复下单。";
        } else if (retryable && d.checkout.review_code === "SELL_LINK_UNVERIFIED") {
          hint = "平台未提供可核验的卖单号。保留原订单，不会重复下单。";
        } else if (retryable && d.checkout.review_code === "PAY_CHANNEL_UNVERIFIED") {
          hint = "平台未提供可核验的支付渠道。保留原订单，不会重复下单。";
        } else if (d.checkout.review_code === "PAY_CHANNEL_CONFLICT") {
          hint = "支付渠道与原请求不符，已保留原订单，不会重复下单。";
        }
      }
      this.setText("task-stage", title + ref);
      this.setText("task-hint", hint);
    } else if (!d.account_id || d.steam_auth_expired) {
      reason = d.account_id ? "Steam 登录已过期。" : "先验证要交易的 Steam 账号。";
      remedy = "管理账号"; target = "accounts";
    } else if (d.buff_auth_expired || d.buff_no_cookie || d.buff_verification_required) {
      reason = d.buff_verification_required ? "需完成平台安全验证。" : "需要核验 BUFF 登录和绑定账号。";
      remedy = "检查连接"; target = "buff";
    } else if (settingsRevision && !(this.budgetMinor(savedPolicy.target_balance) > 0)) {
      reason = "买入预算为零或无效，不会发起交易。"; remedy = "修改策略"; target = "strategies";
    } else if (history) {
      reason = "请先核账并确认旧任务已停止。"; remedy = "核对历史"; target = "purchase-history";
    } else if (run && !d.pipeline_active && (run.completed || run.remaining_minor <= 0 ||
        run.account_id !== d.account_id || configured <= spent)) {
      this.setText("task-stage", run.account_id !== d.account_id ? "本轮属于其他账号" : "本轮已结束");
      this.setText("task-hint", "继续买入需确认新一轮预算，不会自动重置已购金额。");
    } else if (d.status === "error") {
      reason = "请查看最近的运行记录。"; remedy = "查看日志"; target = "debug";
    } else if (d.status === "stopped" && !d.pipeline_active && run) {
      this.setText("task-hint", "继续本轮只使用剩余额度，不重置已购金额。");
    }
    this.actionTarget = target;
    const block = el("task-blocker");
    if (block) block.hidden = !reason;
    this.setText("task-blocker-text", reason);
    this.setText("task-remedy", remedy);
  },
  async openConnection() {
    if (!await tabSwitch("auto")) return;
    const details = el("buff-session-card");
    details.open = true;
    details.querySelector("summary").focus();
    details.scrollIntoView({ block: "nearest" });
  },
  renderScan(d) {
    const scan = d.scan_summary || {};
    const started = !!scan.started_at;
    this.setText("scan-started", started ? new Date(scan.started_at * 1000).toLocaleTimeString("zh-CN", { hour12: false }) + " 开始" : "等待扫描");
    for (const key of ["candidates", "checked", "passed"]) this.setText("scan-" + key, started ? String(scan[key] || 0) : "—");
    this.setText("scan-summary-hint", !started ? "启动任务后显示本轮筛选结果。" :
      "通过筛选后仍需核对下单条件，不代表已购买。" + (d.status !== "running" ? " 当前保留最近一轮结果。" : ""));
    const reasons = { steam_volume: "Steam 近 24 小时成交量不足", steam_volume_missing: "Steam 近 24 小时成交量无法核验", discount: "成本率超过阈值", stability: "价格稳定性未通过", sell_pressure: "卖压过高", market_data: "卖单数据暂不可用", history_data: "历史数据不足或异常", custom_module: "策略模块未通过", buff_precheck: "BUFF 实时预检未通过" };
    const list = el("scan-reasons");
    if (list) {
      list.replaceChildren();
      const entries = Object.entries(scan.reasons || {}).filter(([, count]) => count > 0).sort((a, b) => b[1] - a[1]);
      for (const [reason, count] of entries) {
        const row = document.createElement("div");
        const label = document.createElement("span"); label.textContent = reasons[reason] || "其他条件未通过";
        const value = document.createElement("strong"); value.textContent = String(count);
        const line = document.createElement("span");
        line.className = "reason-fill";
        line.style.width = Math.min(100, 100 * count / Math.max(1, scan.checked)) + "%";
        row.append(label, value, line); list.append(row);
      }
      if (!entries.length) {
        const hint = document.createElement("p"); hint.className = "dashboard-meta";
        hint.textContent = started ? "暂无未通过记录，检查结果会持续更新。" : "这里会汇总每件候选的最终筛选结果。";
        list.append(hint);
      }
    }
  },
  renderStatus(d) {
    this.lastStatus = d;
    this.connection(true);
    const managed = this.managedStatus(d);
    const buy = this.continuationStatus(d);
    // Polling pauses in a hidden tab. Expire the observation, not the independent sale report.
    if (this.buyExpiry != null) clearTimeout(this.buyExpiry);
    if (buy?.ttl_ms) {
      this.buyExpiry = setTimeout(() => {
        if (this.lastStatus !== d || !this.connected) return;
        const stale = {phase: "stale"};
        this.lastStatus = {...d, continuation: stale};
        this.renderRun(this.lastStatus);
        this.renderManagedSnapshot(managed || {}, stale);
      }, buy.ttl_ms);
    }
    this.setText("scan-title", buy ? "买入筛选" : managed ? "行情初筛" : "筛选结果");
    const labels = managed && !buy ? ["行情去重数", "基础筛选数", "符合入场比例数"] : ["候选物品", "已完成检查", "通过筛选"];
    ["candidates", "checked", "passed"].forEach((key, i) => {
      this.setText(el("scan-" + key)?.nextElementSibling, labels[i]);
    });
    const region = d.account_region || {};
    this.setText("health-region", region.region_check_ok ? [region.currency_code, region.region_code].filter(Boolean).join(" / ") : "地区尚未确认");
    if (managed || buy) {
      this.renderManagedSnapshot(managed || {}, buy);
      return;
    }
    this.renderScan(d);
    const expiry = d.steam_session_expires_at;
    this.setText("health-session-note", d.steam_keepalive_enabled
      ? "会话接近到期时自动续期；需要重新登录时会提示。"
      : "自动续期未启用，请留意会话到期时间。");
    const expired = d.steam_auth_expired || (expiry && expiry * 1000 <= Date.now());
    this.setText("health-steam", expired ? "需要重新登录" : expiry ? "令牌到期 " + this.date(expiry) : "尚未取得有效期");
    el("health-steam")?.classList.toggle("text-bad", !!expired);
    const buffNeedsAction = d.buff_auth_expired || d.buff_verification_required || d.buff_no_cookie;
    this.setText("health-buff", d.buff_verification_required ? "需要安全验证" : d.buff_auth_expired ? "需要重新登录" : d.buff_no_cookie ? "尚未配置" : "凭据已配置");
    el("health-buff")?.classList.toggle("text-bad", !!buffNeedsAction);
    if (d.operation_mode === "console") {
      this.setText("health-buff", "暂停检测");
      this.setText("health-steam", "暂停检测");
      this.setText("health-session-note", "平台会话未连接，不会自动续期。");
      this.setText("scan-started", "扫描暂停");
      this.setText("scan-summary-hint", "可在策略中心查看上次扫描的检查记录。");
      return;
    }
    window.BuffSession?.refreshCachedSession?.();
  },
  renderStats(s) {
    this.setText("stat-holding-cost", this.money(s.holding_cost));
    this.setText("stat-holding-count", (s.holding_count || 0) + " 件 · 含待收货");
    this.setText("stat-total-purchased", this.money(s.total_purchased));
    this.setText("stat-sold-count", `已售 ${s.sold_count || 0} 件 · 含已归档成交`);
    const amounts = Object.entries(s.proceeds_by_currency || {}).sort(([a], [b]) => a.localeCompare(b));
    this.setText("stat-proceeds", amounts.map(([currency, group]) => {
      const notes = [];
      if (group.estimated_count) notes.push(`${group.estimated_count} 笔历史估算`);
      if (group.unknown_count) notes.push(`${group.unknown_count} 笔金额未知`);
      return `${currency} ${group.unknown_count ? "已知到账" : "到账"} ${this.money(group.proceeds_minor == null ? null : group.proceeds_minor / 100)}${notes.length ? "（" + notes.join("，") + "）" : ""}`;
    }).join(" · ") || "暂无成交到账");
    const cny = s.proceeds_by_currency?.CNY;
    const profitNotes = ["仅 CNY 成交：到账 − 对应成本"];
    if (cny?.estimated_count) profitNotes.push(`含 ${cny.estimated_count} 笔历史估算`);
    if (cny?.unknown_count) profitNotes.push(`${cny.unknown_count} 笔到账未知未计入`);
    if (amounts.some(([currency]) => currency !== "CNY")) profitNotes.push("其他币种未折算");
    this.setText("stat-profit-note", profitNotes.join(" · "));
    this.setText("stat-diff", this.money(s.total_profit));
    el("stat-diff")?.classList.toggle("text-ok", s.total_profit > 0);
    el("stat-diff")?.classList.toggle("text-bad", s.total_profit < 0);
    this.setText("stat-ratio", s.discount_ratio != null ? (s.discount_ratio * 100).toFixed(2) + "%" : "—");
    this.setText("dashboard-last-purchase", this.date(s.last_purchase_at));
    const list = el("dashboard-recent-list");
    if (list) {
      list.replaceChildren();
      for (const p of s.recent_purchases || []) {
        const row = document.createElement("div"); row.className = "dashboard-recent-row";
        const detail = document.createElement("div");
        const name = document.createElement("strong"); name.textContent = p.name;
        const time = document.createElement("span"); time.className = "dashboard-meta"; time.textContent = this.date(p.at);
        detail.append(name, time);
        const price = document.createElement("strong"); price.className = "dashboard-money"; price.textContent = "¥" + this.money(p.price);
        const state = document.createElement("span"); state.className = "dashboard-tag"; state.textContent = p.sold ? "已售出" : p.state === "archived" ? "已归档" : p.pending_receipt ? "待收货" : "持有中";
        row.append(detail, price, state); list.append(row);
      }
      if (!list.children.length) {
        const empty = document.createElement("p"); empty.className = "dashboard-meta"; empty.textContent = "暂无买入记录。任务成交后会显示在这里。"; list.append(empty);
      }
    }
    this.setText("dashboard-stats-status", "");
  },
  bind() {
    document.querySelectorAll("[data-dashboard-tab]").forEach(button => button.addEventListener("click", () => tabSwitch(button.dataset.dashboardTab)));
    el("task-remedy")?.addEventListener("click", () => this.actionTarget === "buff"
      ? this.openConnection() : tabSwitch(this.actionTarget));
    window.addEventListener("pywebviewready", () => this.applyScale(), { once: true });
    window.matchMedia("(max-width: 768px)").addEventListener("change", () => this.applyScale());
    el("btn-mobile-theme")?.addEventListener("click", () => Theme.cycle());
    this.syncNavigation("auto");
    document.addEventListener("click", e => {
      if (!e.target.closest(".strategy-more-actions")) document.querySelectorAll(".strategy-more-actions[open]").forEach(node => node.removeAttribute("open"));
    });
    document.querySelectorAll(".strategy-more-menu button").forEach(button => button.addEventListener("click", () => button.closest("details")?.removeAttribute("open")));
  },
  applyScale() {
    // A desktop server can also be opened in Chrome. Only the embedded window
    // should inherit its saved scale, never a browser visiting the same URL.
    const scale = el("cfg-ui_scale");
    if (!scale || window.RUNTIME_PROFILE?.mode !== "desktop" || !window.pywebview) return;
    scale.closest(".field").hidden = false;
    document.documentElement.style.zoom = window.matchMedia("(max-width: 768px)").matches ? "" : scale.value;
  },
  syncNavigation(name) {
    const labels = { auto: "任务总览", "purchase-history": "交易中心", purchases: "资产管理", strategies: "策略中心", settings: "设置" };
    const tabs = el("context-tabs");
    const children = Array.from(tabs?.querySelectorAll("[data-tab]") || []);
    const group = children.find(child => child.dataset.tab === name)?.dataset.group || name;
    if (tabs) tabs.hidden = !children.some(child => child.dataset.group === group);
    for (const child of children) {
      child.hidden = child.dataset.group !== group;
      child.setAttribute("aria-pressed", String(child.dataset.tab === name));
    }
    document.querySelectorAll(".nav-menu [data-tab]").forEach(node => {
      const active = node.dataset.tab === group;
      node.classList.toggle("active", active);
      if (active) node.setAttribute("aria-current", "page");
      else node.removeAttribute("aria-current");
    });
    this.setText("page-title-display", labels[group]);
    document.title = labels[group] + " · SkinPilot · 饰航";
  },
};
