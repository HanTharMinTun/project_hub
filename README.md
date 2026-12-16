# University Project Hub — REST API

Backend for requesting, approving and **provisioning Docker containers and Proxmox
virtual machines** for university academic projects. Two roles: `ADMIN` and
`STUDENT`.

Students submit requests against a catalogue of specifications; an administrator
approves them; a **durable background worker** then creates (or later deletes) the
container/VM through the real Docker Engine or Proxmox VE API and tracks the job
with full status, error and provider-id information. Every state change is
audited.

---

## Table of contents

1. [Project overview](#project-overview)
2. [Architecture](#architecture)
3. [Technology stack](#technology-stack)
4. [Installation](#installation)
5. [Virtual environment setup](#virtual-environment-setup)
6. [PostgreSQL configuration](#postgresql-configuration)
7. [Environment variables](#environment-variables)
8. [Database migrations](#database-migrations)
9. [Starting FastAPI](#starting-fastapi)
10. [API endpoints](#api-endpoints)
11. [Authentication](#authentication)
12. [Docker provider configuration](#docker-provider-configuration)
13. [Proxmox provider configuration](#proxmox-provider-configuration)
14. [Background provisioning jobs](#background-provisioning-jobs)
15. [Testing](#testing)
16. [Deployment](#deployment)
17. [Security notes](#security-notes)
18. [Known limitations](#known-limitations)

---

## Project overview

| Area | What works |
|---|---|
| Users | Admin-only creation of `STUDENT` accounts, profile updates, activate/deactivate, self-deactivation protection |
| Auth | JWT access + rotating refresh tokens, reuse detection, Argon2id hashing with transparent bcrypt upgrade |
| Catalogue | Instance specifications (CONTAINER/VM) with admin CRUD; students only see active specs |
| Requests | Student submit / list own / history / cancel; admin review (approve/reject with mandatory reason) |
| Provisioning | Background jobs (CREATE/DELETE) executed by workers against Docker & Proxmox; retry, cancellation, provider-id tracking, duplicate protection |
| Operations | Health/readiness, database health, audit log for every mutation |

## Architecture

```
                 ┌──────────────────────── FastAPI (app/) ────────────────────────┐
 HTTP client ──▶ │ api/v1/routes ──▶ api/dependencies ──▶ services ──▶ repositories │
                 │        (Pydantic schemas)                  (business)   (SQL)     │
                 └───────────────────────────────┬───────────────────────────────┘
                                                 │ SQLAlchemy 2.0 async (asyncpg)
                                                 ▼
                                          PostgreSQL project_hub
                                                 ▲
                 ┌───────────────────────────────┴───────────────────────────────┐
                 │ services/job_queue   durable in-process worker pool            │
                 │ services/job_runner  claims jobs (UPDATE … WHERE QUEUED)       │
                 └───────────────────────────────┬───────────────────────────────┘
                                                 │ infrastructure/base (ProviderClient)
                                   ┌─────────────┴─────────────┐
                                   ▼                           ▼
                        Docker Engine API                Proxmox VE API
                        (/v1.44 over TLS/HTTP)           (/api2/json, API token)
```

* **Layering** – `routes → services → repositories`. Repositories are the only
  layer that touches SQLAlchemy. Services own transactions and business rules.
* **The `provisioning_jobs` table is the queue.** Approval writes a `QUEUED` job
  in the same transaction as the status change; workers claim it atomically, so
  jobs survive restarts and run exactly once even with several processes.
* **No blocking work in HTTP handlers** – all Docker/Proxmox calls happen in the
  background workers, which run in the application's event loop but outside the
  request path.

## Technology stack

- Python 3.11+ (verified with 3.14), FastAPI 0.121, Starlette, Uvicorn
- SQLAlchemy 2.0 (async) + asyncpg, Alembic (async)
- Pydantic v2 / pydantic-settings
- PyJWT (HS256), Argon2id (`argon2-cffi`), optional legacy bcrypt verify
- httpx (Docker & Proxmox clients, tests)
- pytest / pytest-asyncio (+ httpx mock transports)



## Installation

```bash
git clone <repository-url> cu_project_hub
cd cu_project_hub
python3 --version      # 3.11+ required
```

### Automatic setup (recommended)

Everything below (virtualenv, `.env`, PostgreSQL role/database, `database.sql`,
Alembic) is automated by a single idempotent script:

```bash
chmod +x scripts/*.sh
./scripts/setup.sh          # full setup, safe to re-run
./scripts/run_dev.sh        # start the API on http://127.0.0.1:8000
```

Use `./scripts/setup.sh --tests` to also run the test-suite, `--step <name>` for a
single step, or see [`scripts/README.md`](scripts/README.md) for options, superuser
configuration and troubleshooting. The manual steps are documented below for
reference.

## Virtual environment setup

```bash
python3 -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
python -m pip install --upgrade pip
pip install -r requirements.txt
```

## PostgreSQL configuration

The application expects an **existing** database `project_hub` owned by the user
`project_hub_user` with the 8 tables from `database.sql` (+ `refresh_tokens`
added by migration `0002`). The application never creates, drops or truncates
tables.

```sql
-- run once as a superuser
CREATE ROLE project_hub_user WITH LOGIN PASSWORD '...';
CREATE DATABASE project_hub OWNER project_hub_user;
\c project_hub
-- then apply database.sql (8 tables) and: alembic upgrade head
```

Connection settings live in `.env` (`POSTGRES_*`). The async DSN is built as
`postgresql+asyncpg://USER:PASSWORD@HOST:PORT/DB`.

> **Tests** do not need a separate database: a session-scoped fixture creates a
> disposable schema `test_project_hub` in the same database, builds the tables
> there and **drops it afterwards**. Production tables are never touched.

## Environment variables

Copy `.env.example` to `.env` and set real values. Full reference:

| Group | Variable | Default | Purpose |
|---|---|---|---|
| App | `PROJECT_NAME`, `VERSION`, `ENVIRONMENT`, `DEBUG`, `API_V1_PREFIX` | — | metadata / health output |
| DB | `POSTGRES_HOST/PORT/DB/USER/PASSWORD` | — | connection |
| DB pool | `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_POOL_TIMEOUT`, `DB_POOL_RECYCLE`, `DB_CONNECT_TIMEOUT`, `DB_ECHO` | 10/5/30/1800/10/false | pool tuning |
| DB | `DB_SCHEMA` | empty | optional `search_path` (tests only) |
| JWT | `JWT_SECRET_KEY` | insecure default | **must be overridden** (32+ random bytes) |
| JWT | `JWT_ALGORITHM`, `JWT_ISSUER`, `JWT_AUDIENCE`, `JWT_ACCESS_TOKEN_EXPIRE_MINUTES`, `JWT_REFRESH_TOKEN_EXPIRE_DAYS` | HS256 / … / 30 / 7 | token policy |
| Hashing | `ARGON2_TIME_COST`, `ARGON2_MEMORY_COST`, `ARGON2_PARALLELISM`, `ARGON2_HASH_LEN`, `ARGON2_SALT_LEN`, `ALLOW_LEGACY_BCRYPT` | 3/65536/4/32/16/true | Argon2id params |
| Bootstrap | `FIRST_ADMIN_EMAIL`, `FIRST_ADMIN_PASSWORD` | empty | create the first admin on startup (idempotent) |
| CORS | `BACKEND_CORS_ORIGINS` | empty | comma-separated origins |
| Jobs | `JOB_WORKERS_ENABLED`, `JOB_WORKER_COUNT`, `JOB_POLL_INTERVAL_SECONDS`, `JOB_STALE_AFTER_SECONDS`, `JOB_PROVIDER_TIMEOUT_SECONDS` | true/2/2s/900s/120s | worker pool |
| Jobs | `DEFAULT_CONTAINER_IMAGE`, `DEFAULT_VM_IMAGE` | `ubuntu:22.04` / ISO id | image used when a spec has none |
| Docker | `DOCKER_TLS_VERIFY`, `DOCKER_CA_CERT`, `DOCKER_CLIENT_CERT`, `DOCKER_CLIENT_KEY`, `DOCKER_API_TIMEOUT_SECONDS`, `DOCKER_DEFAULT_NETWORK` | true/""/…/60/"" | Engine client |
| Proxmox | `PROXMOX_USER`, `PROXMOX_TOKEN_NAME`, `PROXMOX_TOKEN_VALUE`, `PROXMOX_VERIFY_TLS`, `PROXMOX_API_TIMEOUT_SECONDS`, `PROXMOX_DEFAULT_NODE`, `PROXMOX_DEFAULT_STORAGE`, `PROXMOX_TASK_TIMEOUT_SECONDS`, `PROXMOX_TASK_POLL_SECONDS` | — / false / 60 / — / local-lvm / 120 / 1 | VE client |

`.env` is git-ignored; `.env.example` contains placeholders only (no secrets).

## Database migrations

Alembic runs on the same async asyncpg driver (configured in `migrations/env.py`;
the URL comes from `.env`, never from `alembic.ini`).

```bash
alembic current            # show the applied revision
alembic upgrade head       # apply (0001 baseline is empty; 0002 adds refresh_tokens)
alembic stamp head         # mark an existing schema as up to date (no DDL)
alembic check              # verify models match the live schema
alembic downgrade -1       # only ever drops refresh_tokens
```

`0001_baseline` is intentionally empty (the 8 tables pre-exist) and its
`downgrade()` is a no-op, so a migration can never destroy existing data.

## Starting FastAPI

```bash
source .venv/bin/activate
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

- Swagger UI: <http://127.0.0.1:8000/docs>
- ReDoc: <http://127.0.0.1:8000/redoc>
- OpenAPI: <http://127.0.0.1:8000/openapi.json>

On startup the app configures logging, optionally creates the first admin and
**starts the provisioning worker pool** (re-queueing jobs interrupted by a crash).
On shutdown it stops the workers (an in-flight job is returned to `QUEUED`) and
disposes the connection pool.

## API endpoints

All under `/api/v1`. Every error uses the same body:
`{"code": "...", "message": "...", "details": {...}}`.

### Health & meta

| Method | Path | Auth | Description |
|---|---|---|---|
| GET | `/` | — | name/version/docs links |
| GET | `/health` | — | liveness/readiness (`?include_dependencies=false` = pure liveness) |
| GET | `/health/database` | — | live DB round-trip + table presence (503 when down) |

### Authentication

| Method | Path | Auth | Description |
|---|---|---|---|
| POST | `/auth/login` | — | `{email, password}` → access + refresh token |
| POST | `/auth/refresh` | — | rotate refresh token |
| POST | `/auth/logout` | — | revoke a refresh token (idempotent) |
| GET | `/auth/me` | any | current user |
| GET | `/auth/admin-check` / `/auth/student-check` | role | role wiring probes |

### Users (ADMIN)

| Method | Path | Description |
|---|---|---|
| POST | `/users` | create a STUDENT |
| GET | `/users` | list/search/paginate (`page`, `limit`, `search`, `is_active`, `include_admins`) |
| GET | `/users/{id}` | view |
| PUT | `/users/{id}` | update username/email/full_name |
| PATCH | `/users/{id}/status` | activate/deactivate (no self-deactivation) |

### Servers (ADMIN)

| Method | Path | Description |
|---|---|---|
| POST | `/servers` | register a DOCKER/PROXMOX host |
| GET | `/servers` | list (`provider_type`, `status`, `search`, pagination) |
| GET/PUT/DELETE | `/servers/{id}` | view / update / delete (409 while referenced) |
| GET | `/servers/{id}/health` | TCP probe + provider wiring check |

### Instance specifications

| Method | Path | Auth | Description |
|---|---|---|---|
| POST | `/specs` | ADMIN | create |
| GET | `/specs` | any | list (students: active only) |
| GET | `/specs/{id}` | any | view (students: active only → else 404) |
| PUT / DELETE | `/specs/{id}` | ADMIN | update / delete (409 while referenced) |
| PATCH | `/specs/{id}/status` | ADMIN | activate/deactivate |

### Requests (STUDENT)

| Method | Path | Description |
|---|---|---|
| POST | `/requests` | submit for an active spec |
| GET | `/requests` | own requests (`status`, `spec_id`, `search`, pagination) |
| GET | `/requests/{id}` | own request |
| GET | `/requests/{id}/history` | status history |
| PATCH | `/requests/{id}/cancel` | withdraw while PENDING/APPROVED (cancels its queued job) |

### Requests (ADMIN)

| Method | Path | Description |
|---|---|---|
| GET | `/admin/requests` | all requests (`user_id` filter too) |
| GET | `/admin/requests/{id}` | view any |
| GET | `/admin/requests/{id}/history` | history |
| POST | `/admin/requests/{id}/approve` | approve + enqueue job (optional `server_id`) |
| POST | `/admin/requests/{id}/reject` | reject (`reason` required) |

### Provisioning jobs (ADMIN)

| Method | Path | Description |
|---|---|---|
| GET | `/jobs` | list (`status`, `operation`, `request_id`, `server_id`, pagination) |
| GET | `/jobs/{id}` | job + full execution history |
| POST | `/jobs/{id}/retry` | re-queue a `FAILED` job (idempotent, never duplicates a VM/container) |

## Authentication

1. **Login** – `POST /auth/login` with the account email + password. Passwords are
   stored as **Argon2id** hashes (legacy bcrypt hashes are verified and upgraded
   on the next login).
2. **Use** – send `Authorization: Bearer <access_token>` on every call.
   Access tokens live 30 minutes, refresh tokens 7 days.
3. **Refresh** – `POST /auth/refresh` with the refresh token; the presented token
   is revoked and replaced. Replaying an already-rotated token revokes the whole
   family (reuse detection).
4. **Logout** – `POST /auth/logout` revokes the refresh token.

There is **no registration endpoint**; an `ADMIN` creates accounts and sets
`FIRST_ADMIN_EMAIL/PASSWORD` once for the very first administrator.

```bash
curl -s -X POST localhost:8000/api/v1/auth/login \
  -H 'content-type: application/json' \
  -d '{"email":"admin@uni.edu","password":"..."}'
```

## Docker provider configuration

The Docker client talks to the Engine HTTP API (`/v1.44`).

1. Register the host (ADMIN): `POST /api/v1/servers`
   `{"name":"docker-01","provider_type":"DOCKER","host":"10.0.0.10","port":2376}`.
2. Expose the Engine:
   - **TLS (recommended, port 2376)** – `dockerd --tlsverify --tlscacert=ca.pem …`
     and set `DOCKER_CA_CERT`, `DOCKER_CLIENT_CERT`, `DOCKER_CLIENT_KEY`
     (`DOCKER_TLS_VERIFY=true`).
   - **Plain HTTP (port 2375)** – register the server with port `2375` (TLS is then
     disabled automatically); only use on a trusted network.
3. Each container is labelled `project-hub.managed=true` and named
   `<request-name>-<request-id-prefix>`. That name is the **idempotency key**: a
   retried job finds and adopts the existing container instead of creating a
   second one. Memory and CPU are enforced via `HostConfig`; Docker has no
   per-container disk quota without a quota-enabled storage driver, so `storage_gb`
   is recorded as a label.
4. `GET /servers/{id}/health` reports TCP reachability and `/_ping` wiring.

## Proxmox provider configuration

The Proxmox client talks to the VE API (`https://HOST:8006/api2/json`) with an
**API token**.

1. On the Proxmox host create a role/user and token:

   ```bash
   pveum role add Provisioner -privs "VM.Allocate VM.Clone VM.Config.* VM.PowerMgmt Datastore.AllocateSpace"
   pveum user add projecthub@pve
   pveum aclmod / -user projecthub@pve -role Provisioner
   pveum user token add projecthub@pve provisioner --privsep 0
   ```

2. Set `PROXMOX_USER=projecthub@pve`, `PROXMOX_TOKEN_NAME=provisioner`,
   `PROXMOX_TOKEN_VALUE=<secret>`, `PROXMOX_DEFAULT_NODE=<node>`,
   `PROXMOX_DEFAULT_STORAGE=<storage>` (`PROXMOX_VERIFY_TLS=false` for the
   self-signed certificate).
3. Register the server: `{"provider_type":"PROXMOX","host":"10.0.0.20","port":8006}`.
4. `DEFAULT_VM_IMAGE` must be an ISO volume id (e.g. `local:iso/ubuntu.iso`); it
   is attached as a CD-ROM. VMs are created with `GET /cluster/nextid`,
   `POST /nodes/{node}/qemu`, then started; every task is awaited via
   `/nodes/{node}/tasks/{upid}/status`. Deletion stops (force) then deletes the VM
   and is safe to repeat.

## Background provisioning jobs

```
approval ──(same transaction)──▶ provisioning_jobs: QUEUED + audit "job.queued"
worker   ──UPDATE … WHERE status='QUEUED'──▶ RUNNING (+ audit "job.started")
         ──provider call (timeout)──▶ provider_job_id recorded
         ──▶ SUCCESS/FAILED (+ audit) ──▶ request PROVISIONING → COMPLETED / FAILED
admin    ──POST /jobs/{id}/retry──▶ FAILED → QUEUED (same row, provider id kept)
```

* **Exactly once** – claiming is a conditional `UPDATE`; a second worker gets
  nothing.
* **Idempotent retries** – the existing `instances` row, the recorded
  `provider_job_id` and the deterministic provider name are checked before
  anything is created; if the provider cannot be asked the job fails rather than
  risk a duplicate.
* **Crash safety** – on startup, `RUNNING` jobs older than
  `JOB_STALE_AFTER_SECONDS` are re-queued; graceful shutdown re-queues in-flight
  work.
* **History** – every step is an `audit_logs` row (`entity_type =
  provisioning_job`) and is returned by `GET /jobs/{id}`.

## Testing

```bash
pytest -q            # full suite
pytest -q tests/test_jobs.py
```

* **Isolation** – a session fixture creates the schema `test_project_hub`, builds
  all tables from the metadata and points the app at it (`search_path` via
  asyncpg `connect_args`); it is dropped at the end. **Production tables are never
  modified**, no `DROP DATABASE`/`TRUNCATE` is used.
* Each suite provisions its own `*test*` users/specs/servers and purges them.
* **Infrastructure is mocked** – provisioning jobs run against an in-memory
  `MockProvider`; the Docker/Proxmox clients themselves are tested with
  `httpx.MockTransport`. No real daemon is required.
* **Live smoke test** (optional, no Docker needed):

  ```bash
  python -m tests.docker_mock_engine --port 2375 &
  DOCKER_TLS_VERIFY=false python -m tests.serve_test_schema --port 8010
  # then drive /docs or the /api/v1 endpoints; Ctrl-C and drop the schema
  ```

## Deployment

1. **Process model** – run with `gunicorn -k uvicorn.workers.UvicornWorker`
   (multiple workers) behind nginx/Caddy for TLS termination. The worker pool runs
   inside each application process and is safe with several processes because
   jobs are claimed atomically in PostgreSQL.
2. **Configuration** – inject secrets via the environment (or a secret manager),
   never `.env` in the image. Set a strong `JWT_SECRET_KEY`
   (`openssl rand -hex 32`), leave `FIRST_ADMIN_*` empty once the admin exists.
3. **Database** – point `POSTGRES_*` at the managed instance; run
   `alembic upgrade head` during release (no destructive migrations exist).
4. **Health checks** – liveness `GET /api/v1/health?include_dependencies=false`,
   readiness `GET /api/v1/health` (503 only from `/health/database`).
5. **Tuning** – `JOB_WORKER_COUNT` per process controls provider concurrency;
   `JOB_STALE_AFTER_SECONDS` must exceed the longest provisioning time.
6. **Logging** – structured to stdout; ship with the platform's log collector.

## Security notes

- Argon2id password hashing; uniform 401 for unknown email and wrong password
  (with a dummy hash to avoid timing leaks).
- JWTs pin the algorithm, verify `iss`/`aud`, require `exp/iat/sub/jti/type`;
  refresh tokens are stored server-side (jti only) and are rotated with reuse
  detection.
- Roles are read from the database on every request; deactivation takes effect
  immediately.
- RBAC: students see only their own requests, only active specs, and never the
  job/user/admin routes; anonymous callers get 401.
- Provider credentials are read from the environment only; they are never stored
  in the database or returned by any endpoint. Error messages are sanitised
  (no stack traces, no connection strings).
- No `.env`, certificates or keys are committed (see `.gitignore`).

## Known limitations

- **No frontend** – API only.
- **Proxmox node** – the `servers` table has no `node` column, so the node is set
  globally via `PROXMOX_DEFAULT_NODE` (a single cluster is assumed).
- **Disk quota** – Docker cannot enforce `storage_gb` without a quota-enabled
  storage driver (recorded as a label); Proxmox enforces it via the disk size.
- **Instance status/IP** – containers report their IP immediately; Proxmox VMs
  report `RUNNING` and the IP is left for a future guest-agent integration.
- **Job history** is derived from `audit_logs` (the schema is fixed at 8 tables +
  `refresh_tokens`; no new `job_events` table was introduced).
- **Workers are in-process** – no Celery/Redis dependency; horizontal scaling
  relies on PostgreSQL row claiming (adequate for this scale).
