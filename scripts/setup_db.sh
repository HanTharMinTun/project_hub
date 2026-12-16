#!/usr/bin/env bash
# =====================================================================
# Step 5 - load database.sql (the 9 base tables) and apply Alembic
#          migrations. Both are idempotent:
#            * database.sql only runs when the schema is empty
#            * alembic upgrade head is safe to repeat
# =====================================================================
set -euo pipefail
# shellcheck source=lib/common.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/common.sh"

header "Database schema + migrations"
cd "$PROJECT_ROOT"
load_env

DB_NAME="${POSTGRES_DB:-project_hub}"
DB_USER="${POSTGRES_USER:-project_hub_user}"
DB_PASS="${POSTGRES_PASSWORD:-}"
DB_HOST="${POSTGRES_HOST:-localhost}"
DB_PORT="${POSTGRES_PORT:-5432}"
SQL_FILE="${PROJECT_ROOT}/database.sql"
[ -f "$SQL_FILE" ] || die "database.sql not found."
[ -n "$DB_PASS" ] || die "POSTGRES_PASSWORD is empty in .env."
VPY="$(venv_python)" || die "Virtual environment missing - run setup_venv.sh first."

user_psql() {
    PGPASSWORD="$DB_PASS" psql -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d "$DB_NAME" "$@"
}

# --- 1. Is the schema already populated? ----------------------------
exists="$(user_psql -Atqc "SELECT to_regclass('public.users') IS NOT NULL" 2>/dev/null || echo "")"
if [ "$exists" = "f" ] || [ -z "$exists" ]; then
    info "Applying base schema from database.sql"
    user_psql -v ON_ERROR_STOP=1 -q -f "$SQL_FILE" >/dev/null
    ok "Base tables created (users, servers, instance_specifications, ...)."
else
    ok "Base tables already present - skipping database.sql"
fi

# --- 2. Apply Alembic migrations to head ----------------------------
info "Running: alembic upgrade head"
"$VPY" -m alembic upgrade head
ok "Alembic is at head."
"$VPY" -m alembic current || true

# --- 3. Report the total table count --------------------------------
tables="$(user_psql -Atqc "SELECT count(*) FROM information_schema.tables WHERE table_schema='public' AND table_type='BASE TABLE'")"
info "public tables now: ${tables}"
