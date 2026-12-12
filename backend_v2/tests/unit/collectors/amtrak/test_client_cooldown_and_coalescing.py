"""Upstream-5xx cooldown, shared cache, and request coalescing in AmtrakClient (issue #2128).

During a 2.5-hour Amtraker 502/503 outage (#2108), production logged 71 error
entries because AmtrakClient kept only a per-instance positive cache with no
module-level 5xx cooldown or in-flight request coalescing: every followed train
in Live Activities / JIT, all 3 Amtrak validation routes, and each discovery
run separately hammered https://api-v3.amtraker.com/v3/trains.

Mirrors the NJT upstream-5xx cooldown test suite
(tests/unit/collectors/njt/test_client_upstream_cooldown.py, #2007) and also
covers:
- shared positive caching and single-flight fetch coalescing
- interaction with #2136 (AmtrakEmptyFeedError / provider filtering inside the
  fetch lock; flapping 502 + empty-200 responses must not reset the 5xx window)
- interaction with #2141 / #1507 (AmtrakCooldownError is logged at WARNING and
  re-raised in discovery and validation so total Amtraker outages never write
  bogus 100%-coverage validation rows or stamp last_successful_run healthy)
"""

import asyncio
import time
from datetime import date
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from structlog.testing import capture_logs

from tests.fixtures.amtrak_api_responses import AMTRAK_FULL_RESPONSE
from trackrat.collectors.amtrak import client as client_module
from trackrat.collectors.amtrak.client import (
    AMTRAK_5XX_COOLDOWN_SECONDS,
    AMTRAK_5XX_TRIP_COUNT,
    AMTRAK_5XX_WINDOW_SECONDS,
    AMTRAK_TRAINS_URL,
    AmtrakClient,
    AmtrakCooldownError,
    AmtrakEmptyFeedError,
)
from trackrat.collectors.amtrak.discovery import AmtrakDiscoveryCollector
from trackrat.models.database import TrainJourney
from trackrat.services.jit import JustInTimeUpdateService
from trackrat.services.validation import TrainValidationService
from trackrat.settings import Settings
from trackrat.utils.metrics import (
    upstream_api_duration,
    upstream_api_errors,
    upstream_api_requests,
)


def _http_error_response(status_code: int) -> Mock:
    """Create a stub httpx.Response whose raise_for_status() raises HTTPStatusError."""
    request = httpx.Request("GET", AMTRAK_TRAINS_URL)
    response = Mock(spec=httpx.Response)
    response.status_code = status_code
    response.text = f"<html>{status_code} Upstream Error</html>"
    response.raise_for_status = Mock(
        side_effect=httpx.HTTPStatusError(
            f"Server error '{status_code}'",
            request=request,
            response=response,
        )
    )
    return response


def _json_response(payload: object) -> Mock:
    """Create a stub 200 httpx.Response carrying the given JSON payload."""
    response = Mock(spec=httpx.Response)
    response.status_code = 200
    response.text = "{}"
    response.raise_for_status = Mock(return_value=None)
    response.json = Mock(return_value=payload)
    return response


def _ok_response() -> Mock:
    """Create a stub 200 httpx.Response carrying AMTRAK_FULL_RESPONSE."""
    return _json_response(AMTRAK_FULL_RESPONSE)


def _stubbed_client(get_mock: AsyncMock) -> AmtrakClient:
    """Create a real AmtrakClient with only the HTTP session stubbed."""
    client = AmtrakClient(timeout=10.0)
    session = AsyncMock()
    session.get = get_mock
    session.aclose = AsyncMock()
    client._session = session
    return client


async def _call(client: AmtrakClient) -> Exception | dict:
    """Invoke get_all_trains(), returning any raised exception for inspection."""
    try:
        return await client.get_all_trains()
    except Exception as e:
        return e


@pytest.fixture
def log_entries():
    """structlog entries emitted during the test."""
    with capture_logs() as entries:
        yield entries


