"""Structured logging — one JSON object per line, ready for CloudWatch Logs
Insights. Falls back to ``logging`` if ``structlog`` is not installed, so
tests do not hard-depend on it.
"""
from __future__ import annotations

import logging
import sys
from typing import Any

from .config import get_settings

try:
    import structlog
except ImportError:  # pragma: no cover
    structlog = None  # type: ignore[assignment]

_CONFIGURED = False


def configure() -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return
    settings = get_settings()
    level = getattr(logging, settings.log_level.upper(), logging.INFO)

    handler = logging.StreamHandler(sys.stderr)
    handler.setLevel(level)
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)

    if structlog is not None:
        structlog.configure(
            processors=[
                structlog.processors.add_log_level,
                structlog.processors.TimeStamper(fmt="iso"),
                structlog.contextvars.merge_contextvars,
                structlog.processors.JSONRenderer(),
            ],
            wrapper_class=structlog.make_filtering_bound_logger(level),
            cache_logger_on_first_use=True,
        )
    _CONFIGURED = True


def get_logger(name: str) -> Any:
    configure()
    if structlog is not None:
        return structlog.get_logger(name)
    return logging.getLogger(name)
