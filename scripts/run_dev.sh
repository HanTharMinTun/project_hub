#!/usr/bin/env bash
# =====================================================================
# Start the FastAPI dev server with auto-reload.
#
# Usage:
#   scripts/run_dev.sh                 # 0.0.0.0:8000
#   HOST=127.0.0.1 PORT=8010 scripts/run_dev.sh
# =====================================================================
set -euo pipefail
# shellcheck source=lib/common.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/common.sh"

cd "$PROJECT_ROOT"
VPY="$(venv_python)" || die "Virtual environment missing - run scripts/setup.sh first."
[ -f "${PROJECT_ROOT}/.env" ] || die ".env missing - run scripts/setup.sh first."

HOST="${HOST:-0.0.0.0}"
PORT="${PORT:-8000}"

header "Starting API on http://${HOST}:${PORT}"
info "Swagger UI: http://127.0.0.1:${PORT}/docs"
exec "$VPY" -m uvicorn app.main:app --host "$HOST" --port "$PORT" --reload