def _events(log_entries: list[dict], event: str) -> list[dict]:
    return [e for e in log_entries if e.get("event") == event]


def _state() -> str:
    return (
        f"recent_5xx={len(client_module._amtrak_recent_5xx_times)} "
        f"cooldown_until={client_module._amtrak_cooldown_until} "
        f"cache_keys={len(client_module._amtrak_cache)} "
        f"now={time.monotonic():.3f}"
    )


def _sample(metric, **labels) -> float:
    return metric.labels(**labels)._value.get()


@pytest.mark.asyncio
async def test_consecutive_5xx_open_cooldown_and_short_circuit_next_call(log_entries):
    """AMTRAK_5XX_TRIP_COUNT consecutive 5xx open the cooldown; the next call never hits Amtraker."""
    get_mock = AsyncMock(return_value=_http_error_response(502))
    client = _stubbed_client(get_mock)

    for i in range(AMTRAK_5XX_TRIP_COUNT):
        result = await _call(client)
        assert isinstance(result, httpx.HTTPStatusError), f"call {i}: {result!r}"
        print(f"after 5xx #{i + 1}: {_state()}")

    assert get_mock.await_count == AMTRAK_5XX_TRIP_COUNT
    assert client_module._amtrak_cooldown_until is not None, _state()

    skipped = await _call(client)
    print(f"short-circuited call raised: {skipped!r}")
    assert (
        get_mock.await_count == AMTRAK_5XX_TRIP_COUNT
    ), "call during active cooldown must not contact Amtraker"
    assert isinstance(skipped, AmtrakCooldownError), type(skipped).__name__
    assert "cooldown" in str(skipped)

    started = _events(log_entries, "amtrak_upstream_cooldown_started")
    assert len(started) == 1, started
    assert started[0]["status_code"] == 502
    assert started[0]["trip_count"] == AMTRAK_5XX_TRIP_COUNT
    assert started[0]["window_seconds"] == AMTRAK_5XX_WINDOW_SECONDS
    assert started[0]["cooldown_seconds"] == AMTRAK_5XX_COOLDOWN_SECONDS
    assert started[0]["log_level"] == "warning"
    assert _events(log_entries, "amtrak_upstream_cooldown_ended") == []
    assert len(_events(log_entries, "amtrak_api_failed")) == AMTRAK_5XX_TRIP_COUNT


@pytest.mark.asyncio
async def test_cooldown_lasts_configured_duration():
    """The cooldown deadline is AMTRAK_5XX_COOLDOWN_SECONDS past the tripping 5xx."""
    client = _stubbed_client(AsyncMock(return_value=_http_error_response(503)))

    before = time.monotonic()
    for _ in range(AMTRAK_5XX_TRIP_COUNT):
        await _call(client)
    after = time.monotonic()
    print(_state())

    until = client_module._amtrak_cooldown_until
    assert until is not None
    assert (
        before + AMTRAK_5XX_COOLDOWN_SECONDS
        <= until
        <= after + AMTRAK_5XX_COOLDOWN_SECONDS
    )


@pytest.mark.asyncio
async def test_cooldown_is_shared_across_client_instances():
    """Fresh AmtrakClient instances (JIT, API requests, discovery) share the cooldown."""
    tripping = _stubbed_client(AsyncMock(return_value=_http_error_response(502)))
    for _ in range(AMTRAK_5XX_TRIP_COUNT):
        await _call(tripping)

    other_get = AsyncMock(return_value=_ok_response())
    other = _stubbed_client(other_get)
    result = await _call(other)
    print(f"second client got: {result!r}; {_state()}")

    assert isinstance(result, AmtrakCooldownError)
    assert other_get.await_count == 0


