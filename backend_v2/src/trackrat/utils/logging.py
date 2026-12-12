"""
Structured logging configuration for TrackRat V2.

Uses structlog for better cloud-native logging with context preservation.
"""

import logging
import sys

import structlog
from structlog.types import EventDict, Processor, WrappedLogger

from trackrat.settings import get_settings


def setup_logging() -> None:
    """Configure structured logging for the application."""
    settings = get_settings()

    shared_processors: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.PositionalArgumentsFormatter(),
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        structlog.processors.UnicodeDecoder(),
        add_app_context,
    ]

    # Use JSON in cloud environments (production & staging), console in local dev
    renderer: Processor = (
        structlog.processors.JSONRenderer()
        if settings.environment in ("production", "staging")
        else structlog.dev.ConsoleRenderer(colors=False)
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=[
            structlog.stdlib.ExtraAdder(),
            *shared_processors,
        ],
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            renderer,
        ],
    )

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)

    # Configure standard library root logger so foreign stdlib loggers also emit
    # structured output with any `extra={...}` fields preserved.
    logging.basicConfig(
        handlers=[handler],
        level=getattr(logging, settings.log_level),
        force=True,
    )

    # Disable verbose httpx logs
    logging.getLogger("httpx").setLevel(logging.WARNING)

    # Disable verbose database operation logs
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
    logging.getLogger("sqlalchemy.pool").setLevel(logging.WARNING)
    logging.getLogger("asyncpg").setLevel(logging.WARNING)

    # Suppress noisy APScheduler logs (Phase 1: only show warnings and errors)
    logging.getLogger("apscheduler.scheduler").setLevel(logging.WARNING)
    logging.getLogger("apscheduler.executors.default").setLevel(logging.WARNING)

    # Suppress uvicorn's plain-text access log: request_stats_middleware logs
    # each request as a structured http_request event with the real client IP,
    # user agent and duration, which the uvicorn line lacks behind the tunnel.
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)

    structlog.configure(
        processors=[
            structlog.stdlib.filter_by_level,
            *shared_processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        context_class=dict,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )


def add_app_context(
    logger: WrappedLogger, method_name: str, event_dict: EventDict
) -> EventDict:
    """Add application context to all log entries."""
    settings = get_settings()
    event_dict["environment"] = settings.environment
    event_dict["service"] = "trackrat-v2"
    return event_dict


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    """Get a structured logger instance."""
    return structlog.get_logger(name)  # type: ignore[no-any-return]
