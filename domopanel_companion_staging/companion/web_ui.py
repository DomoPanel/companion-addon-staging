"""Interfaz web Ingress (puerto 8099) de DomoPanel Companion dentro de Home Assistant.

Incluye:
- Asistente paso a paso (Wizard) con validación en vivo (Verificando -> OK / Fallo):
  1. Diagnóstico automático de Home Assistant (HTTP vs HTTPS/DuckDNS, API nativa, trusted_proxies).
  2. Vinculación en 2 clics con código corto (DP-XXXX) o token directo de domopanel.com.
  3. Activación de módulos y comprobación final en vivo.
- Panel de Auditoría de Salud (ITV), Backups Granulares + botón Deshacer,
  y Puente local de «Visión IA» con fotos de referencia guardadas en local.
"""

from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response

from . import __version__
from .audit import build_health_audit_report
from .backup_granular import (
    GRANULAR_SCOPES,
    build_local_cloud_tar_gz,
    decrypt_dpenc2_file,
    discard_undo_point,
    list_backup_snapshots,
    list_undo_points,
    restore_granular_snapshot,
    run_backup_snapshot,
    sync_verified_db_rescue_to_cloud,
    undo_last_restore,
    upload_local_config_backup,
)
from .config import (
    CONFIG_DIR,
    VISION_REFS_DIR,
    ensure_dirs,
    get_local_restic_password,
    load_options,
    load_state,
    save_state,
)
from .ha_client import (
    apply_trusted_proxies_safely,
    call_ha_service,
    fetch_ha_vision_suggestions,
    install_vision_automation_safely,
    install_vision_shell_command_safely,
    check_trusted_proxies,
    detect_local_ha_protocol,
)
from .connect_client import connect_tunnel_background_loop
from .watchdog import collect_system_metrics, send_single_heartbeat, watchdog_background_loop

_bg_task: Optional[asyncio.Task] = None
_connect_task: Optional[asyncio.Task] = None


_DP_ICON_JS = """(function () {
  window.customIcons = window.customIcons || {};
  window.customIcons.dp = {
    getIcon: async function (name) {
      if (name === 'domopanel') {
        return {
          path: 'M12 3.2L21 10.6H18.8V18.2C18.8 19.2 18 20 17 20H7C6 20 5.2 19.2 5.2 18.2V10.6H3L12 3.2ZM7.6 10.4V18H11V10.4H7.6ZM12.4 10.4V13.6H16.4V10.4H12.4ZM12.4 14.8V18H16.4V14.8H12.4Z',
          viewBox: '0 0 24 24',
        };
      }
      return { path: '' };
    },
    getIconList: async function () {
      return [{ name: 'domopanel' }];
    },
  };
})();
"""


def _ensure_ha_custom_icon() -> None:
    """Registra el icono vectorial oficial dp:domopanel en Home Assistant local (idempotente)."""
    try:
        cfg_dir = Path(os.environ.get("HA_CONFIG_DIR", "/config"))
        if not cfg_dir.exists():
            return
        www_dir = cfg_dir / "www"
        www_dir.mkdir(parents=True, exist_ok=True)
        js_path = www_dir / "domopanel_icon.js"
        if not js_path.exists() or js_path.read_text(encoding="utf-8", errors="ignore") != _DP_ICON_JS:
            js_path.write_text(_DP_ICON_JS, encoding="utf-8")

        cfg_yaml = cfg_dir / "configuration.yaml"
        if not cfg_yaml.exists():
            return
        txt = cfg_yaml.read_text(encoding="utf-8")
        if "/local/domopanel_icon.js" in txt:
            return
        lines = txt.splitlines()
        out: list[str] = []
        inserted = False
        in_frontend = False
        for i, line in enumerate(lines):
            out.append(line)
            stripped = line.strip()
            if re.match(r"^frontend\s*:\s*$", line):
                in_frontend = True
                # Comprobar si ya existe extra_module_url dentro del bloque frontend:
                has_extra = False
                for nxt in lines[i + 1 :]:
                    if nxt and not nxt.startswith((" ", "\t", "#")):
                        break
                    if re.match(r"^\s+extra_module_url\s*:", nxt):
                        has_extra = True
                        break
                if not has_extra:
                    out.append("  extra_module_url:")
                    out.append("    - /local/domopanel_icon.js")
                    inserted = True
            elif in_frontend:
                if line and not line.startswith((" ", "\t", "#")):
                    in_frontend = False
                elif not inserted and re.match(r"^\s+extra_module_url\s*:\s*$", line):
                    out.append("    - /local/domopanel_icon.js")
                    inserted = True
        if not inserted:
            out.append("")
            out.append("frontend:")
            out.append("  extra_module_url:")
            out.append("    - /local/domopanel_icon.js")
        cfg_yaml.write_text("\n".join(out) + "\n", encoding="utf-8")
        print("[DomoPanel Companion] Registrado icono oficial dp:domopanel en configuration.yaml", flush=True)
    except Exception as exc:
        print(f"[DomoPanel Companion] Error registrando icono dp:domopanel: {exc}", flush=True)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _bg_task, _connect_task
    ensure_dirs()
    _ensure_ha_custom_icon()
    _bg_task = asyncio.create_task(watchdog_background_loop())
    _connect_task = asyncio.create_task(connect_tunnel_background_loop())
    try:
        yield
    finally:
        if _bg_task:
            _bg_task.cancel()
        if _connect_task:
            _connect_task.cancel()


app = FastAPI(title="DomoPanel Companion", version=__version__, lifespan=lifespan)


@app.get("/health")
async def health():
    return {"ok": True, "version": __version__}


@app.get("/api/diagnostics")
async def api_diagnostics():
    """Paso 1 del Asistente: diagnóstico en vivo del Home Assistant local."""
    opts = load_options()
    state = load_state()
    proto = await detect_local_ha_protocol()
    tp = check_trusted_proxies()
    metrics = collect_system_metrics()

    control_url = (state.get("control_url") or opts["control_url"]).rstrip("/")
    cloud_ok = False
    cloud_detail = ""
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            r = await client.get(f"{control_url}/health")
            cloud_ok = r.status_code < 400
            cloud_detail = f"Conectado a {control_url}" if cloud_ok else f"HTTP {r.status_code}"
    except Exception as exc:
        cloud_detail = f"Sin conexión con {control_url}: {str(exc)[:100]}"

    return {
        "version": __version__,
        "control_url": control_url,
        "cloud_reachable": cloud_ok,
        "cloud_detail": cloud_detail,
        "ha": proto,
        "trusted_proxies": tp,
        "metrics": metrics,
        "paired": bool(state.get("paired")),
        "home_name": state.get("home_name") or proto.get("location_name") or "",
        "pair_code": state.get("pair_code") or "",
        "modules": state.get("modules") or {},
        "last_heartbeat_at": state.get("last_heartbeat_at"),
        "last_heartbeat_ok": state.get("last_heartbeat_ok"),
        "last_audit_at": state.get("last_audit_at"),
        "last_backup_at": state.get("last_backup_at"),
        "last_undo_id": state.get("last_undo_id"),
    }


@app.post("/api/trusted-proxies/apply")
async def api_apply_trusted_proxies():
    ok, msg, bak = apply_trusted_proxies_safely()
    return JSONResponse({"ok": ok, "message": msg, "backup_file": bak}, status_code=200 if ok else 400)


