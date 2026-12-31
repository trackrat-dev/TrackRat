"""NJT background schedulers stand down while getTrainStopList's quota is latched
(issue #2196).

PR #2193 short-circuited the station-board second pass and the nightly
stop-list sweep while the daily-quota latch (#2192) is active, but the three
5-minute schedulers kept queueing per-train collection jobs. Every one of those
jobs calls getTrainStopList, so each was a guaranteed skip that still opened a
DB session, stamped ``last_updated_at`` (making hours-old stop data report
``age_seconds`` of a few seconds) and logged a warning per train.

These tests run against real Postgres and a real (unstarted) APScheduler, so a
queued job is observable through ``get_jobs()``. Each "latched" test is paired
with the same seed while unlatched, proving the seed would otherwise be queued.
"""

import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import timedelta
from unittest.mock import patch

import pytest

import trackrat.collectors.njt.journey as journey_module
import trackrat.services.scheduler as scheduler_module
from tests.unit.services.test_njt_upstream_error_freshness import (
    _persist_journey,
    _UpstreamErrorNJTClient,
)
from tests.unit.services.test_periodic_update_selection import (
    _add_journey,
    _make_scheduler,
    _scheduled_train_ids,
)
from trackrat.collectors.njt import client as client_module
from trackrat.collectors.njt.client import NJTransitClient
from trackrat.collectors.njt.journey import JourneyCollector
from trackrat.utils.time import now_et

STOP_LIST = "TrainData/getTrainStopList"


@pytest.fixture(autouse=True)
def _clean_latch() -> Iterator[None]:
    """The latch is process-wide module state; isolate every test from it."""
    client_module._njt_quota_exhausted_until.clear()
    yield
    client_module._njt_quota_exhausted_until.clear()


def _latch_stop_list(hours: float = 3) -> None:
    client_module._njt_quota_exhausted_until[STOP_LIST] = now_et() + timedelta(
        hours=hours
    )


def _discovery_result(*train_ids: str) -> dict:
    return {"station_results": {"NY": {"all_train_ids": list(train_ids)}}}


def _scheduler_sessions_on(db_session):
    """Route the scheduler's own ``get_session()`` to the test's real session.

    Left alone it would build the process-wide engine on this test's event
    loop, and every later test using that engine would fail on a closed loop.
    """

    @asynccontextmanager
    async def _session() -> AsyncIterator:
        yield db_session

    return patch("trackrat.services.scheduler.get_session", _session)


def _batch_job_train_ids(service) -> list[str]:
    return [
        train_id
        for job in service.scheduler.get_jobs()
        if job.id.startswith("njt_batch_collection_")
        for train_id in job.args[0]
    ]


# --- schedule_departure_collections ----------------------------------------


async def _seed_departing_train(db_session) -> None:
    """An incomplete NJT train leaving in 5 minutes: a departure-time job."""
    now = now_et()
    await _add_journey(
        db_session,
        train_id="3801",
        scheduled_departure=now + timedelta(minutes=5),
        last_updated_at=now - timedelta(minutes=10),
        has_complete_journey=False,
    )


@pytest.mark.asyncio
async def test_departure_collections_queue_when_not_latched(db_session):
    await _seed_departing_train(db_session)
    service = _make_scheduler(batch_size=50)

    await service.schedule_departure_collections(db_session)

    queued = _scheduled_train_ids(service)
    print(f"unlatched departure_collections queued: {queued}")
    assert "3801" in queued


@pytest.mark.asyncio
async def test_departure_collections_queue_nothing_while_latched(db_session):
    await _seed_departing_train(db_session)
    _latch_stop_list()
    service = _make_scheduler(batch_size=50)

    with patch.object(scheduler_module.logger, "debug") as debug:
        await service.schedule_departure_collections(db_session)

    queued = _scheduled_train_ids(service)
    print(f"latched departure_collections queued: {queued}")
    assert queued == [], "every queued job would be a guaranteed quota skip"
    debug.assert_any_call(
        "njt_scheduling_skipped_quota_exhausted", job="departure_collections"
    )


# --- schedule_periodic_updates ---------------------------------------------


async def _seed_in_flight_train(db_session) -> None:
    now = now_et()
    await _add_journey(
        db_session,
        train_id="3901",
        scheduled_departure=now - timedelta(minutes=20),
        last_updated_at=now - timedelta(minutes=30),
    )


@pytest.mark.asyncio
async def test_periodic_updates_queue_when_not_latched(db_session):
    await _seed_in_flight_train(db_session)
    service = _make_scheduler(batch_size=50)

    await service.schedule_periodic_updates(db_session)

    queued = _scheduled_train_ids(service)
    print(f"unlatched periodic_updates queued: {queued}")
    assert queued == ["3901"]


@pytest.mark.asyncio
async def test_periodic_updates_queue_nothing_while_latched(db_session):
    await _seed_in_flight_train(db_session)
    _latch_stop_list()
    service = _make_scheduler(batch_size=50)

    await service.schedule_periodic_updates(db_session)

    queued = _scheduled_train_ids(service)
    print(f"latched periodic_updates queued: {queued}")
    assert queued == []


@pytest.mark.asyncio
async def test_periodic_updates_resume_once_the_latch_expires(db_session):
    """An expired entry lingers until the request path deletes it; it must not
    keep the schedulers idle after the quota resets at ET midnight."""
    await _seed_in_flight_train(db_session)
    _latch_stop_list(hours=-0.01)
    service = _make_scheduler(batch_size=50)

    await service.schedule_periodic_updates(db_session)

    queued = _scheduled_train_ids(service)
    print(f"expired-latch periodic_updates queued: {queued}")
    assert queued == ["3901"]


