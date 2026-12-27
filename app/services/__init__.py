"""Do not eagerly load trading clients just to resolve a service submodule."""
from importlib import import_module

_EXPORTS = {
    "with_retry": "retry",
    "IflowClient": "iflow_client",
    "fetch_iflow_rows": "iflow_client",
    "BuffClient": "buff_client",
    "create_buff_client_from_config": "buff_client",
    "SteamClient": "steam_client",
    "create_steam_client": "steam_client",
    "StabilityAnalyzer": "analysis_client",
}
__all__ = list(_EXPORTS)


def __getattr__(name):
    if name not in _EXPORTS:
        raise AttributeError(name)
    value = getattr(import_module(f".{_EXPORTS[name]}", __name__), name)
    globals()[name] = value
    return value
