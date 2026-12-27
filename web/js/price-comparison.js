(() => {
  const run = el("compare-run");
  const filter = el("compare-filter");
  const search = el("compare-search");
  const status = el("compare-status");
  const platforms = ["BUFF", "C5", "YOUPIN", "ECO"];
  const reasons = {pass: "通过初筛", cap: "超净成本上限", entry: "未过入场线", budget: "超预算", unknown: "缺参考价"};
  const money = cents => cents == null ? "—" : "¥" + (cents / 100).toFixed(2);
  const percent = ratio => ratio == null ? "—" : Number((ratio * 100).toFixed(2)) + "%";
  const date = new Intl.DateTimeFormat("zh-CN", {month:"2-digit", day:"2-digit", hour:"2-digit", minute:"2-digit", hour12:false});
  const stamp = seconds => seconds ? date.format(seconds * 1000) : "时间未知";
  let data = null;

  function offerCell(row, key) {
    const q = row.quotes[key];
    if (!q) return "<td>—</td>";
    const best = row.best.includes(key) && Object.keys(row.quotes).length > 1;
    return `<td class="${best ? "compare-low" : ""}">
      <strong>${money(q.price)}</strong>${best ? " 最低" : ""}
      <small>${percent(q.ratio)} · 在售 ${Number(q.count)}</small>
      <small class="${q.status === "pass" ? "compare-pass" : ""}">${reasons[q.status]}</small></td>`;
  }

  function renderRows() {
    if (!data) return;
    const term = search.value.trim().toLowerCase();
    const rows = data.items.filter(row => {
      if (term && !(row.name + " " + row.title).toLowerCase().includes(term)) return false;
      if (filter.value === "extra") return row.extra;
      if (filter.value === "cheaper") return row.saving > 0;
      if (filter.value === "passed") return row.passed.length;
      return true;
    });
    el("compare-count").textContent = "显示 " + rows.length + " / " + data.items.length;
    el("compare-rows").innerHTML = rows.map(row => `<tr>
      <th scope="row">${escapeHtml(row.title)}<small>${escapeHtml(row.name)}</small><small>${stamp(row.updated)}</small></th>
      <td>${money(row.reference)}<small>净 ${money(row.net)}</small><small>${stamp(row.steam_updated)}</small></td>
      ${platforms.map(key => offerCell(row, key)).join("")}
      <td>${money(row.saving)}</td></tr>`).join("") ||
      `<tr><td colspan="7">${data.items.length ? "没有符合筛选条件的饰品" : "本轮没有符合候选条件的饰品"}</td></tr>`;
  }

  function showResults() {
    const summary = data.summary;
    const cards = [["可比饰品", summary.comparable], ["其他平台更便宜", summary.cheaper], ["仅其他平台过初筛", summary.extra]];
    el("compare-summary").innerHTML = cards.map(([label, count]) =>
      `<div><span>${label}</span><strong>${Number(count)}</strong></div>`).join("");
    const c5 = {unconfigured: "取自 SteamDT", failed: "官方查询失败，使用 SteamDT", official: "官方报价"};
    const eco = {unconfigured: "未配置授权", failed: "官方查询失败", official: "官方报价"};
    status.textContent = `${stamp(data.checked_at)} 查询完成 · BUFF、悠悠有品及 Steam 取自 SteamDT · C5 ${c5[data.sources.C5]} · ECO ${eco[data.sources.ECO]}`;
    const rules = [data.reference_kind === "buy" ? "Steam 最高求购价" : "Steam 最低挂售价"];
    if (data.entry != null) rules.push("预估入场成本率 < " + percent(data.entry));
    rules.push("净到账成本率 ≤ " + percent(data.cap));
    if (data.budget != null) rules.push("单件不超过任务总预算 " + money(data.budget));
    el("compare-details").textContent = rules.join(" · ") +
      "。报价可能延迟，未核实额外费用、剩余预算、成交量及挂单深度。缺价显示 —。";
    renderRows();
    el("compare-results").hidden = false;
  }

  run.addEventListener("click", async () => {
    run.disabled = true;
    data = null;
    el("compare-results").hidden = true;
    status.textContent = "正在按价格区间查询同款饰品…";
    try {
      const result = await fetchJson(API + "/strategies/compare-prices", {method:"POST"});
      if (!result.ok) throw new Error(result.error || "未取得行情");
      data = result;
      showResults();
      run.textContent = "重新比价";
    } catch (error) {
      status.textContent = "比价失败。" + error.message;
    } finally {
      run.disabled = false;
    }
  });
  filter.addEventListener("change", renderRows);
  search.addEventListener("input", renderRows);
})();
