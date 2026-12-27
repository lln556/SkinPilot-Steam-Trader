import json
import os
import subprocess
import sys


def test_managed_settings_are_scoped_versioned_and_reloaded(tmp_path):
    code = """
from fastapi.testclient import TestClient
from app import console
from pathlib import Path
import os, config, json
root = Path(os.environ['LAB'])
config._APP_CONFIG_FILE = root/'app_config.json'
base = {'iflow': {'sort_by':'sell'}, 'buff': {'pay_method':'alipay'}, 'notify': {'pushplus_token':'secret-token'}}
config.save_app_config(base)
console.SETTINGS_DIR = root/'workspace'
console.SETTINGS_DIR.mkdir()
console.check_connection = lambda: None
console.OPERATIONS = root/'events'
console.OPERATIONS.mkdir()
import time
token='c'*48
(console.OPERATIONS/'control.json').write_text(json.dumps({'at':time.time(),'action':'stop','token':token}))
submitted=[]
console._submit=lambda a,t: submitted.append((a,t)) or True
with TestClient(console.create_console(),base_url='http://localhost') as c:
    auth=('operator','test-pass')
    headers={'Origin':'http://localhost', 'X-Workspace-Action':'settings'}
    url='/api/config'
    assert 'data-settings-editable' in c.get('/',auth=auth).text
    r=c.get(url,auth=auth)
    assert 'secret-token' not in r.text
    rev=r.json()['revision']
    body={'revision':rev,'config':{'iflow':{'sort_by':'buy','min_price':1.05},'buff':{'pay_method':'wechat'}}}
    assert c.post(url,json=body,headers=headers).status_code==401
    c.auth=auth
    for bad in ({},{'Origin':'http://localhost'},{**headers,'Origin':'http://other'},{**headers,'Sec-Fetch-Site':'cross-site'}):
        assert c.post(url,json=body,headers=bad).status_code==403
    tasks='/api/managed/action'
    action={'action':'stop','token':token}
    protected={'Origin':'http://localhost','X-Workspace-Action':'task'}
    assert c.post(tasks,json=action).status_code==403
    assert c.post(tasks,json=action,headers={**protected,'Origin':'http://wrong'}).status_code==403
    assert c.post(tasks,json={**action,'budget':100},headers=protected).status_code==400
    assert c.post(tasks,json={**action,'action':'resume'},headers=protected).status_code==409
    assert c.post(tasks,json={**action,'token':'b'*48},headers=protected).status_code==409
    assert not submitted
    assert c.post(tasks,json=action,headers=protected).json()['ok']
    assert submitted==[('stop',token)]
    c.headers.update(headers)
    for invalid in [{'buff':{'pay_method':'other'}},{'pipeline':{'target_balance':100}},
            {'steam_confirm':{'enabled':True}},{'notify':{'pushplus_token':'test'}},
            {'iflow':{'min_price':False}},{'iflow':{'max_price':0}},{'iflow':{'min_price':10,'max_price':2}},
            {'pipeline':{'retry_interval_seconds':0}}, {'system':{'buff_session_check_interval_minutes':2}}]:
        assert c.post(url,json={**body,'config':invalid}).status_code==400
    assert c.post('/api/pipeline/start',json=body).status_code==423
    assert c.post(url,json=body).json()['ok']
    assert c.post(url,json=body).status_code==409
    assert c.get(url).json()['config']['buff']['pay_method']=='wechat'
    assert config.load_app_config()==base
    assert 'secret-token' not in (console.SETTINGS_DIR/'settings.json').read_text()
"""
    env=dict(os.environ, LAB=str(tmp_path), AETHERSWAP_OPERATION_MODE="console",
             AETHERSWAP_AUTH_USER="operator", AETHERSWAP_AUTH_PASS="test-pass")
    subprocess.run([sys.executable, "-B", "-c", code], check=True, env=env,timeout=20)
    from app.workspace_settings import adopt_defaults
    import config
    from unittest.mock import patch
    with patch.object(config, "_APP_CONFIG_FILE", tmp_path/"app_config.json"):
        adopt_defaults()
        data = config.load_app_config()
        assert data['iflow']=={'sort_by':'buy','min_price':1.05}
        assert data['buff']['pay_method']=='wechat'
        assert data['notify']['pushplus_token']=='secret-token'
        assert not (tmp_path/'workspace/settings.json').exists()