@pytest.mark.asyncio
async def test_a_different_endpoints_latch_does_not_stop_scheduling(db_session):
    """Only getTrainStopList backs these jobs; a getTrainSchedule latch is not
    a reason to stop refreshing running trains."""
    await _seed_in_flight_train(db_session)
    client_module._njt_quota_exhausted_until["TrainData/getTrainSchedule"] = (
        now_et() + timedelta(hours=3)
    )
    service = _make_scheduler(batch_size=50)

    await service.schedule_periodic_updates(db_session)

    queued = _scheduled_train_ids(service)
    print(f"getTrainSchedule-latched periodic_updates queued: {queued}")
    assert queued == ["3901"]


# --- schedule_njt_batch_collection -----------------------------------------


@pytest.mark.asyncio
async def test_batch_collection_queues_when_not_latched(db_session):
    await _persist_journey(
        db_session, train_id="4001", last_updated_at=now_et() - timedelta(hours=1)
    )
    service = _make_scheduler(batch_size=50)

    with _scheduler_sessions_on(db_session):
        await service.schedule_njt_batch_collection(_discovery_result("4001"))

    queued = _batch_job_train_ids(service)
    print(f"unlatched batch collection queued: {queued}")
    assert queued == ["4001"]


@pytest.mark.asyncio
async def test_batch_collection_queues_nothing_while_latched(db_session):
    await _persist_journey(
        db_session, train_id="4001", last_updated_at=now_et() - timedelta(hours=1)
    )
    _latch_stop_list()
    service = _make_scheduler(batch_size=50)

    with _scheduler_sessions_on(db_session):
        await service.schedule_njt_batch_collection(_discovery_result("4001"))

    jobs = [job.id for job in service.scheduler.get_jobs()]
    print(f"latched batch collection jobs: {jobs}")
    assert jobs == []


# --- skip logging level ----------------------------------------------------


@asynccontextmanager
async def _njt_client_for(case: str, settings) -> AsyncIterator[object]:
    """The client a skip case sees.

    "quota" and "cooldown" use the real ``NJTransitClient`` with the
    process-wide latch or 5xx cooldown armed, so the real ``_make_request``
    raises before any request leaves the process. "real-upstream-error" needs
    NJT itself to fail, which no local state can produce, so it keeps the
    shared HTTP-error double from the #1827 freshness tests.
    """
    if case == "real-upstream-error":
        yield _UpstreamErrorNJTClient()
        return
    if case == "quota":
        _latch_stop_list()
    else:
        client_module._njt_cooldown_until = time.monotonic() + 60
    async with NJTransitClient(settings) as client:
        yield client


def _event_calls(mock, event: str) -> list:
    return [call for call in mock.call_args_list if call.args[:1] == (event,)]


@pytest.mark.parametrize(
    "case, expected_level",
    [
        ("quota", "debug"),
        ("cooldown", "debug"),
        ("real-upstream-error", "warning"),
    ],
)
@pytest.mark.asyncio
async def test_scheduler_skip_log_level(
    db_session, test_settings, case, expected_level
):
    """Skips that never called NJT are debug; real upstream failures stay warning."""
    await _persist_journey(
        db_session, train_id="4101", last_updated_at=now_et() - timedelta(hours=1)
    )
    service = scheduler_module.SchedulerService(test_settings)

    async with _njt_client_for(case, test_settings) as client:
        service.njt_client = client
        with (
            patch.object(scheduler_module.logger, "debug") as debug,
            patch.object(scheduler_module.logger, "warning") as warning,
        ):
            result = await service._collect_single_njt_journey_safe(
                "4101", now_et().date()
            )

    by_level = {
        "debug": _event_calls(debug, "train_upstream_error_skipped_sync"),
        "warning": _event_calls(warning, "train_upstream_error_skipped_sync"),
    }
    print(f"{case}: result={result} logged={by_level}")
    assert len(by_level[expected_level]) == 1
    other = "warning" if expected_level == "debug" else "debug"
    assert by_level[other] == []
    # The handling itself is unchanged: still an upstream error, still stamped.
    assert result is not None and result["error"] == "NJT upstream error"


@pytest.mark.parametrize(
    "case, expected_level",
    [
        ("quota", "debug"),
        ("cooldown", "debug"),
        ("real-upstream-error", "warning"),
    ],
)
@pytest.mark.asyncio
async def test_collector_skip_log_level(
    db_session, test_settings, case, expected_level
):
    journey = await _persist_journey(
        db_session, train_id="4201", last_updated_at=now_et() - timedelta(hours=1)
    )
    before = now_et()
    async with _njt_client_for(case, test_settings) as client:
        collector = JourneyCollector(client)
        with (
            patch.object(journey_module.logger, "debug") as debug,
            patch.object(journey_module.logger, "warning") as warning,
        ):
            await collector.collect_journey_details(db_session, journey)

    by_level = {
        "debug": _event_calls(debug, "train_upstream_error_skipped"),
        "warning": _event_calls(warning, "train_upstream_error_skipped"),
    }
    print(f"{case}: logged={by_level}")
    assert len(by_level[expected_level]) == 1
    other = "warning" if expected_level == "debug" else "debug"
    assert by_level[other] == []
    assert journey.last_updated_at >= before
    assert journey.api_error_count == 0
