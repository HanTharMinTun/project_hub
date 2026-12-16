# Automatic setup scripts

One-shot scripts that take a fresh `git clone` of this repository to a running
API with an initialised PostgreSQL database. Everything is **idempotent** —
re-running is always safe and never overwrites your `.venv`, `.env`, database,
roles or tables.

> The scripts target Linux, macOS and **Git Bash on Windows**. On native Windows
> without Git Bash, follow the manual steps in the top-level `README.md`.

## Quick start

```bash
git clone <repository-url> cu_project_hub
cd cu_project_hub
chmod +x scripts/*.sh      # if the executable bit was lost
./scripts/setup.sh         # prerequisites → venv → .env → Postgres → schema → verify
./scripts/run_dev.sh       # start the API on http://0.0.0.0:8000
```

`setup.sh` performs, in order:

| Step | Script | What it does |
|---|---|---|
| 1 | `check_prereqs.sh` | Verifies Python ≥ 3.11, `psql`, and `openssl`. |
| 2 | `setup_venv.sh` | Creates `.venv` and `pip install -r requirements.txt`. |
| 3 | `setup_env.sh` | Copies `.env.example` → `.env`, generates a random `JWT_SECRET_KEY` and a random `POSTGRES_PASSWORD` (only when the template placeholders are present). |
| 4 | `setup_postgres.sh` | Starts PostgreSQL if needed, creates the role + database from `.env` (updates the role password if it already exists) and grants rights the test-suite needs. |
| 5 | `setup_db.sh` | Loads `database.sql` (only when the schema is empty) and runs `alembic upgrade head`. |
| 6 | `verify.sh` | Imports the app, checks DB connectivity + the 9 tables + `alembic_version`, and reports the Alembic revision. |

## Options

```bash
./scripts/setup.sh --list              # show the available steps
./scripts/setup.sh --step venv         # run a single step
./scripts/setup.sh --skip-db           # skip steps 4 and 5
./scripts/setup.sh --tests             # run pytest at the end (verify step)
./scripts/setup.sh --help
./scripts/verify.sh                    # verify only
RUN_TESTS=1 ./scripts/verify.sh        # verify + full test-suite
```

## Configuration (environment overrides)

All normal `POSTGRES_*` variables are read from `.env`. These additional
variables tune how the scripts connect:

| Variable | Purpose |
|---|---|
| `PG_SUPERUSER` | Superuser to connect as for role/database creation (e.g. `PG_SUPERUSER=postgres`). Set to `-` to disable the automatic `sudo -u postgres` fallback. |
| `PGHOST` / `PGPORT` / `PGUSER` / `PGPASSWORD` | Standard libpq variables used for the superuser connection (handy in CI). |
| `PYTHON_BIN` | Force an exact interpreter (must be ≥ 3.11). |
| `RUN_TESTS` | `1` runs pytest during `verify.sh`. |
| `RESET_ADMIN_PASSWORD` | `1` also rotates `FIRST_ADMIN_PASSWORD` in `rotate_env_secrets.sh`. |

### PostgreSQL superuser access

Step 4 needs a superuser once. The script tries, in order:

1. `PG_SUPERUSER=<user>` (explicit).
2. Local socket as the current OS user (typical for Homebrew on macOS).
3. `sudo -u postgres psql` (typical for Debian/Ubuntu).

If none work, export the libpq credentials for an admin account, e.g.:

```bash
PGHOST=localhost PGUSER=postgres PGPASSWORD=secret ./scripts/setup.sh --step postgres
```

## Other helpers

| Script | Purpose |
|---|---|
| `run_dev.sh` | Starts `uvicorn app.main:app --reload` (`HOST`/`PORT` overridable). |
| `rotate_env_secrets.sh` | Regenerates `JWT_SECRET_KEY` and `POSTGRES_PASSWORD` in an existing `.env` (and re-points the DB role password on the next `setup.sh --step postgres`). |

## Notes & troubleshooting

- **`role "postgres" does not exist` / peer auth errors** — pass `PG_SUPERUSER`
  or the `PG*` variables described above.
- **`POSTGRES_PASSWORD is still the placeholder`** — run `./scripts/setup_env.sh`
  (it generates a password) or edit `.env` manually.
- **PostgreSQL not reachable** — start it (`sudo systemctl start postgresql`,
  `brew services start postgresql@16`, …); the script also tries `systemctl`,
  `service` and `brew services` automatically.
- **`pg_hba.conf` rejects password auth** — the role is created but cannot log
  in over TCP; allow `md5`/`scram-sha-256` for local connections.
- **Tests** create and drop a disposable `test_project_hub` schema — the
  production tables are never touched, and the role is granted `CREATEDB` so the
  schema can be created.
- **Windows** — run from **Git Bash**; `.venv/Scripts/` is detected automatically.