@app.post("/api/pair/start")
async def api_pair_start(request: Request):
    """Solicita al Control Plane un código corto de vinculación DP-XXXX (estilo Smart TV)."""
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    opts = load_options()
    state = load_state()
    control_url = str(body.get("control_url") or state.get("control_url") or opts["control_url"]).strip().rstrip("/")
    proto = await detect_local_ha_protocol()
    suggested_name = str(body.get("home_name") or proto.get("location_name") or "Mi Home Assistant Local").strip()[:80]

    async with httpx.AsyncClient(timeout=12.0) as client:
        r = await client.post(
            f"{control_url}/api/companion/pair/start",
            json={
                "suggested_name": suggested_name,
                "ha_version": proto.get("ha_version"),
                "local_https_detected": bool(proto.get("local_https_detected")),
                "addon_version": __version__,
            },
        )
        if r.status_code >= 400:
            raise HTTPException(r.status_code, r.text[:200])
        data = r.json()

    state["control_url"] = control_url
    state["pair_code"] = data["pair_code"]
    state["poll_secret"] = data["poll_secret"]
    state["home_name"] = suggested_name
    save_state(state)
    return {
        "ok": True,
        "pair_code": data["pair_code"],
        "expires_in_sec": data.get("expires_in_sec", 900),
        "confirm_url": f"{control_url}/companion",
    }


@app.post("/api/pair/poll")
async def api_pair_poll():
    """Comprueba si el usuario ya confirmó el código DP-XXXX en domopanel.com."""
    state = load_state()
    opts = load_options()
    control_url = (state.get("control_url") or opts["control_url"]).rstrip("/")
    code = state.get("pair_code") or ""
    secret = state.get("poll_secret") or ""
    if not code or not secret:
        return {"paired": False, "status": "no_code"}

    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.post(
            f"{control_url}/api/companion/pair/poll",
            json={"pair_code": code, "poll_secret": secret},
        )
        if r.status_code >= 400:
            return {"paired": False, "status": "error", "detail": r.text[:160]}
        data = r.json()

    if data.get("paired") and data.get("companion_token"):
        state["paired"] = True
        state["home_id"] = data.get("home_id")
        state["home_name"] = data.get("home_name") or state.get("home_name")
        state["companion_token"] = data["companion_token"]
        state["pair_code"] = ""
        state["poll_secret"] = ""
        if isinstance(data.get("modules"), dict):
            state["modules"].update(data["modules"])
        save_state(state)
        hb = await send_single_heartbeat()
        return {"paired": True, "home_name": state["home_name"], "heartbeat": hb}

    return {"paired": False, "status": data.get("status", "pending")}


@app.post("/api/pair/manual-token")
async def api_pair_manual_token(request: Request):
    """Alternativa directa: pegar un token de vinculación generado en domopanel.com."""
    body = await request.json()
    token = str(body.get("companion_token") or "").strip()
    control_url = str(body.get("control_url") or load_options()["control_url"]).strip().rstrip("/")
    if len(token) < 16:
        raise HTTPException(400, "Token inválido.")
    state = load_state()
    state["paired"] = True
    state["companion_token"] = token
    state["control_url"] = control_url
    save_state(state)
    hb = await send_single_heartbeat()
    if not hb.get("ok"):
        state["paired"] = False
        state["companion_token"] = ""
        save_state(state)
        raise HTTPException(401, "No se pudo validar el token con DomoPanel.")
    return {"ok": True, "heartbeat": hb}


def _wipe_local_pairing(state: dict[str, Any]) -> None:
    """Elimina por completo el token y el estado de vinculación local."""
    state["paired"] = False
    state["home_id"] = None
    state["companion_token"] = ""
    state["pair_code"] = ""
    state["poll_secret"] = ""
    state["modules"] = {}
    save_state(state)


@app.post("/api/pair/unlink")
async def api_pair_unlink():
    """Desvinculación atómica: exige confirmación efectiva de borrado en el panel de DomoPanel.
    Si DomoPanel no responde o devuelve error (distinto de 200/401), NO desvincula en local."""
    state = load_state()
    opts = load_options()
    token = (state.get("companion_token") or "").strip()
    control_url = (state.get("control_url") or opts["control_url"]).rstrip("/")

    if not state.get("paired") or not token:
        _wipe_local_pairing(state)
        return {"ok": True, "message": "El hogar ya estaba desvinculado."}

    if not control_url:
        raise HTTPException(
            502,
            "No hay servidor DomoPanel configurado para confirmar la desvinculación. La vinculación se mantiene.",
        )

    try:
        async with httpx.AsyncClient(timeout=12.0) as client:
            r = await client.post(
                f"{control_url}/api/companion/unlink",
                headers={"Authorization": f"Bearer {token}"},
            )
    except Exception as exc:
        raise HTTPException(
            502,
            f"No se pudo conectar con DomoPanel para confirmar la desvinculación ({str(exc)[:100]}). "
            "La desvinculación NO se ha realizado para evitar estados inconsistentes.",
        )

    if r.status_code in (200, 401):
        _wipe_local_pairing(state)
        return {
            "ok": True,
            "message": "Hogar desvinculado definitivamente en DomoPanel y token local eliminado.",
        }

    raise HTTPException(
        502,
        f"DomoPanel rechazó la confirmación de desvinculación (HTTP {r.status_code}). "
        "La desvinculación NO se ha realizado; inténtalo de nuevo.",
    )


async def _require_paired_live(required_module: Optional[str] = None) -> dict[str, Any]:
    """Verifica en vivo contra DomoPanel que el token sigue vigente, activo y con el módulo habilitado.
    Si DomoPanel responde 401, elimina inmediatamente el token local y bloquea la operación."""
    state = load_state()
    opts = load_options()
    token = (state.get("companion_token") or "").strip()
    control_url = (state.get("control_url") or opts["control_url"]).rstrip("/")
    if not state.get("paired") or not token or not control_url:
        raise HTTPException(
            403,
            "Este Home Assistant no está vinculado a ninguna cuenta de DomoPanel. Vincúlalo primero para usar Companion.",
        )

    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            r = await client.get(
                f"{control_url}/api/companion/verify-token",
                headers={"Authorization": f"Bearer {token}"},
            )
    except Exception as exc:
        raise HTTPException(
            503,
            f"No se pudo verificar la vinculación con DomoPanel ({str(exc)[:80]}). Operación bloqueada por seguridad.",
        )

    if r.status_code == 401:
        _wipe_local_pairing(state)
        raise HTTPException(
            401,
            "Este hogar fue desvinculado desde DomoPanel. Se ha eliminado el token local; vuelve a vincularlo para operar.",
        )
    if r.status_code == 403:
        detail = "DomoPanel Companion está pausado o desactivado en este hogar."
        try:
            detail = r.json().get("detail") or detail
        except Exception:
            pass
        raise HTTPException(403, detail)
    if r.status_code != 200:
        raise HTTPException(503, f"Error verificando autorización en DomoPanel (HTTP {r.status_code}).")

    data = r.json() or {}
    mods = data.get("modules") or {}
    if isinstance(mods, dict):
        state["modules"] = mods
        save_state(state)
    if required_module and not mods.get(required_module, False):
        raise HTTPException(403, f"El módulo '{required_module}' está desactivado en DomoPanel.")
    return state


