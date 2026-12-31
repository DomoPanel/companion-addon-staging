"""Motor de Auditoría de Salud («ITV de Home Assistant») y contexto saneado para Copiloto IA.

Principios de seguridad:
- NUNCA lee secrets.yaml ni claves privadas/SSL.
- Sanea cualquier token, contraseña o IP interna antes de devolver datos.
- Consulta home-assistant_v2.db en modo solo lectura (immutable/ro) sin bloquear HA.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import CONFIG_DIR
from .ha_client import fetch_ha_states, fetch_supervisor_addons

_SECRET_REDACT_RULES: list[tuple[re.Pattern, str]] = [
    (re.compile(r"(?i)(token|password|passwd|secret|api[_-]?key|access_token|refresh_token)\s*[:=]\s*['\"]?[^\s'\",}]+['\"]?"), r"\1=[REDACTED]"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{12,}"), r"\1[REDACTED]"),
    (re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"), "[JWT-REDACTED]"),
]


def redact_sensitive_text(text: str, max_chars: int = 4000) -> str:
    clean = str(text or "")
    for pat, repl in _SECRET_REDACT_RULES:
        clean = pat.sub(repl, clean)
    if len(clean) > max_chars:
        clean = "...[recortado]...\n" + clean[-max_chars:]
    return clean


def inspect_recorder_db(config_dir: Path = CONFIG_DIR, top_n: int = 15) -> dict[str, Any]:
    """Inspecciona home-assistant_v2.db en modo solo lectura para detectar 'asesinos de microSD'."""
    db_path = config_dir / "home-assistant_v2.db"
    info: dict[str, Any] = {
        "exists": db_path.exists(),
        "size_mb": 0.0,
        "total_states": 0,
        "top_entities": [],
        "recommended_recorder_exclude": "",
    }
    if not db_path.exists():
        return info

    try:
        info["size_mb"] = round(db_path.stat().st_size / (1024 * 1024), 1)
    except Exception:
        pass

    uri = f"file:{db_path.as_posix()}?mode=ro"
    conn = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=3.0)
        cur = conn.cursor()
        tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}

        rows = []
        if "states" in tables and "states_meta" in tables:
            # Esquema moderno de Home Assistant (2023.4+)
            cur.execute("SELECT COUNT(*) FROM states")
            info["total_states"] = int(cur.fetchone()[0] or 0)
            cur.execute(
                """
                SELECT m.entity_id, COUNT(*) AS cnt
                FROM states s
                JOIN states_meta m ON s.metadata_id = m.metadata_id
                GROUP BY m.entity_id
                ORDER BY cnt DESC
                LIMIT ?
                """,
                (top_n,),
            )
            rows = cur.fetchall()
        elif "states" in tables:
            cur.execute("SELECT COUNT(*) FROM states")
            info["total_states"] = int(cur.fetchone()[0] or 0)
            cur.execute(
                """
                SELECT entity_id, COUNT(*) AS cnt
                FROM states
                WHERE entity_id IS NOT NULL
                GROUP BY entity_id
                ORDER BY cnt DESC
                LIMIT ?
                """,
                (top_n,),
            )
            rows = cur.fetchall()

        total = max(1, info["total_states"])
        top_list = []
        noisy_candidates = []
        for eid, cnt in rows:
            pct = round((cnt / total) * 100.0, 1)
            cnt_i = int(cnt)
            top_list.append({"entity_id": str(eid), "rows": cnt_i, "percent": pct})
            if (pct >= 1.5 or cnt_i >= 25000) and not str(eid).startswith(("person.", "alarm_control_panel.", "lock.")):
                noisy_candidates.append((str(eid), pct, cnt_i))
        info["top_entities"] = top_list

        if noisy_candidates:
            lines = [
                "# Revisa esta lista y quita las entidades cuyo histórico SÍ quieras conservar",
                "recorder:",
                "  exclude:",
                "    entities:",
            ]
            for eid, pct, cnt_i in noisy_candidates[:10]:
                lines.append(f"      - {eid}  # {pct}% · {cnt_i:,} registros".replace(",", "."))
            info["recommended_recorder_exclude"] = "\n".join(lines)
    except Exception as exc:
        info["error"] = f"No se pudo analizar la base de datos: {str(exc)[:140]}"
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass
    return info


def list_installed_integrations(config_dir: Path = CONFIG_DIR) -> dict[str, Any]:
    """Lee dominios de integraciones activas (.storage/core.config_entries) y custom_components (HACS) SIN credenciales."""
    core_domains: set[str] = set()
    entries_path = config_dir / ".storage" / "core.config_entries"
    if entries_path.exists():
        try:
            raw = json.loads(entries_path.read_text(encoding="utf-8", errors="ignore"))
            entries = (raw.get("data") or {}).get("entries") or []
            for e in entries:
                dom = str(e.get("domain") or "").strip()
                if dom:
                    core_domains.add(dom)
        except Exception:
            pass

    custom_components: list[dict[str, str]] = []
    cc_dir = config_dir / "custom_components"
    if cc_dir.exists() and cc_dir.is_dir():
        for item in sorted(cc_dir.iterdir()):
            if not item.is_dir() or item.name.startswith("."):
                continue
            ver = "?"
            name = item.name
            manifest = item / "manifest.json"
            if manifest.exists():
                try:
                    m = json.loads(manifest.read_text(encoding="utf-8", errors="ignore"))
                    ver = str(m.get("version") or "?")
                    name = str(m.get("name") or item.name)
                except Exception:
                    pass
            custom_components.append({"domain": item.name, "name": name, "version": ver})

    return {
        "core_domains": sorted(core_domains),
        "custom_components": custom_components,
    }


def read_recent_error_log(config_dir: Path = CONFIG_DIR, max_lines: int = 45) -> list[str]:
    """Extrae únicamente líneas WARNING/ERROR saneadas del log reciente de Home Assistant."""
    log_path = config_dir / "home-assistant.log"
    if not log_path.exists():
        return []
    try:
        # Leer últimos 64 KB para no cargar ficheros enormes en RAM
        size = log_path.stat().st_size
        with log_path.open("rb") as f:
            if size > 65536:
                f.seek(size - 65536)
            tail = f.read().decode("utf-8", errors="ignore")
        interesting = [
            redact_sensitive_text(line.strip(), max_chars=260)
            for line in tail.splitlines()
            if (" ERROR " in line or " WARNING " in line)
        ]
        return interesting[-max_lines:]
    except Exception:
        return []


def list_safe_entities_from_storage(config_dir: Path = CONFIG_DIR, limit: int = 250) -> list[dict[str, str]]:
    """Obtiene catálogo de entity_id y nombres amigables desde .storage/core.entity_registry (sin token API)."""
    reg_path = config_dir / ".storage" / "core.entity_registry"
    if not reg_path.exists():
        return []
    try:
        raw = json.loads(reg_path.read_text(encoding="utf-8", errors="ignore"))
        entities = (raw.get("data") or {}).get("entities") or []
        out = []
        for e in entities:
            if e.get("disabled_by"):
                continue
            eid = str(e.get("entity_id") or "").strip()
            if not eid:
                continue
            out.append({
                "entity_id": eid,
                "name": str(e.get("name") or e.get("original_name") or eid)[:80],
                "platform": str(e.get("platform") or "")[:40],
            })
            if len(out) >= limit:
                break
        return out
    except Exception:
        return []


def read_automations_summary(config_dir: Path = CONFIG_DIR) -> dict[str, Any]:
    """Lee un resumen seguro de automations.yaml (sin secrets.yaml) y detecta posibles referencias rotas."""
    auto_path = config_dir / "automations.yaml"
    if not auto_path.exists():
        return {"count": 0, "excerpt": "", "referenced_entities": []}
    try:
        raw = auto_path.read_text(encoding="utf-8", errors="ignore")
        aliases = re.findall(r"^\s*-?\s*alias\s*:\s*['\"]?(.+?)['\"]?\s*$", raw, re.M)
        refs = sorted(set(re.findall(r"\b(?:sensor|binary_sensor|switch|light|climate|cover|lock|media_player|fan|vacuum|person|device_tracker)\.[a-z0-9_]+\b", raw)))
        return {
            "count": len(aliases),
            "aliases": aliases[:60],
            "referenced_entities": refs[:200],
            "excerpt": redact_sensitive_text(raw, max_chars=2600),
        }
    except Exception:
        return {"count": 0, "excerpt": "", "referenced_entities": []}


async def build_health_audit_report(config_dir: Path = CONFIG_DIR) -> dict[str, Any]:
    """Construye el informe completo de Auditoría de Salud (ITV) listo para mostrar y/o analizar con IA."""
    recorder = inspect_recorder_db(config_dir)
    integrations = list_installed_integrations(config_dir)
    errors = read_recent_error_log(config_dir)
    automations = read_automations_summary(config_dir)
    addons = await fetch_supervisor_addons()

    states = await fetch_ha_states()
    unavailable_entities: list[str] = []
    entity_catalog: list[dict[str, str]] = []
    live_entity_ids: set[str] = set()
    pending_updates: list[dict[str, str]] = []
    seen_update_keys: set[str] = set()

    addon_slugs = {str(a.get("slug") or "").lower(): a for a in (addons or []) if isinstance(a, dict)}

    if states:
        for st in states:
            eid = str(st.get("entity_id") or "")
            if not eid:
                continue
            live_entity_ids.add(eid)
            val = str(st.get("state") or "")
            attrs = st.get("attributes") or {}

            # Detectar actualizaciones pendientes (HA Core, OS, Supervisor, Complementos, HACS e integraciones)
            if eid.startswith("update.") and val == "on":
                installed_v = str(attrs.get("installed_version") or "").strip()
                latest_v = str(attrs.get("latest_version") or "").strip()
                skipped_v = str(attrs.get("skipped_version") or "").strip()
                in_prog = bool(attrs.get("in_progress"))
                if not in_prog and (not skipped_v or skipped_v != latest_v):
                    title = str(attrs.get("title") or attrs.get("friendly_name") or eid).strip()[:80]
                    # Limpiar sufijo redundante " Update" / " Actualización" si ya viene de friendly_name
                    title = re.sub(r"\s+(Update|Actualizaci[oó]n)$", "", title, flags=re.I).strip() or title
                    low_eid = eid.lower()
                    low_title = title.lower()
                    ent_pic = str(attrs.get("entity_picture") or "")
                    if any(k in low_eid or k in low_title for k in (
                        "home_assistant_core", "home assistant core",
                        "home_assistant_operating_system", "home assistant operating system",
                        "home_assistant_supervisor", "home assistant supervisor",
                    )):
                        cat = "system"
                    elif ent_pic.startswith("/api/hassio/") or "companion" in low_eid or any(sl and sl in low_eid for sl in addon_slugs):
                        cat = "addon"
                    else:
                        cat = "integration"
                    dedup_key = low_title
                    seen_update_keys.add(dedup_key)
                    pending_updates.append({
                        "entity_id": eid,
                        "name": title,
                        "installed": installed_v or "?",
                        "latest": latest_v or "?",
                        "category": cat,
                    })

            if val in ("unavailable", "unknown") and not eid.startswith(("update.", "button.", "event.")):
                unavailable_entities.append(eid)
            if len(entity_catalog) < 220:
                entity_catalog.append({
                    "entity_id": eid,
                    "name": str(attrs.get("friendly_name") or eid)[:80],
                    "state": val[:40],
                    "unit": str(attrs.get("unit_of_measurement") or "")[:16],
                })
    else:
        entity_catalog = list_safe_entities_from_storage(config_dir)
        live_entity_ids = {e["entity_id"] for e in entity_catalog}

    # Respaldo desde Supervisor por si algún complemento tiene actualización y su entidad update.* está deshabilitada
    for a in (addons or []):
        if not isinstance(a, dict) or not a.get("update_available"):
            continue
        aname = str(a.get("name") or a.get("slug") or "Add-on").strip()[:80]
        if aname.lower() in seen_update_keys:
            continue
        seen_update_keys.add(aname.lower())
        pending_updates.append({
            "entity_id": f"addon.{a.get('slug', '')}",
            "name": aname,
            "installed": str(a.get("version") or "?"),
            "latest": str(a.get("version_latest") or "?"),
            "category": "addon",
        })

    # Ordenar: primero sistema, luego complementos, luego integraciones/dispositivos
    _cat_ord = {"system": 0, "addon": 1, "integration": 2}
    pending_updates.sort(key=lambda u: (_cat_ord.get(u.get("category", "integration"), 2), u.get("name", "").lower()))

    broken_auto_refs = (
        [eid for eid in automations.get("referenced_entities", []) if eid not in live_entity_ids][:30]
        if live_entity_ids
        else []
    )

    # Puntuación rápida de salud (0–100)
    score = 100
    warnings: list[str] = []
    if recorder.get("size_mb", 0) >= 2000:
        score -= 20
        warnings.append(f"Base de datos grande ({recorder['size_mb']} MB): conviene aplicar exclusiones en recorder.")
    elif recorder.get("size_mb", 0) >= 1000:
        score -= 10
        warnings.append(f"Base de datos creciendo ({recorder['size_mb']} MB): revisa el Top de entidades ruidosas.")
    if len(unavailable_entities) >= 15:
        score -= 15
        warnings.append(f"{len(unavailable_entities)} entidades huérfanas o 'unavailable' detectadas.")
    elif len(unavailable_entities) >= 5:
        score -= 7
        warnings.append(f"{len(unavailable_entities)} entidades en estado 'unavailable'.")
    if broken_auto_refs:
        score -= 15
        warnings.append(f"{len(broken_auto_refs)} entidades usadas en automatizaciones ya no existen.")
    if len(errors) >= 10:
        score -= 10
        warnings.append(f"{len(errors)} errores/avisos recientes en home-assistant.log.")

    # Penalización por actualizaciones pendientes (Sistema/HA -6 c/u max 18, Complementos -3 c/u max 9, Integraciones -1 c/u max 6; tope 20)
    sys_upds = [u for u in pending_updates if u["category"] == "system"]
    addon_upds = [u for u in pending_updates if u["category"] == "addon"]
    int_upds = [u for u in pending_updates if u["category"] == "integration"]
    upd_penalty = min(20, min(18, len(sys_upds) * 6) + min(9, len(addon_upds) * 3) + min(6, len(int_upds)))
    if upd_penalty > 0:
        score -= upd_penalty
    sys_and_addons = sys_upds + addon_upds
    if sys_and_addons:
        n_sa = len(sys_and_addons)
        names_sa = ", ".join(u["name"] for u in sys_and_addons[:4])
        if n_sa > 4:
            names_sa += f" (+{n_sa - 4})"
        warnings.append(
            f"1 actualización pendiente de sistema/complementos ({names_sa}): conviene aplicarla por seguridad y estabilidad."
            if n_sa == 1
            else f"{n_sa} actualizaciones pendientes de sistema/complementos ({names_sa}): conviene aplicarlas por seguridad y estabilidad."
        )
    if int_upds:
        n_in = len(int_upds)
        names_in = ", ".join(u["name"] for u in int_upds[:4])
        if n_in > 4:
            names_in += f" (+{n_in - 4})"
        warnings.append(
            f"1 actualización pendiente de integraciones/dispositivos ({names_in})."
            if n_in == 1
            else f"{n_in} actualizaciones pendientes de integraciones/dispositivos ({names_in})."
        )

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "health_score": max(10, score),
        "warnings": warnings,
        "pending_updates": pending_updates[:30],
        "recorder": recorder,
        "integrations": integrations,
        "unavailable_entities": unavailable_entities[:60],
        "broken_automation_refs": broken_auto_refs,
        "automations_count": automations.get("count", 0),
        "automations_aliases": automations.get("aliases", []),
        "recent_errors": errors[-25:],
        "addons": addons,
        "entity_catalog": entity_catalog,
        "secrets_excluded": True,
    }
