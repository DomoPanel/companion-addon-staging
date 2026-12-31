"""Cliente directo a la API REST nativa de Home Assistant (sin ha-mcp).

Soporta:
- Home Assistant OS / Supervised mediante SUPERVISOR_TOKEN automático.
- Entornos standalone / DomoPanel Cloud mediante HA_URL + HA_TOKEN.
- Autodetección HTTP vs HTTPS local (convive con DuckDNS + Let's Encrypt).
- Comprobación y parche seguro de trusted_proxies en configuration.yaml con copia previa.
"""

from __future__ import annotations

import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import httpx
import yaml

from .config import CONFIG_DIR

DEFAULT_TRUSTED_PROXIES = ["172.30.32.0/23", "127.0.0.1", "::1"]


def get_ha_credentials() -> tuple[str, str, bool]:
    """Devuelve (base_url, bearer_token, is_supervisor)."""
    sup_tok = os.environ.get("SUPERVISOR_TOKEN", "").strip()
    if sup_tok:
        return "http://supervisor/core", sup_tok, True
    ha_url = os.environ.get("HA_URL", "http://127.0.0.1:8123").rstrip("/")
    ha_tok = os.environ.get("HA_TOKEN", "").strip()
    return ha_url, ha_tok, False


async def detect_local_ha_protocol() -> dict[str, Any]:
    """Detecta si el Home Assistant local escucha en HTTP o HTTPS (ej. DuckDNS + Let's Encrypt)."""
    base_url, tok, is_sup = get_ha_credentials()
    result: dict[str, Any] = {
        "mode": "supervisor" if is_sup else "standalone",
        "api_reachable": False,
        "local_https_detected": False,
        "ha_version": None,
        "location_name": None,
        "detail": "",
    }

    # 1. Probar API oficial (Supervisor o HA_URL)
    headers = {"Authorization": f"Bearer {tok}"} if tok else {}
    async with httpx.AsyncClient(timeout=6.0, verify=False) as client:
        if tok:
            try:
                r = await client.get(f"{base_url}/api/config", headers=headers)
                if r.status_code == 200:
                    data = r.json()
                    result["api_reachable"] = True
                    result["ha_version"] = data.get("version")
                    result["location_name"] = data.get("location_name")
                    result["detail"] = f"Home Assistant {data.get('version', '?')} accesible por API nativa."
            except Exception as exc:
                result["detail"] = f"No se pudo conectar a {base_url}: {exc}"

        # 2. Detectar si el puerto 8123 local habla HTTPS (DuckDNS + Let's Encrypt directo)
        local_host = os.environ.get("HA_LOCAL_HOST", "homeassistant" if is_sup else "127.0.0.1")
        local_port = int(os.environ.get("HA_LOCAL_PORT", "8123"))
        for scheme in ("http", "https"):
            try:
                r2 = await client.get(f"{scheme}://{local_host}:{local_port}/manifest.json", timeout=3.0)
                if r2.status_code < 400:
                    result["local_https_detected"] = scheme == "https"
                    if not result["api_reachable"] and not tok:
                        result["detail"] = f"Puerto {local_port} responde en {scheme.upper()}."
                    break
            except Exception:
                continue

    # 3. Revisión pasiva de configuration.yaml por si tiene ssl_certificate (DuckDNS)
    cfg_yaml = CONFIG_DIR / "configuration.yaml"
    if cfg_yaml.exists() and not result["local_https_detected"]:
        try:
            raw = cfg_yaml.read_text(encoding="utf-8", errors="ignore")
            if re.search(r"^\s*ssl_certificate\s*:", raw, re.M):
                result["local_https_detected"] = True
        except Exception:
            pass

    return result


async def fetch_ha_states() -> list[dict[str, Any]]:
    base_url, tok, _ = get_ha_credentials()
    if not tok:
        return []
    async with httpx.AsyncClient(timeout=12.0, verify=False) as client:
        r = await client.get(f"{base_url}/api/states", headers={"Authorization": f"Bearer {tok}"})
        if r.status_code == 200:
            data = r.json()
            return data if isinstance(data, list) else []
    return []


