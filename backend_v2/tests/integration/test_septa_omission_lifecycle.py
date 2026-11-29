"""PostgreSQL coverage for SEPTA presence and omission reconciliation."""

from datetime import date, datetime, time, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from trackrat.collectors.mta_common import UNSEEN_COMPLETION_GRACE
from trackrat.collectors.septa_common import (
    OMISSION_EXPIRY_THRESHOLD,
    reconcile_journey_omissions,
)
from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.utils.time import ET

# ``reconcile_journey_omissions`` reads the service day from ``now``; noon keeps
# ``now.date()`` equal to the ``date.today()`` the fixtures file journeys under.
NOW = ET.localize(datetime.combine(date.today(), time(12)))


def _journey(data_source: str, train_id: str, **overrides) -> TrainJourney:
    departure = ET.localize(datetime.combine(date.today(), datetime.min.time()))
    values = {
        "train_id": train_id,
        "journey_date": date.today(),
        "line_code": "SEPTA-TEST",
        "line_name": "SEPTA Test",
        "line_color": "#4F758B",
        "destination": "Destination",
        "origin_station_code": "ORIGIN",
        "terminal_station_code": "TERMINAL",
        "data_source": data_source,
        "observation_type": "OBSERVED",
        "scheduled_departure": departure,
        "scheduled_arrival": departure + timedelta(hours=1),
        "api_error_count": 0,
        "is_expired": False,
        "is_completed": False,
        "is_cancelled": False,
    }
    values.update(overrides)
    return TrainJourney(**values)


@pytest.mark.asyncio
@pytest.mark.parametrize("data_source", ["SEPTA_METRO", "SEPTA_RR"])
async def test_reconciliation_persists_lifecycle_policy(
    db_session: AsyncSession, data_source: str
) -> None:
    recovering = _journey(data_source, "recovering", api_error_count=3, is_expired=True)
    streak = _journey(data_source, "streak", api_error_count=2)
    interrupted = _journey(data_source, "interrupted", api_error_count=1)
    completed = _journey(
        data_source,
        "completed",
        api_error_count=3,
        is_expired=True,
        is_completed=True,
    )
    cancelled = _journey(
        data_source,
        "cancelled",
        api_error_count=3,
        is_expired=True,
        is_cancelled=True,
    )
    unrelated_expiry = _journey(
        data_source, "unrelated", api_error_count=1, is_expired=True
    )
    previous_day_same_number = _journey(
        data_source,
        "recovering",
        journey_date=date.today() - timedelta(days=1),
        api_error_count=1,
    )
    unresolved_previous_day = _journey(
        data_source,
        "unresolved",
        journey_date=date.today() - timedelta(days=1),
        api_error_count=1,
    )
    db_session.add_all(
        [
            recovering,
            streak,
            interrupted,
            completed,
            cancelled,
            unrelated_expiry,
            previous_day_same_number,
            unresolved_previous_day,
        ]
    )
    await db_session.commit()

    expired = await reconcile_journey_omissions(
        db_session,
        data_source,
        NOW,
        {
            ("recovering", date.today()),
            ("interrupted", date.today()),
            ("completed", date.today()),
            ("cancelled", date.today()),
            ("unrelated", date.today()),
        },
        {"unresolved"},
    )
    await db_session.commit()

    assert expired == 1
    assert recovering.api_error_count == 0
    assert recovering.is_expired is False
    assert streak.api_error_count == 3
    assert streak.is_expired is True
    assert interrupted.api_error_count == 0
    assert interrupted.is_expired is False
    assert completed.api_error_count == 3
    assert completed.is_expired is True
    assert cancelled.api_error_count == 3
    assert cancelled.is_expired is True
    assert unrelated_expiry.api_error_count == 0
    assert unrelated_expiry.is_expired is True
    assert previous_day_same_number.api_error_count == 2
    assert previous_day_same_number.is_expired is False
    assert unresolved_previous_day.api_error_count == 1
    assert unresolved_previous_day.is_expired is False

    await reconcile_journey_omissions(
        db_session, data_source, NOW, {("interrupted", date.today())}
    )
    await db_session.commit()

    assert interrupted.api_error_count == 0
    await reconcile_journey_omissions(db_session, data_source, NOW, set())
    await db_session.commit()
    assert interrupted.api_error_count == 1
    assert interrupted.is_expired is False


