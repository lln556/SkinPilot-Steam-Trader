import hashlib
import json
import time
import uuid

from sqlmodel import select

from app import accounts, config_loader
from app.database import BuyRun, Purchase, get_session
from app.services.buff_checkout_guard import get_unresolved_checkout
from app.state import get_state
from utils.money import buy_amount_minor


def _confirmation_digest():
    # A manual stop also invalidates an outstanding confirmation in another tab.
    return hashlib.sha256(f"{get_state().stop_revision()}:".encode())


def _snapshot(run):
    snapshot = {
        "run_id": run.run_id,
        "account_id": run.account_id,
        "started_at": run.started_at,
        "budget_minor": run.budget_minor,
        "spent_minor": run.spent_minor,
        "remaining_minor": max(0, run.budget_minor - run.spent_minor),
        "count": run.count,
        "completed": run.completed,
    }
    # The ID alone cannot detect a charge, a lower ceiling or completion during confirmation.
    digest = _confirmation_digest()
    digest.update(json.dumps(snapshot, sort_keys=True).encode())
    snapshot["history_revision"] = digest.hexdigest()
    return snapshot


def _read_state(session, run):
    if run and run.run_id:
        return _snapshot(run)

    # No durable run ID: report the ledger, never reconstruct the last budget.
    digest = _confirmation_digest()
    if run:
        digest.update(run.model_dump_json().encode())
    purchases = select(
        Purchase.id, Purchase.run_id, Purchase.account_id, Purchase.at, Purchase.price,
        Purchase.goods_id, Purchase.name, Purchase.platform, Purchase.app_id,
        Purchase.buff_order_id, Purchase.buff_sell_order_id, Purchase.batch_id, Purchase.bill_order_id,
        Purchase.archived_at, Purchase.archive_reason, Purchase.pending_receipt, Purchase.fulfillment,
        Purchase.assetid, Purchase.sold_at, Purchase.sale_price,
    ).order_by(Purchase.id)
    count = archived = total = 0
    for row in session.exec(purchases):
        # An order/account replacement can leave both count and total unchanged.
        digest.update(json.dumps(tuple(row), ensure_ascii=False).encode())
        count += 1
        archived += row.archived_at is not None
        if total is not None:
            try:
                total += buy_amount_minor(row.price)
            except ValueError:
                total = None
    if not count and not run:
        return None
    return {
        "state": "incomplete_run" if run else "history_only",
        "run_id": "",
        "requires_authorization": True,
        "history_revision": digest.hexdigest(),
        "history_count": count,
        "history_archived_count": archived,
        "history_total_minor": total if count else None,
    }


def current_run():
    with get_session() as session:
        return _read_state(session, session.get(BuyRun, 1))


def check_run_authorization(current, *, account_id, budget, expected_run_id, new_round,
                            confirmed_budget_minor, expected_history_revision):
    """Same checks before requesting startup and again against the locked ledger."""
    limit = buy_amount_minor(budget)
    if (current or {}).get("run_id", "") != expected_run_id:
        raise ValueError("任务已变化，请刷新后重试")
    if new_round:
        if not current:
            raise ValueError("未找到待确认的历史记录或轮次，请刷新任务状态")
        if type(confirmed_budget_minor) is not int or confirmed_budget_minor != limit:
            raise ValueError("请按当前生效的策略上限单独确认新一轮预算")
        if not expected_history_revision or current["history_revision"] != expected_history_revision:
            raise ValueError("历史购买或任务状态已变化，请刷新后重新确认新一轮")
        return limit
    if confirmed_budget_minor is not None or expected_history_revision:
        raise ValueError("启动或继续本轮不能附带新一轮授权")
    if not current:
        return limit
    if current.get("requires_authorization") or not current["run_id"]:
        raise ValueError("无法核实旧轮剩余预算，不能续跑，请单独授权新一轮")
    if current["account_id"] != account_id:
        raise ValueError("本轮属于其他 Steam 账号，不能跨账号续跑")
    if current["spent_minor"] < 0 or current["budget_minor"] <= 0 or current["count"] < 0:
        raise ValueError("无法核实本轮支出，已暂停买入")
    limit = min(current["budget_minor"], limit)
    if current["completed"] or current["spent_minor"] >= limit:
        raise ValueError("本轮已结束或没有剩余额度，请确认后开启新一轮")
    return limit


