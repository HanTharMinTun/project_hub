"""Operational helper: start the API against the isolated test schema.

Used to smoke-test the real server (startup, Swagger, login, provisioning)
without touching production tables::

    TEST_SCHEMA=1 python -m tests.serve_test_schema --port 8010
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

import uvicorn


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8010)
    args = parser.parse_args(argv)

    from app.core.security import hash_password
    from tests import testdb

    # Demo credentials for the smoke server only (override via the environment).
    admin_pw = os.environ.get("SMOKE_ADMIN_PASSWORD", "smoke-admin-pass")
    student_pw = os.environ.get("SMOKE_STUDENT_PASSWORD", "smoke-student-pass")

    # Drops and recreates the isolated schema (production tables untouched).
    database = asyncio.run(testdb.create_test_environment())

    # Seed a demo admin/student/spec/server so the whole flow can be exercised.
    from app.db.session import build_engine
    from app.models import InstanceSpec, Server, User
    from sqlalchemy.ext.asyncio import async_sessionmaker

    async def seed() -> None:
        engine = build_engine(pooled=True)
        try:
            async with async_sessionmaker(bind=engine, expire_on_commit=False)() as s:
                s.add_all(
                    [
                        User(
                            username="smoke_admin",
                            email="smoke.admin@example.com",
                            password_hash=hash_password(admin_pw),
                            full_name="Smoke Admin",
                            role="ADMIN",
                        ),
                        User(
                            username="smoke_student",
                            email="smoke.student@example.com",
                            password_hash=hash_password(student_pw),
                            full_name="Smoke Student",
                            role="STUDENT",
                        ),
                        InstanceSpec(
                            name="smoke-small-container",
                            instance_type="CONTAINER",
                            cpu_cores=1,
                            memory_mb=512,
                            storage_gb=5,
                            description="Smoke-test specification",
                        ),
                        Server(
                            name="smoke-docker",
                            provider_type="DOCKER",
                            host="127.0.0.1",
                            port=2375,
                            status="ONLINE",
                        ),
                    ]
                )
                await s.commit()
        finally:
            await engine.dispose()

    asyncio.run(seed())

    os.environ.setdefault("ENVIRONMENT", "staging")
    from app.main import app

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