async def create_persistent_notification(notification_id: str, title: str, message: str) -> bool:
    """Crea o actualiza una notificación en la campanita nativa de Home Assistant."""
    base_url, tok, _ = get_ha_credentials()
    if not tok or not notification_id:
        return False
    try:
        async with httpx.AsyncClient(timeout=8.0, verify=False) as client:
            r = await client.post(
                f"{base_url}/api/services/persistent_notification/create",
                headers={"Authorization": f"Bearer {tok}"},
                json={
                    "notification_id": str(notification_id)[:64],
                    "title": str(title)[:200],
                    "message": str(message)[:2000],
                },
            )
            return r.status_code < 300
    except Exception:
        return False


async def dismiss_persistent_notification(notification_id: str) -> bool:
    """Descarta una notificación nativa de Home Assistant al finalizar o cancelar un mantenimiento."""
    base_url, tok, _ = get_ha_credentials()
    if not tok or not notification_id:
        return False
    try:
        async with httpx.AsyncClient(timeout=8.0, verify=False) as client:
            r = await client.post(
                f"{base_url}/api/services/persistent_notification/dismiss",
                headers={"Authorization": f"Bearer {tok}"},
                json={"notification_id": str(notification_id)[:64]},
            )
            return r.status_code < 300
    except Exception:
        return False


async def fetch_ha_vision_suggestions() -> dict[str, Any]:
    """Obtiene cámaras, sensores de movimiento/presencia y servicios notify.* reales del HA local."""
    base_url, tok, _ = get_ha_credentials()
    cameras: list[dict[str, str]] = []
    triggers_pri: list[dict[str, str]] = []
    triggers_other: list[dict[str, str]] = []
    notify_services: list[str] = ["persistent_notification.create"]

    states = await fetch_ha_states()
    pri_classes = {"motion", "occupancy", "presence", "door", "opening", "person", "garage_door", "window", "vibration"}
    for st in states:
        eid = str(st.get("entity_id") or "").strip()
        attrs = st.get("attributes") or {}
        fname = str(attrs.get("friendly_name") or eid).strip()
        if eid.startswith("camera."):
            cameras.append({"id": eid, "name": fname})
        elif eid.startswith("binary_sensor."):
            dcls = str(attrs.get("device_class") or "").strip().lower()
            el = eid.lower()
            is_pri = (dcls in pri_classes) or any(k in el for k in ("motion", "mov", "presen", "occup", "person", "puerta", "door", "cam"))
            item = {"id": eid, "name": fname}
            if is_pri:
                triggers_pri.append(item)
            else:
                triggers_other.append(item)

    if tok:
        try:
            async with httpx.AsyncClient(timeout=8.0, verify=False) as client:
                rs = await client.get(f"{base_url}/api/services", headers={"Authorization": f"Bearer {tok}"})
                if rs.status_code == 200 and isinstance(rs.json(), list):
                    for dom_obj in rs.json():
                        if str(dom_obj.get("domain") or "") == "notify":
                            svcs = dom_obj.get("services") or {}
                            for sname in sorted(svcs.keys()):
                                full = f"notify.{sname}"
                                if full not in notify_services:
                                    notify_services.append(full)
        except Exception:
            pass

    cameras.sort(key=lambda x: x["id"])
    triggers_pri.sort(key=lambda x: x["id"])
    triggers_other.sort(key=lambda x: x["id"])
    return {
        "ok": True,
        "cameras": cameras[:80],
        "triggers": (triggers_pri + triggers_other)[:120],
        "notify_services": notify_services[:60],
    }