@app.post("/api/heartbeat/now")
async def api_heartbeat_now():
    await _require_paired_live()
    return await send_single_heartbeat()


@app.post("/api/audit/run")
async def api_audit_run():
    """Ejecuta la Auditoría de Salud (ITV) en local y la sincroniza con DomoPanel (requiere token vigente en vivo)."""
    state = await _require_paired_live("audit_copilot")
    report = await build_health_audit_report()
    state["last_audit_at"] = report["generated_at"]
    save_state(state)

    uploaded = False
    ai_summary = None
    token = (state.get("companion_token") or "").strip()
    control_url = (state.get("control_url") or load_options()["control_url"]).rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.post(
                f"{control_url}/api/companion/audit-upload",
                headers={"Authorization": f"Bearer {token}"},
                json=report,
            )
            if r.status_code == 401:
                _wipe_local_pairing(state)
                raise HTTPException(401, "Este hogar fue desvinculado desde DomoPanel. Vuelve a vincularlo.")
            if r.status_code == 200:
                uploaded = True
                ai_summary = r.json().get("ai_summary")
    except HTTPException:
        raise
    except Exception:
        pass
    return {"ok": True, "uploaded": uploaded, "ai_summary": ai_summary, "report": report}


_BACKUP_JOB_STATE: dict[str, Any] = {
    "running": False,
    "mode": "config",
    "step": 0,
    "total_steps": 2,
    "step_label": "",
    "percent": 0,
    "done": False,
    "ok": False,
    "message": "",
    "updated_at": "",
}


def _set_backup_job(**kwargs: Any) -> None:
    _BACKUP_JOB_STATE.update(kwargs)
    _BACKUP_JOB_STATE["updated_at"] = datetime.now(timezone.utc).isoformat()


@app.get("/api/backups")
async def api_backups_list():
    await _require_paired_live("backup_granular")
    snaps = await asyncio.to_thread(list_backup_snapshots, password=get_local_restic_password())
    undos = list_undo_points()
    return {"snapshots": snaps, "scopes": GRANULAR_SCOPES, "undo_points": undos}


@app.get("/api/backups/status")
async def api_backups_status():
    return dict(_BACKUP_JOB_STATE)


async def _run_backup_job_bg(state: dict[str, Any], opts: dict[str, Any], refresh_db_rescue: bool) -> None:
    total_steps = 3 if refresh_db_rescue else 2
    try:
        _set_backup_job(
            step=1,
            step_label=f"Paso 1/{total_steps}: Creando copia local cifrada de configuración…",
            percent=15,
        )
        res = await asyncio.to_thread(run_backup_snapshot, password=get_local_restic_password())
        cloud_uploaded = False
        cloud_detail = ""
        token = (state.get("companion_token") or "").strip()
        control_url = (state.get("control_url") or opts["control_url"]).rstrip("/")

        _set_backup_job(
            step=2,
            step_label=f"Paso 2/{total_steps}: Empaquetando copia granular de configuración…",
            percent=42 if not refresh_db_rescue else 35,
        )
        ok_tar, tar_bytes, tar_msg = await asyncio.to_thread(build_local_cloud_tar_gz)
        if ok_tar and tar_bytes:
            tar_mb = round(len(tar_bytes) / (1024 * 1024), 2)
            _set_backup_job(
                step=2,
                step_label=f"Paso 2/{total_steps}: Subiendo copia a la nube ({tar_mb} MB)…",
                percent=68 if not refresh_db_rescue else 52,
            )
            up_res = await upload_local_config_backup(
                control_url,
                token,
                tar_bytes,
                trigger="manual",
                raw_size_bytes=int(res.get("raw_bytes") or 0),
            )
            if up_res.get("unauthorized"):
                _wipe_local_pairing(state)
                _set_backup_job(
                    running=False,
                    done=True,
                    ok=False,
                    percent=100,
                    step_label="Sesión desvinculada",
                    message="Este hogar fue desvinculado desde DomoPanel. Vuelve a vincularlo.",
                )
                return
            cloud_uploaded = bool(up_res.get("ok"))
            cloud_detail = str(up_res.get("message") or "")
        else:
            cloud_detail = f"⚠️ Subida de configuración a nube omitida: {tar_msg}"

        # En ejecución MANUAL respetamos estrictamente el checkbox
        db_detail = ""
        if refresh_db_rescue and token and control_url:
            _set_backup_job(
                step=3,
                step_label="Paso 3/3: Ejecutando pre-ITV anti-corrupción y subiendo BD histórica a la nube UE…",
                percent=78,
            )
            db_sync = await sync_verified_db_rescue_to_cloud(
                control_url,
                token,
                force=True,
                trigger="manual",
            )
            if db_sync.get("unauthorized"):
                _wipe_local_pairing(state)
                _set_backup_job(
                    running=False,
                    done=True,
                    ok=False,
                    percent=100,
                    step_label="Sesión desvinculada",
                    message="Este hogar fue desvinculado desde DomoPanel. Vuelve a vincularlo.",
                )
                return
            if db_sync.get("message"):
                db_detail = str(db_sync["message"])

        if res.get("ok") or cloud_uploaded:
            state["last_backup_at"] = datetime.now(timezone.utc).isoformat()
            save_state(state)
        parts = [p for p in (str(res.get("message") or ""), cloud_detail, db_detail) if p]
        final_msg = " · ".join(parts) if parts else "Copia completada."
        ok_final = bool(res.get("ok") or cloud_uploaded)
        _set_backup_job(
            running=False,
            step=total_steps,
            step_label="Copia completada correctamente" if ok_final else "Copia finalizada con incidencias",
            percent=100,
            done=True,
            ok=ok_final,
            message=final_msg,
        )
    except Exception as exc:
        _set_backup_job(
            running=False,
            done=True,
            ok=False,
            percent=100,
            step_label="Error ejecutando la copia",
            message=str(exc)[:180],
        )


@app.post("/api/backups/run")
async def api_backups_run(request: Request = None):
    state = await _require_paired_live("backup_granular")
    if _BACKUP_JOB_STATE.get("running"):
        return JSONResponse(
            {"ok": True, "started": False, "busy": True, "status": dict(_BACKUP_JOB_STATE), "message": "Ya hay una copia en curso."},
            status_code=202,
        )
    opts = load_options()
    refresh_db_rescue = False
    if request is not None:
        try:
            body = await request.json()
            if isinstance(body, dict):
                refresh_db_rescue = bool(body.get("refresh_db_rescue"))
        except Exception:
            pass

    total_steps = 3 if refresh_db_rescue else 2
    mode = "complete" if refresh_db_rescue else "config"
    _set_backup_job(
        running=True,
        mode=mode,
        step=1,
        total_steps=total_steps,
        step_label=f"Paso 1/{total_steps}: Creando copia local cifrada de configuración…",
        percent=12,
        done=False,
        ok=False,
        message="",
    )
    asyncio.create_task(_run_backup_job_bg(dict(state), dict(opts), refresh_db_rescue))
    return JSONResponse(
        {"ok": True, "started": True, "mode": mode, "status": dict(_BACKUP_JOB_STATE)},
        status_code=202,
    )


