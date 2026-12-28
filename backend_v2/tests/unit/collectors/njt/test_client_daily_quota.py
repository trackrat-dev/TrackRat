"""NJT daily-quota latch in NJTransitClient._make_request (issue #2192).

From 2026-12-20 production used up NJT's 40,000/day ``getTrainStopList`` quota
every day, before 08:00 ET on weekdays. NJT then answers that endpoint with
HTTP 500 ``{"errorMessage":"Daily usage limit:40000. Your current daily usage:
40001"}`` until midnight ET. Those 500s counted toward the #2007 upstream-5xx
cooldown, which tripped again and again all day. Because the cooldown is
process-wide, it also blocked ``getTrainSchedule``, the station-board call that
carries tracks, so NY Penn tracks stopped arriving (#2190) even though only
the stop-list quota was gone.

The client now latches just the exhausted endpoint until the next ET midnight,
and a quota response never counts as a 5xx. Only the HTTP transport is
stubbed, at the client boundary, as in test_client_upstream_cooldown.py.
Process-global state is reset around every test by the autouse
``reset_njt_upstream_cooldown`` fixture.
"""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
import pytz
from structlog.testing import capture_logs

from tests.unit.collectors.njt.test_client_error_observability import (
    _response_raising_for_status,
    _stubbed_client,
)
from tests.unit.collectors.njt.test_client_upstream_cooldown import (
    _error,
    _ok,
    _sample,
)
from trackrat.collectors.njt import client as client_module
from trackrat.collectors.njt.client import (
    NJT_5XX_TRIP_COUNT,
    NJTransitAPIError,
    NJTransitCooldownError,
    NJTransitQuotaExhaustedError,
    _next_et_midnight,
    njt_upstream_cooldown_remaining_seconds,
)
from trackrat.utils.metrics import upstream_api_requests
from trackrat.utils.time import ET, now_et

STOP_LIST = "TrainData/getTrainStopList"
SCHEDULE = "TrainData/getTrainSchedule"
QUOTA_BODY = (
    '{"errorMessage":"Daily usage limit:40000. Your current daily usage: 40001"}'
)


def _quota_exhausted() -> object:
    """The exact response production received once the quota was spent."""
    return _response_raising_for_status(
        500, QUOTA_BODY, "Server error '500 Internal Server Error'"
    )


async def _call(client, endpoint: str = STOP_LIST) -> NJTransitAPIError | dict:
    try:
        return await client._make_request(endpoint, {"train": "3840"})
    except NJTransitAPIError as e:
        return e


def _state() -> str:
    return (
        f"quota_latch={client_module._njt_quota_exhausted_until} "
        f"recent_5xx={len(client_module._njt_recent_5xx_times)} "
        f"cooldown_until={client_module._njt_cooldown_until}"
    )


@pytest.mark.asyncio
async def test_quota_response_latches_the_endpoint_until_et_midnight():
    """The first quota 500 is an ordinary upstream error that reached NJT. After
    it, the endpoint is skipped without a request until the next ET midnight,
    and the error is logged once."""
    client = await _stubbed_client()
    client._client.post = AsyncMock(return_value=_quota_exhausted())

    with capture_logs() as logs:
        first = await _call(client)
        print(f"first call: {first!r}; {_state()}")
        skipped = [await _call(client) for _ in range(10)]
        print(f"skipped calls: {[type(s).__name__ for s in skipped]}")

    assert type(first) is NJTransitAPIError, type(first).__name__
    assert "Daily usage limit" in str(first)
    assert all(type(s) is NJTransitQuotaExhaustedError for s in skipped), skipped
    assert all(isinstance(s, NJTransitCooldownError) for s in skipped), (
        "callers and metrics must treat a quota skip as a cooldown skip: "
        "no strike, freshness stamped, status=cooldown"
    )
    assert client._client.post.await_count == 1, (
        f"{client._client.post.await_count} requests reached NJT; every call "
        "after the quota response must be skipped"
    )

    reset_at = client_module._njt_quota_exhausted_until[STOP_LIST]
    assert reset_at == _next_et_midnight(now_et()), _state()
    exhausted = [e for e in logs if e["event"] == "njt_daily_quota_exhausted"]
    assert len(exhausted) == 1, exhausted
    assert exhausted[0]["log_level"] == "error"
    assert exhausted[0]["endpoint"] == STOP_LIST
    assert exhausted[0]["reset_at"] == reset_at.isoformat()


@pytest.mark.asyncio
async def test_quota_responses_never_trip_the_5xx_cooldown():
    """Even with the latch cleared between calls (as at a reset), quota 500s add
    nothing to the 5xx window, so the process-wide cooldown stays closed."""
    client = await _stubbed_client()
    client._client.post = AsyncMock(return_value=_quota_exhausted())

    for i in range(NJT_5XX_TRIP_COUNT + 2):
        client_module._njt_quota_exhausted_until.clear()
        result = await _call(client)
        print(f"quota response #{i + 1}: {type(result).__name__}; {_state()}")
        assert type(result) is NJTransitAPIError

    assert client._client.post.await_count == NJT_5XX_TRIP_COUNT + 2
    assert client_module._njt_recent_5xx_times == [], _state()
    assert client_module._njt_cooldown_until is None, _state()
    assert njt_upstream_cooldown_remaining_seconds() == 0.0


