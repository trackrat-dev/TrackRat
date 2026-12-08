"""
Real-PostgreSQL tests for the time_line_code level's time-of-day comparison.

asyncpg returns timestamptz as UTC-aware, and that is what /predictions/track
passes to predict_track as scheduled_departure. _get_time_line_distribution
used to read .hour off it directly (UTC) while the SQL side extracted the hour
in the session's zone (America/New_York in production), so an 08:30 ET
departure was matched against ~13:30 ET history. Both sides now compare
Eastern wall-clock time, independent of the session's zone (found in #2077).
"""

from datetime import UTC, date, datetime, time, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from trackrat.db.partitioning import ensure_future_partitions
from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.services.historical_track_predictor import (
    MIN_TIME_LINE_RECORDS,
    HistoricalTrackPredictor,
)
from trackrat.utils.time import ET, now_et


def _et(day: date, hour: int, minute: int) -> datetime:
    return ET.localize(datetime.combine(day, time(hour, minute)))


async def _seed_gct_departure(
    db: AsyncSession, *, train_id: str, scheduled_departure: datetime, track: str
) -> None:
    journey_date = scheduled_departure.date()
    journey = TrainJourney(
        train_id=train_id,
        journey_date=journey_date,
        line_code="NH",
        destination="New Haven",
        origin_station_code="GCT",
        terminal_station_code="NHV",
        data_source="MNR",
        scheduled_departure=scheduled_departure,
    )
    db.add(journey)
    await db.flush()
    db.add(
        JourneyStop(
            journey_id=journey.id,
            journey_date=journey_date,
            station_code="GCT",
            station_name="Grand Central Terminal",
            stop_sequence=1,
            scheduled_departure=scheduled_departure,
            track=track,
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("session_time_zone", ["America/New_York", "UTC"])
async def test_utc_aware_departure_matches_eastern_time_of_day_history(
    db_session: AsyncSession, session_time_zone: str
) -> None:
    """An 08:30 ET departure passed as 13:30Z must match 08:30 ET history
    (track 36) and not 13:30 ET history (track 37), whatever the session zone."""
    today = now_et().date()
    await ensure_future_partitions(
        db_session, reference_date=today - timedelta(days=MIN_TIME_LINE_RECORDS + 5)
    )
    for offset in range(1, MIN_TIME_LINE_RECORDS + 1):
        day = today - timedelta(days=offset)
        await _seed_gct_departure(
            db_session,
            train_id=f"AM{offset}",
            scheduled_departure=_et(day, 8, 30),
            track="36",
        )
        await _seed_gct_departure(
            db_session,
            train_id=f"PM{offset}",
            scheduled_departure=_et(day, 13, 30),
            track="37",
        )
    await db_session.commit()

    scheduled_utc = _et(today, 8, 30).astimezone(UTC)
    assert scheduled_utc.hour == 13, f"fixture must carry a UTC hour: {scheduled_utc}"

    await db_session.execute(text(f"SET TIME ZONE '{session_time_zone}'"))
    try:
        dist = await HistoricalTrackPredictor()._get_time_line_distribution(
            db_session, "GCT", "NH", scheduled_utc
        )
    finally:
        await db_session.execute(text("RESET TIME ZONE"))

    print(f"session zone={session_time_zone} scheduled={scheduled_utc} dist={dist}")
    assert dist is not None, "08:30 ET departure matched no time-of-day history"
    assert dist["track_probabilities"] == {"36": 1.0}, (
        "expected only the 08:30 ET history (track 36); track 37 means the "
        f"comparison used the UTC hour: {dist}"
    )
    assert dist["total_records"] == MIN_TIME_LINE_RECORDS
