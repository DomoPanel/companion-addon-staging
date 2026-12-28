#!/usr/bin/env bash
set -euo pipefail

echo "[DomoPanel Companion] Iniciando servicio de asistente y agentes modulares en puerto 8099..."
exec uvicorn companion.web_ui:app --host 0.0.0.0 --port 8099 --log-level info