async def _journey_with_terminal_estimate(
    session: AsyncSession, data_source: str, train_id: str, terminal_estimate: datetime
) -> TrainJourney:
    """A running two-stop trip whose last live estimate is ``terminal_estimate``.

    SEPTA collectors store each stop's delay-adjusted estimate in its actual
    columns (as ``resolve_arrivals`` does), so the terminal's actual times are
    its live estimate. The terminal has not been reached.
    """
    journey = _journey(data_source, train_id)
    session.add(journey)
    await session.flush()
    for code, seq, live, departed in [
        ("ORIGIN", 1, NOW - timedelta(minutes=30), True),
        ("TERMINAL", 2, terminal_estimate, False),
    ]:
        session.add(
            JourneyStop(
                journey_id=journey.id,
                journey_date=journey.journey_date,
                station_code=code,
                station_name=code,
                stop_sequence=seq,
                scheduled_arrival=live - timedelta(minutes=8),
                scheduled_departure=live - timedelta(minutes=8),
                actual_arrival=live,
                actual_departure=live,
                has_departed_station=departed,
            )
        )
    await session.commit()
    return journey


@pytest.mark.asyncio
@pytest.mark.parametrize("data_source", ["SEPTA_METRO", "SEPTA_RR"])
async def test_trip_dropped_near_its_terminal_completes_on_omission_expiry(
    db_session: AsyncSession, data_source: str
) -> None:
    """SEPTA drops many trips 0.5-4 min before their terminal estimate (issue
    #2001: MED5333, WAR4438, TRE1720 on 2026-11-29). With a future estimate no
    longer schedule-inferred, omission expiry is the only place left to complete
    them; ``is_expired`` alone never ends the Live Activity."""
    near = await _journey_with_terminal_estimate(
        db_session, data_source, "near_terminal", NOW + timedelta(minutes=2)
    )
    # PAO9535: dropped 25 min before its terminal estimate, 10 stops to go.
    far = await _journey_with_terminal_estimate(
        db_session, data_source, "mid_route", NOW + timedelta(minutes=25)
    )
    edge = await _journey_with_terminal_estimate(
        db_session,
        data_source,
        "past_grace",
        NOW + UNSEEN_COMPLETION_GRACE + timedelta(seconds=1),
    )
    present = await _journey_with_terminal_estimate(
        db_session, data_source, "still_in_feed", NOW + timedelta(minutes=2)
    )
    still_listed = {("still_in_feed", date.today())}

    for snapshot in range(1, OMISSION_EXPIRY_THRESHOLD + 1):
        expired = await reconcile_journey_omissions(
            db_session, data_source, NOW, still_listed
        )
        await db_session.commit()
        for j in (near, far, edge, present):
            print(
                f"{data_source} snapshot {snapshot}: {j.train_id} "
                f"omissions={j.api_error_count} expired={j.is_expired} "
                f"completed={j.is_completed} actual_arrival={j.actual_arrival}"
            )
        if snapshot < OMISSION_EXPIRY_THRESHOLD:
            assert expired == 0
            assert not near.is_completed, "one missed snapshot must not end a run"

    assert expired == 3
    assert near.is_expired is True
    assert near.is_completed is True
    assert near.actual_arrival == NOW + timedelta(minutes=2)
    assert far.is_expired is True
    assert far.is_completed is False, "a trip lost mid-route has not finished"
    assert edge.is_expired is True
    assert edge.is_completed is False
    assert present.api_error_count == 0
    assert present.is_expired is False
    assert present.is_completed is False


@pytest.mark.asyncio
async def test_trip_completed_on_omission_stays_completed_if_it_reappears(
    db_session: AsyncSession,
) -> None:
    """Completion is final, as for the MTA collectors: within the grace window a
    reappearing trip is at its terminal, and ``mark_journey_present`` leaves
    completed journeys alone."""
    journey = await _journey_with_terminal_estimate(
        db_session, "SEPTA_RR", "reappears", NOW + timedelta(minutes=2)
    )
    for _ in range(OMISSION_EXPIRY_THRESHOLD):
        await reconcile_journey_omissions(db_session, "SEPTA_RR", NOW, set())
    await db_session.commit()
    assert journey.is_completed is True

    await reconcile_journey_omissions(
        db_session, "SEPTA_RR", NOW, {("reappears", date.today())}
    )
    await db_session.commit()

    print(
        f"reappeared: completed={journey.is_completed} expired={journey.is_expired} "
        f"omissions={journey.api_error_count}"
    )
    assert journey.is_completed is True
    assert journey.is_expired is True
