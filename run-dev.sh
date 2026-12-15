#!/usr/bin/env bash
# Switchgear — dev launcher (127.0.0.1:8899).
set -euo pipefail
cd "$(dirname "$0")"
HOST="${MS_HOST:-127.0.0.1}"
PORT="${MS_PORT:-8899}"
echo "Switchgear — unified GPU model scheduler"
echo "  http://${HOST}:${PORT}  (HUD)"
echo "  http://${HOST}:${PORT}/api/status  (status)"
exec .venv/bin/python -m modelscheduler --host "${HOST}" --port "${PORT}"
