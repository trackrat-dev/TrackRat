"""Upstream-5xx cooldown in NJTransitClient._make_request (issue #2007).

On 2026-11-12 production logged 20 ``getTrainStopList`` 502s within one second.
They came from TrackRat's own fan-out: each periodic tick queues up to 100
``collect_journey`` jobs behind a 10-permit semaphore, a 5xx fails fast and
frees its permit, so every queued job still made its call against an NJT that
was down. After ``NJT_5XX_TRIP_COUNT`` 5xx within ``NJT_5XX_WINDOW_SECONDS``
the client now skips NJT for ``NJT_5XX_COOLDOWN_SECONDS``.

While skipping it raises ``NJTransitCooldownError``, a direct subclass of
``NJTransitAPIError`` that the scheduler, collector and JIT paths handle through
their base-class arm as a no-strike upstream error that still stamps freshness
(tests/unit/services/test_njt_upstream_error_freshness.py) — so a cooldown
changes how often NJT is called and nothing about journey accounting. The
subclass only lets ``upstream_api_requests`` label the skip status="cooldown".

Only the HTTP transport is stubbed, at the client boundary, as in
test_client_error_observability.py. Process-global cooldown state is reset
around every test by the autouse ``reset_njt_upstream_cooldown`` fixture.
"""

import asyncio
import time
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from structlog.testing import capture_logs

from tests.unit.collectors.njt.test_client_error_observability import (
    _response_raising_for_status,
    _stubbed_client,
)
from trackrat.collectors.njt import client as client_module
from trackrat.collectors.njt.client import (
    NJT_5XX_COOLDOWN_SECONDS,
    NJT_5XX_TRIP_COUNT,
    NJT_5XX_WINDOW_SECONDS,
    NJTransitAPIError,
    NJTransitCooldownError,
    NJTransitNullDataError,
    TrainNotFoundError,
    njt_upstream_cooldown_remaining_seconds,
)
from trackrat.utils.metrics import (
    upstream_api_duration,
    upstream_api_errors,
    upstream_api_requests,
)

ENDPOINT = "TrainData/getTrainStopList"


def _error(status_code: int) -> Mock:
    return _response_raising_for_status(
        status_code, "<html>Bad Gateway</html>", f"Server error '{status_code}'"
    )


def _ok() -> Mock:
    response = Mock(spec=httpx.Response)
    response.status_code = 200
    response.text = '{"TRAIN_ID": "3840"}'
    response.raise_for_status = Mock(return_value=None)
    response.json = Mock(return_value={"TRAIN_ID": "3840"})
    return response


async def _call(client) -> NJTransitAPIError | dict:
    """Make one request, returning the raised error instead of propagating it."""
    try:
        return await client._make_request(ENDPOINT, {"train": "3840"})
    except NJTransitAPIError as e:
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
        f"recent_5xx={len(client_module._njt_recent_5xx_times)} "
        f"cooldown_until={client_module._njt_cooldown_until} "
        f"now={time.monotonic():.3f}"
    )


@pytest.mark.asyncio
async def test_trip_count_5xx_short_circuits_the_next_call(log_entries):
    """N consecutive 5xx open the cooldown; the N+1th call never reaches NJT."""
    client = await _stubbed_client()
    client._client.post = AsyncMock(return_value=_error(502))

    for i in range(NJT_5XX_TRIP_COUNT):
        result = await _call(client)
        assert isinstance(result, NJTransitAPIError), f"call {i}: {result!r}"
        print(f"after 5xx #{i + 1}: {_state()}")

    assert client._client.post.await_count == NJT_5XX_TRIP_COUNT
    assert client_module._njt_cooldown_until is not None, _state()

    skipped = await _call(client)
    print(f"short-circuited call raised: {skipped!r}")
    assert (
        client._client.post.await_count == NJT_5XX_TRIP_COUNT
    ), "the call during the cooldown must not reach NJT"
    assert type(skipped) is NJTransitCooldownError, type(skipped).__name__
    assert not isinstance(skipped, (TrainNotFoundError, NJTransitNullDataError)), (
        "must reach callers' base NJTransitAPIError (no-strike upstream-error) "
        "arm, not the not-found or null-data arms ordered above it"
    )
    assert "cooldown" in str(skipped)

    started = _events(log_entries, "njt_upstream_cooldown_started")
    assert len(started) == 1, started
    assert started[0]["status_code"] == 502
    assert started[0]["trip_count"] == NJT_5XX_TRIP_COUNT
    assert started[0]["window_seconds"] == NJT_5XX_WINDOW_SECONDS
    assert started[0]["cooldown_seconds"] == NJT_5XX_COOLDOWN_SECONDS
    assert started[0]["log_level"] == "warning"
    assert _events(log_entries, "njt_upstream_cooldown_ended") == []