@app.post("/api/backups/restore")
async def api_backups_restore(request: Request):
    state = await _require_paired_live("backup_granular")
    body = await request.json()
    snap_id = str(body.get("snapshot_id") or "").strip()
    scope = str(body.get("scope") or "").strip()
    db_copy_id = str(body.get("db_copy_id") or "").strip()
    source = str(body.get("source") or "local").strip()
    if not scope or (scope != "database_rescue" and not snap_id):
        raise HTTPException(400, "Debes indicar snapshot_id y categoría (scope).")
    opts = load_options()

    tmp_db_dir = None
    db_gz_path: Optional[Path] = None
    tmp_cfg_dir = None
    cloud_tar_path: Optional[Path] = None
    token = (state.get("companion_token") or "").strip()
    control_url = (state.get("control_url") or opts["control_url"]).rstrip("/")

    if source == "cloud_cfg" and scope != "database_rescue":
        import shutil as _shutil
        import tempfile as _tempfile

        clean_sid = re.sub(r"[^0-9_]", "", snap_id)
        if not clean_sid:
            raise HTTPException(400, "Identificador de copia en nube UE no válido.")
        tmp_cfg_dir = Path(_tempfile.mkdtemp(prefix="dp_dl_cfg_"))
        cloud_tar_path = tmp_cfg_dir / f"cfg_{clean_sid}.tar.gz"
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                rp = await client.get(
                    f"{control_url}/api/companion/local-backup/{clean_sid}?presign=1",
                    headers={"Authorization": f"Bearer {token}"},
                )
            ps = rp.json() if rp.status_code == 200 else {"mode": "direct"}
            if ps.get("mode") == "s3" and ps.get("download_url"):
                enc_p = tmp_cfg_dir / f"cfg_{clean_sid}.tar.gz.enc"
                async with httpx.AsyncClient(timeout=180.0) as s3_cli:
                    async with s3_cli.stream("GET", str(ps["download_url"])) as rs3:
                        if rs3.status_code != 200:
                            _shutil.rmtree(tmp_cfg_dir, ignore_errors=True)
                            return JSONResponse({"ok": False, "error": f"Error descargando copia desde la nube (HTTP {rs3.status_code})."}, status_code=502)
                        with open(enc_p, "wb") as fout:
                            async for chunk in rs3.aiter_bytes(512 * 1024):
                                fout.write(chunk)
                await asyncio.to_thread(decrypt_dpenc2_file, enc_p, cloud_tar_path, str(ps["enc_key_hex"]), str(ps["mac_key_hex"]))
            else:
                async with httpx.AsyncClient(timeout=120.0) as client:
                    async with client.stream(
                        "GET",
                        f"{control_url}/api/companion/local-backup/{clean_sid}",
                        headers={"Authorization": f"Bearer {token}"},
                    ) as rc:
                        if rc.status_code != 200:
                            _shutil.rmtree(tmp_cfg_dir, ignore_errors=True)
                            return JSONResponse(
                                {"ok": False, "error": f"No se pudo descargar la copia de configuración de Nube UE (HTTP {rc.status_code})."},
                                status_code=400,
                            )
                        with open(cloud_tar_path, "wb") as fout:
                            async for chunk in rc.aiter_bytes(512 * 1024):
                                fout.write(chunk)
        except Exception as exc:
            _shutil.rmtree(tmp_cfg_dir, ignore_errors=True)
            return JSONResponse({"ok": False, "error": f"Error descargando copia de Nube UE: {str(exc)[:140]}"}, status_code=502)

    if scope in ("database_rescue", "full_with_db"):
        import shutil as _shutil
        import tempfile as _tempfile

        tmp_db_dir = Path(_tempfile.mkdtemp(prefix="dp_dl_db_"))
        db_gz_path = tmp_db_dir / "home-assistant_v2.db.gz"
        q_sep = f"?copy_id={db_copy_id}&presign=1" if db_copy_id else "?presign=1"
        dl_url = f"{control_url}/api/companion/local-db-rescue/download" + (f"?copy_id={db_copy_id}" if db_copy_id else "")
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                rp = await client.get(
                    f"{control_url}/api/companion/local-db-rescue/download{q_sep}",
                    headers={"Authorization": f"Bearer {token}"},
                )
            ps = rp.json() if rp.status_code == 200 else {"mode": "direct"}
            if ps.get("mode") == "s3" and ps.get("download_url"):
                enc_p = tmp_db_dir / "home-assistant_v2.db.gz.enc"
                async with httpx.AsyncClient(timeout=300.0) as s3_cli:
                    async with s3_cli.stream("GET", str(ps["download_url"])) as rs3:
                        if rs3.status_code != 200:
                            _shutil.rmtree(tmp_db_dir, ignore_errors=True)
                            if tmp_cfg_dir:
                                _shutil.rmtree(tmp_cfg_dir, ignore_errors=True)
                            return JSONResponse({"ok": False, "error": f"Error descargando BD desde la nube (HTTP {rs3.status_code})."}, status_code=502)
                        with open(enc_p, "wb") as fout:
                            async for chunk in rs3.aiter_bytes(1024 * 1024):
                                fout.write(chunk)
                await asyncio.to_thread(decrypt_dpenc2_file, enc_p, db_gz_path, str(ps["enc_key_hex"]), str(ps["mac_key_hex"]))
            else:
                async with httpx.AsyncClient(timeout=180.0) as client:
                    async with client.stream(
                        "GET",
                        dl_url,
                        headers={"Authorization": f"Bearer {token}"},
                    ) as rd:
                        if rd.status_code != 200:
                            _shutil.rmtree(tmp_db_dir, ignore_errors=True)
                            if tmp_cfg_dir:
                                _shutil.rmtree(tmp_cfg_dir, ignore_errors=True)
                            return JSONResponse(
                                {"ok": False, "error": f"No hay copia verificada de BD disponible en la nube (HTTP {rd.status_code})."},
                                status_code=400,
                            )
                        with open(db_gz_path, "wb") as fout:
                            async for chunk in rd.aiter_bytes(1024 * 1024):
                                fout.write(chunk)
        except Exception as exc:
            _shutil.rmtree(tmp_db_dir, ignore_errors=True)
            if tmp_cfg_dir:
                _shutil.rmtree(tmp_cfg_dir, ignore_errors=True)
            return JSONResponse({"ok": False, "error": f"Error descargando BD verificada: {str(exc)[:140]}"}, status_code=502)

    try:
        res = await restore_granular_snapshot(
            snapshot_id=snap_id,
            scope=scope,
            password=get_local_restic_password(),
            db_rescue_gz_path=db_gz_path,
            cloud_tar_gz_path=cloud_tar_path,
        )
    finally:
        import shutil as _shutil
        if tmp_db_dir:
            _shutil.rmtree(tmp_db_dir, ignore_errors=True)
        if tmp_cfg_dir:
            _shutil.rmtree(tmp_cfg_dir, ignore_errors=True)

    if res.get("undo_id"):
        state = load_state()
        state["last_undo_id"] = res["undo_id"]
        save_state(state)
    return JSONResponse(res, status_code=200 if res.get("ok") else 400)


@app.post("/api/backups/undo")
async def api_backups_undo(request: Request):
    await _require_paired_live("backup_granular")
    body = await request.json()
    undo_id = str(body.get("undo_id") or load_state().get("last_undo_id") or "").strip()
    if not undo_id:
        raise HTTPException(400, "No hay ningún punto de deshacer disponible.")
    ok, msg = await asyncio.to_thread(undo_last_restore, undo_id)
    if ok:
        await call_ha_service("automation", "reload")
    return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 400)


