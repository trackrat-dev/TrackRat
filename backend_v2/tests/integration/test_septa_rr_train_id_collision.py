"""
Integration tests (real Postgres) for issue #2087: SEPTA RR same-day train_id
collisions (5309P at 08:43 vs 5309 at 09:28 on the Media/Wawa line).

Covers both shapes of the collision:
1. GTFS ``trip_short_name`` distinguishes them (``5309P`` vs ``5309``) while
   ``trip_id`` shares the ``MED5309_`` prefix: collector preserves the suffix
   (``MED5309P`` vs ``MED5309``).
2. GTFS ``trip_short_name`` is identical (``MED5309`` for both): collector
   disambiguates the second run to ``MED5309_0928`` instead of overwriting
   08:43 (fabricating +45 min delay) or dropping 09:28 once 08:43 completes;
   ``_merge_departures`` leaves the 09:38 GTFS row visible while 08:51 is live
   or already departed under ``hide_departed=False``; and JIT refresh updates
   the right run without cross-contamination.
"""

from datetime import date, datetime, time
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from trackrat.collectors.septa_rr.client import (
    SeptaRailClient,
    SeptaRailStopUpdate,
    SeptaRailTripUpdate,
)
from trackrat.collectors.septa_rr.collector import SeptaRailCollector
from trackrat.models.database import (
    GTFSCalendar,
    GTFSRoute,
    GTFSStopTime,
    GTFSTrip,
    TrainJourney,
)
from trackrat.services.departure import DepartureService
from trackrat.services.gtfs import GTFSService
from trackrat.utils.time import ET

SERVICE_DATE = date(2026, 11, 29)  # Sunday — exact date of health check #2068
SUBURBAN = "SEPR90005"
THIRTIETH = "SEPR90004"
PENN_MED = "SEPR90406"
WAWA = "SEPR90300"

TRIP_EARLY = "MED5309_20261018_SID1"
TRIP_LATE = "MED5309_20261018_SID2"


async def _seed_two_5309_runs(
    db: AsyncSession,
    *,
    early_short_name: str,
    late_short_name: str,
) -> None:
    """Seed GTFS static rows for 08:43 (5309P) and 09:28 (5309) Wawa runs."""
    GTFSService._service_id_cache.clear()
    route = GTFSRoute(
        data_source="SEPTA_RR",
        route_id="MED",
        route_short_name="MED",
        route_long_name="Media/Wawa Line",
        route_color="4F758B",
    )
    db.add(route)
    await db.flush()

    db.add_all(
        [
            GTFSCalendar(
                data_source="SEPTA_RR",
                service_id=sid,
                monday=False,
                tuesday=False,
                wednesday=False,
                thursday=False,
                friday=False,
                saturday=False,
                sunday=True,
                start_date=date(2026, 10, 18),
                end_date=date(2026, 12, 31),
            )
            for sid in ("SID1", "SID2")
        ]
    )

    trip_early = GTFSTrip(
        data_source="SEPTA_RR",
        trip_id=TRIP_EARLY,
        route_id=route.id,
        service_id="SID1",
        trip_headsign="Wawa",
        train_id=early_short_name,
        direction_id=1,
    )
    trip_late = GTFSTrip(
        data_source="SEPTA_RR",
        trip_id=TRIP_LATE,
        route_id=route.id,
        service_id="SID2",
        trip_headsign="Wawa",
        train_id=late_short_name,
        direction_id=1,
    )
    db.add_all([trip_early, trip_late])
    await db.flush()

    early_stops = [
        (1, SUBURBAN, "08:43:00"),
        (2, THIRTIETH, "08:48:00"),
        (3, PENN_MED, "08:51:00"),
        (4, WAWA, "09:20:00"),
    ]
    late_stops = [
        (1, SUBURBAN, "09:28:00"),
        (2, THIRTIETH, "09:33:00"),
        (3, PENN_MED, "09:38:00"),
        (4, WAWA, "10:07:00"),
    ]
    for db_trip, stop_spec in ((trip_early, early_stops), (trip_late, late_stops)):
        for seq, station_code, hhmmss in stop_spec:
            db.add(
                GTFSStopTime(
                    trip_id=db_trip.id,
                    stop_sequence=seq,
                    gtfs_stop_id=station_code.removeprefix("SEPR"),
                    station_code=station_code,
                    arrival_time=hhmmss,
                    departure_time=hhmmss,
                )
            )
    await db.commit()