def install_vision_shell_command_safely(
    control_url: str,
    token: str,
    config_dir: Path = CONFIG_DIR,
) -> tuple[bool, str, str]:
    """Inserta o actualiza shell_command.domopanel_vision_ia en configuration.yaml con copia previa .bak."""
    cfg_path = config_dir / "configuration.yaml"
    if not cfg_path.exists():
        return False, "No se encontró /config/configuration.yaml.", ""
    raw = cfg_path.read_text(encoding="utf-8", errors="replace")

    if re.search(r"(?m)^shell_command\s*:\s*!include\b", raw):
        return (
            False,
            "Tu configuration.yaml usa 'shell_command: !include ...'. Copia el bloque manualmente en ese archivo incluido.",
            "",
        )

    base = (control_url or "").strip().rstrip("/")
    if not re.match(r"^https://(?:[a-z0-9-]+\.)?(?:domopanel|domohelper)\.com$", base, re.I):
        return False, "URL de control no autorizada por el complemento.", ""
    clean_tok = (token or "").strip()
    if not re.match(r"^[A-Za-z0-9._-]{16,200}$", clean_tok):
        return False, "Token de vinculación con formato no válido.", ""
    entry_block = (
        "  domopanel_vision_ia: >-\n"
        "    /bin/sh -c '(ls -1t /config/www/vision_ia_*.jpg 2>/dev/null | tail -n +31 | xargs -r rm -f) >/dev/null 2>&1;\n"
        f'    exec curl -fsS -X POST "{base}/api/companion/vision/analyze"\n'
        f'    -H "Authorization: Bearer {clean_tok}"\n'
        "    -F \"camera_id=$1\" -F \"camera_name=$2\" -F \"photo=@$3\"'\n"
        "    domopanel \"{{ camera_id | default('') }}\" \"{{ camera_name }}\" \"{{ image_path }}\"\n"
    )

    bak_name = f"configuration.yaml.bak_vision_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}"
    bak_path = config_dir / bak_name
    shutil.copy2(cfg_path, bak_path)

    m_sc = re.search(r"(?m)^shell_command\s*:\s*$", raw)
    if m_sc:
        lines = raw.splitlines(keepends=True)
        sc_idx = None
        for i, ln in enumerate(lines):
            if re.match(r"^shell_command\s*:\s*$", ln):
                sc_idx = i
                break
        # Buscar final del bloque shell_command
        end_idx = len(lines)
        for j in range(sc_idx + 1, len(lines)):
            if lines[j].strip() and not lines[j].startswith((" ", "\t", "#")):
                end_idx = j
                break
        # Eliminar domopanel_vision_ia / domopanel_ojo_ia previa si ya existía dentro de shell_command
        sub = lines[sc_idx + 1 : end_idx]
        new_sub: list[str] = []
        skip_ojo = False
        for ln in sub:
            if re.match(r"^[ \t]{1,4}domopanel_(?:ojo|vision)_ia\s*:", ln):
                skip_ojo = True
                continue
            if skip_ojo:
                if ln.strip() == "" or re.match(r"^[ \t]{3,}", ln):
                    continue
                skip_ojo = False
            new_sub.append(ln)
        new_lines = lines[: sc_idx + 1] + [entry_block] + new_sub + lines[end_idx:]
        new_raw = "".join(new_lines)
    else:
        sep = "\n\n" if raw and not raw.endswith("\n\n") else ("\n" if raw and not raw.endswith("\n") else "")
        new_raw = raw + sep + "# DomoPanel Visión IA (auto-rotación 30 fotos)\nshell_command:\n" + entry_block

    cfg_path.write_text(new_raw, encoding="utf-8")
    return (
        True,
        f"shell_command.domopanel_vision_ia instalado en configuration.yaml (copia previa: {bak_name}). Reinicia Home Assistant 1 vez para activarlo.",
        bak_name,
    )


_SAFE_CAM_RE = re.compile(r"^camera\.[a-z0-9_]{1,80}$")
_SAFE_TRIG_RE = re.compile(r"^(?:binary_sensor|sensor|input_boolean)\.[a-z0-9_]{1,80}$")
_SAFE_MOB_RE = re.compile(r"^notify\.[a-z0-9_]{1,80}$")


