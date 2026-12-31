"""Bucle del Vigilante 24/7: recolecta métricas técnicas no invasivas y envía latidos al Control Plane."""

from __future__ import annotations

import asyncio
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import httpx

from . import __version__
from .audit import build_health_audit_report
from .backup_granular import build_local_cloud_tar_gz, run_backup_snapshot, sync_verified_db_rescue_to_cloud, upload_local_config_backup
from .config import CONFIG_DIR, get_local_restic_password, load_options, load_state, save_state
from .ha_client import (
    check_trusted_proxies,
    create_persistent_notification,
    detect_local_ha_protocol,
    dismiss_persistent_notification,
    fetch_supervisor_addons,
)


def _read_cpu_temp_c() -> Optional[float]:
    for path in (
        Path("/sys/class/thermal/thermal_zone0/temp"),
        Path("/sys/class/hwmon/hwmon0/temp1_input"),
    ):
        if path.exists():
            try:
                val = float(path.read_text(encoding="utf-8").strip())
                return round(val / 1000.0 if val > 200 else val, 1)
            except Exception:
                continue
    return None


def _read_ram_percent() -> Optional[float]:
    meminfo = Path("/proc/meminfo")
    if not meminfo.exists():
        return None
    try:
        vals: dict[str, int] = {}
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) >= 2:
                vals[parts[0].rstrip(":")] = int(parts[1])
        total = vals.get("MemTotal", 0)
        avail = vals.get("MemAvailable", vals.get("MemFree", 0))
        if total > 0:
            return round(((total - avail) / total) * 100.0, 1)
    except Exception:
        pass
    return None


def collect_system_metrics(config_dir: Path = CONFIG_DIR) -> dict[str, Any]:
    target = config_dir if config_dir.exists() else Path("/")
    disk_pct = 0.0
    disk_free_gb = 0.0
    try:
        du = shutil.disk_usage(target)
        disk_pct = round((du.used / max(1, du.total)) * 100.0, 1)
        disk_free_gb = round(du.free / (1024**3), 2)
    except Exception:
        pass

    db_path = config_dir / "home-assistant_v2.db"
    db_size_mb = round(db_path.stat().st_size / (1024 * 1024), 1) if db_path.exists() else 0.0

    return {
        "disk_percent": disk_pct,
        "disk_free_gb": disk_free_gb,
        "db_size_mb": db_size_mb,
        "ram_percent": _read_ram_percent(),
        "cpu_temp_c": _read_cpu_temp_c(),
    }


