#!/usr/bin/env bash
# =====================================================================
# Step 1 - verify required tooling is installed
#   python >= 3.11, psql client, openssl (for the JWT secret)
# =====================================================================
set -euo pipefail
# shellcheck source=lib/common.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/common.sh"

header "Checking prerequisites"
missing=0

# --- Python ----------------------------------------------------------
if PY="$(find_python)"; then
    ok "Python found: $("$PY" --version 2>&1) -> ${PY}"
    export PYTHON_BIN="$PY"
else
    err "Python ${MIN_PYTHON_MAJOR}.${MIN_PYTHON_MINOR}+ not found."
    err "  Ubuntu/Debian: sudo apt-get install -y python3 python3-venv"
    err "  macOS:         brew install python@3.12"
    err "  Windows:       https://www.python.org/downloads/ (enable 'Add to PATH')"
    missing=1
fi

# --- venv module -----------------------------------------------------
if [ -n "${PY:-}" ] && ! "$PY" -c 'import venv' >/dev/null 2>&1; then
    err "Python venv module is missing. Ubuntu/Debian: sudo apt-get install -y python3-venv"
    missing=1
fi

# --- PostgreSQL client ----------------------------------------------
if command -v psql >/dev/null 2>&1; then
    ok "psql found: $(psql --version)"
else
    err "PostgreSQL client (psql) not found."
    err "  Ubuntu/Debian: sudo apt-get install -y postgresql postgresql-contrib"
    err "  macOS:         brew install postgresql@16"
    err "  Windows:       install PostgreSQL from https://www.postgresql.org/download/"
    missing=1
fi

# --- openssl (optional; used to generate JWT_SECRET_KEY) -------------
if command -v openssl >/dev/null 2>&1; then
    ok "openssl found"
else
    warn "openssl not found - a fallback (python secrets) will generate the JWT secret"
fi

[ "$missing" -eq 0 ] || die "Install the missing prerequisites above and re-run."
ok "All prerequisites satisfied."