def test_persistent_history_deduplicates_and_paginates(tmp_path):
    from app.managed_events import record, history
    path=tmp_path/'events.db'
    sample=dict(phase="scanning",reason="none",candidates=180,checked=81,passed=0,count=0,
                spent_minor=0,remaining_minor=21000,next_scan_at=0,account_id="not-public")
    for n in range(60):
        record(path,dict(sample,checked=n),now=1700000000+n)
        record(path,dict(sample,checked=n),now=1700000000+n)
    first=history(path)
    assert first['more'] and len(first['lines'])==50
    last=history(path,before=first['lines'][-1]['id'])
    assert len(last['lines'])==10 and last['lines'][-1]['checked']==0
    assert len(history(path,q="59 / 180")['lines'])==1
    assert not history(path,level="warn")['lines']
    assert b"not-public" not in path.read_bytes()
    record(path,dict(sample,phase="blocked",reason="risk"),now=1700000000+32*86400)
    assert len(history(path)['lines'])==1
    assert '验证' in history(path,level="error")['lines'][0]['msg']


def test_only_operator_stopped_original_round_can_resume():
    from deploy.managed_operator import allowed
    s=dict(phase='scanning', reason='none', remaining_minor=1200, spent_minor=100, count=1,
           unresolved=False,alerts=[],login_valid=True,policy_active=False)
    assert allowed(s,True,None,10)=='stop'
    for phase in ['blocked','ordering','reconciling','stopped','completed','checking']:
        assert not allowed(dict(s,phase=phase),True,None,10)
    stopped=dict(s,phase='stopped',alerts=['stopped:none','buyer_lock_missing','stale'])
    receipt=dict(remaining_minor=1200,spent_minor=100,count=1,not_before=11)
    assert not allowed(stopped,False,None,20)
    assert not allowed(stopped,False,receipt,10)
    assert allowed(stopped,False,receipt,12)=='resume'
    for changes in (dict(unresolved=True),dict(policy_active=True),dict(login_valid=False),
                    dict(remaining_minor=0),dict(spent_minor=120),dict(alerts=['auth'])):
        assert not allowed({**stopped,**changes},False,receipt,12)


def test_operator_commands_only_with_a_fresh_ticket(monkeypatch,tmp_path):
    import deploy.managed_operator as op
    from types import SimpleNamespace
    calls=[]
    guard=tmp_path/'buff_checkout_guard.json'
    guard.write_text('{"unresolved":false}')
    (tmp_path/'buy').mkdir()
    (tmp_path/'buy/status.json').write_text(json.dumps(dict(phase='stopped',reason='none',
        heartbeat=op.time.time(),count=0,spent_minor=0)))
    receipt=tmp_path/'receipt'
    for k,v in dict(worker_id='pinned',monitor=SimpleNamespace(CONFIG=tmp_path,OBS=tmp_path,
                    parse=json.loads,read=lambda p:json.loads(p.read_text()),
                    save=lambda p,v:p.write_text(json.dumps(v))),RECEIPT=receipt,
                    record=lambda *args:None,docker=lambda *a:calls.append(a),
                    inspect_worker=lambda:(False,'started','finished')).items():
        monkeypatch.setattr(op,k,v,raising=False)
    s=dict(remaining_minor=21000,spent_minor=0,count=0,next_scan_at=0)
    def ticket(action):
        monkeypatch.setattr(op,'offer',((action,'started',21000,0,0),op.time.monotonic()+60,'test'),raising=False)
        monkeypatch.setattr(op,'evidence',lambda:(s,action,'started',None))
    ticket('stop')
    assert not op.perform('resume','test') and not calls
    ticket('stop')
    assert op.perform('stop','test') and receipt.exists()
    assert not op.perform('stop','test')
    ticket('resume')
    assert op.perform('resume','test') and not receipt.exists()
    assert not op.perform('resume','test')
    assert calls==[('kill','--signal=TERM','pinned'),('start','pinned')]
