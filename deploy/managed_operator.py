"""Local single-run operator. Never give the Web container a Docker socket or worker secrets.

Install in a private directory next to managed_events.py and a release-specific
observer. Only the public subdirectory is bind mounted read-only in the console.
"""
import json
import os
from pathlib import Path
import re
import secrets
import socketserver
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent
PUBLIC = ROOT/'public'
RECEIPT = ROOT/'operator-stop.json'
TOTALS = ('remaining_minor','spent_minor','count')


def allowed(state, running, receipt, now):
    if (state['remaining_minor'] <= 0 or state['unresolved'] or not state['login_valid']
            or state['policy_active']):
        return None
    if running:
        if not state['alerts'] and state['phase'] in ('scanning','waiting') and not receipt:
            return 'stop'
    elif (receipt and state['phase']=='stopped' and state['reason']=='none'
          and set(state['alerts']) in (set(['stopped:none','buyer_lock_missing']),
                                       set(['stopped:none','buyer_lock_missing','stale']))
          and all(receipt[k]==state[k] for k in TOTALS) and now>=receipt['not_before']):
        return 'resume'
    return None


def docker(*args):
    return subprocess.run(['/usr/bin/docker', *args],check=True,capture_output=True,
                          timeout=6,text=True).stdout.strip()


def inspect_worker():
    fmt = '{{.Image}} {{.State.Status}} {{.State.ExitCode}} {{.State.StartedAt}} {{.State.FinishedAt}}'
    image, status, code, started, finished = docker('inspect','--format',fmt,worker_id).split()
    if image != image_id or status not in ('running','exited') or code != '0':
        raise ValueError('unexpected worker')
    return status=='running',started,finished


def evidence():
    now = time.time()
    db = monitor.query()
    pin = monitor.read(monitor.HERE/'watch_pin.json')
    summary = monitor.verify(db,pin,now)
    status = monitor.signals(db,pin,now)
    report = monitor.read(monitor.OBS/'buy/status.json')
    if (any(report[k]!=summary[k] for k in ('spent_minor','count')) or
            any(report[k]!=status[k] for k in ('phase','reason','checked','passed','candidates')) or
            report['budget_minor'] != summary['remaining_minor']+summary['spent_minor']):
        raise ValueError('inconsistent sample')
    state = dict(**summary,**status,next_scan_at=report['next_scan_at'])
    running,started,finished = inspect_worker()
    receipt = monitor.read(RECEIPT) if RECEIPT.exists() else None
    if receipt and (receipt['worker']!=worker_id or receipt['finished']!=finished or receipt['started']!=started):
        raise ValueError('worker generation changed')
    action = allowed(state,running,receipt,now)
    if (db['run']['completed'] or running!=db['locked'] or
            any(row['fulfillment']=='pending_offer' for row in db['rows'])):
        action = None
    if not running and not receipt or ('stale' in state['alerts'] and running):
        state.update(phase='stale',reason='unavailable')
    return state,action,started,receipt


def sample():
    global offer
    try:
        s,action,started,receipt = evidence()
        record(PUBLIC/'events.db',s)
        scope = (action,started,*(s[k] for k in TOTALS))
        if offer is None or offer[0]!=scope or offer[1]<time.monotonic():
            offer = (scope,time.monotonic()+60,secrets.token_hex(24))
        return dict(action=action,token=offer[2] if action else '',paused=bool(receipt),
                    not_before=receipt['not_before'] if receipt else 0,remaining_minor=s['remaining_minor'])
    except Exception:
        offer = None
        print('Observation unavailable; controls locked',flush=True)
        return {}


def perform(action,token):
    global offer
    ticket,offer = offer,None
    if not ticket or not secrets.compare_digest(ticket[2],token):
        return False
    s,permitted,started,receipt = evidence()
    if (action!=permitted or ticket[0]!=(action,started,*(s[k] for k in TOTALS))
            or ticket[1]<time.monotonic()):
        return False
    record(PUBLIC/'events.db',dict(s,phase=action,reason='none'))
    if action=='stop':
        # Cooperative termination only; never force-kill an in-flight write.
        guard = monitor.CONFIG/'buff_checkout_guard.json'
        before = guard.read_bytes()
        if monitor.parse(before)['unresolved']:
            return False
        docker('kill','--signal=TERM',worker_id)
        for _ in range(60):
            time.sleep(.25)
            active,original,finished = inspect_worker()
            if not active:
                break
        if active or original!=started:
            return False
        # A stop raced with an order or a worker fault: no automatic restart grant.
        journal = monitor.read(monitor.CONFIG/'buff_checkout_guard.json')
        stopped = monitor.read(monitor.OBS/'buy/status.json')
        if (guard.read_bytes()!=before or journal['unresolved'] or stopped['phase']!='stopped' or stopped['reason']!='none'
                or time.time()-stopped['heartbeat']>30
                or any(stopped[k]!=s[k] for k in ('spent_minor','count'))):
            return False
        monitor.save(RECEIPT,dict(worker=worker_id,started=started,finished=finished,
            not_before=s['next_scan_at'],**{k:s[k] for k in TOTALS}))
    elif action=='resume':
        # Consume the grant BEFORE dispatch. Even a timeout must never retry.
        RECEIPT.unlink()
        docker('start',worker_id)
    else:
        return False
    return True


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(2)
        try:
            req = self.rfile.readline(128).decode('ascii').strip()
            if re.fullmatch(r'(stop|resume) [a-f0-9]{48}',req):
                result = {'ok':perform(*req.split())}
                monitor.save(PUBLIC/'control.json',dict(sample(),at=int(time.time())))
            else:
                result = {}
        except Exception:
            result = {}
        self.wfile.write(json.dumps(result).encode()+b'\n')


if __name__=='__main__':
    os.umask(0o077)
    sys.path.insert(0,str(ROOT))
    from managed_events import record
    sys.path.insert(0,str(ROOT.parent/'buff-continue'))
    import watch_payment as monitor
    worker_id,image_id = (ROOT/'pin').read_text().split()
    if not re.fullmatch('[0-9a-f]{64}',worker_id) or not re.fullmatch('sha256:[0-9a-f]{64}',image_id):
        raise SystemExit('invalid pin')
    offer = None
    path = PUBLIC/'control.sock'
    path.unlink(missing_ok=True)
    with socketserver.UnixStreamServer(str(path),Handler) as server:
        server.timeout = 1
        while True:
            monitor.save(PUBLIC/'control.json',dict(sample(),at=int(time.time())))
            end = time.monotonic()+12
            while time.monotonic()<end:
                server.handle_request()