@pytest.mark.asyncio
async def test_success_between_5xx_resets_failure_count(log_entries):
    """A single transient 5xx followed by a valid Amtrak 200 clears the window."""
    responses = (
        [_http_error_response(502)] * (AMTRAK_5XX_TRIP_COUNT - 1)
        + [_ok_response()]
        + [_http_error_response(503)] * (AMTRAK_5XX_TRIP_COUNT - 1)
    )
    get_mock = AsyncMock(side_effect=responses)
    client = _stubbed_client(get_mock)

    for i in range(len(responses)):
        result = await _call(client)
        print(f"after call {i + 1}: {type(result).__name__}; {_state()}")
        if isinstance(result, dict):
            # Expire cache so the following 5xx actually hits Amtraker
            client.clear_cache()

    assert get_mock.await_count == len(responses)
    assert client_module._amtrak_cooldown_until is None, _state()
    assert len(client_module._amtrak_recent_5xx_times) == AMTRAK_5XX_TRIP_COUNT - 1
    assert _events(log_entries, "amtrak_upstream_cooldown_started") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "empty_payload",
    [
        {},
        {
            "v45": [
                {
                    **AMTRAK_FULL_RESPONSE["2150"][0],
                    "trainNum": "v45",
                    "trainID": "v45-5",
                    "provider": "Via",
                }
            ]
        },
    ],
    ids=["empty_dict", "via_only"],
)
async def test_flapping_502_and_empty_200_does_not_clear_5xx_window(
    empty_payload, log_entries
):
    """Flapping 502 -> empty/non-Amtrak 200 -> 502 must still trip the 5xx cooldown (#2127/#2128)."""
    get_mock = AsyncMock(
        side_effect=[
            _http_error_response(502),
            _json_response(empty_payload),
            _http_error_response(502),
        ]
    )
    client = _stubbed_client(get_mock)

    first = await _call(client)
    second = await _call(client)
    third = await _call(client)
    fourth = await _call(client)
    print(
        f"results={[type(r).__name__ for r in (first, second, third, fourth)]}; "
        f"{_state()}"
    )

    assert isinstance(first, httpx.HTTPStatusError)
    assert isinstance(second, AmtrakEmptyFeedError)
    assert isinstance(third, httpx.HTTPStatusError)
    assert isinstance(fourth, AmtrakCooldownError)
    assert get_mock.await_count == 3
    assert client_module._amtrak_cache == {}
    assert len(_events(log_entries, "amtrak_upstream_cooldown_started")) == 1


@pytest.mark.asyncio
async def test_4xx_does_not_count_toward_cooldown():
    """Only 5xx responses indicate an upstream outage; 4xx must not trip cooldown."""
    get_mock = AsyncMock(return_value=_http_error_response(429))
    client = _stubbed_client(get_mock)

    for _ in range(AMTRAK_5XX_TRIP_COUNT * 2):
        result = await _call(client)
        assert isinstance(result, httpx.HTTPStatusError)
    print(_state())

    assert get_mock.await_count == AMTRAK_5XX_TRIP_COUNT * 2
    assert client_module._amtrak_cooldown_until is None
    assert client_module._amtrak_recent_5xx_times == []


@pytest.mark.asyncio
async def test_5xx_older_than_window_are_pruned():
    """Failures older than AMTRAK_5XX_WINDOW_SECONDS do not trip the cooldown."""
    stale = time.monotonic() - AMTRAK_5XX_WINDOW_SECONDS - 1.0
    client_module._amtrak_recent_5xx_times.extend([stale] * (AMTRAK_5XX_TRIP_COUNT - 1))
    print(f"seeded: {_state()}")

    client = _stubbed_client(AsyncMock(return_value=_http_error_response(502)))
    await _call(client)
    print(f"after one fresh 5xx: {_state()}")

    assert client_module._amtrak_cooldown_until is None
    assert len(client_module._amtrak_recent_5xx_times) == 1


