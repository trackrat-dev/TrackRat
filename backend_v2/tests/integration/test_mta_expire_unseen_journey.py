"""
Integration tests (real Postgres) for completion-on-expiry in the shared
GTFS-RT collectors (issue #2001, PR #2061 review).

``check_journey_completed`` only runs for trips still in the feed. Feeds drop a
trip when it reaches its terminal (NYCT does, and SUBWAY expires on the first
missed snapshot), so the last stored terminal estimate is often a minute or two
in the future. Since a future live estimate now outranks the timetable, nothing
would complete such a run, and the Live Activity end push (``is_completed or
is_cancelled``; ``is_expired`` is excluded on purpose) would never fire.
``expire_unseen_journey`` completes a dropped journey whose last live estimate
is within ``UNSEEN_COMPLETION_GRACE`` of now, and only expires the rest.
"""

from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

from trackrat.collectors.mta_common import (
    UNSEEN_COMPLETION_GRACE,
    expire_unseen_journey,
)
from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.utils.time import ET

NOW = ET.localize(datetime(2026, 11, 29, 8, 30))
SERVICE_DATE = date(2026, 11, 29)


async def _journey(
    session: AsyncSession,
    train_id: str,
    terminal_estimate: datetime | None,
    data_source: str = "SUBWAY",
    observed: bool = True,
) -> TrainJourney:
    """A three-stop run, scheduled to finish at 08:10, 15 min late at its origin.

    The origin and middle stop carry live times already in the past and the
    terminal carries ``terminal_estimate``; ``observed=False`` leaves every stop
    with no live time at all.
    """
    journey = TrainJourney(
        train_id=train_id,
        journey_date=SERVICE_DATE,
        data_source=data_source,
        observation_type="OBSERVED",
        line_code="1",
        destination="Terminal",
        origin_station_code="S101",
        terminal_station_code="S103",
        scheduled_departure=ET.localize(datetime(2026, 11, 29, 7, 50)),
        scheduled_arrival=ET.localize(datetime(2026, 11, 29, 8, 10)),
        is_completed=False,
        is_expired=False,
        is_cancelled=False,
        api_error_count=2,
    )
    session.add(journey)
    await session.flush()
    schedule = [
        ("S101", 1, datetime(2026, 11, 29, 7, 50), datetime(2026, 11, 29, 8, 5)),
        ("S102", 2, datetime(2026, 11, 29, 8, 0), datetime(2026, 11, 29, 8, 15)),
        ("S103", 3, datetime(2026, 11, 29, 8, 10), None),
    ]
    for code, seq, sched, live in schedule:
        live_et = terminal_estimate if seq == 3 else ET.localize(live)
        if not observed:
            live_et = None
        session.add(
            JourneyStop(
                journey_id=journey.id,
                journey_date=SERVICE_DATE,
                station_code=code,
                station_name=code,
                stop_sequence=seq,
                scheduled_arrival=ET.localize(sched),
                scheduled_departure=ET.localize(sched),
                actual_arrival=live_et,
                actual_departure=live_et,
                has_departed_station=False,
            )
        )
    await session.flush()
    return journey


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case, terminal_estimate, expect_completed",
    [
        # The review's failure case: dropped on arrival, estimate 2 min ahead.
        ("dropped_at_terminal", NOW + timedelta(minutes=2), True),
        ("estimate_already_passed", NOW - timedelta(minutes=3), True),
        ("grace_boundary", NOW + UNSEEN_COMPLETION_GRACE, True),
        # Dropped mid-route (or dropped and re-added at its origin, #1982):
        # still far from its terminal, so lost rather than finished.
        (
            "dropped_mid_route",
            NOW + UNSEEN_COMPLETION_GRACE + timedelta(seconds=1),
            False,
        ),
        ("dropped_far_out", NOW + timedelta(minutes=40), False),
    ],
)
async def test_unseen_journey_completes_only_near_its_last_estimate(
    db_session: AsyncSession,
    case: str,
    terminal_estimate: datetime,
    expect_completed: bool,
):
    journey = await _journey(db_session, f"T_{case}", terminal_estimate)

    with capture_logs() as entries:
        completed = await expire_unseen_journey(db_session, journey, NOW)
    await db_session.commit()
    logged = [e for e in entries if e["event"] == "mta_journey_completed_on_expiry"]

    print(
        f"{case}: now={NOW:%H:%M:%S} terminal_estimate={terminal_estimate:%H:%M:%S} "
        f"-> completed={journey.is_completed} expired={journey.is_expired} "
        f"actual_arrival={journey.actual_arrival}"
    )
    assert completed is expect_completed
    assert journey.is_completed is expect_completed
    # Expired either way: boards and congestion skip expired rows as before.
    assert journey.is_expired is True
    if expect_completed:
        assert journey.actual_arrival == terminal_estimate
        # The fields must reach the log record: as stdlib ``extra=`` they were
        # dropped, leaving a bare event name that can't be audited per trip.
        assert len(logged) == 1, logged
        assert logged[0]["train_id"] == f"T_{case}", logged
        assert logged[0]["data_source"] == "SUBWAY", logged
        # Read back from Postgres, so rendered in UTC: compare the instant.
        assert (
            datetime.fromisoformat(logged[0]["actual_arrival"]) == terminal_estimate
        ), logged
    else:
        assert logged == [], logged


@pytest.mark.asyncio
async def test_journey_with_no_live_estimate_is_only_expired(db_session: AsyncSession):
    """Rows whose stops never carried a live time cannot be judged finished."""
    journey = await _journey(db_session, "T_no_live", None, observed=False)

    completed = await expire_unseen_journey(db_session, journey, NOW)

    print(f"no_live: completed={journey.is_completed} expired={journey.is_expired}")
    assert completed is False
    assert journey.is_completed is False
    assert journey.is_expired is True


@pytest.mark.asyncio
async def test_estimate_compared_across_timezones(db_session: AsyncSession):
    """BART/Metra pass provider-local clocks; the comparison is instant-based."""
    pacific_now = NOW.astimezone(ZoneInfo("America/Los_Angeles"))
    journey = await _journey(
        db_session, "T_tz", NOW + timedelta(minutes=2), data_source="BART"
    )

    assert await expire_unseen_journey(db_session, journey, pacific_now) is True


# Every collector whose expiry pass shares mta_common.
UNSEEN_EXPIRY_COLLECTORS = ["lirr", "mnr", "subway", "bart", "mbta", "metra"]
COLLECTORS_DIR = Path(__file__).resolve().parents[2] / "src" / "trackrat" / "collectors"


@pytest.mark.parametrize("name", UNSEEN_EXPIRY_COLLECTORS)
def test_collector_expiry_passes_go_through_the_helper(name: str):
    """A raw ``is_expired = True`` in an expiry pass would skip completion and
    bring back the frozen Live Activity for that system."""
    source = (COLLECTORS_DIR / name / "collector.py").read_text()
    raw = [
        n
        for n, line in enumerate(source.splitlines(), 1)
        if "journey.is_expired = True" in line
    ]
    print(f"{name}: helper calls={source.count('expire_unseen_journey(')} raw={raw}")
    assert raw == [], f"{name}/collector.py sets is_expired directly at {raw}"
    assert "await expire_unseen_journey(session, journey, collection_start)" in source
