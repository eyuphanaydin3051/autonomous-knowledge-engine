"""Workspace configuration: `config.yaml` (settings) and `.env` (secrets)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List

import yaml

from .profile import Profile, load_profile

REPO_ROOT = Path(__file__).resolve().parents[2]
SECRET_KEYS = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_ALLOWED_USER_ID", "DISCORD_WEBHOOK_URL", "NTFY_TOPIC_URL")
FREE_FORM = ("models.chains", "models.providers")  # the user picks the keys here

DEFAULTS: Dict[str, Any] = {
    "workspace_root": ".",
    "profile": "",
    "scan_interval_sec": 30,
    "stability_sec": 4,
    "allow_full_permissions": False,
    "panel": {"host": "127.0.0.1", "port": 8770},
    "models": {"chains": {}, "providers": {}},
    "quota": {"pause_minutes": 20, "claude_min_session_remaining_pct": 0, "claude_min_weekly_remaining_pct": 0},
    "telegram": {"enabled": False, "stale_minutes": 15},
    "notifications": {"providers": [], "quiet_start": "", "quiet_end": ""},
}


class ConfigError(ValueError):
    """config.yaml is missing or wrong."""


def _merge(base: Dict[str, Any], over: Dict[str, Any], where: str = "") -> Dict[str, Any]:
    out = dict(base)
    for key, value in over.items():
        path = f"{where}.{key}" if where else str(key)
        if where not in FREE_FORM and key not in base:
            raise ConfigError(f"config.yaml: bilinmeyen ayar: {path}")
        if value is None:
            continue
        if isinstance(base.get(key), dict):
            if not isinstance(value, dict):
                raise ConfigError(f"config.yaml: {path} bir sözlük olmalı")
            out[key] = _merge(base[key], value, path)
        else:
            out[key] = value
    return out


def read_dotenv(path: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip().strip("\"'")
    return values


@dataclass
class Config:
    path: Path
    workspace: Path
    profile: Profile
    data: Dict[str, Any]
    env: Dict[str, str]

    @property
    def state_dir(self) -> Path:
        return self.workspace / ".ake"

    @property
    def jobs_dir(self) -> Path:
        return self.workspace / "_jobs"

    def chain(self, name: str) -> List[str]:
        chain = self.data["models"]["chains"].get(name)
        if not chain or not isinstance(chain, list):
            raise ConfigError(f"config.yaml: models.chains.{name} tanımlı değil")
        return [str(m) for m in chain]


def _profile_root(name: str, workspace: Path) -> Path:
    if not name or any(c in name for c in "/\\:") or ".." in name:
        raise ConfigError(f"config.yaml: geçersiz profile: {name!r}")
    for base in (workspace / "profiles", REPO_ROOT / "profiles"):
        if (base / name / "profile.yaml").is_file():
            return base / name
    raise ConfigError(f"Profil bulunamadı: {name}")


def load_config(path: Path) -> Config:
    path = path.resolve()
    if not path.is_file():
        raise ConfigError(f"config.yaml bulunamadı: {path} (önce: python ake.py init)")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: sözlük olmalı")
    data = _merge(DEFAULTS, raw)
    workspace = (path.parent / str(data["workspace_root"])).resolve()
    env = read_dotenv(workspace / ".env")
    for key in SECRET_KEYS:
        if os.environ.get(key):
            env[key] = os.environ[key]
    cfg = Config(path, workspace, load_profile(_profile_root(str(data["profile"]), workspace)), data, env)
    for jt in cfg.profile.job_types:
        for stage in jt.stages:
            if stage.type == "agent":
                cfg.chain(stage.model)
            if stage.permissions == "full" and not data["allow_full_permissions"]:
                raise ConfigError(
                    f"{jt.id}/{stage.id} tam yetki istiyor (permissions: full). Profile güveniyorsan "
                    "config.yaml içinde allow_full_permissions: true yap.")
    return cfg
