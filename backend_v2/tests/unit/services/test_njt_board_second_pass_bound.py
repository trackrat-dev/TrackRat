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


@pytest.mark.asyncio
async def test_far_future_scheduled_train_is_excluded_from_second_pass(db_session):
    """Evening SCHEDULED trains created by the 00:30 schedule sweep must not be
    polled every 15 minutes all day by hub board views."""
    interval = get_settings().journey_update_interval_minutes
    stale_at = now_et() - timedelta(minutes=interval + 10)
    await _persist_journey(
        db_session,
        train_id="3922",
        last_updated_at=stale_at,
        with_stop_at="NP",
    )
    future_journey = await _persist_journey(
        db_session,
        train_id="3999",
        last_updated_at=stale_at,
        with_stop_at="NP",
    )
    future_journey.observation_type = "SCHEDULED"
    future_journey.scheduled_departure = now_et() + timedelta(hours=4)
    await db_session.refresh(future_journey, ["stops"])
    future_journey.stops[0].scheduled_departure = now_et() + timedelta(hours=4)
    future_journey.last_updated_at = stale_at
    await db_session.commit()

    client = _UpstreamErrorNJTClient(with_schedule=True)
    await _board_view(db_session, client)
    print(f"getTrainStopList calls (due vs +4h future): {client.calls}")

    assert client.calls == ["3922"], client.calls


@pytest.mark.asyncio
async def test_far_future_board_train_with_empty_stops_is_still_backfilled(db_session):
    """If Pass 1's getTrainSchedule lists a +2h train with empty STOPS=[], Pass 2
    still backfills it via getTrainStopList despite being >30m ahead."""
    interval = get_settings().journey_update_interval_minutes
    stale_at = now_et() - timedelta(minutes=interval + 10)
    future_board_train = await _persist_journey(
        db_session,
        train_id="3980",
        last_updated_at=stale_at,
        with_stop_at="NP",
    )
    future_board_train.scheduled_departure = now_et() + timedelta(hours=2)
    await db_session.refresh(future_board_train, ["stops"])
    future_board_train.stops[0].scheduled_departure = now_et() + timedelta(hours=2)
    future_board_train.last_updated_at = stale_at
    await db_session.commit()

    class _EmptyStopsBoardClient(_UpstreamErrorNJTClient):
        async def get_train_schedule_with_stops(self, station_code: str) -> dict:
            return {"ITEMS": [{"TRAIN_ID": "3980", "STOPS": []}]}

    client = _EmptyStopsBoardClient(with_schedule=True)
    await _board_view(db_session, client)
    print(f"getTrainStopList calls for empty-STOPS +2h board train: {client.calls}")

    assert client.calls == ["3980"], client.calls


@pytest.mark.asyncio
async def test_second_pass_short_circuits_when_stop_list_quota_is_latched(db_session):
    """Once TrainData/getTrainStopList latches on daily quota exhaustion, Pass 2
    stops immediately without iterating remaining stale journeys."""
    from trackrat.collectors.njt import client as client_module

    interval = get_settings().journey_update_interval_minutes
    await _persist_journey(
        db_session,
        train_id="3931",
        last_updated_at=now_et() - timedelta(minutes=interval + 20),
        with_stop_at="NP",
    )
    await _persist_journey(
        db_session,
        train_id="3932",
        last_updated_at=now_et() - timedelta(minutes=interval + 10),
        with_stop_at="NP",
    )

    class _LatchingClient(_UpstreamErrorNJTClient):
        async def get_train_stop_list(self, train_id: str) -> None:
            self.calls.append(train_id)
            client_module._njt_quota_exhausted_until["TrainData/getTrainStopList"] = (
                now_et() + timedelta(hours=4)
            )
            raise client_module.NJTransitAPIError("Daily usage limit:40000")

    client = _LatchingClient(with_schedule=True)
    await _board_view(db_session, client)
    await _board_view(db_session, client)
    print(f"getTrainStopList calls across 2 views with latch: {client.calls}")

    assert client.calls == ["3931"], client.calls
