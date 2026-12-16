"""FastAPI application factory.

Lifespan manages the async DB engine: connections are created lazily and the
pool is disposed gracefully on shutdown.  No schema DDL is ever executed here.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1.router import api_router
from app.core.config import settings
from app.core.exceptions import DatabaseUnavailable, register_exception_handlers
from app.core.logging import configure_logging, get_logger
from app.db.bootstrap import create_first_admin
from app.db.session import AsyncSessionLocal, dispose_engine
from app.services.job_queue import job_queue

logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Startup / shutdown hooks.

    Besides logging and the first-admin bootstrap this starts (and stops) the
    provisioning job worker pool.  The workers own their own database sessions
    and never touch a request handler, so slow Docker/Proxmox work cannot block
    the API.
    """
    configure_logging()
    logger.info(
        "Starting %s v%s (%s) - API prefix %s",
        settings.PROJECT_NAME,
        settings.VERSION,
        settings.ENVIRONMENT,
        settings.API_V1_PREFIX,
    )
    try:
        # Idempotent: only acts when FIRST_ADMIN_EMAIL/PASSWORD are set.
        try:
            async with AsyncSessionLocal() as session:
                await create_first_admin(session)
        except Exception:  # pragma: no cover - startup must not fail hard
            logger.exception("First-admin bootstrap skipped due to an error")
        # Durable background queue: re-queues interrupted jobs and starts the
        # worker pool.  A failure here must not prevent the API from serving.
        try:
            await job_queue.start()
        except Exception:  # pragma: no cover - defensive
            logger.exception("Provisioning job workers could not be started")
        yield
    finally:
        try:
            await job_queue.stop()
        except Exception:  # pragma: no cover - shutdown is best effort
            logger.exception("Provisioning job workers could not be stopped")
        await dispose_engine()
        logger.info("Database engine disposed - shutdown complete")


def create_app() -> FastAPI:
    """Build and configure the FastAPI application."""
    application = FastAPI(
        title=settings.PROJECT_NAME,
        version=settings.VERSION,
        description=(
            "REST API for requesting Docker containers and Proxmox VMs for "
            "university academic projects."
        ),
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        lifespan=lifespan,
    )

    if settings.cors_origins:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    application.include_router(api_router, prefix=settings.API_V1_PREFIX)
    register_exception_handlers(application)

    @application.get("/", tags=["meta"], summary="API root")
    async def root() -> dict[str, str]:
        return {
            "name": settings.PROJECT_NAME,
            "version": settings.VERSION,
            "docs": "/docs",
            "health": f"{settings.API_V1_PREFIX}/health",
        }

    return application


app = create_app()
