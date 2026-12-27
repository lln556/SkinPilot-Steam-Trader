"""Parameter-only comparisons over immutable recorded evidence."""
import copy
import uuid

from app import strategy_engine as se
from app.decision_records import DecisionError, SCHEMA_VERSION, get_record, list_versions


def _supported(record):
    if record['schema_version'] != SCHEMA_VERSION:
        raise DecisionError('此检查记录版本不支持预演，仍可查看原始解释')
    from app.decision_versions import rules_version
    if record.get('rules_version') != rules_version(record['kind']):
        raise DecisionError('规则实现版本已变化，此记录仅支持查看原始解释，请选择新的检查记录')
    if record['kind'] == 'reprice':
        raise DecisionError('自动调价仅提供决策解释，不支持参数预演或另存副本')


def _non_simulatable_params(record):
    items = []
    modules = record.get('modules') or {}
    for index, step in enumerate((record.get('strategy') or {}).get('steps') or []):
        if step.get('enabled') is False:
            continue
        mid = step.get('module_id') or ''
        schema = (modules.get(mid) or {}).get('params_schema') or (se.BUILTIN_MODULES.get(mid) or {}).get('params_schema') or {}
        for key, meta in schema.items():
            if not isinstance(meta, dict):
                continue
            if meta.get('read_only') or (se.BUILTIN_MODULES.get(mid) or {}).get('params_schema', {}).get(key, {}).get('read_only'):
                items.append({
                    'step_index': index,
                    'module_id': mid,
                    'key': key,
                    'label': meta.get('label') or key,
                    'reason': '兼容旧参数，当前算法不按该数值重算，无法模拟变化',
                })
    return items


def _effective_inputs(kind, inputs, strategy):
    snapshot = copy.deepcopy(inputs)
    if kind == 'buy':
        for step in (strategy or {}).get('steps') or []:
            if step.get('module_id') == 'guard.target_balance' and step.get('enabled') is not False:
                params = step.get('params') if isinstance(step.get('params'), dict) else {}
                if 'target_balance' in params and params['target_balance'] is not None and params['target_balance'] != '':
                    snapshot.setdefault('account', {})['target_balance'] = float(params['target_balance'])
                break
    return snapshot


def _changed_params(original_strategy, preview_strategy):
    changes = []
    before_steps = (original_strategy or {}).get('steps') or []
    after_steps = (preview_strategy or {}).get('steps') or []
    for index in range(min(len(before_steps), len(after_steps))):
        before_step = before_steps[index]
        after_step = after_steps[index]
        if before_step.get('enabled') is False:
            continue
        before_params = before_step.get('params') or {}
        after_params = after_step.get('params') or {}
        keys = list(dict.fromkeys([*before_params.keys(), *after_params.keys()]))
        for key in keys:
            if before_params.get(key) != after_params.get(key):
                changes.append({
                    'step_index': index,
                    'module_id': after_step.get('module_id') or '',
                    'key': key,
                    'before': before_params.get(key),
                    'after': after_params.get(key),
                })
    return changes


def _changed_outcomes(original, preview, changed_steps):
    before = original.get('steps', [])
    after = preview.get('steps', [])
    outcomes = []
    for index in changed_steps:
        b = before[index] if index < len(before) else {}
        a = after[index] if index < len(after) else {}
        outcomes.append({
            'step_index': index,
            'module_id': a.get('module_id') or b.get('module_id') or '',
            'before_status': b.get('status'),
            'after_status': a.get('status'),
            'before_reason': b.get('reason'),
            'after_reason': a.get('reason'),
            'before_actual': b.get('actual'),
            'after_actual': a.get('actual'),
            'before_threshold': b.get('threshold'),
            'after_threshold': a.get('threshold'),
        })
    return outcomes


