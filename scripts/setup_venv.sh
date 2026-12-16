#!/usr/bin/env bash
# =====================================================================
# Step 2 - create / refresh the virtual environment and install deps
# =====================================================================
set -euo pipefail
# shellcheck source=lib/common.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/common.sh"

header "Virtual environment"
cd "$PROJECT_ROOT"

PY="$(find_python)" || die "Python ${MIN_PYTHON_MAJOR}.${MIN_PYTHON_MINOR}+ is required (run check_prereqs.sh)."

if [ -d "${PROJECT_ROOT}/.venv" ] && venv_python >/dev/null 2>&1; then
    ok "Reusing existing virtual environment: ${PROJECT_ROOT}/.venv"
else
    info "Creating virtual environment at ${PROJECT_ROOT}/.venv"
    "$PY" -m venv "${PROJECT_ROOT}/.venv"
    ok "Virtual environment created."
fi

VPY="$(venv_python)" || die "Could not locate the virtual environment Python."
info "Upgrading pip/setuptools/wheel"
"$VPY" -m pip install --upgrade --quiet pip setuptools wheel

info "Installing runtime + test dependencies from requirements.txt"
"$VPY" -m pip install --quiet -r "${PROJECT_ROOT}/requirements.txt"
ok "Dependencies installed ($("$VPY" --version 2>&1))."
