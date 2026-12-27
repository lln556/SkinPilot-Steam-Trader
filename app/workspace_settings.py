"""Operator defaults, separate from the immutable configuration of a live managed run."""
from contextlib import contextmanager
from hashlib import sha256
import json
import math
import re
from threading import RLock

from app.config_schema import merge, validate_and_fill
from config import _atomic_write_json

_LOCK = RLock()
# Only these non-secret controls can be transferred to ordinary business mode.
_FIELDS = {
    'iflow': {'sort_by': {'sell', 'buy'}, 'type': r'[a-zA-Z0-9_]{1,32}',
              'platforms': r'(?i)(?:buff|youpin|c5|eco)(?:\s*[,\-]\s*(?:buff|youpin|c5|eco)){0,3}',
              'min_price': (float, 0, 1000000), 'max_price': (float, .01, 1000000),
              'min_volume': (int, 0, 100000000), 'steam_min_volume_24h': (int, 1, 100000000)},
    'buff': {'pay_method': {'alipay', 'wechat'}},
    'pipeline': {'start_time_limit_enabled': bool, 'start_time_hour': (int, 0, 23),
                 'end_time_hour': (int, 0, 23), 'retry_interval_seconds': (int, 60, 86400),
                 'current_price_refresh_minutes': (int, 1, 1440)},
    'notify': {'holdings_report_interval_hours': (int, 0, 720),
               'holdings_report_change_threshold_pct': (int, 1, 100)},
    'inventory': {'refresh_seconds': (int, 600, 86400)},
    'system': {'timezone': r'[A-Za-z0-9_+./-]{1,128}', 'timezone_offset_minutes': (int, -840, 840),
               'exchange_rate_refresh_hours': (float, 0, 720), 'buff_session_keepalive_enabled': bool,
               'session_keepalive_hours': (float, .5, 720), 'buff_session_check_interval_minutes': (int, 0, 10080)},
    'steam_deals': {'enabled': bool, 'auto_refresh_days': (int, 0, 3650),
                    'max_game_threads': (int, 1, 20), 'max_region_threads': (int, 1, 16)},
}


def _valid(value, rule):
    if rule is bool:
        return type(value) is bool
    if isinstance(rule, set):
        return isinstance(value, str) and value in rule
    if isinstance(rule, str):
        return isinstance(value, str) and bool(re.fullmatch(rule, value)) and '..' not in value
    if isinstance(rule, tuple):
        kind, low, high = rule
        return (type(value) in ((int, float) if kind is float else (int,)) and
                low <= value <= high and math.isfinite(value))
    return False


def validate(patch, base):
    if not isinstance(patch, dict) or not patch:
        raise ValueError("请提交需要修改的设置")
    for section, changes in patch.items():
        if not isinstance(changes, dict) or not changes:
            raise ValueError("无效的设置分组")
        for key, value in changes.items():
            if not _valid(value, _FIELDS.get(section, {}).get(key)):
                raise ValueError("请检查设置的取值范围，不能修改密钥或交易权限")
    settings = merge(base, patch)
    if settings['iflow']['min_price'] > settings['iflow']['max_price']:
        raise ValueError("最低价不能高于最高价")
    if 0 < settings['system']['buff_session_check_interval_minutes'] < 15:
        raise ValueError("登录检测间隔应为 0 或至少 15 分钟")
    return settings


@contextmanager
def locked(folder):
    with _LOCK, (folder/'.lock').open('a+b') as lock:
        # The Linux console and the ordinary business process must not race a handoff.
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _read(path):
    if not path.exists():
        return {}
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 16384:
        raise ValueError("invalid defaults")
    return json.loads(path.read_bytes())


def snapshot(folder, base, body=None):
    if 'config' not in base:
        return base, 503
    path = folder/'settings.json'
    with locked(folder):
        saved = _read(path)
        current = validate(saved, base['config']) if saved else base['config']
        def version(data):
            return sha256(json.dumps([base['revision'], data], sort_keys=True).encode()).hexdigest()
        if body is not None:
            if not isinstance(body, dict) or set(body) != {'revision','config'} or body['revision'] != version(saved):
                return {'ok': False, 'error': '设置已被修改，请刷新后重新核对'}, 409
            try:
                current = validate(body['config'], current)
            except ValueError as error:
                return {'ok': False, 'error': str(error)}, 400
            saved = merge(saved, body['config'])
            _atomic_write_json(path, saved)
        return {**base, 'ok': True, 'config': current, 'revision': version(saved)}, 200


def adopt_defaults():
    """Only at ordinary API startup, never in a pinned buyer, observer or migration."""
    from app.operation_mode import require_business
    from app.config_loader import _config_update_lock, _invalidate_config_cache
    from config import get_app_config_path, load_app_config, save_app_config
    require_business()
    path = get_app_config_path().parent/'workspace'/'settings.json'
    if not path.exists():
        return
    with _config_update_lock, locked(path.parent):
        if not path.exists():
            return
        patch = _read(path)
        original = load_app_config()
        validate(patch, validate_and_fill(original))
        save_app_config(merge(original, patch))
        _invalidate_config_cache()
        path.unlink()
