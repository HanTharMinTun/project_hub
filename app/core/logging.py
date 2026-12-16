"""Centralised logging configuration.

A single ``configure_logging`` call at application startup keeps log output
structured and consistent across uvicorn workers, services and infrastructure.
"""

from __future__ import annotations

import logging
import sys

from app.core.config import settings

_LOG_FORMAT = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"
_CONFIGURED = False


def configure_logging(level: int | str | None = None) -> None:
    """Configure the root logger exactly once."""
    global _CONFIGURED
    if _CONFIGURED:
        return

    log_level = level or ("DEBUG" if settings.DEBUG else "INFO")

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter(_LOG_FORMAT))

    root = logging.getLogger()
    root.setLevel(log_level)
    root.handlers = [handler]

    # Quieten overly chatty third-party loggers.
    logging.getLogger("uvicorn.access").setLevel("INFO")
    logging.getLogger("sqlalchemy.engine").setLevel("WARN")

    _CONFIGURED = True


def get_logger(name: str) -> logging.Logger:
    """Return a module-scoped logger."""
    return logging.getLogger(name)