def _rt_trip(trip_id: str, delay_seconds: int = 0) -> SeptaRailTripUpdate:
    return SeptaRailTripUpdate(
        trip_id=trip_id,
        route_id="MED",
        direction_id=1,
        vehicle_label=None,
        stop_updates=[
            SeptaRailStopUpdate(
                stop_sequence=1,
                arrival_delay=delay_seconds,
                departure_delay=delay_seconds,
            )
        ],
    )


async def _load_journeys(db: AsyncSession) -> list[TrainJourney]:
    db.expire_all()
    result = await db.execute(
        select(TrainJourney)
        .where(TrainJourney.data_source == "SEPTA_RR")
        .options(selectinload(TrainJourney.stops))
        .order_by(TrainJourney.scheduled_departure)
    )
    return list(result.scalars().all())


@pytest.mark.asyncio
async def test_suffixed_5309p_and_5309_stay_distinct_in_collector_and_board(
    db_session: AsyncSession,
) -> None:
    """When GTFS trip_short_name carries '5309P' vs '5309', both runs produce
    distinct TrainJourney rows (MED5309P and MED5309), 5309P completing does
    not drop 5309, and /trains/departures with hide_departed=False returns both."""
    await _seed_two_5309_runs(
        db_session, early_short_name="5309P", late_short_name="5309"
    )

    client = AsyncMock(spec=SeptaRailClient)
    collector = SeptaRailCollector(client=client)
    departure_service = DepartureService()

    # 09:00 ET: both 5309P (08:43, on time) and 5309 (09:28, +2 min) are in the feed.
    t_0900 = ET.localize(datetime.combine(SERVICE_DATE, time(9, 0)))
    client.get_trip_updates.return_value = [
        _rt_trip(TRIP_EARLY, delay_seconds=0),
        _rt_trip(TRIP_LATE, delay_seconds=120),
    ]
    with patch("trackrat.collectors.septa_rr.collector.now_et", return_value=t_0900):
        stats_1 = await collector.collect(db_session)

    journeys = await _load_journeys(db_session)
    print(
        f"09:00 stats={stats_1} journeys="
        f"{[(j.train_id, j.scheduled_departure.astimezone(ET).strftime('%H:%M'), j.is_completed) for j in journeys]}"
    )
    assert [(j.train_id, j.scheduled_departure.astimezone(ET).strftime("%H:%M")) for j in journeys] == [
        ("MED5309P", "08:43"),
        ("MED5309", "09:28"),
    ]
    # 5309P's Penn Medicine stop must NOT have been overwritten with 5309's 09:38 time.
    early_pm = next(s for s in journeys[0].stops if s.station_code == PENN_MED)
    assert early_pm.updated_arrival.astimezone(ET) == ET.localize(
        datetime.combine(SERVICE_DATE, time(8, 51))
    )

    # At 09:00 ET, 5309P has departed Penn Medicine (08:51) but is still en
    # route to Wawa (09:20); hide_departed=False must return BOTH runs.
    with (
        patch("trackrat.services.departure.now_et", return_value=t_0900),
        patch("trackrat.services.gtfs.now_et", return_value=t_0900),
    ):
        board_0900 = await departure_service.get_departures(
            db_session,
            PENN_MED,
            None,
            date=SERVICE_DATE,
            hide_departed=False,
            data_sources=["SEPTA_RR"],
        )

    rows_0900 = [
        (d.train_id, d.departure.scheduled_time.astimezone(ET).strftime("%H:%M"), d.observation_type)
        for d in board_0900.departures
    ]
    print(f"09:00 Penn Medicine board (hide_departed=False): {rows_0900}")
    assert rows_0900 == [
        ("MED5309P", "08:51", "OBSERVED"),
        ("MED5309", "09:38", "OBSERVED"),
    ]

    # 09:25 ET: 5309P reaches Wawa (09:20) and completes; 5309 (+3 min) must keep updating.
    t_0925 = ET.localize(datetime.combine(SERVICE_DATE, time(9, 25)))
    client.get_trip_updates.return_value = [
        _rt_trip(TRIP_EARLY, delay_seconds=0),
        _rt_trip(TRIP_LATE, delay_seconds=180),
    ]
    with patch("trackrat.collectors.septa_rr.collector.now_et", return_value=t_0925):
        await collector.collect(db_session)

    # Next poll at 09:27 ET: 5309P is already completed; 5309 (+4 min) still updates.
    t_0927 = ET.localize(datetime.combine(SERVICE_DATE, time(9, 27)))
    client.get_trip_updates.return_value = [_rt_trip(TRIP_LATE, delay_seconds=240)]
    with patch("trackrat.collectors.septa_rr.collector.now_et", return_value=t_0927):
        stats_3 = await collector.collect(db_session)

    journeys = await _load_journeys(db_session)
    print(
        f"09:27 stats={stats_3} journeys="
        f"{[(j.train_id, j.is_completed, j.update_count) for j in journeys]}"
    )
    assert journeys[0].train_id == "MED5309P" and journeys[0].is_completed is True
    assert journeys[1].train_id == "MED5309" and journeys[1].is_completed is False
    late_pm = next(s for s in journeys[1].stops if s.station_code == PENN_MED)
    assert late_pm.updated_arrival.astimezone(ET) == ET.localize(
        datetime.combine(SERVICE_DATE, time(9, 42))
    )

    # At 09:27 ET (after 5309P completed at Wawa), 5309 must still be served live.
    with (
        patch("trackrat.services.departure.now_et", return_value=t_0927),
        patch("trackrat.services.gtfs.now_et", return_value=t_0927),
    ):
        board_0927 = await departure_service.get_departures(
            db_session,
            PENN_MED,
            None,
            date=SERVICE_DATE,
            hide_departed=False,
            data_sources=["SEPTA_RR"],
        )

    rows_0927 = [
        (d.train_id, d.departure.scheduled_time.astimezone(ET).strftime("%H:%M"), d.observation_type)
        for d in board_0927.departures
    ]
    print(f"09:27 Penn Medicine board (hide_departed=False): {rows_0927}")
    assert rows_0927 == [("MED5309", "09:38", "OBSERVED")]


