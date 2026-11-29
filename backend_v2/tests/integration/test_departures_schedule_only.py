"""`schedule_only` serves the GTFS timetable for today (issue #2017).

The E2E suite skips weekday-only routes on days without weekday service. The
weekend half of that is a clock check; the holiday half needs the backend to
answer "does the timetable run trains on this pair today?". Today's live board
cannot: it carries GTFS trips only from now onward, so an empty board at night
looks the same as a holiday. `schedule_only=true` forces the future-date GTFS
path for any date.

NJT ships no calendar.txt, only calendar_dates.txt additions per service day,
so the fixture models Thanksgiving 2026 the way NJT does: the weekday service
is simply not added on 2026-11-26.
"""

from datetime import date, datetime, time
from unittest.mock import patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from trackrat.api.trains import get_departures
from trackrat.models.database import (
    GTFSCalendarDate,
    GTFSRoute,
    GTFSStopTime,
    GTFSTrip,
)
from trackrat.services.gtfs import GTFSService
from trackrat.utils.time import ET

WEEKDAY = date(2026, 11, 25)
THANKSGIVING = date(2026, 11, 26)


async def _seed_weekday_only_trip(db: AsyncSession) -> None:
    """One Hoboken -> Dover trip, added on WEEKDAY but not on THANKSGIVING."""
    route = GTFSRoute(
        data_source="NJT",
        route_id="ME",
        route_short_name="ME",
        route_long_name="Morris & Essex Line",
        route_color="00A94F",
    )
    db.add(route)
    await db.flush()
    db.add(
        GTFSCalendarDate(
            data_source="NJT", service_id="WKDY", date=WEEKDAY, exception_type=1
        )
    )
    trip = GTFSTrip(
        data_source="NJT",
        trip_id="ME-6611",
        route_id=route.id,
        service_id="WKDY",
        trip_headsign="Dover",
        train_id="6611",
        direction_id=0,
    )
    db.add(trip)
    await db.flush()
    db.add_all(
        [
            GTFSStopTime(
                trip_id=trip.id,
                stop_sequence=1,
                gtfs_stop_id="HB",
                station_code="HB",
                arrival_time="06:00:00",
                departure_time="06:00:00",
            ),
            GTFSStopTime(
                trip_id=trip.id,
                stop_sequence=2,
                gtfs_stop_id="DV",
                station_code="DV",
                arrival_time="07:30:00",
                departure_time="07:30:00",
            ),
        ]
    )
    await db.flush()


async def _timetable(db: AsyncSession, today: date, now_hour: int) -> list[str]:
    """Train ids the endpoint serves for today's HB->DV timetable."""
    fixed_now = ET.localize(datetime.combine(today, time(now_hour)))
    with patch("trackrat.services.departure.now_et", return_value=fixed_now):
        response = await get_departures(
            from_station="HB",
            to_station="DV",
            date=today,
            time_from=None,
            time_to=None,
            hide_departed=False,
            data_sources="NJT",
            lines=None,
            limit=1,
            schedule_only=True,
            db=db,
        )
    train_ids = [d.train_id for d in response.departures]
    print(f"{today} at {now_hour:02d}:00 ET -> {train_ids}")
    return train_ids


@pytest.mark.asyncio
async def test_schedule_only_serves_todays_timetable_including_departed_trains(
    db_session: AsyncSession,
) -> None:
    """At 21:00 the 06:00 train is long gone, yet the timetable still lists it.

    That is what separates "the pair ran today" from "no service today": the
    live board at this hour would hold nothing either way.
    """
    GTFSService._service_id_cache.clear()
    await _seed_weekday_only_trip(db_session)

    assert await _timetable(db_session, WEEKDAY, now_hour=21) == ["6611"]


@pytest.mark.asyncio
async def test_schedule_only_is_empty_on_a_holiday_without_weekday_service(
    db_session: AsyncSession,
) -> None:
    """Thanksgiving mid-morning: the weekday service isn't added, so 0 trips."""
    GTFSService._service_id_cache.clear()
    await _seed_weekday_only_trip(db_session)

    assert await _timetable(db_session, THANKSGIVING, now_hour=9) == []