@pytest.mark.asyncio
async def test_calls_resume_after_cooldown_expires_and_end_is_logged_once(log_entries):
    """Once the deadline passes, calls resume, end is logged once, and a fresh burst reopens it."""
    get_mock = AsyncMock(return_value=_http_error_response(502))
    client = _stubbed_client(get_mock)
    for _ in range(AMTRAK_5XX_TRIP_COUNT):
        await _call(client)

    client_module._amtrak_cooldown_until = time.monotonic() - 0.001
    client._session.get = AsyncMock(return_value=_ok_response())

    result = await _call(client)
    print(f"after cooldown: {type(result).__name__}; {_state()}")

    assert isinstance(result, dict) and "2150" in result
    assert client._session.get.await_count == 1
    assert client_module._amtrak_cooldown_until is None
    ended = _events(log_entries, "amtrak_upstream_cooldown_ended")
    assert len(ended) == 1, ended
    assert ended[0]["url"] == AMTRAK_TRAINS_URL

    # Clear positive cache and verify another burst reopens cooldown
    client.clear_cache()
    client._session.get = AsyncMock(return_value=_http_error_response(504))
    for _ in range(AMTRAK_5XX_TRIP_COUNT):
        await _call(client)
    assert client_module._amtrak_cooldown_until is not None, _state()
    assert len(_events(log_entries, "amtrak_upstream_cooldown_started")) == 2


@pytest.mark.asyncio
async def test_skipped_calls_record_cooldown_metric_not_error():
    """Cooldown skips record status='cooldown' with no error count or duration sample."""
    labels = {"api": "amtrak", "endpoint": "all_trains"}
    before = {
        status: _sample(upstream_api_requests, status=status, **labels)
        for status in ("error", "cooldown", "success")
    }
    cooldown_errors_before = _sample(
        upstream_api_errors, error_type="AmtrakCooldownError", **labels
    )
    duration_count_before = sum(
        b.get() for b in upstream_api_duration.labels(**labels)._buckets
    )

    get_mock = AsyncMock(return_value=_http_error_response(502))
    client = _stubbed_client(get_mock)
    for _ in range(AMTRAK_5XX_TRIP_COUNT):
        with pytest.raises(httpx.HTTPStatusError):
            await client.get_all_trains()
    after_trip = {
        s: _sample(upstream_api_requests, status=s, **labels) - before[s]
        for s in before
    }
    count_after_trip = sum(
        b.get() for b in upstream_api_duration.labels(**labels)._buckets
    )

    with pytest.raises(AmtrakCooldownError):
        await client.get_all_trains()
    after_skip = {
        s: _sample(upstream_api_requests, status=s, **labels) - before[s]
        for s in before
    }
    count_after_skip = sum(
        b.get() for b in upstream_api_duration.labels(**labels)._buckets
    )
    print(f"after trip: {after_trip}; after skip: {after_skip}")
    print(
        f"duration samples: before={duration_count_before} "
        f"after_trip={count_after_trip} after_skip={count_after_skip}"
    )

    assert after_trip == {"error": AMTRAK_5XX_TRIP_COUNT, "cooldown": 0, "success": 0}
    assert after_skip == {"error": AMTRAK_5XX_TRIP_COUNT, "cooldown": 1, "success": 0}
    assert get_mock.await_count == AMTRAK_5XX_TRIP_COUNT
    assert (
        _sample(upstream_api_errors, error_type="AmtrakCooldownError", **labels)
        == cooldown_errors_before
    )
    assert count_after_skip == count_after_trip


@pytest.mark.asyncio
async def test_positive_cache_is_shared_across_client_instances():
    """A second fresh AmtrakClient reuses the warm module-level cache without an HTTP call."""
    first_get = AsyncMock(return_value=_ok_response())
    first = _stubbed_client(first_get)
    result1 = await first.get_all_trains()

    second_get = AsyncMock(return_value=_ok_response())
    second = _stubbed_client(second_get)
    result2 = await second.get_all_trains()

    print(f"first_calls={first_get.await_count} second_calls={second_get.await_count}")
    assert first_get.await_count == 1
    assert second_get.await_count == 0
    assert result1 == result2
    assert "2150" in result2


