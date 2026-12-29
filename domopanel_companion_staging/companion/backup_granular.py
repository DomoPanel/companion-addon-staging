"""Motor de Backups Cifrados Incrementales (Restic) y Restauración Granular con botón «Deshacer».

Categorías de restauración granular soportadas:
- automations  : automations.yaml, scenes.yaml, scripts.yaml (recarga HA sin reiniciar!)
- dashboards   : .storage/lovelace* y dashboards YAML
- core_yaml    : configuration.yaml y packages/
- addon:<slug> : datos de un complemento concreto en /addon_configs/<slug> (ej. zigbee2mqtt, esphome)
- integrations : bloque .storage/core.* (sin tocar home-assistant_v2.db ni el historial energético)
- full         : restauración completa de /config (+ base de datos)
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import hmac
import io
import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import httpx

from .config import ADDON_CONFIGS_DIR, CONFIG_DIR, DATA_DIR, UNDO_DIR
from .ha_client import call_ha_service, control_supervisor_addon

_CLOUD_EXCLUDE_PARTS = {
    "__pycache__",
    "tts",
    "deps",
    "backups",
    ".cloud",
    "node_modules",
    "media",
    ".git",
    ".esphome",
    "log",
    "logs",
}

_CLOUD_EXCLUDE_EXTS = {
    ".bin",
    ".ota",
    ".img",
    ".iso",
    ".zip",
    ".tar",
    ".gz",
    ".tgz",
    ".xz",
    ".mp4",
    ".mkv",
    ".avi",
    ".mov",
}


def build_local_cloud_tar_gz(
    config_dir: Path = CONFIG_DIR,
    addon_configs_dir: Path = ADDON_CONFIGS_DIR,
    max_bytes: int = 48 * 1024 * 1024,
) -> tuple[bool, bytes, str]:
    """Empaqueta configuración + .storage + complementos (sin home-assistant_v2.db ni binarios pesados) en un .tar.gz listo para subir a DomoPanel Cloud."""
    buf = io.BytesIO()
    files_added = 0
    try:
        with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=6) as tf:
            if config_dir.exists():
                for p in config_dir.rglob("*"):
                    if not p.is_file():
                        continue
                    rel = p.relative_to(config_dir)
                    if any(part in _CLOUD_EXCLUDE_PARTS for part in rel.parts):
                        continue
                    name_low = p.name.lower()
                    if name_low.startswith("home-assistant_v2.db") or name_low.endswith(".log") or ".log." in name_low:
                        continue
                    if p.suffix.lower() in _CLOUD_EXCLUDE_EXTS:
                        continue
                    if p.stat().st_size > 8 * 1024 * 1024:
                        continue
                    tf.add(str(p), arcname=f"config/{rel.as_posix()}", recursive=False)
                    files_added += 1
            if addon_configs_dir.exists():
                for p in addon_configs_dir.rglob("*"):
                    if not p.is_file():
                        continue
                    rel = p.relative_to(addon_configs_dir)
                    if any(part in _CLOUD_EXCLUDE_PARTS for part in rel.parts):
                        continue
                    if p.name.lower().endswith(".log") or p.suffix.lower() in _CLOUD_EXCLUDE_EXTS or p.stat().st_size > 4 * 1024 * 1024:
                        continue
                    tf.add(str(p), arcname=f"addon_configs/{rel.as_posix()}", recursive=False)
                    files_added += 1
        raw = buf.getvalue()
        if len(raw) > max_bytes:
            return False, b"", f"El archivo comprimido ({len(raw)/(1024*1024):.1f} MB) supera el límite de 48 MB."
        return True, raw, f"Paquete listo ({files_added} ficheros, {len(raw)/1024:.0f} KB)."
    except Exception as exc:
        return False, b"", str(exc)

GRANULAR_SCOPES: dict[str, dict[str, Any]] = {
    "automations": {
        "label": "Solo Automatizaciones, Escenas y Scripts",
        "description": "Restaura automations.yaml, scenes.yaml y scripts.yaml sin perder historial ni reiniciar Home Assistant.",
        "loses_history": False,
        "needs_restart": False,
        "patterns": ["automations.yaml", "scenes.yaml", "scripts.yaml"],
    },
    "dashboards": {
        "label": "Solo Dashboards / Paneles (Lovelace)",
        "description": "Recupera tus paneles visuales (.storage/lovelace*) conservando intactos sensores y energía.",
        "loses_history": False,
        "needs_restart": False,
        "patterns": [".storage/lovelace*", "ui-lovelace.yaml", "dashboards"],
    },
    "core_yaml": {
        "label": "Solo configuration.yaml y packages/",
        "description": "Restaura tu configuración YAML principal y paquetes sin tocar la base de datos.",
        "loses_history": False,
        "needs_restart": True,
        "patterns": ["configuration.yaml", "packages"],
    },
    "integrations": {
        "label": "Solo Integraciones y Dispositivos (.storage/core.*)",
        "description": "Restaura el registro de integraciones y dispositivos en bloque sin tocar home-assistant_v2.db.",
        "loses_history": False,
        "needs_restart": True,
        "patterns": [
            ".storage/core.config_entries",
            ".storage/core.device_registry",
            ".storage/core.entity_registry",
            ".storage/core.area_registry",
        ],
    },
    "full": {
        "label": "Configuración completa (sin tocar la BD histórica)",
        "description": "Restaura toda tu configuración, automatizaciones, paneles e integraciones conservando tu BD actual.",
        "loses_history": False,
        "needs_restart": True,
        "patterns": ["*"],
    },
    "full_with_db": {
        "label": "TODO (configuración y BD histórica verificada)",
        "description": "Restaura toda la configuración junto con la última copia sana verificada (pre-ITV) de home-assistant_v2.db.",
        "loses_history": True,
        "needs_restart": True,
        "patterns": ["*"],
    },
    "database_rescue": {
        "label": "Solo Base de datos histórica (copia sana pre-ITV)",
        "description": "Restaura únicamente home-assistant_v2.db desde el Escudo Anti-Corrupción en nube UE.",
        "loses_history": True,
        "needs_restart": True,
        "patterns": ["home-assistant_v2.db"],
    },
}


def build_verified_db_rescue_gz(
    prev_meta: Optional[dict[str, Any]] = None,
    config_dir: Path = CONFIG_DIR,
    max_gz_mb: int = 500,
) -> dict[str, Any]:
    """Ejecuta los 4 filtros pre-ITV anti-corrupción sobre home-assistant_v2.db en caliente,
    comprime en gzip con verificación SHA-256 y devuelve ruta temporal lista para subir a DomoPanel UE."""
    src_db = config_dir / "home-assistant_v2.db"
    if not src_db.exists():
        return {"ok": False, "skipped": True, "reason": "No existe home-assistant_v2.db en /config."}

    prev = prev_meta or {}
    corrupt_reason: Optional[str] = None

    # Filtro 1: ¿HA renombró una BD corrupta (*.db.corrupt*) después de la última copia sana?
    prev_epoch = 0.0
    if prev.get("time"):
        try:
            prev_epoch = datetime.fromisoformat(str(prev["time"]).replace("Z", "+00:00")).timestamp()
        except Exception:
            prev_epoch = 0.0
    for cf in sorted(config_dir.glob("home-assistant_v2.db.corrupt*")):
        try:
            if cf.stat().st_mtime > (prev_epoch + 5.0):
                corrupt_reason = f"Home Assistant renombró una BD dañada ({cf.name}) y creó una nueva."
                break
        except Exception:
            pass

    tmp_dir = Path(tempfile.mkdtemp(prefix="dp_db_shield_"))
    tmp_db = tmp_dir / "tmp_online_backup.db"
    tmp_gz = tmp_dir / "home-assistant_v2.db.gz"
    sc = dc = vc = None
    raw_bytes = 0
    stats_rows = 0

    try:
        # Filtro 2: Volcado online seguro (sqlite3 .backup) sin parar Home Assistant
        if not corrupt_reason:
            try:
                sc = sqlite3.connect(f"file:{src_db.as_posix()}?mode=ro", uri=True, timeout=10.0)
                dc = sqlite3.connect(str(tmp_db))
                sc.backup(dc)
                dc.close()
                dc = None
                sc.close()
                sc = None
            except Exception as exc:
                corrupt_reason = f"Error al volcar SQLite en caliente: {str(exc)[:140]}"

        # Filtro 3: Chequeo estructural SQLite (integrity_check / quick_check)
        if not corrupt_reason:
            raw_bytes = tmp_db.stat().st_size if tmp_db.exists() else 0
            if raw_bytes < 4096:
                corrupt_reason = "La base de datos temporal está vacía o truncada (< 4 KB)."
            else:
                try:
                    vc = sqlite3.connect(f"file:{tmp_db.as_posix()}?mode=ro", uri=True, timeout=12.0)
                    pragma_sql = "PRAGMA quick_check(1)" if raw_bytes >= 1500 * 1024 * 1024 else "PRAGMA integrity_check(1)"
                    chk_row = vc.execute(pragma_sql).fetchone()
                    chk_val = str(chk_row[0]).strip().lower() if chk_row else ""
                    if chk_val != "ok":
                        corrupt_reason = f"Corrupción estructural SQLite detectada ({chk_val[:140]})."
                    else:
                        # Filtro 4: Tablas críticas + termómetro 'statistics' + tamaño
                        tbls = {r[0] for r in vc.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                        if "states" not in tbls:
                            corrupt_reason = "Falta la tabla crítica 'states' en la base de datos."
                        elif "statistics" in tbls:
                            stats_rows = int(vc.execute("SELECT COUNT(*) FROM statistics").fetchone()[0] or 0)
                            prev_stats = int(prev.get("statistics_rows") or 0)
                            if prev_stats >= 100 and stats_rows < int(prev_stats * 0.60):
                                corrupt_reason = (
                                    f"Desplome anómalo en estadísticas energéticas ({prev_stats} → {stats_rows} registros): "
                                    "posible reinicio o pérdida de base de datos."
                                )
                        if not corrupt_reason and prev.get("raw_bytes"):
                            prev_raw = int(prev.get("raw_bytes") or 0)
                            prev_stats = int(prev.get("statistics_rows") or 0)
                            if prev_raw >= 5 * 1024 * 1024 and raw_bytes < int(prev_raw * 0.25) and stats_rows <= prev_stats:
                                corrupt_reason = (
                                    f"Reducción brusca del tamaño de la BD ({round(prev_raw/1048576,1)} MB → "
                                    f"{round(raw_bytes/1048576,1)} MB): posible reinicio de base de datos."
                                )
                except Exception as exc:
                    corrupt_reason = f"Error al auditar la integridad de SQLite: {str(exc)[:140]}"
                finally:
                    if vc:
                        vc.close()
                        vc = None

        if corrupt_reason:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return {"ok": False, "corrupt": True, "reason": corrupt_reason}

        # Comprimir + SHA-256 + verificar descompresión íntegra antes de subir
        h_sha = hashlib.sha256()
        with open(tmp_db, "rb") as fin, open(tmp_gz, "wb") as fraw:
            with gzip.GzipFile(filename="home-assistant_v2.db", mode="wb", compresslevel=6, fileobj=fraw) as fout:
                while True:
                    chunk = fin.read(1024 * 1024)
                    if not chunk:
                        break
                    fout.write(chunk)
            fraw.flush()

        gz_bytes = tmp_gz.stat().st_size
        if gz_bytes > max_gz_mb * 1024 * 1024:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return {
                "ok": False,
                "error": f"La BD comprimida ({gz_bytes/(1024*1024):.1f} MB) supera el límite del plan ({max_gz_mb} MB).",
            }

        with open(tmp_gz, "rb") as fchk:
            while True:
                b = fchk.read(1024 * 1024)
                if not b:
                    break
                h_sha.update(b)
        verified_raw = 0
        with gzip.open(tmp_gz, "rb") as fgz:
            while True:
                dec = fgz.read(1024 * 1024)
                if not dec:
                    break
                verified_raw += len(dec)
        if verified_raw != raw_bytes:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return {"ok": False, "error": f"Verificación gzip fallida ({verified_raw} != {raw_bytes})."}

        # Eliminar el volcado sin comprimir y devolver el .gz listo para enviar
        tmp_db.unlink(missing_ok=True)
        return {
            "ok": True,
            "tmp_dir": str(tmp_dir),
            "gz_path": str(tmp_gz),
            "gz_bytes": gz_bytes,
            "raw_bytes": raw_bytes,
            "statistics_rows": stats_rows,
            "sha256": h_sha.hexdigest(),
        }
    except Exception as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return {"ok": False, "error": str(exc)[:220]}
    finally:
        for conn in (dc, sc, vc):
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass


DPENC2_MAGIC = b"DPENC2"


def encrypt_dpenc2_file(src_path: Path, dst_path: Path, enc_key_hex: str, mac_key_hex: str) -> None:
    """Cifra un archivo en streaming con Encrypt-then-MAC DPENC2 (AES-256-CTR + HMAC-SHA256) usando openssl."""
    nonce = secrets.token_bytes(16)
    tmp_ct = dst_path.with_suffix(dst_path.suffix + ".ct")
    try:
        res = subprocess.run(
            ["openssl", "enc", "-aes-256-ctr", "-K", enc_key_hex, "-iv", nonce.hex(), "-in", str(src_path), "-out", str(tmp_ct)],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if res.returncode != 0:
            raise RuntimeError(f"Error cifrando DPENC2 con openssl: {(res.stderr or '')[:160]}")
        mac_key = bytes.fromhex(mac_key_hex)
        h = hmac.new(mac_key, digestmod=hashlib.sha256)
        with open(dst_path, "wb") as fout, open(tmp_ct, "rb") as fct:
            header = DPENC2_MAGIC + nonce
            fout.write(header)
            h.update(header)
            while True:
                chunk = fct.read(1024 * 1024)
                if not chunk:
                    break
                fout.write(chunk)
                h.update(chunk)
            fout.write(h.digest())
    finally:
        tmp_ct.unlink(missing_ok=True)


def decrypt_dpenc2_file(src_path: Path, dst_path: Path, enc_key_hex: str, mac_key_hex: str) -> None:
    """Verifica HMAC-SHA256 y descifra un archivo DPENC2 en streaming usando openssl."""
    total_size = src_path.stat().st_size
    with open(src_path, "rb") as fin:
        magic = fin.read(6)
    if magic != DPENC2_MAGIC:
        shutil.copy2(src_path, dst_path)
        return
    if total_size < 6 + 16 + 32:
        raise RuntimeError("Archivo DPENC2 truncado.")
    payload_end = total_size - 32
    mac_key = bytes.fromhex(mac_key_hex)
    h = hmac.new(mac_key, digestmod=hashlib.sha256)
    with open(src_path, "rb") as fin:
        rem = payload_end
        while rem > 0:
            chunk = fin.read(min(1024 * 1024, rem))
            if not chunk:
                break
            h.update(chunk)
            rem -= len(chunk)
        stored_tag = fin.read(32)
    if not hmac.compare_digest(h.digest(), stored_tag):
        raise RuntimeError("Fallo de integridad HMAC-SHA256 al descifrar DPENC2.")

    tmp_ct = src_path.with_suffix(src_path.suffix + ".ct")
    try:
        with open(src_path, "rb") as fin, open(tmp_ct, "wb") as fct:
            fin.seek(6)
            nonce = fin.read(16)
            rem = payload_end - 22
            while rem > 0:
                chunk = fin.read(min(1024 * 1024, rem))
                if not chunk:
                    break
                fct.write(chunk)
                rem -= len(chunk)
        res = subprocess.run(
            ["openssl", "enc", "-d", "-aes-256-ctr", "-K", enc_key_hex, "-iv", nonce.hex(), "-in", str(tmp_ct), "-out", str(dst_path)],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if res.returncode != 0:
            raise RuntimeError(f"Error descifrando DPENC2 con openssl: {(res.stderr or '')[:160]}")
    finally:
        tmp_ct.unlink(missing_ok=True)


def measure_local_config_raw_bytes(
    config_dir: Path = CONFIG_DIR,
    addon_configs_dir: Path = ADDON_CONFIGS_DIR,
) -> int:
    """Calcula el tamaño lógico sin comprimir de la configuración local (excluyendo BD y logs)."""
    total = 0
    if config_dir.exists():
        for p in config_dir.rglob("*"):
            if not p.is_file():
                continue
            rel = p.relative_to(config_dir)
            if any(part in _CLOUD_EXCLUDE_PARTS for part in rel.parts):
                continue
            name_low = p.name.lower()
            if name_low.startswith("home-assistant_v2.db") or name_low.endswith(".log") or ".log." in name_low:
                continue
            try:
                total += p.stat().st_size
            except Exception:
                pass
    if addon_configs_dir.exists():
        for p in addon_configs_dir.rglob("*"):
            if not p.is_file():
                continue
            rel = p.relative_to(addon_configs_dir)
            if any(part in _CLOUD_EXCLUDE_PARTS for part in rel.parts):
                continue
            if p.name.lower().endswith(".log"):
                continue
            try:
                total += p.stat().st_size
            except Exception:
                pass
    return total


def _save_local_snap_size(snap_id: str, raw_bytes: int) -> None:
    p = DATA_DIR / "local_snap_sizes.json"
    data: dict[str, int] = {}
    if p.exists():
        try:
            loaded = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = {str(k): int(v) for k, v in loaded.items()}
        except Exception:
            data = {}
    data[str(snap_id)[:12]] = int(raw_bytes)
    if len(data) > 40:
        for k in list(data.keys())[:-40]:
            data.pop(k, None)
    try:
        p.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception:
        pass


def _load_local_snap_sizes() -> dict[str, int]:
    p = DATA_DIR / "local_snap_sizes.json"
    if not p.exists():
        return {}
    try:
        loaded = json.loads(p.read_text(encoding="utf-8"))
        return {str(k): int(v) for k, v in loaded.items()} if isinstance(loaded, dict) else {}
    except Exception:
        return {}


async def upload_local_config_backup(
    control_url: str,
    token: str,
    tar_bytes: bytes,
    *,
    trigger: str = "manual",
    raw_size_bytes: int = 0,
) -> dict[str, Any]:
    """Sube la copia de configuración directamente a S3 UE cifrada (DPENC2) mediante URL prefirmada,
    con fallback automático al Control Plane si S3 no está configurado."""
    base = control_url.rstrip("/")
    hdrs = {"Authorization": f"Bearer {token}"}
    tar_mb = round(len(tar_bytes) / (1024 * 1024), 2)

    try:
        async with httpx.AsyncClient(timeout=25.0) as client:
            rq = await client.post(
                f"{base}/api/companion/local-backup/request-upload",
                headers=hdrs,
                json={"size_bytes": len(tar_bytes)},
            )
        if rq.status_code == 401:
            return {"ok": False, "unauthorized": True}
        req_data = rq.json() if rq.status_code == 200 else {"mode": "direct"}
    except Exception:
        req_data = {"mode": "direct"}

    if req_data.get("mode") == "s3" and req_data.get("upload_url"):
        tmp_dir = Path(tempfile.mkdtemp(prefix="dp_s3_cfg_"))
        try:
            plain_p = tmp_dir / "cfg.tar.gz"
            enc_p = tmp_dir / "cfg.tar.gz.enc"
            plain_p.write_bytes(tar_bytes)
            await asyncio.to_thread(
                encrypt_dpenc2_file,
                plain_p,
                enc_p,
                str(req_data["enc_key_hex"]),
                str(req_data["mac_key_hex"]),
            )
            enc_bytes = enc_p.read_bytes()
            async with httpx.AsyncClient(timeout=120.0) as s3_cli:
                rp = await s3_cli.put(
                    str(req_data["upload_url"]),
                    content=enc_bytes,
                    headers={"Content-Type": "application/octet-stream"},
                )
            if rp.status_code not in (200, 201, 204):
                return {"ok": False, "message": f"⚠️ Error subiendo copia a la nube (HTTP {rp.status_code})."}
            async with httpx.AsyncClient(timeout=25.0) as client:
                rc = await client.post(
                    f"{base}/api/companion/local-backup/confirm-upload",
                    headers=hdrs,
                    json={
                        "snap_id": req_data["snap_id"],
                        "trigger": trigger,
                        "plain_size_bytes": len(tar_bytes),
                        "raw_size_bytes": int(raw_size_bytes or 0),
                    },
                )
            if rc.status_code == 401:
                return {"ok": False, "unauthorized": True}
            if rc.status_code == 200:
                return {"ok": True, "storage": "s3", "message": f"Copia de configuración subida a la nube ({tar_mb} MB)."}
            return {"ok": False, "message": f"⚠️ Error confirmando copia en la nube (HTTP {rc.status_code})."}
        except Exception as exc:
            return {"ok": False, "message": f"⚠️ Error subiendo configuración a la nube: {str(exc)[:110]}"}
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    # Fallback clásico directo al Control Plane
    try:
        async with httpx.AsyncClient(timeout=90.0) as client:
            r = await client.post(
                f"{base}/api/companion/local-backup/upload",
                headers=hdrs,
                data={"trigger": trigger},
                files={"archive": ("companion_backup.tar.gz", tar_bytes, "application/gzip")},
            )
        if r.status_code == 401:
            return {"ok": False, "unauthorized": True}
        if r.status_code == 200:
            return {"ok": True, "storage": "direct", "message": f"Copia de configuración subida a la nube UE ({tar_mb} MB)."}
        return {"ok": False, "message": f"⚠️ Error subiendo configuración a nube (HTTP {r.status_code})."}
    except Exception as exc:
        return {"ok": False, "message": f"⚠️ Sin subida a nube: {str(exc)[:100]}"}


async def sync_verified_db_rescue_to_cloud(
    control_url: str,
    token: str,
    *,
    force: bool = False,
    trigger: str = "scheduled",
) -> dict[str, Any]:
    """Comprueba el plan en DomoPanel, ejecuta pre-ITV local sobre home-assistant_v2.db y sube
    la copia sana verificada a DomoPanel UE (o envía alerta de corrupción sin sobrescribir la copia buena)."""
    base = control_url.rstrip("/")
    hdrs = {"Authorization": f"Bearer {token}"}
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            rm = await client.get(f"{base}/api/companion/local-db-rescue/meta", headers=hdrs)
            if rm.status_code == 401:
                return {"ok": False, "unauthorized": True}
            if rm.status_code != 200:
                return {"ok": False, "skipped": True, "reason": f"meta HTTP {rm.status_code}"}
            meta_resp = rm.json()
    except Exception as exc:
        return {"ok": False, "skipped": True, "reason": str(exc)[:120]}

    if not meta_resp.get("has_db_rescue"):
        return {"ok": True, "skipped": True, "reason": "Plan gratuito (sin Escudo BD)."}

    prev_meta = meta_resp.get("meta") or {}
    max_gz_mb = int(meta_resp.get("max_db_gz_mb") or 500)
    if not force and prev_meta.get("time"):
        try:
            last_dt = datetime.fromisoformat(str(prev_meta["time"]).replace("Z", "+00:00"))
            age_h = (datetime.now(timezone.utc) - last_dt).total_seconds() / 3600.0
            if age_h < 20.0:
                return {"ok": True, "skipped": True, "recent": True}
        except Exception:
            pass

    res = await asyncio.to_thread(build_verified_db_rescue_gz, prev_meta, CONFIG_DIR, max_gz_mb)
    if res.get("corrupt"):
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                await client.post(
                    f"{base}/api/companion/local-db-rescue/corruption-alert",
                    headers=hdrs,
                    json={"reason": res.get("reason") or "Corrupción detectada en pre-ITV local"},
                )
        except Exception:
            pass
        return {"ok": False, "corrupt": True, "message": f"⚠️ Escudo BD: {res.get('reason')} (copia sana protegida)."}

    if not res.get("ok"):
        return {"ok": False, "message": res.get("error") or res.get("reason") or "No se pudo verificar la BD."}

    tmp_dir = Path(res["tmp_dir"])
    gz_path = Path(res["gz_path"])
    gz_mb = round(res["gz_bytes"] / (1024 * 1024), 2)
    try:
        # Intentar subida directa cifrada (DPENC2) a S3 UE mediante URL prefirmada
        req_data: dict[str, Any] = {"mode": "direct"}
        try:
            async with httpx.AsyncClient(timeout=25.0) as client:
                rq = await client.post(
                    f"{base}/api/companion/local-db-rescue/request-upload",
                    headers=hdrs,
                    json={"gz_bytes": int(res["gz_bytes"])},
                )
            if rq.status_code == 401:
                return {"ok": False, "unauthorized": True}
            if rq.status_code == 200:
                req_data = rq.json()
        except Exception:
            req_data = {"mode": "direct"}

        if req_data.get("mode") == "s3" and req_data.get("upload_url"):
            enc_path = tmp_dir / "home-assistant_v2.db.gz.enc"
            await asyncio.to_thread(
                encrypt_dpenc2_file,
                gz_path,
                enc_path,
                str(req_data["enc_key_hex"]),
                str(req_data["mac_key_hex"]),
            )
            enc_size = enc_path.stat().st_size

            async def _file_chunks():
                with open(enc_path, "rb") as f:
                    while True:
                        ch = f.read(1024 * 1024)
                        if not ch:
                            break
                        yield ch

            async with httpx.AsyncClient(timeout=600.0) as s3_cli:
                rp = await s3_cli.put(
                    str(req_data["upload_url"]),
                    content=_file_chunks(),
                    headers={
                        "Content-Type": "application/octet-stream",
                        "Content-Length": str(enc_size),
                    },
                )
            if rp.status_code not in (200, 201, 204):
                return {"ok": False, "message": f"Error subiendo BD verificada a la nube (HTTP {rp.status_code})."}
            async with httpx.AsyncClient(timeout=30.0) as client:
                rc = await client.post(
                    f"{base}/api/companion/local-db-rescue/confirm-upload",
                    headers=hdrs,
                    json={
                        "copy_id": req_data["copy_id"],
                        "raw_bytes": int(res["raw_bytes"]),
                        "gz_bytes": int(res["gz_bytes"]),
                        "statistics_rows": int(res["statistics_rows"]),
                        "sha256": str(res["sha256"]),
                        "trigger": trigger,
                    },
                )
            if rc.status_code == 401:
                return {"ok": False, "unauthorized": True}
            if rc.status_code == 200:
                return {"ok": True, "uploaded": True, "storage": "s3", "message": f"BD histórica verificada (pre-ITV) subida a la nube ({gz_mb} MB)."}
            return {"ok": False, "message": f"Error confirmando BD en la nube (HTTP {rc.status_code}): {rc.text[:120]}"}

        # Fallback clásico al Control Plane
        async with httpx.AsyncClient(timeout=300.0) as client:
            with open(gz_path, "rb") as fgz:
                ru = await client.post(
                    f"{base}/api/companion/local-db-rescue/upload",
                    headers=hdrs,
                    data={
                        "raw_bytes": str(res["raw_bytes"]),
                        "statistics_rows": str(res["statistics_rows"]),
                        "sha256": str(res["sha256"]),
                        "trigger": trigger,
                    },
                    files={"db_gz": ("home-assistant_v2.db.gz", fgz, "application/gzip")},
                )
        if ru.status_code == 200:
            return {"ok": True, "uploaded": True, "message": f"BD histórica verificada (pre-ITV) subida ({gz_mb} MB)."}
        return {"ok": False, "message": f"Error subiendo BD verificada (HTTP {ru.status_code}): {ru.text[:140]}"}
    except Exception as exc:
        return {"ok": False, "message": f"Error de red subiendo BD verificada: {str(exc)[:120]}"}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _restic_env(repo_url: str, password: str, aws_key: str = "", aws_secret: str = "") -> dict[str, str]:
    env = dict(os.environ)
    env["RESTIC_REPOSITORY"] = repo_url
    env["RESTIC_PASSWORD"] = password
    if aws_key:
        env["AWS_ACCESS_KEY_ID"] = aws_key
    if aws_secret:
        env["AWS_SECRET_ACCESS_KEY"] = aws_secret
    return env


def _default_local_repo() -> str:
    return str((DATA_DIR / "local_restic_repo").as_posix())


def _safe_sqlite_snapshot(config_dir: Path, tmp_dir: Path) -> Optional[Path]:
    """Realiza un volcado consistente de home-assistant_v2.db fuera de /config sin parar HA."""
    src_db = config_dir / "home-assistant_v2.db"
    if not src_db.exists():
        return None
    dst_db = tmp_dir / "home-assistant_v2.db.consistent"
    src_conn = None
    dst_conn = None
    try:
        src_conn = sqlite3.connect(f"file:{src_db.as_posix()}?mode=ro", uri=True, timeout=5.0)
        dst_conn = sqlite3.connect(str(dst_db))
        src_conn.backup(dst_conn)
        return dst_db
    except Exception:
        return None
    finally:
        if dst_conn:
            dst_conn.close()
        if src_conn:
            src_conn.close()


def _create_undo_snapshot(scope: str, target_paths: list[Path], base_root: Path) -> str:
    """Guarda una copia local instantánea antes de sobrescribir nada (permite 'Deshacer' en 1 clic)."""
    UNDO_DIR.mkdir(parents=True, exist_ok=True)
    undo_id = f"undo_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{scope.replace(':', '_')}"
    undo_folder = UNDO_DIR / undo_id
    files_root = undo_folder / "files"
    files_root.mkdir(parents=True, exist_ok=True)

    saved_rel: list[str] = []
    for p in target_paths:
        if not p.exists():
            continue
        try:
            rel = p.relative_to(base_root)
        except ValueError:
            continue
        dst = files_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if p.is_dir():
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(p, dst)
        else:
            shutil.copy2(p, dst)
        saved_rel.append(rel.as_posix())

    meta = {
        "undo_id": undo_id,
        "scope": scope,
        "base_root": str(base_root),
        "saved_paths": saved_rel,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    (undo_folder / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    # Mantener solo las últimas 5 instantáneas de deshacer
    existing = sorted([d for d in UNDO_DIR.iterdir() if d.is_dir()], key=lambda d: d.name, reverse=True)
    for old in existing[5:]:
        shutil.rmtree(old, ignore_errors=True)

    return undo_id


def undo_last_restore(undo_id: str) -> tuple[bool, str]:
    """Revierte la última restauración granular devolviendo exactamente los ficheros previos."""
    clean_id = Path(undo_id).name
    undo_folder = UNDO_DIR / clean_id
    meta_path = undo_folder / "meta.json"
    if not meta_path.exists():
        return False, "No se encontró el punto de deshacer solicitado."

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    base_root = Path(meta["base_root"])
    files_root = undo_folder / "files"
    restored = 0
    for rel in meta.get("saved_paths", []):
        src = files_root / rel
        dst = base_root / rel
        if not src.exists():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(src, dst)
        else:
            shutil.copy2(src, dst)
        restored += 1

    return True, f"Restauración deshecha correctamente ({restored} elementos recuperados al estado anterior)."


UNDO_TTL_SECONDS = 24 * 3600


def _format_undo_remaining(rem_sec: float) -> str:
    mins = max(1, int(rem_sec // 60))
    hrs, m = divmod(mins, 60)
    if hrs > 0:
        return f"{hrs} h {m} min"
    return f"{m} min"


def discard_undo_point(undo_id: Optional[str] = None) -> tuple[bool, str]:
    """Elimina manualmente un punto Deshacer (o todos si no se especifica ID)."""
    if not UNDO_DIR.exists():
        return True, "No había puntos de deshacer pendientes."
    if undo_id:
        target = UNDO_DIR / Path(undo_id).name
        if target.exists() and target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
            return True, "Punto «Deshacer» descartado."
        return False, "Punto «Deshacer» no encontrado."
    removed = 0
    for d in list(UNDO_DIR.iterdir()):
        if d.is_dir():
            shutil.rmtree(d, ignore_errors=True)
            removed += 1
    return True, f"Punto «Deshacer» descartado ({removed})."


def list_undo_points() -> list[dict[str, Any]]:
    if not UNDO_DIR.exists():
        return []
    now = datetime.now(timezone.utc)
    items = []
    for d in sorted(UNDO_DIR.iterdir(), key=lambda x: x.name, reverse=True):
        if not d.is_dir():
            continue
        mp = d / "meta.json"
        if not mp.exists():
            continue
        try:
            meta = json.loads(mp.read_text(encoding="utf-8"))
            created_raw = str(meta.get("created_at") or "")
            try:
                created_dt = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
                if created_dt.tzinfo is None:
                    created_dt = created_dt.replace(tzinfo=timezone.utc)
            except Exception:
                created_dt = datetime.fromtimestamp(mp.stat().st_mtime, tz=timezone.utc)
            age_sec = (now - created_dt).total_seconds()
            if age_sec >= UNDO_TTL_SECONDS:
                shutil.rmtree(d, ignore_errors=True)
                continue
            rem_sec = max(0.0, UNDO_TTL_SECONDS - age_sec)
            meta["remaining_label"] = _format_undo_remaining(rem_sec)
            items.append(meta)
        except Exception:
            pass
    return items[:5]


def run_backup_snapshot(
    *,
    password: str,
    repo_url: Optional[str] = None,
    aws_key: str = "",
    aws_secret: str = "",
    config_dir: Path = CONFIG_DIR,
    addon_configs_dir: Path = ADDON_CONFIGS_DIR,
) -> dict[str, Any]:
    """Ejecuta un backup incremental cifrado Restic (o fallback local tar/zip si no hay binario restic)."""
    effective_repo = (repo_url or "").strip() or _default_local_repo()
    effective_pw = (password or "").strip() or "domopanel-local-default-key"

    if not shutil.which("restic"):
        # Fallback limpio para pruebas locales sin restic instalado (guarda snapshot estructurado en /data/snapshots_dev)
        snap_root = DATA_DIR / "snapshots_dev"
        snap_id = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        snap_dir = snap_root / snap_id
        snap_dir.mkdir(parents=True, exist_ok=True)
        cfg_dst = snap_dir / "config"
        if config_dir.exists():
            shutil.copytree(
                config_dir,
                cfg_dst,
                ignore=shutil.ignore_patterns("*.log", "*.log.*", "home-assistant_v2.db-wal", "home-assistant_v2.db-shm", "__pycache__"),
                dirs_exist_ok=True,
            )
        if addon_configs_dir.exists():
            shutil.copytree(addon_configs_dir, snap_dir / "addon_configs", dirs_exist_ok=True)
        meta = {
            "id": snap_id,
            "time": datetime.now(timezone.utc).isoformat(),
            "engine": "local-dev-copy",
            "tags": ["domopanel-companion"],
        }
        (snap_dir / "snapshot.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        # Rotación automática local: conservar las últimas 10 copias
        all_snaps = sorted([d for d in snap_root.iterdir() if d.is_dir()], key=lambda x: x.name, reverse=True)
        for old_d in all_snaps[10:]:
            shutil.rmtree(old_d, ignore_errors=True)
        return {"ok": True, "snapshot_id": snap_id, "engine": "local-dev-copy", "message": f"Snapshot local {snap_id} creado (rotación automática: máx. 10 copias)."}

    env = _restic_env(effective_repo, effective_pw, aws_key, aws_secret)
    # Inicializar repositorio si aún no existe
    chk = subprocess.run(["restic", "snapshots", "--json"], env=env, capture_output=True, text=True, timeout=30)
    if chk.returncode != 0:
        init_res = subprocess.run(["restic", "init"], env=env, capture_output=True, text=True, timeout=30)
        if init_res.returncode != 0 and "already initialized" not in (init_res.stderr or "").lower():
            return {"ok": False, "error": f"No se pudo inicializar el repositorio cifrado: {init_res.stderr[:240]}"}

    # Copias locales cifradas = SOLO configuración (sin home-assistant_v2.db) para que tarden ~2 s y no inflen el disco
    targets = [str(config_dir)]
    if addon_configs_dir.exists():
        targets.append(str(addon_configs_dir))

    cmd = [
        "restic",
        "backup",
        *targets,
        "--tag",
        "domopanel-companion",
        "--exclude",
        "home-assistant_v2.db",
        "--exclude",
        "home-assistant_v2.db-wal",
        "--exclude",
        "home-assistant_v2.db-shm",
        "--exclude",
        "*.log*",
        "--json",
    ]
    res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=180)
    if res.returncode != 0:
        return {"ok": False, "error": (res.stderr or res.stdout)[:300]}

    snap_id = "latest"
    raw_processed = 0
    for line in reversed((res.stdout or "").splitlines()):
        try:
            obj = json.loads(line)
            if obj.get("message_type") == "summary" and obj.get("snapshot_id"):
                snap_id = str(obj["snapshot_id"])[:12]
                raw_processed = int(obj.get("total_bytes_processed") or 0)
                break
        except Exception:
            continue
    if raw_processed <= 0:
        raw_processed = measure_local_config_raw_bytes(config_dir, addon_configs_dir)
    _save_local_snap_size(snap_id, raw_processed)
    # Rotación automática local: conservar las últimas 10 copias cifradas y liberar espacio antiguo
    subprocess.run(
        ["restic", "forget", "--tag", "domopanel-companion", "--keep-last", "10", "--prune"],
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    size_mb = round(raw_processed / (1024 * 1024), 2)
    return {"ok": True, "snapshot_id": snap_id, "size_mb": size_mb, "raw_bytes": raw_processed, "engine": "restic", "message": f"Copia local cifrada creada ({size_mb} MB · máx. 10)."}


def list_backup_snapshots(
    *,
    password: str,
    repo_url: Optional[str] = None,
    aws_key: str = "",
    aws_secret: str = "",
) -> list[dict[str, Any]]:
    effective_repo = (repo_url or "").strip() or _default_local_repo()
    effective_pw = (password or "").strip() or "domopanel-local-default-key"

    if not shutil.which("restic"):
        snap_root = DATA_DIR / "snapshots_dev"
        if not snap_root.exists():
            return []
        snaps = []
        for d in sorted(snap_root.iterdir(), key=lambda x: x.name, reverse=True):
            sp = d / "snapshot.json"
            if sp.exists():
                try:
                    snaps.append(json.loads(sp.read_text(encoding="utf-8")))
                except Exception:
                    pass
        return snaps[:30]

    env = _restic_env(effective_repo, effective_pw, aws_key, aws_secret)
    res = subprocess.run(["restic", "snapshots", "--json"], env=env, capture_output=True, text=True, timeout=25)
    if res.returncode != 0:
        return []
    saved_sizes = _load_local_snap_sizes()
    fallback_raw = measure_local_config_raw_bytes()
    try:
        raw = json.loads(res.stdout or "[]")
        out = []
        for s in sorted(raw, key=lambda x: x.get("time", ""), reverse=True)[:30]:
            sid = str(s.get("short_id") or s.get("id", ""))[:12]
            summ = s.get("summary") if isinstance(s.get("summary"), dict) else {}
            rbytes = int(summ.get("total_bytes_processed") or saved_sizes.get(sid) or fallback_raw or 0)
            out.append({
                "id": sid,
                "time": s.get("time", ""),
                "hostname": s.get("hostname", ""),
                "tags": s.get("tags") or [],
                "size_mb": round(rbytes / (1024 * 1024), 2) if rbytes > 0 else 0,
                "engine": "restic",
            })
        return out
    except Exception:
        return []


def _resolve_scope_targets(scope: str, root: Path) -> list[Path]:
    if scope.startswith("addon:"):
        slug = Path(scope.split(":", 1)[1]).name
        return [root / slug]
    spec = GRANULAR_SCOPES.get(scope)
    if not spec:
        return []
    if scope in ("full", "full_with_db"):
        return [
            p for p in root.iterdir()
            if not p.name.startswith("home-assistant_v2.db")
        ] if root.exists() else []
    paths: list[Path] = []
    for pat in spec["patterns"]:
        if "*" in pat:
            paths.extend(root.glob(pat))
        else:
            paths.append(root / pat)
    return paths


def _extract_and_verify_db_gz(gz_path: Path, dst_tmp: Path) -> tuple[bool, str]:
    try:
        with gzip.open(gz_path, "rb") as fin, open(dst_tmp, "wb") as fout:
            shutil.copyfileobj(fin, fout, length=1024 * 1024)
        vc = sqlite3.connect(f"file:{dst_tmp.as_posix()}?mode=ro", uri=True, timeout=12.0)
        try:
            chk = vc.execute("PRAGMA quick_check(1)").fetchone()
            if not chk or str(chk[0]).strip().lower() != "ok":
                return False, f"La BD descargada no superó PRAGMA quick_check ({chk})."
        finally:
            vc.close()
        return True, "OK"
    except Exception as exc:
        return False, str(exc)[:180]


async def restore_granular_snapshot(
    *,
    snapshot_id: str,
    scope: str,
    password: str,
    repo_url: Optional[str] = None,
    aws_key: str = "",
    aws_secret: str = "",
    config_dir: Path = CONFIG_DIR,
    addon_configs_dir: Path = ADDON_CONFIGS_DIR,
    db_rescue_gz_path: Optional[Path] = None,
    cloud_tar_gz_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Restaura granularmente una categoría concreta creando antes un punto 'Deshacer' automático (24 h)."""
    if not (scope in GRANULAR_SCOPES or scope.startswith("addon:")):
        return {"ok": False, "error": f"Categoría de restauración no válida: {scope}"}

    is_addon = scope.startswith("addon:")
    addon_slug = Path(scope.split(":", 1)[1]).name if is_addon else ""
    base_root = addon_configs_dir if is_addon else config_dir
    wants_db = scope in ("database_rescue", "full_with_db")
    if wants_db and (not db_rescue_gz_path or not db_rescue_gz_path.exists()):
        return {"ok": False, "error": "No hay copia verificada de BD histórica disponible en la nube."}

    # 1. Crear copia instantánea previa ('Deshacer' temporal 24 h)
    existing_targets = _resolve_scope_targets(scope, base_root)
    if wants_db:
        cur_db = config_dir / "home-assistant_v2.db"
        if cur_db.exists() and cur_db not in existing_targets:
            existing_targets.append(cur_db)
    undo_id = _create_undo_snapshot(scope, existing_targets, base_root)

    # 2. Si es un complemento en HAOS, detenerlo temporalmente
    if is_addon:
        await control_supervisor_addon(addon_slug, "stop")

    restored_files: list[str] = []
    try:
        if scope != "database_rescue":
            if cloud_tar_gz_path and cloud_tar_gz_path.exists():
                with tempfile.TemporaryDirectory(prefix="dp_cloud_rst_") as tmp:
                    tmp_path = Path(tmp)
                    with tarfile.open(cloud_tar_gz_path, "r:gz") as tf:
                        for member in tf.getmembers():
                            if member.name.startswith("/") or ".." in Path(member.name).parts:
                                continue
                            if member.issym() or member.islnk():
                                continue
                            tf.extract(member, path=tmp_path)
                    src_root = (tmp_path / "addon_configs") if is_addon else (tmp_path / "config")
                    if not src_root.exists():
                        return {"ok": False, "error": "La copia de Nube UE no contiene ficheros de configuración válidos.", "undo_id": undo_id}
                    for src in _resolve_scope_targets(scope, src_root):
                        if not src.exists():
                            continue
                        rel = src.relative_to(src_root)
                        dst = base_root / rel
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        if src.is_dir():
                            if dst.exists():
                                shutil.rmtree(dst)
                            shutil.copytree(src, dst)
                        else:
                            shutil.copy2(src, dst)
                        restored_files.append(rel.as_posix())
            elif not shutil.which("restic"):
                snap_dir = DATA_DIR / "snapshots_dev" / Path(snapshot_id).name
                src_root = (snap_dir / "addon_configs") if is_addon else (snap_dir / "config")
                if not src_root.exists():
                    return {"ok": False, "error": f"Snapshot {snapshot_id} no encontrado.", "undo_id": undo_id}
                src_targets = _resolve_scope_targets(scope, src_root)
                for src in src_targets:
                    if not src.exists():
                        continue
                    rel = src.relative_to(src_root)
                    dst = base_root / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if src.is_dir():
                        if dst.exists():
                            shutil.rmtree(dst)
                        shutil.copytree(src, dst)
                    else:
                        shutil.copy2(src, dst)
                    restored_files.append(rel.as_posix())
            else:
                effective_repo = (repo_url or "").strip() or _default_local_repo()
                effective_pw = (password or "").strip() or "domopanel-local-default-key"
                env = _restic_env(effective_repo, effective_pw, aws_key, aws_secret)
                with tempfile.TemporaryDirectory(prefix="dp_rst_") as tmp:
                    tmp_path = Path(tmp)
                    res = subprocess.run(
                        ["restic", "restore", snapshot_id, "--target", str(tmp_path)],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=180,
                    )
                    if res.returncode != 0:
                        return {"ok": False, "error": (res.stderr or res.stdout)[:300], "undo_id": undo_id}

                    rel_base = str(base_root).lstrip("/")
                    src_root = tmp_path / rel_base
                    if not src_root.exists():
                        for cand in tmp_path.rglob(base_root.name):
                            if cand.is_dir():
                                src_root = cand
                                break
                    if not src_root.exists():
                        return {"ok": False, "error": "No se encontraron los ficheros solicitados dentro del snapshot.", "undo_id": undo_id}

                    for src in _resolve_scope_targets(scope, src_root):
                        if not src.exists():
                            continue
                        rel = src.relative_to(src_root)
                        dst = base_root / rel
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        if src.is_dir():
                            if dst.exists():
                                shutil.rmtree(dst)
                            shutil.copytree(src, dst)
                        else:
                            shutil.copy2(src, dst)
                        restored_files.append(rel.as_posix())

        # Restaurar BD histórica verificada (database_rescue o full_with_db)
        if wants_db and db_rescue_gz_path:
            tmp_db = config_dir / ".dp_restore_db.sqlite.tmp"
            ok_db, db_err = await asyncio.to_thread(_extract_and_verify_db_gz, db_rescue_gz_path, tmp_db)
            if not ok_db:
                tmp_db.unlink(missing_ok=True)
                return {"ok": False, "error": db_err, "undo_id": undo_id}
            for wal in ("home-assistant_v2.db-wal", "home-assistant_v2.db-shm"):
                (config_dir / wal).unlink(missing_ok=True)
            tmp_db.replace(config_dir / "home-assistant_v2.db")
            restored_files.append("home-assistant_v2.db")
    finally:
        if is_addon:
            await control_supervisor_addon(addon_slug, "start")

    # 3. Recarga inteligente o reinicio si se tocó la BD o YAML principal
    reload_note = ""
    if scope == "automations":
        ok_a, _ = await call_ha_service("automation", "reload")
        await call_ha_service("script", "reload")
        await call_ha_service("scene", "reload")
        reload_note = " Automatizaciones recargadas en vivo sin reiniciar Home Assistant." if ok_a else ""
    elif wants_db or scope in ("full", "core_yaml", "integrations"):
        await call_ha_service("homeassistant", "restart")
        reload_note = " Home Assistant se está reiniciando brevemente para aplicar los cambios."

    return {
        "ok": True,
        "scope": scope,
        "snapshot_id": snapshot_id or "db_rescue",
        "undo_id": undo_id,
        "restored_count": len(restored_files),
        "restored_files": restored_files[:40],
        "message": f"Restauración '{scope}' completada ({len(restored_files)} elementos).{reload_note} Punto «Deshacer» disponible durante 24 h.",
    }