@pytest.mark.asyncio
async def test_cooldown_lasts_its_configured_duration():
    """The cooldown deadline is NJT_5XX_COOLDOWN_SECONDS past the tripping 5xx."""
    client = await _stubbed_client()
    client._client.post = AsyncMock(return_value=_error(503))

    before = time.monotonic()
    for _ in range(NJT_5XX_TRIP_COUNT):
        await _call(client)
    after = time.monotonic()
    print(_state())

    until = client_module._njt_cooldown_until
    assert until is not None
    assert (
        before + NJT_5XX_COOLDOWN_SECONDS <= until <= after + NJT_5XX_COOLDOWN_SECONDS
    )


@pytest.mark.asyncio
async def test_cooldown_is_shared_across_client_instances():
    """JIT refresh and the train API each build their own client; one cooldown
    has to cover them, or the process keeps calling a down NJT through them."""
    tripping = await _stubbed_client()
    tripping._client.post = AsyncMock(return_value=_error(500))
    for _ in range(NJT_5XX_TRIP_COUNT):
        await _call(tripping)

    other = await _stubbed_client()
    other._client.post = AsyncMock(return_value=_ok())
    result = await _call(other)
    print(f"second client got: {result!r}; {_state()}")

    assert isinstance(result, NJTransitAPIError)
    assert other._client.post.await_count == 0


@pytest.mark.asyncio
async def test_success_between_5xx_resets_the_count(log_entries):
    """'Consecutive': a success between failures means NJT is answering."""
    client = await _stubbed_client()
    responses = (
        [_error(502)] * (NJT_5XX_TRIP_COUNT - 1)
        + [_ok()]
        + [_error(502)] * (NJT_5XX_TRIP_COUNT - 1)
    )
    client._client.post = AsyncMock(side_effect=responses)

    for i in range(len(responses)):
        await _call(client)
        print(f"after call {i + 1}: {_state()}")

    assert client._client.post.await_count == len(responses)
    assert client_module._njt_cooldown_until is None, _state()
    assert len(client_module._njt_recent_5xx_times) == NJT_5XX_TRIP_COUNT - 1
    assert _events(log_entries, "njt_upstream_cooldown_started") == []


@pytest.mark.asyncio
async def test_4xx_does_not_count_toward_the_cooldown():
    """Only 5xx means NJT is down; a 4xx (e.g. its Cloudflare-style 409) is an
    answer about one request and must not stop every other call."""
    client = await _stubbed_client()
    client._client.post = AsyncMock(return_value=_error(409))

    for _ in range(NJT_5XX_TRIP_COUNT * 2):
        result = await _call(client)
        assert isinstance(result, NJTransitAPIError)
    print(_state())

    assert client._client.post.await_count == NJT_5XX_TRIP_COUNT * 2
    assert client_module._njt_cooldown_until is None
    assert client_module._njt_recent_5xx_times == []


@pytest.mark.asyncio
async def test_5xx_older_than_the_window_do_not_count():
    """Failures spread past the window are not an outage burst."""
    stale = time.monotonic() - NJT_5XX_WINDOW_SECONDS - 1
    client_module._njt_recent_5xx_times.extend([stale] * (NJT_5XX_TRIP_COUNT - 1))
    print(f"seeded: {_state()}")

    client = await _stubbed_client()
    client._client.post = AsyncMock(return_value=_error(502))
    await _call(client)
    print(f"after one fresh 5xx: {_state()}")

    assert (
        client_module._njt_cooldown_until is None
    ), "stale failures outside the window must be pruned, not counted"
    assert len(client_module._njt_recent_5xx_times) == 1


@pytest.mark.asyncio
async def test_calls_resume_after_the_cooldown_and_end_is_logged_once(log_entries):
    """Once the deadline passes the next call reaches NJT, the end is logged
    once, and a further run of 5xx can open a fresh cooldown."""
    client = await _stubbed_client()
    client._client.post = AsyncMock(return_value=_error(502))
    for _ in range(NJT_5XX_TRIP_COUNT):
        await _call(client)

    # The cooldown elapsing, without sleeping a minute in a unit test.
    client_module._njt_cooldown_until = time.monotonic() - 0.001
    client._client.post = AsyncMock(side_effect=[_ok(), _ok()])

    first = await _call(client)
    second = await _call(client)
    print(f"after cooldown: {first!r}, {second!r}; {_state()}")

    assert first == {"TRAIN_ID": "3840"}
    assert second == {"TRAIN_ID": "3840"}
    assert client._client.post.await_count == 2
    assert client_module._njt_cooldown_until is None
    ended = _events(log_entries, "njt_upstream_cooldown_ended")
    assert len(ended) == 1, ended
    assert ended[0]["endpoint"] == ENDPOINT

    client._client.post = AsyncMock(return_value=_error(504))
    for _ in range(NJT_5XX_TRIP_COUNT):
        await _call(client)
    assert client_module._njt_cooldown_until is not None, _state()
    assert len(_events(log_entries, "njt_upstream_cooldown_started")) == 2