# ---------------------------------------------------------------------------
# Visión IA local: gestión de fotos de referencia (guardadas SOLO en casa del cliente)
# ---------------------------------------------------------------------------
@app.get("/api/vision/refs")
async def api_vision_refs_list():
    state = await _require_paired_live("vision_ojo_ia")
    return {"refs": state.get("vision_refs") or []}


@app.post("/api/vision/refs")
async def api_vision_refs_add(label: str = Form(...), category: str = Form("pet"), photo: UploadFile = File(...)):
    await _require_paired_live("vision_ojo_ia")
    clean_label = label.strip()[:60]
    clean_cat = category.strip().lower()
    if clean_cat not in ("pet", "person", "vehicle", "other"):
        clean_cat = "other"
    raw = await photo.read()
    if not raw or len(raw) > 2 * 1024 * 1024:
        raise HTTPException(400, "La foto de referencia debe pesar menos de 2 MB.")
    ensure_dirs()
    ref_id = f"ref_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S%f')}"
    ext = Path(photo.filename or "ref.jpg").suffix.lower() or ".jpg"
    if ext not in (".jpg", ".jpeg", ".png", ".webp"):
        ext = ".jpg"
    file_path = VISION_REFS_DIR / f"{ref_id}{ext}"
    file_path.write_bytes(raw)

    state = load_state()
    refs = state.get("vision_refs") or []
    refs.append({
        "id": ref_id,
        "label": clean_label,
        "category": clean_cat,
        "filename": file_path.name,
        "created_at": datetime.now(timezone.utc).isoformat(),
    })
    state["vision_refs"] = refs[:12]
    save_state(state)
    return {"ok": True, "refs": state["vision_refs"]}


@app.delete("/api/vision/refs/{ref_id}")
async def api_vision_refs_delete(ref_id: str):
    state = await _require_paired_live("vision_ojo_ia")
    refs = state.get("vision_refs") or []
    kept = []
    for r in refs:
        if r.get("id") == ref_id:
            p = VISION_REFS_DIR / Path(str(r.get("filename") or "")).name
            if p.exists():
                p.unlink(missing_ok=True)
        else:
            kept.append(r)
    state["vision_refs"] = kept
    save_state(state)
    return {"ok": True, "refs": kept}


@app.post("/api/ojo-ia/analyze")
async def api_ojo_ia_local_bridge(request: Request):
    """Recibe llamada del Blueprint de HA, adjunta referencias locales y consulta DomoPanel Visión IA."""
    state = await _require_paired_live("vision_ojo_ia")
    body = await request.json()
    token = (state.get("companion_token") or "").strip()
    control_url = (state.get("control_url") or load_options()["control_url"]).rstrip("/")

    image_b64 = str(body.get("image_b64") or "").strip()
    mime_type = str(body.get("mime_type") or "image/jpeg").strip()
    if not image_b64:
        img_path_str = str(body.get("image_path") or "").strip()
        if not img_path_str:
            raise HTTPException(400, "Falta image_path o image_b64.")
        p = Path(img_path_str).resolve()
        allowed_roots = [CONFIG_DIR.resolve(), Path("/tmp").resolve()]
        if not any(str(p).startswith(str(ar)) for ar in allowed_roots) or not p.exists():
            raise HTTPException(403, "Ruta de imagen no permitida o inexistente.")
        raw = p.read_bytes()
        if len(raw) > 4 * 1024 * 1024:
            raise HTTPException(413, "Imagen demasiado grande (> 4 MB).")
        image_b64 = base64.b64encode(raw).decode("ascii")
        mime_type = mimetypes.guess_type(str(p))[0] or "image/jpeg"

    # Adjuntar hasta 4 referencias locales (en memoria, sin guardarse en el servidor de DomoPanel)
    refs_payload = []
    for ref in (state.get("vision_refs") or [])[:4]:
        rp = VISION_REFS_DIR / Path(str(ref.get("filename") or "")).name
        if rp.exists() and rp.stat().st_size <= 1_500_000:
            refs_payload.append({
                "label": ref.get("label", ""),
                "category": ref.get("category", "other"),
                "mime_type": mimetypes.guess_type(str(rp))[0] or "image/jpeg",
                "image_b64": base64.b64encode(rp.read_bytes()).decode("ascii"),
            })

    async with httpx.AsyncClient(timeout=35.0) as client:
        r = await client.post(
            f"{control_url}/api/companion/vision/analyze",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "camera_name": str(body.get("camera_name") or "Cámara")[:64],
                "rule_prompt": str(body.get("rule_prompt") or "")[:600],
                "mime_type": mime_type,
                "image_b64": image_b64,
                "references": refs_payload,
            },
        )
        if r.status_code >= 400:
            raise HTTPException(r.status_code, r.text[:240])
        res = r.json()

    # Si supera la gravedad mínima solicitada y hay notify_service, dispara notificación en HA
    sev_order = {"ignore": 0, "info": 1, "warning": 2, "critical": 3}
    min_sev = str(body.get("min_severity") or "warning").lower()
    got_sev = str(res.get("severity") or "info").lower()
    notify_svc = str(body.get("notify_service") or "").strip()
    if notify_svc and sev_order.get(got_sev, 0) >= sev_order.get(min_sev, 2):
        parts = notify_svc.split(".", 1)
        if len(parts) == 2 and parts[0] == "notify":
            prefix = "🚨 CRÍTICO · " if got_sev == "critical" else ("⚠️ " if got_sev == "warning" else "ℹ️ ")
            await call_ha_service(
                "notify",
                parts[1],
                {
                    "title": f"{prefix}Visión IA · {body.get('camera_name', 'Cámara')}",
                    "message": res.get("summary") or "Evento detectado.",
                },
            )
    return res


def _ingress_base_from_request(request: Request) -> str:
    """Obtiene el prefijo exacto de HA Ingress (X-Ingress-Path) para enlaces y formularios."""
    raw = (request.headers.get("x-ingress-path") or "").strip().rstrip("/")
    if raw.startswith("/"):
        return raw
    return ""


async def _proxy_to_cloud_embed(request: Request, remote_subpath: str) -> Response:
    """Puente reverso transparente hacia la interfaz unificada /_dp_companion/* en DomoPanel."""
    state = load_state()
    opts = load_options()
    token = (state.get("companion_token") or "").strip()
    control_url = (state.get("control_url") or opts["control_url"]).rstrip("/")
    if not token or not control_url:
        return HTMLResponse(_INGRESS_HTML)

    embed_base = _ingress_base_from_request(request) or "/_dp_companion"
    qs = f"?{request.url.query}" if request.url.query else ""
    target_url = f"{control_url}/_dp_companion{remote_subpath}{qs}"
    fwd_headers = {
        "Authorization": f"Bearer {token}",
        "X-DP-Embed-Base": embed_base,
        "X-DP-Addon-Version": __version__,
    }
    ctype = request.headers.get("content-type")
    if ctype:
        fwd_headers["Content-Type"] = ctype

    body_bytes = await request.body() if request.method in ("POST", "PUT", "PATCH") else None
    try:
        async with httpx.AsyncClient(timeout=90.0, follow_redirects=False) as client:
            r = await client.request(
                request.method,
                target_url,
                headers=fwd_headers,
                content=body_bytes,
            )
    except Exception as exc:
        return HTMLResponse(
            f"<div style='font-family:sans-serif;padding:24px;max-width:600px;margin:20px auto;background:#fff3e0;border:1px solid #ffb74d;border-radius:12px;'>"
            f"<h2 style='margin-top:0;color:#e65100;'>Sin conexión temporal con DomoPanel</h2>"
            f"<p style='font-size:13px;color:#5d4037;'>No se pudo alcanzar <code>{control_url}</code> ({str(exc)[:120]}).</p>"
            f"<p style='font-size:13px;'><a href='?wizard=1' style='color:#0288d1;font-weight:700;'>Abrir modo local sin conexión (diagnóstico y backups locales)</a></p>"
            f"</div>",
            status_code=502,
        )

    if r.status_code == 401:
        # El hogar fue desvinculado o eliminado en DomoPanel: limpiar token local y mostrar pantalla de vinculación
        _wipe_local_pairing(state)
        return HTMLResponse(_INGRESS_HTML)

    out_headers: dict[str, str] = {}
    for hk in ("location", "content-disposition", "cache-control"):
        if hk in r.headers:
            out_headers[hk] = r.headers[hk]
    return Response(
        content=r.content,
        status_code=r.status_code,
        media_type=r.headers.get("content-type"),
        headers=out_headers,
    )


