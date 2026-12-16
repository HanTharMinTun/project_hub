"""API v1 route aggregation.

Each domain module exposes an ``APIRouter``; they are mounted here under the
versioned prefix defined in settings (``/api/v1``).
"""

from __future__ import annotations

from fastapi import APIRouter

from app.api.v1.routes import (
    admin_requests,
    auth,
    health,
    jobs,
    requests,
    servers,
    specs,
    users,
)

api_router = APIRouter()
api_router.include_router(health.router)
api_router.include_router(auth.router)
api_router.include_router(users.router)
api_router.include_router(servers.router)
api_router.include_router(specs.router)
api_router.include_router(requests.router)
api_router.include_router(admin_requests.router)
api_router.include_router(jobs.router)

__all__ = ["api_router"]
