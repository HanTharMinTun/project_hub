#!/usr/bin/env bash
# =====================================================================
# Step 6 - verify the setup without modifying production data
#           1. Python version + imports
#           2. Database connectivity + expected tables
#           3. Alembic revision state
#           4. (optional) full test-suite via RUN_TESTS=1
#
# Run with RUN_TESTS=1 to also run pytest. NOTE: the test-suite creates
# and drops a disposable schema `test_project_hub` (never touches the
# production tables), but it does run DDL, so it needs --allow-ddl.
# =====================================================================
set -euo pipefail
# shellcheck source=lib/common.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/common.sh"

header "Verifying installation"
cd "$PROJECT_ROOT"
load_env
VPY="$(venv_python)" || die "Virtual environment missing - run setup_venv.sh first."
fail=0

# --- 1. Python imports ----------------------------------------------
info "Checking Python imports"
if "$VPY" - <<'PY'
import app.main  # noqa: F401  (imports the whole FastAPI app graph)
PY
then
    ok "Application imports cleanly."
else
    err "Application failed to import."; fail=1
fi

# --- 2. Database connectivity + tables ------------------------------
info "Checking database connectivity"
if "$VPY" - <<'PY'
import asyncio
from app.core.config import settings
import asyncpg

# 9 application tables (from database.sql + migration 0002) + alembic_version.
EXPECTED = {
    "users", "refresh_tokens", "servers", "instance_specs",
    "instance_requests", "request_events", "provisioning_jobs",
    "instances", "audit_logs", "alembic_version",
}

async def main() -> None:
    conn = await asyncpg.connect(
        host=settings.POSTGRES_HOST, port=settings.POSTGRES_PORT,
        user=settings.POSTGRES_USER, password=settings.POSTGRES_PASSWORD,
        database=settings.POSTGRES_DB, timeout=5,
    )
    try:
        rows = await conn.fetch(
            "SELECT tablename FROM pg_tables WHERE schemaname='public'"
        )
    finally:
        await conn.close()
    present = {r["tablename"] for r in rows}
    missing = EXPECTED - present
    if missing:
        raise SystemExit(f"missing tables: {sorted(missing)}")
    print(f"  connected; {len(present)} public tables present")

asyncio.run(main())
PY
then
    ok "Database reachable and schema complete."
else
    err "Database check failed."; fail=1
fi

# --- 3. Alembic state ------------------------------------------------
info "Checking Alembic revision"
if "$VPY" -m alembic current 2>/dev/null | grep -q '('; then
    ok "Alembic reports a current revision."
elif "$VPY" -m alembic heads 2>/dev/null | grep -q .; then
    warn "Alembic has no applied revision yet (run: alembic upgrade head)"
else
    warn "Alembic revision could not be determined."
fi

# --- 4. Optional test-suite -----------------------------------------
if [ "${RUN_TESTS:-0}" = "1" ]; then
    header "Running test-suite (RUN_TESTS=1)"
    if "$VPY" -m pytest -q; then
        ok "Test-suite passed."
    else
        err "Test-suite failed."; fail=1
    fi
else
    info "Skipping pytest (set RUN_TESTS=1 to run the suite; it creates a disposable schema)."
fi

# --- Summary ---------------------------------------------------------
echo
if [ "$fail" -eq 0 ]; then
    ok "Verification complete - the project is ready."
    info "Start the API with:  scripts/run_dev.sh"
else
    die "Verification found problems - see messages above."
fi
