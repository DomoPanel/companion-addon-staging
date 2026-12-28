"""Gestión de configuración, estado persistente y referencias locales de DomoPanel Companion."""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path
from typing import Any

DATA_DIR = Path(os.environ.get("COMPANION_DATA_DIR", "/data"))
CONFIG_DIR = Path(os.environ.get("HA_CONFIG_DIR", "/config"))
ADDON_CONFIGS_DIR = Path(os.environ.get("HA_ADDON_CONFIGS_DIR", "/addon_configs"))
OPTIONS_PATH = DATA_DIR / "options.json"
STATE_PATH = DATA_DIR / "companion_state.json"
UNDO_DIR = DATA_DIR / "undo_snapshots"
VISION_REFS_DIR = DATA_DIR / "vision_refs"

DEFAULT_OPTIONS: dict[str, Any] = {
    "control_url": os.environ.get("DOMOPANEL_CONTROL_URL", "https://domohelper.com"),
    "heartbeat_interval_sec": 60,
}


def get_local_restic_password() -> str:
    """Devuelve la clave local autogestionada para cifrar las copias Restic en /data/local_restic_repo.
    - Si existía una contraseña previa en options.json o un repositorio previo con clave por defecto, la conserva
      para no romper copias locales anteriores.
    - En instalaciones nuevas genera una clave aleatoria de 256 bits y la persiste en companion_state.json."""
    opts = load_options()
    legacy_opt_pw = str(opts.get("backup_password") or "").strip()
    if legacy_opt_pw:
        return legacy_opt_pw

    state = load_state()
    saved_pw = str(state.get("local_restic_password") or "").strip()
    if saved_pw:
        return saved_pw

    # Si ya existe un repo local previo sin clave guardada en state, mantener la clave heredada para no romperlo
    repo_dir = DATA_DIR / "local_restic_repo"
    if repo_dir.exists() and any(repo_dir.iterdir()):
        chosen = "domopanel-local-default-key"
    else:
        chosen = secrets.token_urlsafe(32)
    state["local_restic_password"] = chosen
    save_state(state)
    return chosen


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    UNDO_DIR.mkdir(parents=True, exist_ok=True)
    VISION_REFS_DIR.mkdir(parents=True, exist_ok=True)


def load_options() -> dict[str, Any]:
    opts = dict(DEFAULT_OPTIONS)
    if OPTIONS_PATH.exists():
        try:
            raw = json.loads(OPTIONS_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                opts.update(raw)
        except Exception:
            pass
    # Variables de entorno tienen prioridad en despliegues standalone/pruebas
    if os.environ.get("DOMOPANEL_CONTROL_URL"):
        opts["control_url"] = os.environ["DOMOPANEL_CONTROL_URL"].strip()
    opts["control_url"] = str(opts.get("control_url") or "https://domohelper.com").rstrip("/")
    opts["heartbeat_interval_sec"] = max(30, min(300, int(opts.get("heartbeat_interval_sec") or 60)))
    return opts


def load_state() -> dict[str, Any]:
    ensure_dirs()
    if STATE_PATH.exists():
        try:
            raw = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
        except Exception:
            pass
    return {
        "paired": False,
        "home_id": None,
        "home_name": "",
        "companion_token": "",
        "control_url": "",
        "pair_code": "",
        "poll_secret": "",
        "modules": {
            "watchdog": True,
            "backup_granular": True,
            "audit_copilot": True,
            "vision_bridge": True,
            "tunnel_proxy": False,
        },
        "vision_refs": [],
        "last_heartbeat_ok": None,
        "last_heartbeat_at": None,
        "last_backup_at": None,
        "last_audit_at": None,
        "last_undo_id": None,
    }


def save_state(state: dict[str, Any]) -> None:
    ensure_dirs()
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    tmp.replace(STATE_PATH)