@pytest.mark.asyncio
async def test_identical_gtfs_short_name_disambiguates_and_does_not_suppress_board(
    db_session: AsyncSession,
) -> None:
    """Even when GTFS lacks the 'P' suffix and labels both trips 'MED5309':
    - While only 08:43 is live, /trains/departures (hide_departed=False) still
      surfaces the 09:38 GTFS run (not suppressed by 08:51's primary key).
    - Once 09:28 enters the feed (even after 08:43 completes), the collector
      disambiguates it to MED5309_0928 instead of overwriting or dropping it.
    - JIT refresh updates MED5309_0928 without colliding with MED5309."""
    await _seed_two_5309_runs(
        db_session, early_short_name="MED5309", late_short_name="MED5309"
    )

    client = AsyncMock(spec=SeptaRailClient)
    collector = SeptaRailCollector(client=client)
    departure_service = DepartureService()

    # Step 1 (08:55 ET): only the 08:43 run has been observed (already departed Penn Med).
    t_0855 = ET.localize(datetime.combine(SERVICE_DATE, time(8, 55)))
    client.get_trip_updates.return_value = [_rt_trip(TRIP_EARLY, delay_seconds=0)]
    with patch("trackrat.collectors.septa_rr.collector.now_et", return_value=t_0855):
        await collector.collect(db_session)

    with (
        patch("trackrat.services.departure.now_et", return_value=t_0855),
        patch("trackrat.services.gtfs.now_et", return_value=t_0855),
    ):
        board_before = await departure_service.get_departures(
            db_session,
            PENN_MED,
            None,
            date=SERVICE_DATE,
            hide_departed=False,
            data_sources=["SEPTA_RR"],
        )

    rows_before = [
        (d.train_id, d.departure.scheduled_time.astimezone(ET).strftime("%H:%M"), d.observation_type)
        for d in board_before.departures
    ]
    print(f"08:55 Penn Medicine board: {rows_before}")
    assert rows_before == [
        ("MED5309", "08:51", "OBSERVED"),
        ("MED5309", "09:38", "SCHEDULED"),
    ]

    # Step 2 (09:25 ET): 08:43 completes at Wawa (09:20), then 09:28 appears in the feed.
    t_0925 = ET.localize(datetime.combine(SERVICE_DATE, time(9, 25)))
    client.get_trip_updates.return_value = [_rt_trip(TRIP_EARLY, delay_seconds=0)]
    with patch("trackrat.collectors.septa_rr.collector.now_et", return_value=t_0925):
        await collector.collect(db_session)

    journeys = await _load_journeys(db_session)
    assert len(journeys) == 1 and journeys[0].is_completed is True

    t_0927 = ET.localize(datetime.combine(SERVICE_DATE, time(9, 27)))
    client.get_trip_updates.return_value = [_rt_trip(TRIP_LATE, delay_seconds=120)]
    with patch("trackrat.collectors.septa_rr.collector.now_et", return_value=t_0927):
        stats_late = await collector.collect(db_session)

    journeys = await _load_journeys(db_session)
    print(
        f"09:27 stats={stats_late} journeys="
        f"{[(j.train_id, j.scheduled_departure.astimezone(ET).strftime('%H:%M'), j.is_completed) for j in journeys]}"
    )
    assert [j.train_id for j in journeys] == ["MED5309", "MED5309_0928"]
    assert journeys[0].is_completed is True
    assert journeys[1].is_completed is False

    # Step 3: JIT refresh on MED5309_0928 picks TRIP_LATE even when TRIP_EARLY is first.
    client.get_trip_updates.return_value = [
        _rt_trip(TRIP_EARLY, delay_seconds=0),
        _rt_trip(TRIP_LATE, delay_seconds=300),
    ]
    with patch("trackrat.collectors.septa_rr.collector.now_et", return_value=t_0927):
        await collector.collect_journey_details(db_session, journeys[1])
    await db_session.commit()

    journeys = await _load_journeys(db_session)
    late_pm = next(s for s in journeys[1].stops if s.station_code == PENN_MED)
    assert late_pm.updated_arrival.astimezone(ET) == ET.localize(
        datetime.combine(SERVICE_DATE, time(9, 43))
    )

    # Step 4: /trains/departures (hide_departed=False) at 09:27 returns the
    # disambiguated 09:38 run once 08:43 has completed (and does not duplicate
    # it with the static GTFS row).
    with (
        patch("trackrat.services.departure.now_et", return_value=t_0927),
        patch("trackrat.services.gtfs.now_et", return_value=t_0927),
    ):
        board_after = await departure_service.get_departures(
            db_session,
            PENN_MED,
            None,
            date=SERVICE_DATE,
            hide_departed=False,
            data_sources=["SEPTA_RR"],
        )

    rows_after = [
        (d.train_id, d.departure.scheduled_time.astimezone(ET).strftime("%H:%M"), d.observation_type)
        for d in board_after.departures
    ]
    print(f"09:27 Penn Medicine board: {rows_after}")
    assert rows_after == [("MED5309_0928", "09:38", "OBSERVED")]