async def send_single_heartbeat() -> dict[str, Any]:
    opts = load_options()
    state = load_state()
    token = (state.get("companion_token") or "").strip()
    control_url = (state.get("control_url") or opts.get("control_url") or "").rstrip("/")
    if not token or not control_url:
        return {"ok": False, "skipped": True, "reason": "No vinculado aún con DomoPanel."}

    proto = await detect_local_ha_protocol()
    metrics = collect_system_metrics()
    tp = check_trusted_proxies()
    addons = await fetch_supervisor_addons()

    payload = {
        "addon_version": __version__,
        "ha_version": proto.get("ha_version"),
        "ha_reachable": bool(proto.get("api_reachable")),
        "local_https_detected": bool(proto.get("local_https_detected")),
        "trusted_proxies_ok": bool(tp.get("configured")),
        "disk_percent": metrics.get("disk_percent"),
        "disk_free_gb": metrics.get("disk_free_gb"),
        "db_size_mb": metrics.get("db_size_mb"),
        "ram_percent": metrics.get("ram_percent"),
        "cpu_temp_c": metrics.get("cpu_temp_c"),
        "addons_summary": [
            {"slug": a["slug"], "state": a["state"]}
            for a in addons
            if any(k in str(a.get("slug") or "") for k in ("zigbee", "mosquitto", "node", "esphome", "frigate"))
        ],
        "modules": state.get("modules") or {},
    }

    async with httpx.AsyncClient(timeout=12.0) as client:
        r = await client.post(
            f"{control_url}/api/companion/heartbeat",
            headers={"Authorization": f"Bearer {token}"},
            json=payload,
        )
        now_iso = datetime.now(timezone.utc).isoformat()
        state["last_heartbeat_at"] = now_iso
        if r.status_code == 200:
            data = r.json()
            state["last_heartbeat_ok"] = True
            if isinstance(data.get("modules"), dict):
                state["modules"].update(data["modules"])

            # Sincronizar avisos de mantenimiento en la campanita nativa de Home Assistant
            active_notices = data.get("active_notices") or []
            dismiss_ids = data.get("dismiss_notice_ids") or []
            synced_notices = state.get("synced_notices")
            if not isinstance(synced_notices, dict):
                synced_notices = {}
            for n in active_notices:
                if not isinstance(n, dict):
                    continue
                nid = str(n.get("notification_id") or "").strip()
                ver = str(n.get("updated_at_iso") or n.get("status") or "1")
                if not nid or synced_notices.get(nid) == ver:
                    continue
                ok_n = await create_persistent_notification(
                    nid,
                    str(n.get("title") or "DomoPanel"),
                    str(n.get("message") or n.get("raw_title") or ""),
                )
                if ok_n:
                    synced_notices[nid] = ver
            for did in dismiss_ids:
                did_s = str(did or "").strip()
                if did_s and did_s in synced_notices:
                    await dismiss_persistent_notification(did_s)
                    synced_notices.pop(did_s, None)
            state["synced_notices"] = synced_notices
            save_state(state)

            # Ejecutar órdenes remotas solicitadas desde domopanel.com (ej. lanzar auditoría o backup)
            pending_cmd = str(data.get("pending_command") or "").strip().lower()
            if pending_cmd == "run_audit":
                report = await build_health_audit_report()
                await client.post(
                    f"{control_url}/api/companion/audit-upload",
                    headers={"Authorization": f"Bearer {token}"},
                    json=report,
                    timeout=25.0,
                )
                state["last_audit_at"] = datetime.now(timezone.utc).isoformat()
                save_state(state)
            elif pending_cmd == "run_backup":
                bak = await asyncio.to_thread(
                    run_backup_snapshot,
                    password=get_local_restic_password(),
                )
                ok_tar, tar_bytes, tar_msg = await asyncio.to_thread(build_local_cloud_tar_gz)
                if ok_tar and tar_bytes:
                    try:
                        await upload_local_config_backup(
                            control_url,
                            token,
                            tar_bytes,
                            trigger="scheduled",
                            raw_size_bytes=int(bak.get("raw_bytes") or 0),
                        )
                    except Exception:
                        pass
                # Si el hogar tiene Plan Backup Completo + Escudo BD, pasar pre-ITV diaria y subir BD verificada
                if data.get("has_db_rescue"):
                    try:
                        await sync_verified_db_rescue_to_cloud(
                            control_url,
                            token,
                            force=False,
                            trigger="scheduled",
                        )
                    except Exception:
                        pass
                if bak.get("ok") or ok_tar:
                    state["last_backup_at"] = datetime.now(timezone.utc).isoformat()
                    save_state(state)
            return {"ok": True, "server_reply": data}

        if r.status_code == 401:
            state["paired"] = False
            state["companion_token"] = ""
            state["last_heartbeat_ok"] = False
            save_state(state)
            return {"ok": False, "status_code": 401, "detail": "Hogar desvinculado en DomoPanel."}

        state["last_heartbeat_ok"] = False
        save_state(state)
        return {"ok": False, "status_code": r.status_code, "detail": r.text[:200]}


async def watchdog_background_loop() -> None:
    """Bucle infinito de vigilancia que corre mientras el Add-on está encendido."""
    await asyncio.sleep(4)
    while True:
        opts = load_options()
        state = load_state()
        interval = int(opts.get("heartbeat_interval_sec") or 60)
        if state.get("paired"):
            try:
                await send_single_heartbeat()
            except Exception:
                pass
        await asyncio.sleep(interval)