def open_run(account_id, budget, expected_run_id, new_round, *, revision=None,
             confirmed_budget_minor=None, expected_history_revision="", expected_stop_revision=None):
    """Called with the configuration, checkout and pipeline start locks held."""
    if expected_stop_revision is None:
        expected_stop_revision = get_state().stop_revision()
    if not account_id or get_unresolved_checkout() is not None:
        raise ValueError("请核实当前账号和未决订单")
    # Receipt writers also take the account guard before locking the ledger.
    with accounts.current_account_guard(), get_session() as session:
        # Before the first BuyRun there is no row to lock. Exclude inserts and
        # edits to the purchase history until the new authorization commits.
        connection = session.connection()
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        elif connection.dialect.name == "postgresql" and not expected_run_id:
            connection.exec_driver_sql("LOCK TABLE purchase IN SHARE ROW EXCLUSIVE MODE")
        row = session.get(BuyRun, 1, with_for_update=True)
        limit = check_run_authorization(
            _read_state(session, row),
            account_id=account_id, budget=budget, expected_run_id=expected_run_id, new_round=new_round,
            confirmed_budget_minor=confirmed_budget_minor, expected_history_revision=expected_history_revision,
        )
        if row is None or new_round:
            row = row or BuyRun(id=1)
            row.run_id = uuid.uuid4().hex
            row.started_at = time.time()
            row.account_id = account_id
            row.spent_minor = row.count = 0
            row.completed = False
        row.budget_minor = limit
        if new_round or revision is not None:
            if not revision or config_loader.config_revision() != revision:
                raise ValueError("设置或策略已变化，请刷新后重新确认")
            if (str((accounts.get_current_account() or {}).get("steam_id") or "") != account_id
                    or str((config_loader.get_steam_credentials() or {}).get("steam_id") or "") != account_id):
                raise ValueError("Steam 账号已变化，请重新核实")
        session.add(row)
        # A stop during the SQL write must still be able to roll back the grant.
        session.flush()
        result = _snapshot(row)
        if get_unresolved_checkout() is not None:
            raise ValueError("原订单结果尚未核实，暂停新买入")
        if get_state().stop_revision() != expected_stop_revision:
            raise ValueError("确认期间收到停止请求，未启动买入")
        session.commit()
        return result


def record_charge(session, purchase):
    """Called within the unique BUFF order insert transaction, never on edits."""
    # Different orders can both pass the unique order index. Serialize their
    # increments with round changes, and refresh even a cached ORM instance.
    run = session.get(BuyRun, 1, with_for_update=True, populate_existing=True)
    if (not run or run.run_id != purchase.run_id or run.account_id != purchase.account_id
            or purchase.app_id != 730 or purchase.platform != "BUFF" or not purchase.buff_order_id):
        raise ValueError("付款凭证与本轮账号或执行渠道不匹配，保留订单待核")
    run.spent_minor += buy_amount_minor(purchase.price)
    run.count += 1
    session.add(run)


def retire_for_restore():
    """A backup can replace history, not restore permission to spend."""
    with get_session() as session:
        run = session.get(BuyRun, 1)
        if run and not run.completed:
            run.completed = True
            session.commit()


def finish_run(run_id):
    with get_session() as session:
        # The singleton may have been reassigned while an old task was
        # finishing. Check its identity only after acquiring the grant lock.
        row = session.get(BuyRun, 1, with_for_update=True)
        if row and row.run_id == run_id:
            row.completed = True
            session.add(row)
            session.commit()


def verify_buyer(client, identity, *, price=None):
    current = current_run()
    account_id = identity.get("account_id")
    if (not current or not current["run_id"] or not account_id or current["run_id"] != identity.get("run_id")
            or current["account_id"] != account_id
            or str((config_loader.get_steam_credentials() or {}).get("steam_id") or "") != account_id
            or str(getattr(client, "verified_steam_id", "") or "") != account_id):
        raise ValueError("BUFF 绑定、当前 Steam 身份或本轮不匹配，已阻止交易")
    if price is not None and (current["completed"] or buy_amount_minor(price) > current["remaining_minor"]):
        raise ValueError("本轮已结束或剩余额度不足，未创建订单")
