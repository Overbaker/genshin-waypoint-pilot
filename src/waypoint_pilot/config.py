"""Configuration loading: defaults < JSON file < WAYPOINT_PILOT_* env vars < explicit overrides.

Nothing machine-specific is hardcoded in the package. Put local paths and the
relay URL in a JSON file (see `config.example.json`), pointed to by `--config`,
`$WAYPOINT_PILOT_CONFIG`, or `./waypoint_pilot.json` (git-ignored).
"""

from __future__ import annotations

import json
import os
from dataclasses import fields, replace
from pathlib import Path
from typing import Any, Mapping

from .models import RunnerConfig

ENV_PREFIX = "WAYPOINT_PILOT_"
CONFIG_ENV = ENV_PREFIX + "CONFIG"
DEFAULT_CONFIG_FILE = "waypoint_pilot.json"

_FIELD_TYPES = {f.name: (f.type if isinstance(f.type, str) else f.type.__name__) for f in fields(RunnerConfig)}
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", ""}


class ConfigError(ValueError):
    pass


def _coerce(name: str, value: Any) -> Any:
    kind = _FIELD_TYPES[name]
    try:
        if kind == "bool":
            if isinstance(value, bool):
                return value
            s = str(value).strip().lower()
            if s in _TRUE:
                return True
            if s in _FALSE:
                return False
            raise ValueError(value)
        if kind == "int":
            if isinstance(value, bool):
                raise ValueError(value)
            return int(value)
        if kind == "float":
            if isinstance(value, bool):
                raise ValueError(value)
            return float(value)
        return str(value)
    except (TypeError, ValueError):
        raise ConfigError(f"invalid value for {name} ({kind}): {value!r}") from None


def _check_keys(data: Mapping[str, Any], source: str) -> None:
    unknown = sorted(set(data) - set(_FIELD_TYPES))
    if unknown:
        raise ConfigError(f"unknown config key(s) in {source}: {', '.join(unknown)}")


def resolve_config_path(path: str | os.PathLike | None, env: Mapping[str, str]) -> Path | None:
    if path:
        p = Path(path)
        if not p.exists():
            raise ConfigError(f"config file not found: {p}")
        return p
    if env.get(CONFIG_ENV):
        p = Path(env[CONFIG_ENV])
        if not p.exists():
            raise ConfigError(f"config file not found (${CONFIG_ENV}): {p}")
        return p
    p = Path(DEFAULT_CONFIG_FILE)
    return p if p.exists() else None


def load_config_file(path: str | os.PathLike) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8-sig") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: top level must be a JSON object")
    data = {k: v for k, v in data.items() if not k.startswith("_")}  # allow "_comment" keys
    _check_keys(data, str(path))
    return data


def env_overrides(env: Mapping[str, str]) -> dict[str, str]:
    out = {}
    for name in _FIELD_TYPES:
        key = ENV_PREFIX + name.upper()
        if key in env:
            out[name] = env[key]
    return out


def load_config(
    path: str | os.PathLike | None = None,
    env: Mapping[str, str] | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> RunnerConfig:
    """Build a RunnerConfig. `overrides` entries whose value is None are ignored."""
    env = os.environ if env is None else env
    merged: dict[str, Any] = {}
    cfg_path = resolve_config_path(path, env)
    if cfg_path is not None:
        merged.update(load_config_file(cfg_path))
    merged.update(env_overrides(env))
    if overrides:
        ov = {k: v for k, v in overrides.items() if v is not None}
        _check_keys(ov, "overrides")
        merged.update(ov)
    return replace(RunnerConfig(), **{k: _coerce(k, v) for k, v in merged.items()})


def missing_live_settings(cfg: RunnerConfig) -> list[str]:
    """Names of settings that must be configured before a live run."""
    need = ["tp_path", "bgi_exe_path"]
    if cfg.enable_lumine2:
        need += ["lumine2_script_path", "relay_health_url"]
    return [n for n in need if not getattr(cfg, n)]
