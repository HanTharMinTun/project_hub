#!/usr/bin/env bash
# =====================================================================
# University Project Hub - shared shell helpers
#
# Sourced by every script in scripts/. Do not execute directly.
# =====================================================================

# Resolve the repository root (directory containing requirements.txt).
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPTS_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
PROJECT_ROOT="$(cd "${SCRIPTS_DIR}/.." && pwd)"
export SCRIPTS_DIR PROJECT_ROOT

# ---------------------------------------------------------------------
# Logging (colours only when stdout is a terminal)
# ---------------------------------------------------------------------
if [ -t 1 ]; then
    C_RESET=$'\033[0m'; C_RED=$'\033[0;31m'; C_GREEN=$'\033[0;32m'
    C_YELLOW=$'\033[0;33m'; C_BLUE=$'\033[0;34m'; C_BOLD=$'\033[1m'
else
    C_RESET=''; C_RED=''; C_GREEN=''; C_YELLOW=''; C_BLUE=''; C_BOLD=''
fi

info()  { printf '%s[info]%s  %s\n'  "$C_BLUE"   "$C_RESET" "$*"; }
ok()    { printf '%s[ ok ]%s  %s\n'  "$C_GREEN"  "$C_RESET" "$*"; }
warn()  { printf '%s[warn]%s  %s\n'  "$C_YELLOW" "$C_RESET" "$*" >&2; }
err()   { printf '%s[fail]%s  %s\n'  "$C_RED"    "$C_RESET" "$*" >&2; }
die()   { err "$*"; exit 1; }
header(){ printf '\n%s==> %s%s\n' "$C_BOLD" "$*" "$C_RESET"; }

# ---------------------------------------------------------------------
# Python interpreter detection
# The project requires Python >= 3.11 (see README / requirements.txt).
# ---------------------------------------------------------------------
MIN_PYTHON_MAJOR=3
MIN_PYTHON_MINOR=11

python_ok() {
    "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null
}

find_python() {
    # Honour an explicit override first.
    if [ -n "${PYTHON_BIN:-}" ]; then
        if command -v "$PYTHON_BIN" >/dev/null 2>&1 && python_ok "$PYTHON_BIN"; then
            echo "$PYTHON_BIN"; return 0
        fi
        die "PYTHON_BIN='${PYTHON_BIN}' is not Python ${MIN_PYTHON_MAJOR}.${MIN_PYTHON_MINOR}+"
    fi
    local cand
    for cand in python3.13 python3.12 python3.11 python3 python; do
        if command -v "$cand" >/dev/null 2>&1 && python_ok "$cand"; then
            echo "$cand"; return 0
        fi
    done
    return 1
}

# Path to the virtual environment's python (works on Linux/macOS + Git Bash).
venv_python() {
    if [ -x "${PROJECT_ROOT}/.venv/bin/python" ]; then
        echo "${PROJECT_ROOT}/.venv/bin/python"
    elif [ -x "${PROJECT_ROOT}/.venv/Scripts/python.exe" ]; then
        echo "${PROJECT_ROOT}/.venv/Scripts/python.exe"
    else
        return 1
    fi
}

# ---------------------------------------------------------------------
# .env loading
# Exports every KEY=VALUE from .env so scripts and psql can reuse it.
# Existing environment variables always win (allows CI overrides).
# ---------------------------------------------------------------------
load_env() {
    local env_file="${PROJECT_ROOT}/.env"
    [ -f "$env_file" ] || return 0
    local line key value
    while IFS= read -r line || [ -n "$line" ]; do
        # Skip blank lines and comments.
        case "$line" in ''|\#*) continue ;; esac
        key="${line%%=*}"
        value="${line#*=}"
        # Trim surrounding whitespace from the key.
        key="$(printf '%s' "$key" | tr -d '[:space:]')"
        [ -n "$key" ] || continue
        # Strip optional surrounding quotes from the value.
        value="${value%\"}"; value="${value#\"}"
        value="${value%\'}"; value="${value#\'}"
        # Only set if not already present in the environment.
        if [ -z "${!key+x}" ]; then
            export "$key=$value"
        fi
    done < "$env_file"
    # Sensible fallbacks used by the scripts themselves.
    export POSTGRES_HOST="${POSTGRES_HOST:-localhost}"
    export POSTGRES_PORT="${POSTGRES_PORT:-5432}"
    export POSTGRES_DB="${POSTGRES_DB:-project_hub}"
    export POSTGRES_USER="${POSTGRES_USER:-project_hub_user}"
}

# ---------------------------------------------------------------------
# PostgreSQL helpers
# Connects as a superuser. Uses PGHOST/PGPORT/PGUSER/PGPASSWORD when
# present, otherwise falls back to `sudo -u postgres` (Debian/Ubuntu)
# or the current OS user (macOS Homebrew).
# ---------------------------------------------------------------------
PSQL_SUPER=(psql)

detect_superuser_psql() {
    PSQL_SUPER=(psql)
    # Explicit override always wins.
    if [ "${PG_SUPERUSER:-}" = "-" ]; then
        PSQL_SUPER=(psql)
        return 0
    fi
    if [ -n "${PG_SUPERUSER:-}" ]; then
        PSQL_SUPER=(psql -U "$PG_SUPERUSER")
        return 0
    fi
    # Local socket, current OS user (works for Homebrew postgres on macOS).
    if psql -d postgres -Atqc 'SELECT 1' >/dev/null 2>&1; then
        return 0
    fi
    # Debian/Ubuntu peer auth for the postgres OS user.
    if command -v sudo >/dev/null 2>&1 && sudo -n -u postgres psql -d postgres -Atqc 'SELECT 1' >/dev/null 2>&1; then
        PSQL_SUPER=(sudo -n -u postgres psql)
        return 0
    fi
    return 1
}

# Run a single SQL statement as superuser and print the raw result.
pg_super_query() {
    "${PSQL_SUPER[@]}" -v ON_ERROR_STOP=1 -d postgres -Atqc "$1"
}

# Is a TCP endpoint accepting connections?
port_open() {
    local host="$1" port="$2"
    "$(venv_python || echo python3)" - "$host" "$port" <<'PY' 2>/dev/null
import socket, sys
host, port = sys.argv[1], int(sys.argv[2])
try:
    with socket.create_connection((host, port), timeout=3):
        pass
except OSError:
    sys.exit(1)
PY
}
