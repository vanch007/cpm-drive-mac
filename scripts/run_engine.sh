#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${SKYDIVE_PYTHON:-$ROOT/.venv/bin/python}"
if [[ ! -x "$PY" ]]; then
  PY="$(command -v python3)"
fi

export PYTHONPATH="$ROOT:${PYTHONPATH:-}"
export SKYDIVE_HOST="${SKYDIVE_HOST:-127.0.0.1}"
export SKYDIVE_PORT="${SKYDIVE_PORT:-8798}"

echo "[MLXLocalSkydive v4.1] Starting MiniCPM-o 5.5 full-duplex bridge on http://$SKYDIVE_HOST:$SKYDIVE_PORT ..."
exec "$PY" -m skydive.orchestrator