@pytest.mark.asyncio
async def test_other_endpoints_keep_reaching_njt_while_one_is_latched():
    """The #2190 failure: an exhausted getTrainStopList must not stop the
    getTrainSchedule station-board refresh that carries tracks."""
    client = await _stubbed_client()
    client._client.post = AsyncMock(return_value=_quota_exhausted())
    await _call(client, STOP_LIST)

    client._client.post = AsyncMock(return_value=_ok())
    board = await _call(client, SCHEDULE)
    stop_list = await _call(client, STOP_LIST)
    print(f"schedule: {board!r}; stop list: {stop_list!r}; {_state()}")

    assert board == {"TRAIN_ID": "3840"}, board
    assert type(stop_list) is NJTransitQuotaExhaustedError
    assert client._client.post.await_count == 1, "only getTrainSchedule was sent"


@pytest.mark.asyncio
async def test_real_5xx_still_trips_the_cooldown_alongside_a_latch():
    """The latch is not a blanket 5xx exemption: genuine outage 5xx on another
    endpoint still open the #2007 cooldown."""
    client = await _stubbed_client()
    client._client.post = AsyncMock(return_value=_quota_exhausted())
    await _call(client, STOP_LIST)

    client._client.post = AsyncMock(return_value=_error(502))
    for _ in range(NJT_5XX_TRIP_COUNT):
        await _call(client, SCHEDULE)
    print(_state())

    assert client_module._njt_cooldown_until is not None, _state()


@pytest.mark.asyncio
async def test_latch_clears_once_et_midnight_passes():
    """At the reset the endpoint reaches NJT again, and the reset is logged."""
    client = await _stubbed_client()
    client._client.post = AsyncMock(return_value=_ok())
    client_module._njt_quota_exhausted_until[STOP_LIST] = now_et() - timedelta(
        seconds=1
    )

    with capture_logs() as logs:
        result = await _call(client)
    print(f"after reset: {result!r}; {_state()}")

    assert result == {"TRAIN_ID": "3840"}
    assert client._client.post.await_count == 1
    assert STOP_LIST not in client_module._njt_quota_exhausted_until
    assert [e["endpoint"] for e in logs if e["event"] == "njt_daily_quota_reset"] == [
        STOP_LIST
    ]


@pytest.mark.asyncio
async def test_ordinary_500_does_not_latch():
    """A 500 without the quota marker is an outage signal, not a quota one."""
    client = await _stubbed_client()
    client._client.post = AsyncMock(return_value=_error(500))
    await _call(client)
    print(_state())

    assert client_module._njt_quota_exhausted_until == {}
    assert len(client_module._njt_recent_5xx_times) == 1


@pytest.mark.asyncio
async def test_latched_stop_list_is_counted_as_cooldown():
    """A latched get_train_stop_list made no request, so upstream_api_requests
    labels it status="cooldown", not "error"."""
    labels = {"api": "njtransit", "endpoint": "train_stop_list"}
    before = {
        s: _sample(upstream_api_requests, status=s, **labels)
        for s in ("error", "cooldown")
    }
    client = await _stubbed_client()
    client._client.post = AsyncMock(return_value=_quota_exhausted())

    with pytest.raises(NJTransitAPIError):
        await client.get_train_stop_list("3840")
    with pytest.raises(NJTransitQuotaExhaustedError):
        await client.get_train_stop_list("3841")
    delta = {
        s: _sample(upstream_api_requests, status=s, **labels) - before[s]
        for s in before
    }
    print(f"metric delta: {delta}")

    assert delta == {"error": 1, "cooldown": 1}


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        # Late evening ET rolls to the coming midnight.
        (ET.localize(datetime(2026, 12, 27, 23, 59, 59)), datetime(2026, 12, 28)),
        # Just after midnight ET waits a full day, not zero seconds.
        (ET.localize(datetime(2026, 12, 28, 0, 0, 1)), datetime(2026, 12, 29)),
        # A UTC moment is read on the ET calendar: 03:00Z is 22:00 ET the
        # previous evening.
        (
            pytz.utc.localize(datetime(2026, 12, 28, 3, 0)),
            datetime(2026, 12, 28),
        ),
        # Across the spring-forward change the reset is ET midnight, EDT.
        (ET.localize(datetime(2026, 3, 8, 12, 0)), datetime(2026, 3, 9)),
    ],
)
def test_next_et_midnight(moment, expected):
    result = _next_et_midnight(moment)
    print(f"{moment.isoformat()} -> {result.isoformat()}")
    assert result == ET.localize(expected)
    assert result > moment


@pytest.mark.asyncio
async def test_latch_uses_et_wall_clock():
    """The reset time comes from now_et(), so a quota hit at 23:30 ET resets
    30 minutes later rather than a day later."""
    late = ET.localize(datetime(2026, 12, 27, 23, 30))
    client = await _stubbed_client()
    client._client.post = AsyncMock(return_value=_quota_exhausted())
    with patch.object(client_module, "now_et", return_value=late):
        await _call(client)
    print(_state())
    assert client_module._njt_quota_exhausted_until[STOP_LIST] == ET.localize(
        datetime(2026, 12, 28)
    )
