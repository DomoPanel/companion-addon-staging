"""Núcleo modular unificado de DomoPanel Companion (HA Local y DomoPanel Cloud)."""

import re
from pathlib import Path

_FALLBACK_VERSION = "0.5.18"


def _detect_addon_version() -> str:
    for cand in (
        Path(__file__).resolve().parent.parent / "config.yaml",
        Path("/opt/domopanel-companion/config.yaml"),
    ):
        if cand.exists():
            try:
                m = re.search(r'(?m)^version:\s*["\']?([^"\'\r\n]+)["\']?', cand.read_text(encoding="utf-8"))
                if m:
                    return m.group(1).strip()
            except Exception:
                pass
    return _FALLBACK_VERSION


__version__ = _detect_addon_version()