@pytest.mark.asyncio
async def test_in_flight_5xx_after_opening_do_not_reopen(log_entries):
    """The production shape: ten permits' worth of requests already in flight
    when NJT starts failing. The ones landing after the cooldown opened must not
    extend it or log a second start."""
    in_flight = 10
    release = asyncio.Event()

    async def slow_502(*args, **kwargs):
        await release.wait()
        return _error(502)

    client = await _stubbed_client()
    client._client.post = AsyncMock(side_effect=slow_502)

    tasks = [asyncio.create_task(_call(client)) for _ in range(in_flight)]
    await asyncio.sleep(0)
    assert client._client.post.await_count == in_flight, "all must be in flight"
    release.set()
    results = await asyncio.gather(*tasks)
    print(f"{len(results)} in-flight results; {_state()}")

    assert all(isinstance(r, NJTransitAPIError) for r in results)
    started = _events(log_entries, "njt_upstream_cooldown_started")
    assert len(started) == 1, started
    assert (
        client_module._njt_recent_5xx_times == []
    ), "5xx landing during the cooldown must not pre-arm the next one"


@pytest.mark.asyncio
async def test_remaining_seconds_tracks_the_deadline():
    """The sweep's wait reads the client's own deadline (no second copy)."""
    assert njt_upstream_cooldown_remaining_seconds() == 0.0, _state()

    client = await _stubbed_client()
    client._client.post = AsyncMock(return_value=_error(502))
    for _ in range(NJT_5XX_TRIP_COUNT):
        await _call(client)
    remaining = njt_upstream_cooldown_remaining_seconds()
    print(f"remaining={remaining:.3f}; {_state()}")
    assert 0 < remaining <= NJT_5XX_COOLDOWN_SECONDS

    client_module._njt_cooldown_until = time.monotonic() - 1
    assert (
        njt_upstream_cooldown_remaining_seconds() == 0.0
    ), f"a passed deadline must read as no wait, not negative: {_state()}"


def _sample(metric, **labels) -> float:
    return metric.labels(**labels)._value.get()


@pytest.mark.asyncio
async def test_skipped_calls_are_counted_as_cooldown_not_error():
    """A call short-circuited by the cooldown never reached NJT, so
    upstream_api_requests labels it status="cooldown" and it adds no error
    count or latency sample; a real 5xx is still status="error"."""
    labels = {"api": "njtransit", "endpoint": "station_messages"}
    before = {
        status: _sample(upstream_api_requests, status=status, **labels)
        for status in ("error", "cooldown", "success")
    }
    cooldown_errors_before = _sample(
        upstream_api_errors, error_type="NJTransitCooldownError", **labels
    )
    duration_count_before = sum(
        b.get() for b in upstream_api_duration.labels(**labels)._buckets
    )

    client = await _stubbed_client()
    client._client.post = AsyncMock(return_value=_error(502))
    for _ in range(NJT_5XX_TRIP_COUNT):
        with pytest.raises(NJTransitAPIError):
            await client.get_station_messages()
    after_trip = {
        s: _sample(upstream_api_requests, status=s, **labels) - before[s]
        for s in before
    }
    count_after_trip = sum(
        b.get() for b in upstream_api_duration.labels(**labels)._buckets
    )

    with pytest.raises(NJTransitCooldownError):
        await client.get_station_messages()
    after_skip = {
        s: _sample(upstream_api_requests, status=s, **labels) - before[s]
        for s in before
    }
    count_after_skip = sum(
        b.get() for b in upstream_api_duration.labels(**labels)._buckets
    )
    print(f"after {NJT_5XX_TRIP_COUNT} 5xx: {after_trip}; after skip: {after_skip}")
    print(
        f"duration samples: before={duration_count_before} "
        f"after_trip={count_after_trip} after_skip={count_after_skip}"
    )

    assert after_trip == {"error": NJT_5XX_TRIP_COUNT, "cooldown": 0, "success": 0}
    assert after_skip == {"error": NJT_5XX_TRIP_COUNT, "cooldown": 1, "success": 0}
    assert client._client.post.await_count == NJT_5XX_TRIP_COUNT
    assert (
        _sample(upstream_api_errors, error_type="NJTransitCooldownError", **labels)
        == cooldown_errors_before
    ), "a skipped call is not an upstream error"
    assert (
        count_after_skip == count_after_trip
    ), "a skipped call made no request and must not add a latency sample"
