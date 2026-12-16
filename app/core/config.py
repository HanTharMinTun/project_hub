"""Application settings loaded from the environment (12-factor style).

All configuration is read from environment variables (or a local ``.env`` file
which is git-ignored).  Secrets are never hardcoded; the in-code defaults are
only safe, non-sensitive fallbacks that keep the app importable in CI/tests.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Strongly typed application configuration."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ------------------------------------------------------------------
    # Application metadata
    # ------------------------------------------------------------------
    PROJECT_NAME: str = "University Project Hub"
    API_V1_PREFIX: str = "/api/v1"
    VERSION: str = "0.1.0"
    ENVIRONMENT: Literal["local", "test", "staging", "production"] = "local"
    DEBUG: bool = False

    # ------------------------------------------------------------------
    # Database  (existing PostgreSQL database - never recreated)
    # ------------------------------------------------------------------
    POSTGRES_HOST: str = "localhost"
    POSTGRES_PORT: int = 5432
    POSTGRES_DB: str = "project_hub"
    POSTGRES_USER: str = "project_hub_user"
    POSTGRES_PASSWORD: str = ""

    DB_ECHO: bool = False
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 5
    DB_POOL_TIMEOUT: int = 30
    DB_POOL_RECYCLE: int = 1800
    DB_CONNECT_TIMEOUT: int = 10
    # Optional PostgreSQL schema to put first on the session ``search_path``.
    # Empty = the default (``public``).  Tests point this at an isolated schema.
    DB_SCHEMA: str = ""

    # ------------------------------------------------------------------
    # Security / JWT
    # ------------------------------------------------------------------
    JWT_SECRET_KEY: str = Field(
        default="change-me-in-.env-this-is-not-a-real-secret",
        description="HS256 signing key. MUST be overridden via .env.",
    )
    JWT_ALGORITHM: str = "HS256"
    JWT_ISSUER: str = "university-project-hub"
    JWT_AUDIENCE: str = "project-hub-api"
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    JWT_REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # ------------------------------------------------------------------
    # Password hashing (Argon2id)
    # ------------------------------------------------------------------
    ARGON2_TIME_COST: int = 3
    ARGON2_MEMORY_COST: int = 65536  # KiB (64 MiB)
    ARGON2_PARALLELISM: int = 4
    ARGON2_HASH_LEN: int = 32
    ARGON2_SALT_LEN: int = 16
    # bcrypt hashes created by earlier versions are still accepted and are
    # transparently upgraded to Argon2id on the next successful login.
    ALLOW_LEGACY_BCRYPT: bool = True

    # Uniform argon2 cost for "user not found" so timing does not leak identity.
    AUTH_DUMMY_HASH: str = (
        "$argon2id$v=19$m=65536,t=3,p=4$"
        "c29tZXNhbHRzb21lc2FsdA$"
        "Xb0nQ0k8m2T0bFf0nq3VnQ7b1oJ1O0n3y9m2m6b1M0E"
    )

    # ------------------------------------------------------------------
    # Bootstrap (development / initial deployment only)
    # ------------------------------------------------------------------
    # No public registration exists.  If both are set, the application creates
    # the initial ADMIN on startup (idempotent) so the system is usable.
    FIRST_ADMIN_EMAIL: str = ""
    FIRST_ADMIN_PASSWORD: str = ""

    # ------------------------------------------------------------------
    # CORS
    # ------------------------------------------------------------------
    # Stored as a raw string (comma-separated) because pydantic-settings
    # JSON-decodes list-typed env vars *before* validators run. Use
    # ``cors_origins`` for the parsed value.
    BACKEND_CORS_ORIGINS: str = ""

    # ------------------------------------------------------------------
    # Proxmox / Docker integration
    # ------------------------------------------------------------------
    # Provisioning is real: the Docker client speaks the Engine HTTP API
    # (``/v1.44/...``) and the Proxmox client the VE API (``/api2/json``).
    # Credentials are ONLY read from the environment - never from the database.
    DOCKER_DEFAULT_HOST: str = ""
    PROXMOX_DEFAULT_HOST: str = ""

    # --- Docker Engine -------------------------------------------------
    # Server endpoints default to TLS on port 2376; a plain-HTTP engine on 2375
    # disables TLS automatically.  Set DOCKER_TLS_VERIFY=false to talk plain
    # HTTP to a TLS port (e.g. a local proxy in development).
    DOCKER_TLS_VERIFY: bool = True
    DOCKER_CA_CERT: str = ""
    DOCKER_CLIENT_CERT: str = ""
    DOCKER_CLIENT_KEY: str = ""
    DOCKER_API_TIMEOUT_SECONDS: float = Field(default=60.0, gt=0)
    # Network attached to every container (empty = the engine default bridge).
    DOCKER_DEFAULT_NETWORK: str = ""

    # --- Proxmox VE ----------------------------------------------------
    # API-token authentication: ``user@realm!tokenid`` + secret, sent as
    # ``Authorization: PVEAPIToken=...``.  Leave blank to disable the provider.
    PROXMOX_USER: str = ""
    PROXMOX_TOKEN_NAME: str = ""
    PROXMOX_TOKEN_VALUE: str = ""
    # The Proxmox web API uses a self-signed certificate by default.
    PROXMOX_VERIFY_TLS: bool = False
    PROXMOX_API_TIMEOUT_SECONDS: float = Field(default=60.0, gt=0)
    # Node used for creates (the server's registered node takes precedence).
    PROXMOX_DEFAULT_NODE: str = ""
    PROXMOX_DEFAULT_STORAGE: str = "local-lvm"
    # Task polling while waiting for a Proxmox task to finish.
    PROXMOX_TASK_TIMEOUT_SECONDS: float = Field(default=120.0, gt=0)
    PROXMOX_TASK_POLL_SECONDS: float = Field(default=1.0, gt=0)

    # ------------------------------------------------------------------
    # Background provisioning jobs
    # ------------------------------------------------------------------
    # Jobs are executed by an in-process worker pool that uses the
    # ``provisioning_jobs`` table itself as the durable queue (row claiming via
    # ``SELECT ... FOR UPDATE SKIP LOCKED``), so no broker is required.
    JOB_WORKERS_ENABLED: bool = True
    JOB_WORKER_COUNT: int = Field(default=2, ge=1, le=32)
    # How often an idle worker polls the table for work enqueued by another
    # process (and how long it waits on the in-process inbox first).
    JOB_POLL_INTERVAL_SECONDS: float = Field(default=2.0, gt=0)
    # A RUNNING job older than this is considered abandoned (crashed worker)
    # and is re-queued on the next application start.
    JOB_STALE_AFTER_SECONDS: int = Field(default=900, gt=0)
    # Upper bound for a single provider (Docker/Proxmox) call.
    JOB_PROVIDER_TIMEOUT_SECONDS: float = Field(default=120.0, gt=0)
    # Images used when a specification does not carry one.  The catalogue has
    # no image column, so these defaults are configuration, not data.
    DEFAULT_CONTAINER_IMAGE: str = "ubuntu:22.04"
    DEFAULT_VM_IMAGE: str = "ubuntu-22.04-cloud"

    @field_validator("BACKEND_CORS_ORIGINS", mode="before")
    @classmethod
    def _normalise_cors_origins(cls, value: object) -> str:
        """Accept a comma-separated string or a JSON list and return a string."""
        if value is None:
            return ""
        if isinstance(value, (list, tuple)):
            return ",".join(str(item).strip() for item in value if str(item).strip())
        return str(value).strip()

    def _split_origins(self) -> list[str]:
        raw = self.BACKEND_CORS_ORIGINS.strip()
        if raw.startswith("["):
            import json

            try:
                return [str(origin) for origin in json.loads(raw)]
            except ValueError:
                pass
        return [origin.strip() for origin in raw.split(",") if origin.strip()]

    @property
    def cors_origins(self) -> list[str]:
        """Parsed list of allowed CORS origins."""
        return self._split_origins()

    @property
    def database_url(self) -> str:
        """Async SQLAlchemy DSN (asyncpg driver).

        The PostgreSQL session ``search_path`` can be pinned with
        ``POSTGRES_SEARCH_PATH`` (see ``DB_SCHEMA``).  The test-suite uses this
        to run against an **isolated schema** (``test_project_hub``) inside the
        same database, so production tables are never touched.
        """
        return self._dsn(self.POSTGRES_DB)

    def _dsn(self, database: str, *, search_path: str | None = None) -> str:
        """Build an asyncpg DSN (no secrets in ``alembic.ini``/code).

        A non-default schema (**tests only**) is pinned on every connection by
        :func:`app.db.session.build_engine` / ``connect_args`` - asyncpg needs
        ``server_settings`` as a real dict, which a URL cannot carry.  This
        property therefore always returns a plain DSN.
        """
        del search_path  # schema pinning happens in the engine's connect_args
        return (
            f"postgresql+asyncpg://{self.POSTGRES_USER}:"
            f"{self.POSTGRES_PASSWORD}@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}"
            f"/{database}"
        )

    @property
    def database_url_without_db(self) -> str:
        """DSN for the maintenance connection (used to CREATE/DROP schemas).

        The application user is not allowed to connect to ``postgres``, so the
        maintenance connection uses the application database with the *default*
        ``public`` search path.
        """
        return self._dsn(self.POSTGRES_DB, search_path="public")

    @property
    def async_database_url(self) -> str:
        """Alias kept for readability in the database layer."""
        return self.database_url


@lru_cache
def get_settings() -> Settings:
    """Return a cached ``Settings`` instance (single source of truth)."""
    return Settings()


settings = get_settings()