@pytest.mark.asyncio
async def test_concurrent_cold_cache_fetches_coalesce_to_single_http_call():
    """Concurrent callers across fresh AmtrakClient instances share a single upstream fetch."""
    release = asyncio.Event()
    calls = 0

    async def slow_ok(*args, **kwargs):
        nonlocal calls
        calls += 1
        await release.wait()
        return _ok_response()

    clients = [_stubbed_client(AsyncMock(side_effect=slow_ok)) for _ in range(5)]
    tasks = [asyncio.create_task(c.get_all_trains()) for c in clients]
    await asyncio.sleep(0)
    assert calls == 1, f"expected 1 in-flight HTTP call while locked, got {calls}"

    release.set()
    results = await asyncio.gather(*tasks)
    print(f"total HTTP calls across 5 concurrent clients: {calls}")

    assert calls == 1
    assert all("2150" in r for r in results)


@pytest.mark.asyncio
async def test_concurrent_5xx_burst_caps_upstream_calls_at_trip_count():
    """N concurrent callers during a 502 outage hit Amtraker at most AMTRAK_5XX_TRIP_COUNT times."""
    calls = 0

    async def failing_get(*args, **kwargs):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        return _http_error_response(502)

    clients = [_stubbed_client(AsyncMock(side_effect=failing_get)) for _ in range(6)]
    results = await asyncio.gather(*(_call(c) for c in clients))
    http_errors = [r for r in results if isinstance(r, httpx.HTTPStatusError)]
    cooldown_errors = [r for r in results if isinstance(r, AmtrakCooldownError)]
    print(
        f"6 concurrent callers: calls={calls} http_errors={len(http_errors)} "
        f"cooldown_errors={len(cooldown_errors)}"
    )

    assert calls == AMTRAK_5XX_TRIP_COUNT
    assert len(http_errors) == AMTRAK_5XX_TRIP_COUNT
    assert len(cooldown_errors) == 6 - AMTRAK_5XX_TRIP_COUNT


@pytest.mark.asyncio
async def test_validation_outage_stops_amplification_and_propagates_total_failure(
    log_entries,
):
    """During a 502 outage, run_validation() trips cooldown on route 2, skips route 3 at
    WARNING without saving a bogus empty ValidationResult row, validates NJT normally,
    and still raises so run_with_freshness_check does not stamp last_successful_run
    (#1507 / #2128 / #2129)."""
    settings = Settings(
        njt_api_token="test_token",
        internal_api_url="http://localhost:8000",
        environment="testing",
    )
    service = TrainValidationService(settings=settings)
    amtrak_get = AsyncMock(return_value=_http_error_response(502))
    service.amtrak_client = _stubbed_client(amtrak_get)

    njt_client = AsyncMock()
    njt_client.get_train_schedule_with_stops = AsyncMock(
        return_value={
            "ITEMS": [
                {
                    "TRAIN_ID": "1234",
                    "STOPS": [
                        {"STATION_2CHAR": "PJ"},
                        {"STATION_2CHAR": "NY"},
                        {"STATION_2CHAR": "HL"},
                    ],
                }
            ]
        }
    )
    service.njt_client = njt_client

    api_resp = Mock()
    api_resp.status_code = 200
    api_resp.json.return_value = {"departures": [{"train_id": "1234"}]}
    http_client = AsyncMock()
    http_client.get = AsyncMock(return_value=api_resp)
    service.http_client = http_client

    saved_results = []

    async def capture_save(result, missing_details=None, db=None):
        saved_results.append(result)

    service._save_validation_result = capture_save  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="AMTRAK"):
        await service.run_validation()

    amtrak_routes = [
        (origin, dest)
        for origin, dest, sources in TrainValidationService.MONITORED_ROUTES
        if "AMTRAK" in sources
    ]
    print(
        f"amtrak_routes={len(amtrak_routes)} upstream_calls={amtrak_get.await_count} "
        f"saved_sources={[r.source for r in saved_results]}"
    )

    # Cooldown prevented route 3 from hitting Amtraker
    assert amtrak_get.await_count == AMTRAK_5XX_TRIP_COUNT
    # Zero bogus Amtrak validation rows were recorded; NJT routes still succeeded
    assert [r.source for r in saved_results] == ["NJT", "NJT", "NJT"]
    # Route 3 logged cooldown skip at WARNING, not ERROR
    assert (
        len(_events(log_entries, "amtrak_route_scan_failed")) == AMTRAK_5XX_TRIP_COUNT
    )
    scan_skipped = _events(log_entries, "amtrak_route_scan_skipped_cooldown")
    assert len(scan_skipped) == len(amtrak_routes) - AMTRAK_5XX_TRIP_COUNT
    assert all(e["log_level"] == "warning" for e in scan_skipped)
    route_skipped = _events(log_entries, "route_validation_skipped_cooldown")
    assert len(route_skipped) == len(amtrak_routes) - AMTRAK_5XX_TRIP_COUNT
    assert all(e["log_level"] == "warning" for e in route_skipped)
    assert len(_events(log_entries, "route_validation_failed")) == AMTRAK_5XX_TRIP_COUNT