def parameter_strategy(record, params):
    _supported(record)
    strategy = copy.deepcopy(record['strategy'])
    if not isinstance(params, dict):
        raise DecisionError('临时参数必须是对象')
    non_sim = {(item['step_index'], item['key']): item for item in _non_simulatable_params(record)}
    for index, changes in params.items():
        try:
            position = int(index)
            if str(position) != str(index) or position < 0:
                raise ValueError
            step = strategy['steps'][position]
        except (ValueError, TypeError, IndexError):
            raise DecisionError('临时参数指定了不存在的步骤') from None
        if not isinstance(changes, dict):
            raise DecisionError('步骤参数必须是对象')
        module = record['modules'].get(step['module_id']) or {}
        schema = module.get('params_schema') or {}
        if step.get('enabled') is False or not set(changes).issubset(schema):
            raise DecisionError('只能修改已启用模块的既有参数，不能改变策略结构')
        baseline_params = step.get('params', {})
        candidate = {**baseline_params, **changes}
        for key, value in changes.items():
            if (position, key) in non_sim and value != baseline_params.get(key):
                raise DecisionError(f"{non_sim[(position, key)]['label']} 为兼容只读参数，无法模拟变化")
            expected = schema[key].get('type')
            if value is None or (isinstance(value, str) and not value.strip() and expected in {'number', 'integer'}):
                raise DecisionError('参数值不能为空')
        errors = se._validate_step_params(step['module_id'], module, candidate)
        if errors:
            raise DecisionError('；'.join(errors))
        for key, meta in schema.items():
            if key not in candidate or not isinstance(meta, dict):
                continue
            expected = str(meta.get('type') or '').lower()
            if expected == 'integer' and candidate[key] is not None and candidate[key] != '':
                candidate[key] = int(candidate[key])
            elif expected == 'number' and candidate[key] is not None and candidate[key] != '':
                candidate[key] = float(candidate[key])
        step['params'] = candidate
    return strategy


def compare(raw):
    record_id = raw.get('record_id')
    if not record_id:
        raise DecisionError('请选择检查记录，再进行策略预演')
    record = get_record(record_id)
    preview_strategy = parameter_strategy(record, raw.get('params') or {})
    version_id = raw.get('version_id') or 'original'
    inputs, evaluated_at = record['inputs'], record['evaluated_at']
    if version_id != 'original':
        version = next((v for v in list_versions(record_id) if v['id'] == version_id), None)
        if version is None:
            raise DecisionError('行情数据版本不存在或已清理，请重新选择')
        inputs, evaluated_at = version['inputs'], version['evaluated_at']
    if record['kind'] == 'buy':
        from app.decision_buy import evaluate
    else:
        from app.decision_sell import evaluate
    original_inputs = copy.deepcopy(inputs)
    preview_inputs = _effective_inputs(record['kind'], inputs, preview_strategy)
    original = evaluate(original_inputs, copy.deepcopy(record['strategy']), evaluated_at, modules=copy.deepcopy(record['modules']))
    preview = evaluate(preview_inputs, preview_strategy, evaluated_at, modules=copy.deepcopy(record['modules']))
    before, after = original.get('steps', []), preview.get('steps', [])
    changed = [i for i in range(max(len(before), len(after))) if (before[i] if i < len(before) else None) != (after[i] if i < len(after) else None)]
    return {
        'ok': True,
        'record_id': record_id,
        'version_id': version_id,
        'evaluated_at': evaluated_at,
        'original': original,
        'preview': preview,
        'strategy': record['strategy'],
        'preview_strategy': preview_strategy,
        'inputs': inputs,
        'effective_inputs': preview_inputs,
        'changed_steps': changed,
        'changed_params': _changed_params(record['strategy'], preview_strategy),
        'changed_outcomes': _changed_outcomes(original, preview, changed),
        'non_simulatable_params': _non_simulatable_params(record),
    }


def save_copy(record_id, name, params):
    record = get_record(record_id)
    strategy = parameter_strategy(record, params)
    if not isinstance(name, str) or not name.strip():
        raise DecisionError('请输入策略副本名称')
    # Saving uses today's validator: never silently substitute a changed module
    # implementation for the module recorded in the decision.
    current_modules = se._module_by_id()
    for step in strategy['steps']:
        if step.get('enabled') is False:
            continue
        mid = step['module_id']
        if record['modules'].get(mid) != current_modules.get(mid):
            raise DecisionError('策略模块版本已变化，无法安全另存此记录的参数')
    strategy.update(id=f"custom.{strategy['strategy_type']}.{uuid.uuid4().hex}", name=name.strip(), origin='custom', readonly=False)
    strategy.pop('created_at', None)
    strategy.pop('updated_at', None)
    saved = se.save_strategy(strategy)
    return {'ok': True, 'strategy': saved, 'enabled': False}
