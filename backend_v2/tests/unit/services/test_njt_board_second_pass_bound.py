"""The station-board second pass is bounded by the periodic sweep's staleness
(issue #2192).

A station-only NJT board view with a cache miss runs a second pass that calls
``getTrainStopList`` for up to 50 trains at the station, in addition to the
``getTrainSchedule`` bulk pass. It used to select any train more than 60s
stale. From 2026-12-19 one client polled six NJT hub boards about every 52s,
which re-fetched every active train at those hubs roughly once a minute:
3,253 stop-list calls in 30 minutes, against 46 the day before. That used up
the 40,000/day quota before 08:00 ET.

The second pass now selects only trains staler than
``journey_update_interval_minutes``, the periodic sweep's own threshold, so
board traffic cannot refresh a train more often than the sweep would. These
tests run against real Postgres. Only the NJT client is stubbed, at the
``NJTransitClient`` boundary, as in test_njt_upstream_error_freshness.py.
"""

from datetime import timedelta
from unittest.mock import patch

import pytest

from tests.unit.services.test_njt_upstream_error_freshness import (
    _persist_journey,
    _UpstreamErrorNJTClient,
)
from trackrat.services.departure import DepartureService
from trackrat.settings import get_settings
from trackrat.utils.time import now_et


async def _board_view(db_session, client: _UpstreamErrorNJTClient) -> list[str]:
    with patch("trackrat.services.departure.NJTransitClient", return_value=client):
        await DepartureService()._ensure_fresh_station_data(
            db_session, "NP", now_et().date()
        )
    return client.calls


@pytest.mark.asyncio
async def test_recently_refreshed_train_is_not_refetched_by_board_views(db_session):
    """A train refreshed 5 minutes ago is past the 60s board cutoff but not the
    sweep's interval. Repeated board views must not spend quota on it."""
    interval = get_settings().journey_update_interval_minutes
    assert interval > 5, f"test assumes a sweep interval above 5 min, got {interval}"
    await _persist_journey(
        db_session,
        train_id="3920",
        last_updated_at=now_et() - timedelta(minutes=5),
        with_stop_at="NP",
    )

    client = _UpstreamErrorNJTClient(with_schedule=True)
    for _ in range(5):
        await _board_view(db_session, client)
    print(f"getTrainStopList calls after 5 board views: {client.calls}")

    assert client.calls == [], (
        "board views re-fetched a train refreshed 5 minutes ago; with a client "
        "polling hub boards every minute this drains NJT's daily quota"
    )


@pytest.mark.asyncio
async def test_train_staler_than_the_sweep_interval_is_still_refreshed(db_session):
    """The second pass still does its job for trains the sweep has not reached,
    and only once: the refresh stamps the train, so the next view skips it."""
    interval = get_settings().journey_update_interval_minutes
    await _persist_journey(
        db_session,
        train_id="3921",
        last_updated_at=now_et() - timedelta(minutes=interval + 5),
        with_stop_at="NP",
    )

    client = _UpstreamErrorNJTClient(with_schedule=True)
    for _ in range(3):
        await _board_view(db_session, client)
    print(f"getTrainStopList calls after 3 board views: {client.calls}")

    assert client.calls == ["3921"], client.calls