@app.get("/local-api/diagnostics")
async def local_api_diagnostics():
    return await api_diagnostics()


@app.get("/local-api/backups")
async def local_api_backups():
    return await api_backups_list()


@app.get("/local-api/backup-status")
async def local_api_backup_status():
    return await api_backups_status()


@app.get("/local-api/ha-entities")
async def local_api_ha_entities():
    await _require_paired_live()
    return await fetch_ha_vision_suggestions()


@app.post("/local-action/vision-install-shell")
async def local_action_vision_install_shell():
    state = await _require_paired_live("vision_ojo_ia")
    opts = load_options()
    token = (state.get("companion_token") or "").strip()
    control_url = (state.get("control_url") or opts["control_url"]).rstrip("/")
    if not token or not control_url:
        return JSONResponse({"ok": False, "detail": "Hogar no vinculado correctamente."}, status_code=400)
    ok, msg, bak = await asyncio.to_thread(install_vision_shell_command_safely, control_url, token)
    return JSONResponse({"ok": ok, "message": msg, "backup_file": bak}, status_code=200 if ok else 400)


@app.post("/local-action/vision-install-automation")
async def local_action_vision_install_automation(request: Request):
    await _require_paired_live("vision_ojo_ia")
    body = await request.json()
    try:
        cam_id = int(body.get("camera_id") or 0)
    except Exception:
        cam_id = 0
    cam_name = str(body.get("camera_name") or "").strip()
    cam_entity = str(body.get("camera_entity") or "").strip()
    trig_entity = str(body.get("trigger_entity") or "").strip()
    mob_service = str(body.get("ha_mobile_service") or "").strip()
    if cam_id <= 0 or not cam_entity:
        return JSONResponse({"ok": False, "detail": "Datos de cámara incompletos."}, status_code=400)
    ok, msg, bak, updated = await asyncio.to_thread(
        install_vision_automation_safely,
        cam_id,
        cam_name,
        cam_entity,
        trig_entity,
        mob_service,
    )
    if ok:
        await call_ha_service("automation", "reload")
    return JSONResponse({"ok": ok, "message": msg, "backup_file": bak, "updated": updated}, status_code=200 if ok else 400)


@app.post("/local-action/backup")
async def local_action_backup(request: Request):
    return await api_backups_run(request)


@app.post("/local-action/restore")
async def local_action_restore(request: Request):
    return await api_backups_restore(request)


@app.post("/local-action/undo")
async def local_action_undo(request: Request):
    return await api_backups_undo(request)


@app.post("/local-action/undo_discard")
async def local_action_undo_discard():
    await _require_paired_live("backup_granular")
    ok, msg = await asyncio.to_thread(discard_undo_point)
    return {"ok": ok, "message": msg}


@app.post("/local-action/audit")
async def local_action_audit():
    return await api_audit_run()


@app.post("/local-action/heartbeat")
async def local_action_heartbeat():
    return await api_heartbeat_now()


@app.post("/local-action/trusted-proxies")
async def local_action_trusted_proxies():
    return await api_apply_trusted_proxies()


@app.post("/local-action/unlink")
async def local_action_unlink():
    return await api_pair_unlink()


@app.get("/assets/{asset_path:path}")
async def proxy_embed_assets(request: Request, asset_path: str):
    return await _proxy_to_cloud_embed(request, f"/assets/{asset_path}")


@app.api_route("/action/{action_path:path}", methods=["GET", "POST", "DELETE"])
async def proxy_embed_actions(request: Request, action_path: str):
    return await _proxy_to_cloud_embed(request, f"/action/{action_path}")


@app.get("/", response_class=HTMLResponse)
async def index_page(request: Request):
    state = load_state()
    if state.get("paired") and state.get("companion_token") and request.query_params.get("wizard") != "1":
        return await _proxy_to_cloud_embed(request, "/")
    return HTMLResponse(_INGRESS_HTML)


