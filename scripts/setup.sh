#!/usr/bin/env bash
# =====================================================================
# University Project Hub - one-shot automatic setup
#
# Usage:
#   ./scripts/setup.sh               # run every step (idempotent)
#   ./scripts/setup.sh --tests       # also run the pytest suite at the end
#   ./scripts/setup.sh --skip-db     # skip PostgreSQL/schema steps
#   ./scripts/setup.sh --step venv   # run a single step
#   ./scripts/setup.sh --list        # list the available steps
#
# Environment overrides:
#   POSTGRES_*        connection settings (also read from .env)
#   PG_SUPERUSER      PostgreSQL superuser to connect as (e.g. postgres)
#   PYTHON_BIN        exact python interpreter to use (>= 3.11)
#   RUN_TESTS=1       run pytest during verification
#
# Safe to re-run: existing .venv, .env, roles, databases and tables are
# detected and preserved.
# =====================================================================
set -euo pipefail
# shellcheck source=lib/common.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/common.sh"

STEPS=("prereqs" "venv" "env" "postgres" "db" "verify")
SKIP_DB=0
RUN_TESTS_FLAG=0
SINGLE_STEP=""

STEP_DESC_prereqs="Check python>=3.11, psql, openssl"
STEP_DESC_venv="Create .venv and pip install requirements.txt"
STEP_DESC_env="Create .env from .env.example + generate JWT secret"
STEP_DESC_postgres="Start PostgreSQL if needed; create role + database"
STEP_DESC_db="Load database.sql (if empty) and run alembic upgrade head"
STEP_DESC_verify="Import app, check DB/tables/Alembic (optional pytest)"

usage() {
    # Print the leading comment block (everything up to the first code line).
    awk 'NR>1 && /^#/ { sub(/^# ?/, ""); print; next } NR>1 { exit }' "${BASH_SOURCE[0]}"
}

list_steps() {
    local s desc_var
    for s in "${STEPS[@]}"; do
        desc_var="STEP_DESC_${s}"
        printf '  %-9s %s\n' "$s" "${!desc_var}"
    done
}

run_step() {
    local step="$1"
    local script
    case "$step" in
        prereqs)  script="${SCRIPTS_DIR}/check_prereqs.sh" ;;
        venv)     script="${SCRIPTS_DIR}/setup_venv.sh" ;;
        env)      script="${SCRIPTS_DIR}/setup_env.sh" ;;
        postgres) script="${SCRIPTS_DIR}/setup_postgres.sh" ;;
        db)       script="${SCRIPTS_DIR}/setup_db.sh" ;;
        verify)   script="${SCRIPTS_DIR}/verify.sh" ;;
        *) die "Unknown step: ${step}" ;;
    esac
    bash "$script"
}

# --- argument parsing ------------------------------------------------
while [ "$#" -gt 0 ]; do
    case "$1" in
        --tests)      RUN_TESTS_FLAG=1 ;;
        --skip-db)    SKIP_DB=1 ;;
        --step)       shift; SINGLE_STEP="${1:-}"; [ -n "$SINGLE_STEP" ] || die "--step needs a value" ;;
        --step=*)     SINGLE_STEP="${1#*=}" ;;
        --list)       list_steps; exit 0 ;;
        -h|--help)    usage; exit 0 ;;
        *)            die "Unknown option: $1 (try --help)" ;;
    esac
    shift
done

# --- single-step mode ------------------------------------------------
if [ -n "$SINGLE_STEP" ]; then
    run_step "$SINGLE_STEP"
    exit 0
fi

# --- full run --------------------------------------------------------
header "University Project Hub - automatic setup"
info "Project root: ${PROJECT_ROOT}"

for step in "${STEPS[@]}"; do
    if [ "$SKIP_DB" -eq 1 ] && { [ "$step" = "postgres" ] || [ "$step" = "db" ]; }; then
        warn "Skipping step '${step}' (--skip-db)"
        continue
    fi
    run_step "$step"
done

echo
ok "Setup finished."
info "Next:"
info "  scripts/run_dev.sh                 # start the API on :8000"
info "  RUN_TESTS=1 scripts/setup.sh       # re-run setup and execute the test-suite"
