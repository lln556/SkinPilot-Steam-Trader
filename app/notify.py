import threading
import time
from utils import http_client as http
def send_pushplus(token: str, title: str, content: str, template: str = "html") -> bool:
    if not token or not token.strip():
        return False
    try:
        r = http.post(
            "http://www.pushplus.plus/send",
            json={"token": token.strip(), "title": title, "content": content, "template": template},
            timeout=10,
        )
        return r.status_code == 200
    except Exception:
        return False
_last_manual_notify_time: dict = {}
_last_manual_notify_lock = threading.Lock()  


def reset_manual_notify_cooldown(platform: str) -> None:
    """Clear the manual intervention alert cooldown after a platform recovers."""
    with _last_manual_notify_lock:
        _last_manual_notify_time.pop(platform, None)


def notify_manual_intervention_required(platform: str, reason: str) -> bool:
    """
    Sends a PushPlus notification when manual intervention is required (e.g., login expired).
    Includes rate-limiting per platform (max 1 notify per 4 hours).
    """
    from app.config_loader import load_app_config_validated
    now = time.time()
    with _last_manual_notify_lock:
        last_time = _last_manual_notify_time.get(platform, 0)
        if now - last_time < 14400:
            return False
        _last_manual_notify_time[platform] = now
    cfg = load_app_config_validated()
    notify_cfg = cfg.get("notify") or {}
    token = (notify_cfg.get("pushplus_token") or "").strip()
    if not token:
        with _last_manual_notify_lock:
            _last_manual_notify_time[platform] = last_time
        return False
    title = f"[SkinPilot 报警] {platform} 平台需要手动介入"
    guidance = "为了避免被限制或错失交易，请尽快前往图形界面或浏览器完成手动登录与验证操作。"
    if platform == "Buff":
        from app.state import get_status
        if get_status().get("buff_verification_required"):
            title = "[SkinPilot 提醒] BUFF 请求已暂停，请重新验证"
            reason = "BUFF 请求触发了安全检查，系统已暂停相关操作。"
            guidance = (
                "请在首页「BUFF 登录检测」点击「重新验证并解除限制」。"
                "若仍需安全验证，请在 BUFF 完成验证后重新导入。"
                "解除限制后不会自动启动买入。"
            )
    content = (
        f"<b>报警平台:</b> {platform}<br/><br/>"
        f"<b>原因说明:</b><br/>"
        f"<span style='color: red;'>{reason}</span><br/><br/>"
        f"{guidance}"
    )
    success = send_pushplus(token, title, content)
    if not success:
        with _last_manual_notify_lock:
            _last_manual_notify_time[platform] = last_time
    return success
def compute_holdings_stats(holdings: list, resell_ratio: float = 0.85) -> tuple:
    ratio = max(0.01, min(1, float(resell_ratio) or 0.85))
    total_price = sum(float(t.get("price", 0) or 0) for t in holdings)
    total_mp = sum(float(t.get("market_price", 0) or 0) for t in holdings if t.get("market_price") is not None)
    has_cmp = any(t.get("current_market_price") is not None for t in holdings)
    total_cmp = sum(float(t.get("current_market_price", 0) or 0) for t in holdings) if has_cmp else None
    change_total_mp = 0.0
    change_total_cmp = 0.0
    for t in holdings:
        if t.get("market_price") is None or t.get("current_market_price") is None:
            continue
        mp = float(t.get("market_price") or 0)
        cmp = float(t.get("current_market_price") or 0)
        if mp <= 0:
            continue
        change_total_mp += mp
        change_total_cmp += cmp
    pl = (change_total_cmp - change_total_mp) if change_total_mp > 0 else None
    pl_pct = (pl / change_total_mp * 100) if pl is not None and change_total_mp > 0 else None
    return total_price, total_mp, total_cmp, pl, pl_pct, ratio
def build_holdings_report_content(
    holdings: list,
    resell_ratio: float = 0.85,
) -> str:
    total_price, total_mp, total_cmp, pl, pl_pct, ratio = compute_holdings_stats(holdings, resell_ratio)
    count = len(holdings)
    purchase_count = sum(t.get("market_price") is not None for t in holdings)
    current_count = sum(t.get("current_market_price") is not None for t in holdings)
    comparable_count = sum(t.get("market_price") is not None
                           and float(t["market_price"]) > 0
                           and t.get("current_market_price") is not None for t in holdings)
    total_after_tax = total_cmp / 1.15 if total_cmp and total_cmp > 0 else None
    discount_ratio = (total_price / total_after_tax) if total_after_tax and total_after_tax > 0 and total_price > 0 else None
    cash_profit = (total_after_tax * ratio - total_price) if total_after_tax is not None and total_price >= 0 else None
    self_use_profit = (total_after_tax - total_price) if total_after_tax is not None else None
    lines = [
        f"总购入价 {total_price:.2f}",
        f"总购入市场价（{purchase_count}/{count}件） {total_mp:.2f}" if purchase_count else "总购入市场价 —（未记录）",
        f"总现市场价（{current_count}/{count}件） {total_cmp:.2f}" if total_cmp is not None else "总现市场价 —",
        f"总税后价格 {total_after_tax:.2f}" if total_after_tax is not None else "总税后价格 —",
        f"实际折扣比率 {discount_ratio:.4f}" if discount_ratio is not None else "实际折扣比率 —",
        f"总变现收益 {'+' if cash_profit and cash_profit >= 0 else ''}{cash_profit:.2f}" if cash_profit is not None else "总变现收益 —",
        f"总自用收益 {'+' if self_use_profit and self_use_profit >= 0 else ''}{self_use_profit:.2f}" if self_use_profit is not None else "总自用收益 —",
    ]
    if pl is not None and pl_pct is not None:
        lines.append(f"总市场变动（{comparable_count}件） {'+' if pl >= 0 else ''}{pl:.2f} ({'+' if pl_pct >= 0 else ''}{pl_pct:.2f}%)")
    else:
        lines.append("总市场变动 —")
    if purchase_count < count or current_count < count:
        lines.append(f"缺少 {count - purchase_count} 件购入市场价、{count - current_count} 件当前市场价；"
                     f"市场变动仅比较两种价格都有记录的 {comparable_count} 件。")
    return "<br/>".join(lines)