_INGRESS_HTML = r"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>DomoPanel Companion — Asistente</title>
<style>
  :root { --primary:#03a9f4; --primary-d:#0288d1; --ok:#2e7d32; --warn:#ef6c00; --err:#c62828; --bg:#f5f7f9; --card:#fff; --border:#e0e0e0; --txt:#212121; --muted:#616161; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Arial,sans-serif; background:var(--bg); color:var(--txt); line-height:1.45; }
  .wrap { max-width:960px; margin:0 auto; padding:20px 16px 40px; }
  .header { display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap; margin-bottom:18px; }
  .brand { display:flex; align-items:center; gap:12px; }
  .logo { width:44px; height:44px; border-radius:12px; background:linear-gradient(135deg,#0288d1,#03a9f4); color:#fff; font-weight:800; display:flex; align-items:center; justify-content:center; font-size:18px; }
  h1 { margin:0; font-size:20px; }
  .sub { font-size:12px; color:var(--muted); }
  .card { background:var(--card); border:1px solid var(--border); border-radius:14px; padding:18px; margin-bottom:16px; box-shadow:0 1px 2px rgba(0,0,0,.04); }
  .card h2 { margin:0 0 6px; font-size:15px; display:flex; align-items:center; gap:8px; }
  .step-badge { display:inline-flex; align-items:center; justify-content:center; width:24px; height:24px; border-radius:50%; background:#e1f5fe; color:var(--primary-d); font-weight:700; font-size:12px; }
  .grid { display:grid; gap:12px; }
  @media(min-width:720px){ .grid-2 { grid-template-columns:1fr 1fr; } .grid-3 { grid-template-columns:repeat(3,1fr); } }
  .check-row { display:flex; align-items:center; justify-content:space-between; padding:10px 12px; border:1px solid #eceff1; border-radius:10px; background:#fafafa; font-size:13px; gap:10px; }
  .pill { font-size:11px; font-weight:700; padding:3px 9px; border-radius:999px; white-space:nowrap; }
  .pill-ok { background:#e8f5e9; color:var(--ok); }
  .pill-warn { background:#fff3e0; color:var(--warn); }
  .pill-err { background:#ffebee; color:var(--err); }
  .pill-info { background:#e1f5fe; color:var(--primary-d); }
  .btn { border:0; border-radius:9px; padding:9px 14px; font-size:13px; font-weight:600; cursor:pointer; background:var(--primary); color:#fff; transition:.15s; }
  .btn:hover { background:var(--primary-d); }
  .btn-sec { background:#fff; color:var(--txt); border:1px solid var(--border); }
  .btn-sec:hover { background:#f5f7f9; }
  .btn-warn { background:#ef6c00; }
  .btn-ok { background:#2e7d32; }
  .code-big { font-family:Consolas,monospace; font-size:28px; letter-spacing:4px; font-weight:800; color:var(--primary-d); background:#e1f5fe; border:1px dashed #03a9f4; border-radius:12px; padding:14px 20px; text-align:center; margin:10px 0; }
  .input, select { width:100%; padding:8px 10px; border:1px solid #cfd8dc; border-radius:8px; font-size:13px; }
  pre { background:#263238; color:#eceff1; padding:10px 12px; border-radius:8px; overflow:auto; font-size:12px; margin:8px 0 0; }
  .muted { font-size:12px; color:var(--muted); }
  .tabs { display:flex; gap:8px; flex-wrap:wrap; margin-bottom:14px; }
  .tab { padding:8px 14px; border-radius:10px; border:1px solid var(--border); background:#fff; cursor:pointer; font-size:13px; font-weight:600; color:var(--muted); }
  .tab.active { background:#e1f5fe; border-color:#03a9f4; color:var(--primary-d); }
  .hidden { display:none; }
  .toast { position:fixed; bottom:18px; right:18px; background:#263238; color:#fff; padding:10px 16px; border-radius:10px; font-size:13px; box-shadow:0 4px 16px rgba(0,0,0,.25); z-index:99; }
</style>
</head>
<body>
<div class="wrap">
  <div class="header">
    <div class="brand">
      <div class="logo">DP</div>
      <div>
        <h1>DomoPanel Companion</h1>
        <div class="sub">Asistente de instalación · Vigilante 24/7 · Backups Granulares · Auditoría ITV · Visión IA</div>
      </div>
    </div>
    <div id="global-status" class="pill pill-info">Verificando…</div>
  </div>

  <div class="card" style="background:#f5faff;border-color:#b3e5fc;">
    <div style="font-size:13px;color:#01579b;">
      <strong>🔒 Vinculación requerida:</strong> para usar Backups Granulares, Auditoría ITV, Copiloto IA, Vigilante 24/7 y Visión IA, vincula primero este Home Assistant con tu cuenta de DomoPanel en el paso 2. Una vez vinculado, el panel unificado aparecerá aquí automáticamente.
    </div>
  </div>

  <!-- WIZARD DE DIAGNÓSTICO Y VINCULACIÓN -->
  <div id="tab-wizard">
    <div class="card">
      <h2><span class="step-badge">1</span> Comprobación automática de tu Home Assistant</h2>
      <p class="muted">Validamos en vivo la conexión interna, el protocolo (compatible con DuckDNS + Let's Encrypt) y la salida hacia DomoPanel.</p>
      <div class="grid" id="diag-list" style="margin-top:10px;">
        <div class="check-row"><span>Conectando con Home Assistant…</span><span class="pill pill-info">Verificando…</span></div>
      </div>
      <div id="tp-box" class="hidden" style="margin-top:12px; padding:12px; border-radius:10px; background:#fff8e1; border:1px solid #ffe082;">
        <strong style="font-size:13px;">Solo necesario si activas Acceso Remoto / Modo Privado:</strong>
        <p class="muted" style="margin:4px 0 8px;">Faltan las 3 líneas de <code>trusted_proxies</code> en <code>configuration.yaml</code>. Podemos añadirlas creando antes una copia de seguridad automática.</p>
        <button class="btn btn-warn" onclick="applyTrustedProxies()">Añadir automáticamente (con copia previa .bak)</button>
      </div>
      <div style="margin-top:12px; display:flex; gap:8px; flex-wrap:wrap;">
        <button class="btn btn-sec" onclick="loadDiagnostics()">Re-verificar ahora</button>
      </div>
    </div>

    <div class="card">
      <h2><span class="step-badge">2</span> Vincular con tu cuenta de DomoPanel</h2>
      <div id="pair-not-linked">
        <p class="muted">Pulsa el botón para generar un código temporal (estilo Smart TV), introdúcelo en <strong>DomoPanel → Companion</strong> junto con el nombre que quieras darle al hogar, y todo se configurará solo.</p>
        <div style="margin:10px 0; max-width:360px;">
          <label class="muted">Servidor DomoPanel</label>
          <input id="inp-control-url" class="input" value="https://domohelper.com"/>
        </div>
        <button class="btn" onclick="startPairing()">Generar código de vinculación</button>
        <div id="pair-code-area" class="hidden" style="margin-top:14px;">
          <div class="code-big" id="pair-code-val">DP-0000</div>
          <p class="muted" style="text-align:center;">Introduce este código en <a id="pair-confirm-link" href="#" target="_blank" style="color:#0288d1;font-weight:700;">tu panel de DomoPanel</a>. Comprobando confirmación automáticamente…</p>
        </div>
      </div>

      <div id="pair-linked" class="hidden">
        <div class="check-row" style="background:#e8f5e9;border-color:#a5d6a7;">
          <div>
            <strong id="linked-home-name">Hogar vinculado</strong>
            <div class="muted" id="linked-hb-info">Latido activo</div>
          </div>
          <span class="pill pill-ok">✓ Vinculado</span>
        </div>
        <div style="margin-top:12px; display:flex; gap:8px; flex-wrap:wrap;">
          <button class="btn btn-ok" onclick="window.location.href = BASE">Abrir panel unificado de DomoPanel</button>
          <button class="btn btn-sec" onclick="sendHeartbeatNow()">Enviar latido de prueba ahora</button>
          <button class="btn btn-sec" onclick="unlinkHome()">Desvincular este hogar</button>
        </div>
      </div>
    </div>
  </div>
</div>
<div id="toast" class="toast hidden"></div>

<script>
const BASE = window.location.pathname.endsWith('/') ? window.location.pathname : window.location.pathname + '/';
const api = (p) => BASE + p.replace(/^\//, '');
let pollTimer = null;

function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.classList.remove('hidden');
  setTimeout(() => el.classList.add('hidden'), 4200);
}

async function loadDiagnostics() {
  const r = await fetch(api('api/diagnostics'));
  const d = await r.json();
  const gs = document.getElementById('global-status');
  gs.textContent = d.paired ? ('✓ Conectado · ' + (d.home_name || 'Hogar')) : 'Pendiente de vincular';
  gs.className = 'pill ' + (d.paired ? 'pill-ok' : 'pill-warn');

  const rows = [
    ['API nativa de Home Assistant', d.ha.api_reachable ? 'pill-ok' : 'pill-warn', d.ha.api_reachable ? ('✓ OK (' + (d.ha.ha_version || 'HA') + ')') : 'Sin token Supervisor/HA'],
    ['Protocolo local (convivencia DuckDNS/SSL)', 'pill-info', d.ha.local_https_detected ? 'HTTPS local detectado (auto-adaptado)' : 'HTTP interno estándar'],
    ['Conexión saliente con DomoPanel', d.cloud_reachable ? 'pill-ok' : 'pill-err', d.cloud_reachable ? '✓ OK' : '✗ Fallo'],
    ['Proxy de confianza (trusted_proxies)', d.trusted_proxies.configured ? 'pill-ok' : 'pill-warn', d.trusted_proxies.configured ? '✓ Configurado' : 'Opcional (solo para túnel)'],
    ['Salud rápida del sistema', 'pill-info', `Disco ${d.metrics.disk_percent}% · BD ${d.metrics.db_size_mb} MB` + (d.metrics.cpu_temp_c ? ` · ${d.metrics.cpu_temp_c}°C` : '')]
  ];
  document.getElementById('diag-list').innerHTML = rows.map(x => `<div class="check-row"><span>${x[0]}</span><span class="pill ${x[1]}">${x[2]}</span></div>`).join('');
  document.getElementById('tp-box').classList.toggle('hidden', !!d.trusted_proxies.configured || !d.trusted_proxies.file_exists);
  document.getElementById('inp-control-url').value = d.control_url || 'https://domohelper.com';

  document.getElementById('pair-not-linked').classList.toggle('hidden', !!d.paired);
  document.getElementById('pair-linked').classList.toggle('hidden', !d.paired);
  if (d.paired) {
    document.getElementById('linked-home-name').textContent = d.home_name || 'Hogar vinculado';
    document.getElementById('linked-hb-info').textContent = d.last_heartbeat_at ? ('Último latido: ' + d.last_heartbeat_at) : 'Listo para enviar latidos';
  }
}

async function applyTrustedProxies() {
  const r = await fetch(api('api/trusted-proxies/apply'), { method: 'POST' });
  const d = await r.json();
  toast(d.message || 'Hecho');
  loadDiagnostics();
}

async function startPairing() {
  const r = await fetch(api('api/pair/start'), {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({
      control_url: document.getElementById('inp-control-url').value
    })
  });
  if (!r.ok) { toast('Error al generar código'); return; }
  const d = await r.json();
  document.getElementById('pair-code-val').textContent = d.pair_code;
  document.getElementById('pair-confirm-link').href = d.confirm_url;
  document.getElementById('pair-code-area').classList.remove('hidden');
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(async () => {
    const pr = await fetch(api('api/pair/poll'), { method:'POST' });
    const pd = await pr.json();
    if (pd.paired) {
      clearInterval(pollTimer);
      toast('✓ ¡Hogar vinculado con DomoPanel! Abriendo panel unificado…');
      setTimeout(() => window.location.reload(), 900);
    }
  }, 4000);
}

async function sendHeartbeatNow() {
  const r = await fetch(api('api/heartbeat/now'), { method:'POST' });
  const d = await r.json();
  toast(d.ok ? '✓ Latido recibido por DomoPanel' : ('Error: ' + (d.detail || d.reason)));
  loadDiagnostics();
}

async function unlinkHome() {
  if (!confirm('¿Desvincular este Home Assistant de DomoPanel? Se notificará a DomoPanel para revocar el token y tu configuración local no se borrará.')) return;
  const r = await fetch(api('api/pair/unlink'), { method:'POST' });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) {
    toast(d.detail || 'No se pudo confirmar la desvinculación con DomoPanel.');
    return;
  }
  toast(d.message || 'Hogar desvinculado en ambos lados');
  loadDiagnostics();
}

async function loadBackups() {
  const r = await fetch(api('api/backups'));
  const d = await r.json();
  const sel = document.getElementById('sel-snap');
  sel.innerHTML = (d.snapshots || []).length
    ? d.snapshots.map(s => `<option value="${s.id}">${s.id} · ${(s.time || '').slice(0,19).replace('T',' ')} (${s.engine})</option>`).join('')
    : '<option value="">Aún no hay copias creadas</option>';
  document.getElementById('btn-undo-last').classList.toggle('hidden', !(d.undo_points || []).length);
}

async function runBackupNow() {
  toast('Creando copia cifrada incremental…');
  const r = await fetch(api('api/backups/run'), { method:'POST' });
  const d = await r.json();
  toast(d.message || d.error || 'Completado');
  loadBackups();
}

async function restoreGranular() {
  const snap = document.getElementById('sel-snap').value;
  const scope = document.getElementById('sel-scope').value;
  if (!snap) { toast('Crea primero una copia'); return; }
  if (!confirm(`¿Restaurar '${scope}' desde ${snap}? Se guardará antes una copia instantánea de Deshacer.`)) return;
  const r = await fetch(api('api/backups/restore'), {
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({ snapshot_id: snap, scope })
  });
  const d = await r.json();
  document.getElementById('bak-result').textContent = d.message || d.error;
  toast(d.ok ? '✓ Restauración granular completada' : ('Error: ' + d.error));
  loadBackups();
}

async function undoLast() {
  const r = await fetch(api('api/backups/undo'), { method:'POST', headers:{'Content-Type':'application/json'}, body:'{}' });
  const d = await r.json();
  toast(d.message || 'Deshecho');
}

async function runAuditNow() {
  document.getElementById('audit-out').innerHTML = '<div class="muted">Analizando base de datos, integraciones y registros…</div>';
  const r = await fetch(api('api/audit/run'), { method:'POST' });
  const d = await r.json();
  const rep = d.report;
  const topHtml = (rep.recorder.top_entities || []).slice(0,8).map(e => `<li><code>${e.entity_id}</code>: ${e.rows} filas (${e.percent}%)</li>`).join('') || '<li>Sin datos suficientes aún</li>';
  const warnHtml = (rep.warnings || []).map(w => `<li>${w}</li>`).join('') || '<li>Todo saludable ✓</li>';
  const excl = rep.recorder.recommended_recorder_exclude ? `<pre>${rep.recorder.recommended_recorder_exclude}</pre>` : '';
  document.getElementById('audit-out').innerHTML = `
    <div class="check-row" style="margin-bottom:10px;">
      <strong>Puntuación de salud: ${rep.health_score} / 100</strong>
      <span class="pill ${rep.health_score>=80?'pill-ok':'pill-warn'}">${d.uploaded ? '✓ Sincronizado con DomoPanel' : 'Solo local'}</span>
    </div>
    <ul style="font-size:13px;">${warnHtml}</ul>
    <h3 style="font-size:13px;margin:10px 0 4px;">Top entidades en base de datos (${rep.recorder.size_mb} MB)</h3>
    <ul style="font-size:12px;">${topHtml}</ul>
    ${excl}
  `;
}

async function loadRefs() {
  const r = await fetch(api('api/vision/refs'));
  const d = await r.json();
  document.getElementById('refs-list').innerHTML = (d.refs || []).length
    ? d.refs.map(x => `<div class="check-row"><span><strong>${x.label}</strong> <span class="muted">(${x.category})</span></span><button class="btn btn-sec" onclick="delRef('${x.id}')">Eliminar</button></div>`).join('')
    : '<div class="muted">No hay fotos de referencia guardadas en local todavía.</div>';
}

async function uploadRef(ev) {
  ev.preventDefault();
  const fd = new FormData(ev.target);
  const r = await fetch(api('api/vision/refs'), { method:'POST', body: fd });
  if (r.ok) { ev.target.reset(); toast('✓ Referencia guardada en local'); loadRefs(); }
  else { toast('Error al subir la referencia'); }
}

async function delRef(id) {
  await fetch(api('api/vision/refs/' + id), { method:'DELETE' });
  toast('Referencia eliminada');
  loadRefs();
}

loadDiagnostics();
</script>
</body>
</html>
"""