@pytest.mark.asyncio
async def test_discovery_during_cooldown_logs_warning_and_reraises(log_entries):
    """Discovery during an active cooldown does not call Amtraker, logs WARNING (not ERROR),
    and re-raises AmtrakCooldownError so run_with_freshness_check does not stamp success
    (#1507 / #2128 / #2129)."""
    tripping = _stubbed_client(AsyncMock(return_value=_http_error_response(503)))
    for _ in range(AMTRAK_5XX_TRIP_COUNT):
        await _call(tripping)

    collector = AmtrakDiscoveryCollector()
    discovery_get = AsyncMock(return_value=_ok_response())
    collector.client = _stubbed_client(discovery_get)

    with pytest.raises(AmtrakCooldownError):
        await collector.discover_trains()

    print(f"discovery upstream calls={discovery_get.await_count}")
    assert discovery_get.await_count == 0
    assert _events(log_entries, "amtrak_discovery_failed") == []
    skipped = _events(log_entries, "amtrak_discovery_skipped_cooldown")
    assert len(skipped) == 1
    assert skipped[0]["log_level"] == "warning"


@pytest.mark.asyncio
async def test_jit_refresh_during_cooldown_preserves_journey_without_error_log(
    log_entries,
):
    """JIT ensure_fresh_data during active cooldown returns stale journey without ERROR log."""
    tripping = _stubbed_client(AsyncMock(return_value=_http_error_response(502)))
    for _ in range(AMTRAK_5XX_TRIP_COUNT):
        await _call(tripping)

    journey = TrainJourney(
        id=42,
        train_id="A2150",
        journey_date=date(2026, 12, 5),
        data_source="AMTRAK",
        has_complete_journey=True,
        is_completed=False,
        is_cancelled=False,
        is_expired=False,
    )
    session = AsyncMock()
    session.scalar = AsyncMock(return_value=journey)
    session.rollback = AsyncMock()

    jit_service = JustInTimeUpdateService()
    jit_get = AsyncMock(return_value=_ok_response())
    jit_service.amtrak_collector.client = _stubbed_client(jit_get)

    result = await jit_service.ensure_fresh_data(
        session,
        train_id="A2150",
        journey_date=date(2026, 12, 5),
        force_refresh=True,
        data_source="AMTRAK",
    )
    print(f"jit result={result} calls={jit_get.await_count}")

    assert result is journey
    assert jit_get.await_count == 0
    session.rollback.assert_not_called()
    assert _events(log_entries, "failed_to_refresh_journey") == []
    skipped = _events(log_entries, "journey_refresh_skipped_cooldown")
    assert len(skipped) == 1
    assert skipped[0]["log_level"] == "warning"
