"""Unit tests for structured logging configuration (issue #2100)."""

import io
import json
import logging
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest
import structlog

from trackrat.collectors.metra import collector as metra_collector_module
from trackrat.collectors.metra.client import MetraClient
from trackrat.collectors.metra.collector import MetraCollector
from trackrat.settings import get_settings
from trackrat.utils.logging import get_logger, setup_logging


@pytest.fixture(autouse=True)
def restore_logging_state():
    """Preserve global structlog, stdlib root logger, and settings cache across tests."""
    original_structlog_config = structlog.get_config()
    root_logger = logging.getLogger()
    original_handlers = list(root_logger.handlers)
    original_level = root_logger.level
    structlog.contextvars.clear_contextvars()
    get_settings.cache_clear()
    try:
        yield
    finally:
        structlog.contextvars.clear_contextvars()
        structlog.configure(**original_structlog_config)
        root_logger.handlers.clear()
        for handler in original_handlers:
            root_logger.addHandler(handler)
        root_logger.setLevel(original_level)
        get_settings.cache_clear()


def _configure_for_env(
    monkeypatch: pytest.MonkeyPatch, environment: str
) -> io.StringIO:
    """Point TRACKRAT_ENVIRONMENT to ``environment``, capture stdout, and run setup_logging()."""
    monkeypatch.setenv("TRACKRAT_ENVIRONMENT", environment)
    monkeypatch.setenv("TRACKRAT_LOG_LEVEL", "INFO")
    get_settings.cache_clear()

    stream = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stream)
    setup_logging()
    return stream


def test_setup_logging_production_emits_json_with_app_context(monkeypatch):
    stream = _configure_for_env(monkeypatch, "production")

    logger = get_logger("trackrat.test.logging.production")
    logger.info("sample_event", train_id="3842")

    payload = json.loads(stream.getvalue().strip())
    assert payload["event"] == "sample_event"
    assert payload["level"] == "info"
    assert payload["logger"] == "trackrat.test.logging.production"
    assert payload["environment"] == "production"
    assert payload["service"] == "trackrat-v2"
    assert payload["train_id"] == "3842"
    assert "timestamp" in payload


def test_setup_logging_staging_emits_json_with_app_context(monkeypatch):
    stream = _configure_for_env(monkeypatch, "staging")

    logger = get_logger("trackrat.test.logging.staging")
    logger.warning("staging_event", route="NEC")

    payload = json.loads(stream.getvalue().strip())
    assert payload["event"] == "staging_event"
    assert payload["level"] == "warning"
    assert payload["environment"] == "staging"
    assert payload["service"] == "trackrat-v2"
    assert payload["route"] == "NEC"


def test_setup_logging_development_uses_console_renderer(monkeypatch):
    stream = _configure_for_env(monkeypatch, "development")

    logger = get_logger("trackrat.test.logging.development")
    logger.info("dev_event", train_id="99")

    line = stream.getvalue().strip()
    with pytest.raises(json.JSONDecodeError):
        json.loads(line)
    assert "dev_event" in line
    assert "environment=development" in line
    assert "service=trackrat-v2" in line
    assert "train_id=99" in line


def test_setup_logging_respects_log_level_and_merges_contextvars(monkeypatch):
    stream = _configure_for_env(monkeypatch, "production")

    structlog.contextvars.bind_contextvars(correlation_id="req-42")
    logger = get_logger("trackrat.test.logging.level_and_ctx")
    logger.debug("suppressed_debug_event")
    logger.info("visible_info_event")

    lines = [line for line in stream.getvalue().splitlines() if line.strip()]
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["event"] == "visible_info_event"
    assert payload["correlation_id"] == "req-42"


def test_setup_logging_stdlib_extra_fields_preserved_in_json(monkeypatch):
    stream = _configure_for_env(monkeypatch, "production")

    stdlib_logger = logging.getLogger("trackrat.test.logging.stdlib_extra")
    stdlib_logger.warning(
        "metra_empty_feed",
        extra={
            "consecutive_empty_cycles": 5,
            "auth_method": "query_param",
        },
    )

    payload = json.loads(stream.getvalue().strip())
    assert payload["event"] == "metra_empty_feed"
    assert payload["level"] == "warning"
    assert payload["logger"] == "trackrat.test.logging.stdlib_extra"
    assert payload["environment"] == "production"
    assert payload["service"] == "trackrat-v2"
    assert payload["consecutive_empty_cycles"] == 5
    assert payload["auth_method"] == "query_param"
    assert "timestamp" in payload


@pytest.mark.asyncio
async def test_metra_empty_feed_emits_structured_json_end_to_end(monkeypatch):
    """End-to-end check that MetraCollector.collect() emits JSON with monitoring fields."""
    stream = _configure_for_env(monkeypatch, "production")

    # Swap in a fresh logger proxy so cache_logger_on_first_use=True does not
    # permanently bind the module-level logger for later tests.
    monkeypatch.setattr(
        metra_collector_module,
        "logger",
        get_logger("trackrat.collectors.metra.collector"),
    )
    monkeypatch.setattr(metra_collector_module, "_consecutive_empty_cycles", 4)

    client = MagicMock(spec=MetraClient)
    client.has_credentials = True
    client._auth_method = "query_param"
    client.get_all_arrivals = AsyncMock(return_value=[])
    collector = MetraCollector(client=client)

    await collector.collect(AsyncMock())

    lines = [line for line in stream.getvalue().splitlines() if line.strip()]
    events = [json.loads(line) for line in lines]
    empty_events = [e for e in events if e.get("event") == "metra_empty_feed"]
    assert len(empty_events) == 1, f"Expected one metra_empty_feed event, got: {events}"
    payload = empty_events[0]
    assert payload["level"] == "warning"
    assert payload["consecutive_empty_cycles"] == 5
    assert payload["auth_method"] == "query_param"
    assert payload["environment"] == "production"
    assert payload["service"] == "trackrat-v2"