def install_vision_automation_safely(
    camera_id: int,
    camera_name: str,
    camera_entity: str,
    trigger_entity: str = "",
    ha_mobile_service: str = "",
    config_dir: Path = CONFIG_DIR,
) -> tuple[bool, str, str, bool]:
    """Crea o actualiza la automatización 'Visión IA <cámara>' en automations.yaml
    construyendo el YAML localmente a partir de parámetros estrictamente validados
    (nunca acepta YAML libre desde el navegador)."""
    if not isinstance(camera_id, int) or camera_id <= 0 or camera_id > 9999999:
        return False, "Identificador de cámara no válido.", "", False
    cam_ent = (camera_entity or "").strip().lower()
    if not _SAFE_CAM_RE.match(cam_ent):
        return False, "Entidad de cámara no válida (debe tener formato camera.nombre).", "", False
    trig_ent = (trigger_entity or "").strip().lower()
    if trig_ent and not _SAFE_TRIG_RE.match(trig_ent):
        return False, "Sensor de disparo no válido (binary_sensor.*, sensor.* o input_boolean.*).", "", False
    mob_svc = (ha_mobile_service or "").strip().lower()
    if mob_svc and not _SAFE_MOB_RE.match(mob_svc):
        return False, "Servicio móvil HA no válido (debe tener formato notify.mobile_app_*).", "", False

    clean_name = re.sub(r"[\r\n\t\"'`$<>\\]", " ", (camera_name or f"Cámara {camera_id}")).strip()[:60] or f"Cámara {camera_id}"
    slug = re.sub(r"[^a-z0-9]+", "_", clean_name.lower()).strip("_") or f"cam_{camera_id}"
    if not trig_ent:
        trig_ent = f"binary_sensor.movimiento_{slug}"

    auto_id = f"domopanel_vision_ia_cam_{int(camera_id)}"
    alias_name = f"Visión IA {clean_name}"

    persistent_step = {
        "action": "persistent_notification.create",
        "data": {
            "title": "{{ (ojo_res.stdout | from_json).ha_title }}",
            "message": "{{ (ojo_res.stdout | from_json).ha_message }}\n\n![Captura]({{ local_img }})",
        },
    }
    if mob_svc:
        notify_step: dict[str, Any] = {
            "choose": [
                {
                    "conditions": [
                        {
                            "condition": "template",
                            "value_template": "{{ (ojo_res.stdout | from_json).max_severity in ['warning', 'critical'] }}",
                        }
                    ],
                    "sequence": [
                        {
                            "action": mob_svc,
                            "data": {
                                "title": "{{ (ojo_res.stdout | from_json).ha_title }}",
                                "message": "{{ (ojo_res.stdout | from_json).ha_message }}",
                                "data": {
                                    "image": "{{ local_img }}",
                                    "channel": "{{ 'alarm_stream_max' if (ojo_res.stdout | from_json).max_severity == 'critical' else 'domopanel_aviso' }}",
                                    "importance": "high",
                                    "priority": "high",
                                    "ttl": 0,
                                    "push": {
                                        "interruption-level": "{{ 'critical' if (ojo_res.stdout | from_json).max_severity == 'critical' else 'active' }}",
                                        "sound": {
                                            "name": "default",
                                            "critical": "{{ 1 if (ojo_res.stdout | from_json).max_severity == 'critical' else 0 }}",
                                            "volume": 1.0,
                                        },
                                    },
                                },
                            },
                        }
                    ],
                }
            ],
            "default": [persistent_step],
        }
    else:
        notify_step = persistent_step

    entry: dict[str, Any] = {
        "id": auto_id,
        "alias": alias_name,
        "description": f"Automatización única para {clean_name}. Cada alerta guarda su propia foto única (auto-rotación de las 30 últimas).",
        "triggers": [{"trigger": "state", "entity_id": trig_ent, "to": "on"}],
        "conditions": [],
        "actions": [
            {
                "variables": {
                    "snap_name": f"vision_ia_{slug}_{{{{ now().strftime('%Y%m%d_%H%M%S') }}}}.jpg",
                    "img_file": "/config/www/{{ snap_name }}",
                    "local_img": "/local/{{ snap_name }}",
                }
            },
            {
                "action": "camera.snapshot",
                "target": {"entity_id": cam_ent},
                "data": {"filename": "{{ img_file }}"},
            },
            {"delay": "00:00:01"},
            {
                "action": "shell_command.domopanel_vision_ia",
                "data": {
                    "camera_id": str(camera_id),
                    "camera_name": clean_name,
                    "image_path": "{{ img_file }}",
                },
                "response_variable": "ojo_res",
            },
            {
                "condition": "template",
                "value_template": "{{ (ojo_res.stdout | from_json).notify_ha | default(false) }}",
            },
            notify_step,
        ],
        "mode": "single",
    }

    auto_path = config_dir / "automations.yaml"
    existing: list[Any] = []
    bak_name = ""
    if auto_path.exists():
        raw = auto_path.read_text(encoding="utf-8", errors="replace")
        bak_name = f"automations.yaml.bak_vision_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}"
        shutil.copy2(auto_path, config_dir / bak_name)
        if raw.strip():
            try:
                loaded = yaml.safe_load(raw)
                if isinstance(loaded, list):
                    existing = loaded
            except Exception as exc:
                return False, f"No se pudo leer automations.yaml actual ({str(exc)[:100]}).", bak_name, False

    updated = False
    for idx, item in enumerate(existing):
        if isinstance(item, dict) and str(item.get("id") or "") == auto_id:
            existing[idx] = entry
            updated = True
            break
    if not updated:
        existing.append(entry)

    dumped = yaml.safe_dump(existing, allow_unicode=True, sort_keys=False, width=1000)
    auto_path.write_text(dumped, encoding="utf-8")
    verbo = "actualizado" if updated else "creado"
    msg = (
        f"Se ha {verbo} la automatización «{alias_name}» para el control de la cámara {clean_name}. "
        "Puedes desactivarla cuando no quieras que Visión IA funcione o añadirle los tags y agruparla en la categoría que desees."
    )
    return True, msg, bak_name, updated


