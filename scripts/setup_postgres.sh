#!/usr/bin/env bash
# =====================================================================
# Step 4 - make sure PostgreSQL is running, then create the role
#          and database referenced by .env (idempotent).
#
# Reads POSTGRES_DB / POSTGRES_USER / POSTGRES_PASSWORD from .env.
# Connect as a superuser with PG_SUPERUSER=<user> (e.g. PG_SUPERUSER=postgres)
# if the defaults (peer auth / sudo -u postgres / current OS user)
# do not work.
# =====================================================================
set -euo pipefail
# shellcheck source=lib/common.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/common.sh"

header "PostgreSQL: role + database"
cd "$PROJECT_ROOT"
load_env

DB_NAME="${POSTGRES_DB:-project_hub}"
DB_USER="${POSTGRES_USER:-project_hub_user}"
DB_PASS="${POSTGRES_PASSWORD:-}"
DB_HOST="${POSTGRES_HOST:-localhost}"
DB_PORT="${POSTGRES_PORT:-5432}"

[ -n "$DB_PASS" ] || die "POSTGRES_PASSWORD is empty in .env - set it and re-run."
case "$DB_PASS" in replace-with-real-password) die "POSTGRES_PASSWORD is still the placeholder - run setup_env.sh (or rotate_env_secrets.sh) first." ;; esac

# --- 1. Ensure the server is reachable ------------------------------
if ! port_open "$DB_HOST" "$DB_PORT"; then
    warn "Nothing listening on ${DB_HOST}:${DB_PORT}; trying to start PostgreSQL."
    if command -v systemctl >/dev/null 2>&1 && systemctl list-unit-files 2>/dev/null | grep -q '^postgresql\.service'; then
        sudo -n systemctl start postgresql 2>/dev/null || sudo systemctl start postgresql || true
    elif command -v service >/dev/null 2>&1; then
        sudo -n service postgresql start 2>/dev/null || sudo service postgresql start || true
    elif command -v brew >/dev/null 2>&1; then
        brew services start postgresql 2>/dev/null || true
    fi
    sleep 2
fi
port_open "$DB_HOST" "$DB_PORT" || die "PostgreSQL is not reachable on ${DB_HOST}:${DB_PORT}. Start it and re-run."

# --- 2. Verify superuser access -------------------------------------
detect_superuser_psql || die "Cannot connect to PostgreSQL as a superuser.
  * Try: PG_SUPERUSER=postgres $0
  * Or export PGHOST/PGPORT/PGUSER/PGPASSWORD for an admin connection.
  * On macOS the current user is usually superuser already."

# --- 3. Create / update the role ------------------------------------
if [ "$(pg_super_query "SELECT 1 FROM pg_roles WHERE rolname = '${DB_USER}'")" = "1" ]; then
    info "Role '${DB_USER}' exists - updating password."
    pg_super_query "ALTER ROLE \"${DB_USER}\" WITH LOGIN PASSWORD '${DB_PASS}'" >/dev/null
else
    info "Creating role '${DB_USER}'"
    pg_super_query "CREATE ROLE \"${DB_USER}\" WITH LOGIN PASSWORD '${DB_PASS}'" >/dev/null
fi
ok "Role '${DB_USER}' ready."

# --- 4. Create the database (owned by the role) ---------------------
if [ "$(pg_super_query "SELECT 1 FROM pg_database WHERE datname = '${DB_NAME}'")" = "1" ]; then
    info "Database '${DB_NAME}' already exists - leaving it untouched."
else
    info "Creating database '${DB_NAME}' owned by '${DB_USER}'"
    pg_super_query "CREATE DATABASE \"${DB_NAME}\" OWNER \"${DB_USER}\"" >/dev/null
    ok "Database '${DB_NAME}' created."
fi

pg_super_query "GRANT ALL PRIVILEGES ON DATABASE \"${DB_NAME}\" TO \"${DB_USER}\"" >/dev/null || true

# The test-suite creates a disposable schema (test_project_hub) inside this
# database, so the role needs CREATEDB-equivalent rights on its own database.
if [ "$(pg_super_query "SELECT rolcreatedb FROM pg_roles WHERE rolname = '${DB_USER}'")" = "f" ]; then
    pg_super_query "ALTER ROLE \"${DB_USER}\" CREATEDB" >/dev/null || true
fi

# --- 5. Confirm the application role can log in ---------------------
info "Verifying '${DB_USER}' can connect to '${DB_NAME}'"
if PGPASSWORD="$DB_PASS" psql -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d "$DB_NAME" -Atqc 'SELECT 1' >/dev/null 2>&1; then
    ok "Application role can connect."
else
    die "Role '${DB_USER}' cannot connect to '${DB_NAME}' over TCP (${DB_HOST}:${DB_PORT}).
  Check pg_hba.conf allows md5/scram password auth from your host."
fi
