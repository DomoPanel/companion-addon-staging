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
                r2 = await client.get(f"{scheme}://{local_host}:{local_port}/api/", timeout=3.0)
                if r2.status_code in (200, 401, 403):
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
