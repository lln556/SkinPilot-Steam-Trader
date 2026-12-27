"""Bounded, single-writer history of verified observations. Not a financial ledger."""
from contextlib import closing
import sqlite3
import time

PHASES = {'checking':'买入核验', 'scanning':'买入扫描', 'waiting':'等待扫描', 'ordering':'下单中',
          'reconciling':'核对订单', 'blocked':'买入受阻', 'stopped':'买入已停止', 'completed':'本轮已结束',
          'stale':'状态待核实', 'stop':'操作员请求停止', 'resume':'操作员请求继续'}
REASONS = {'none':'', 'auth':'请核对登录与账号绑定', 'risk':'等待平台安全验证', 'cooldown':'限流冷却中',
           'pending':'原订单待核对', 'unknown':'交易结果未知', 'preview':'预检未通过', 'ledger':'账本待核实',
           'unavailable':'数据暂不可用', 'no_match':'没有符合条件的物品', 'budget':'已达预算上限'}
FIELDS = ('candidates','checked','passed','count','spent_minor','remaining_minor','next_scan_at')


def record(path, state, *, now=None):
    at = int(time.time() if now is None else now)
    phase, reason = state['phase'], state['reason']
    level = 'error' if phase == 'blocked' else 'warn' if phase in ('stale','reconciling') else 'info'
    values = tuple(state[k] for k in FIELDS)
    if not all(type(n) is int and 0 <= n < 2**53 for n in values):
        raise ValueError('invalid counters')
    total, checked, passed, count, spent, remaining, due = values
    msg = ' · '.join(filter(None, (PHASES[phase], REASONS[reason],
        f'已检查 {checked} / {total} 件 · 通过 {passed} 件' if total else '',
        f'已记账 {count} 笔 · 剩余 ¥{remaining/100:.2f}' if phase != 'stale' else '')))
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        db.execute('''CREATE TABLE IF NOT EXISTS event(
            id INTEGER PRIMARY KEY AUTOINCREMENT,t INTEGER,level TEXT,phase TEXT,reason TEXT,
            candidates INTEGER,checked INTEGER,passed INTEGER,count INTEGER,spent_minor INTEGER,
            remaining_minor INTEGER,next_scan_at INTEGER,msg TEXT)''')
        row = (level,phase,reason,*values,msg)
        last = db.execute('SELECT * FROM event ORDER BY id DESC LIMIT 1').fetchone()
        if last and last[2:] == row and at-last[1]<900:
            return
        db.execute('INSERT INTO event VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?)', (at,*row))
        if not last or at//3600 != last[1]//3600:
            db.execute('DELETE FROM event WHERE t < ? OR id <= ?', (at-30*86400, db.execute(
                'SELECT max(id) FROM event').fetchone()[0]-200000))


def history(path, *, q='', level='all', before=0, since=0, after=0):
    where, args = ['id > ?', 't >= ?'], [since,after]
    if before:
        where.append('id < ?')
        args.append(before)
    if level != 'all':
        where.append('level = ?')
        args.append(level)
    if q:
        where.append('instr(msg, ?) > 0')
        args.append(q[:80])
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute('SELECT * FROM event WHERE '+' AND '.join(where)+' ORDER BY id DESC LIMIT 51',args)
        lines = [dict(row) for row in rows]
    return {'lines':lines[:50], 'more':len(lines)>50}