async def fetch_supervisor_addons() -> list[dict[str, Any]]:
    """Lista complementos instalados y su estado en HAOS (vacío fuera de HAOS)."""
    sup_tok = os.environ.get("SUPERVISOR_TOKEN", "").strip()
    if not sup_tok:
        return []
    async with httpx.AsyncClient(timeout=8.0) as client:
        try:
            r = await client.get(
                "http://supervisor/addons",
                headers={"Authorization": f"Bearer {sup_tok}"},
            )
            if r.status_code == 200:
                addons = (r.json().get("data") or {}).get("addons") or []
                return [
                    {
                        "slug": a.get("slug"),
                        "name": a.get("name"),
                        "state": a.get("state"),
                        "version": a.get("version"),
                        "update_available": bool(a.get("update_available")),
                    }
                    for a in addons
                    if a.get("installed")
                ]
        except Exception:
            pass
    return []


async def call_ha_service(domain: str, service: str, payload: Optional[dict[str, Any]] = None) -> tuple[bool, str]:
    """Ejecuta un servicio seguro en Home Assistant (ej. automation/reload o notify/...)."""
    base_url, tok, _ = get_ha_credentials()
    if not tok:
        return False, "No hay token de API de Home Assistant configurado."
    async with httpx.AsyncClient(timeout=15.0, verify=False) as client:
        try:
            r = await client.post(
                f"{base_url}/api/services/{domain}/{service}",
                headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                json=payload or {},
            )
            if r.status_code < 300:
                return True, f"Servicio {domain}.{service} ejecutado."
            return False, f"HTTP {r.status_code}: {r.text[:160]}"
        except Exception as exc:
            return False, str(exc)


async def control_supervisor_addon(slug: str, action: str) -> tuple[bool, str]:
    """Detiene, inicia o reinicia un complemento concreto en HAOS (solo para restauración granular)."""
    sup_tok = os.environ.get("SUPERVISOR_TOKEN", "").strip()
    if not sup_tok:
        return False, "No disponible fuera de Home Assistant OS."
    if action not in ("start", "stop", "restart"):
        return False, "Acción inválida."
    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            r = await client.post(
                f"http://supervisor/addons/{slug}/{action}",
                headers={"Authorization": f"Bearer {sup_tok}"},
            )
            if r.status_code < 300:
                return True, f"Complemento {slug}: {action} OK."
            return False, f"HTTP {r.status_code}: {r.text[:160]}"
        except Exception as exc:
            return False, str(exc)


def check_trusted_proxies(config_dir: Path = CONFIG_DIR) -> dict[str, Any]:
    """Comprueba si configuration.yaml ya declara use_x_forwarded_for y trusted_proxies."""
    cfg_path = config_dir / "configuration.yaml"
    if not cfg_path.exists():
        return {
            "file_exists": False,
            "configured": False,
            "missing": ["configuration.yaml no encontrado"],
            "snippet": _trusted_proxies_snippet(),
        }
    raw = cfg_path.read_text(encoding="utf-8", errors="ignore")
    has_xff = bool(re.search(r"^\s*use_x_forwarded_for\s*:\s*true\b", raw, re.I | re.M))
    has_tp = bool(re.search(r"^\s*trusted_proxies\s*:", raw, re.M))
    has_haos_net = "172.30.32.0/23" in raw or "127.0.0.1" in raw
    missing = []
    if not has_xff:
        missing.append("use_x_forwarded_for: true")
    if not has_tp or not has_haos_net:
        missing.append("trusted_proxies (172.30.32.0/23)")
    return {
        "file_exists": True,
        "configured": has_xff and has_tp and has_haos_net,
        "missing": missing,
        "snippet": _trusted_proxies_snippet(),
    }


def _trusted_proxies_snippet() -> str:
    return (
        "http:\n"
        "  use_x_forwarded_for: true\n"
        "  trusted_proxies:\n"
        "    - 172.30.32.0/23\n"
        "    - 127.0.0.1\n"
    )


def apply_trusted_proxies_safely(config_dir: Path = CONFIG_DIR) -> tuple[bool, str, Optional[str]]:
    """Añade trusted_proxies a configuration.yaml creando copia previa .bak (sin romper YAML previo)."""
    cfg_path = config_dir / "configuration.yaml"
    if not cfg_path.exists():
        return False, "No se encontró configuration.yaml en el directorio de configuración.", None

    status = check_trusted_proxies(config_dir)
    if status["configured"]:
        return True, "configuration.yaml ya tiene configurado trusted_proxies.", None

    raw = cfg_path.read_text(encoding="utf-8")
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    bak_path = config_dir / f"configuration.yaml.bak_{ts}"
    shutil.copy2(cfg_path, bak_path)

    # Validar si ya existe bloque http: al nivel raíz
    http_match = re.search(r"^http\s*:\s*$", raw, re.M)
    if http_match:
        insert_pos = http_match.end()
        addition = ""
        if not re.search(r"^\s+use_x_forwarded_for\s*:", raw, re.M):
            addition += "\n  use_x_forwarded_for: true"
        if not re.search(r"^\s+trusted_proxies\s*:", raw, re.M):
            addition += "\n  trusted_proxies:\n    - 172.30.32.0/23\n    - 127.0.0.1"
        elif "172.30.32.0/23" not in raw:
            raw = re.sub(
                r"(^\s+trusted_proxies\s*:\s*\n)",
                r"\1    - 172.30.32.0/23\n",
                raw,
                count=1,
                flags=re.M,
            )
        if addition:
            raw = raw[:insert_pos] + addition + raw[insert_pos:]
    else:
        sep = "\n\n" if raw.endswith("\n") else "\n\n"
        raw = raw + sep + "# Añadido por DomoPanel Companion (copia previa: " + bak_path.name + ")\n" + _trusted_proxies_snippet()

    # Comprobación sintáctica básica YAML (tolerando !secret / !include de HA)
    class _HAYamlLoader(yaml.SafeLoader):
        pass

    for tag in ("!include", "!include_dir_list", "!include_dir_named", "!include_dir_merge_list", "!include_dir_merge_named", "!secret", "!env_var"):
        _HAYamlLoader.add_constructor(tag, lambda loader, node: f"{node.tag} {node.value}")
    try:
        yaml.load(raw, Loader=_HAYamlLoader)
    except Exception as exc:
        return False, f"Se abortó el cambio porque el YAML resultante no validó ({exc}). Copia intacta.", bak_path.name

    cfg_path.write_text(raw, encoding="utf-8")
    return True, f"Configuración aplicada con éxito (copia previa guardada en {bak_path.name}). Reinicia Home Assistant para activarla.", bak_path.name
