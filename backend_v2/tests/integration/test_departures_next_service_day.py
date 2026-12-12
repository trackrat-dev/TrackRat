"""Regression for issue #1997: tonight's trips filed under tomorrow's service.

LIRR's static GTFS files its after-midnight eastbound Penn Station trips under
the *next* service date with times like ``00:24:00``, not under today as
``24:24:00`` (confirmed against the live feed: today's service ends Penn →
Jamaica at 23:57, tomorrow's begins 00:10). The same-day GTFS merge in
``DepartureService.get_departures`` only queried today's active services, so
the board — and trip-search leg 2, which reuses it — stopped at the last
pre-midnight train even though the window runs to 02:00 tomorrow.

The merge now also reads the next service day, up to
``NEXT_SERVICE_DAY_OVERLAP`` past midnight (and never beyond ``time_to``).
"""

from datetime import date, datetime, time, timedelta
from unittest.mock import patch

import pytest

from trackrat.models.database import (
    GTFSCalendar,
    GTFSRoute,
    GTFSStopTime,
    GTFSTrip,
)
from trackrat.services.departure import DepartureService
from trackrat.services.gtfs import GTFSService
from trackrat.utils.time import ET

TODAY = date(2026, 11, 24)
TOMORROW = TODAY + timedelta(days=1)
FROM_CODE = "NY"
TO_CODE = "JAM"

# (train number, service id, GTFS departure time at Penn)
SCHEDULE = [
    ("1001", "TODAY", "22:30:00"),  # tonight, filed under today
    ("1002", "TOMORROW", "00:24:00"),  # tonight after midnight, filed under tomorrow
    ("1003", "TOMORROW", "01:52:00"),  # last train inside the 02:00 overlap
    ("1004", "TOMORROW", "02:30:00"),  # past the overlap: tomorrow's service
    ("1005", "TOMORROW", "06:00:00"),  # tomorrow morning: must stay off tonight
]


def _plus_minutes(gtfs_time: str, minutes: int) -> str:
    h, m, s = (int(part) for part in gtfs_time.split(":"))
    total = h * 60 + m + minutes
    return f"{total // 60:02d}:{total % 60:02d}:{s:02d}"


async def _seed(db) -> None:
    route = GTFSRoute(
        data_source="LIRR",
        route_id="1",
        route_short_name="",
        route_long_name="Babylon Branch",
        route_color="00985F",
    )
    db.add(route)
    for service_id, day in (("TODAY", TODAY), ("TOMORROW", TOMORROW)):
        db.add(
            GTFSCalendar(
                data_source="LIRR",
                service_id=service_id,
                monday=True,
                tuesday=True,
                wednesday=True,
                thursday=True,
                friday=True,
                saturday=True,
                sunday=True,
                start_date=day,
                end_date=day,
            )
        )
    await db.flush()

    for train_number, service_id, dep in SCHEDULE:
        trip = GTFSTrip(
            data_source="LIRR",
            trip_id=f"GO103_26_{train_number}",
            route_id=route.id,
            service_id=service_id,
            trip_headsign="Babylon",
            train_id=train_number,
            direction_id=0,
        )
        db.add(trip)
        await db.flush()
        for seq, code, stop_time in (
            (1, FROM_CODE, dep),
            (2, TO_CODE, _plus_minutes(dep, 20)),
        ):
            db.add(
                GTFSStopTime(
                    trip_id=trip.id,
                    stop_sequence=seq,
                    gtfs_stop_id=code,
                    station_code=code,
                    arrival_time=stop_time,
                    departure_time=stop_time,
                )
            )
    await db.flush()


async def _board(db, now: datetime, time_to: datetime | None = None):
    GTFSService._service_id_cache.clear()
    with patch("trackrat.services.departure.now_et", return_value=now):
        response = await DepartureService().get_departures(
            db,
            from_station=FROM_CODE,
            to_station=TO_CODE,
            time_to=time_to,
            data_sources=["LIRR"],
            limit=50,
        )
    rows = [
        (d.train_id, d.journey_date, d.departure.scheduled_time)
        for d in response.departures
    ]
    print(f"now={now.isoformat()} time_to={time_to} rows={rows}")
    return response.departures


@pytest.mark.asyncio
async def test_tonight_board_includes_trips_filed_under_tomorrow(db_session):
    await _seed(db_session)
    departures = await _board(
        db_session, ET.localize(datetime.combine(TODAY, time(22, 0)))
    )

    assert [d.train_id for d in departures] == ["L1001", "L1002", "L1003"], (
        "Tonight's board must continue past midnight into trips filed under "
        "tomorrow's service, and stop at the 02:00 overlap end"
    )
    after_midnight = departures[1]
    assert after_midnight.journey_date == TOMORROW
    assert after_midnight.departure.scheduled_time == ET.localize(
        datetime.combine(TOMORROW, time(0, 24))
    )
    assert after_midnight.arrival is not None
    assert after_midnight.arrival.scheduled_time == ET.localize(
        datetime.combine(TOMORROW, time(0, 44))
    )


@pytest.mark.asyncio
async def test_next_service_day_respects_shorter_time_to(db_session):
    await _seed(db_session)
    departures = await _board(
        db_session,
        ET.localize(datetime.combine(TODAY, time(22, 0))),
        time_to=ET.localize(datetime.combine(TOMORROW, time(1, 0))),
    )

    assert [d.train_id for d in departures] == [
        "L1001",
        "L1002",
    ], "Next-service-day trips past the caller's time_to must not be merged"


@pytest.mark.asyncio
async def test_board_after_todays_last_trip_is_not_empty(db_session):
    """The issue's symptom: once today's service has run out (22:30 departed),
    the board was empty until morning. It must show the after-midnight trips,
    and still not tomorrow's 02:30 / 06:00 service."""
    await _seed(db_session)
    departures = await _board(
        db_session, ET.localize(datetime.combine(TODAY, time(23, 0)))
    )

    assert [d.train_id for d in departures] == ["L1002", "L1003"]
    assert all(d.journey_date == TOMORROW for d in departures)


@pytest.mark.asyncio
async def test_next_service_day_query_is_bounded_in_sql(db_session):
    """Issue #2070: the next-service-day read must stop at ``time_to`` in SQL.

    Unbounded, it returned tomorrow's first ``limit`` trips on every board all
    day and the merge discarded all but the few before 02:00, slowing every
    board's GTFS merge 2.3-2.8x. Query the GTFS service directly so a Python
    post-filter cannot hide an unbounded read.
    """
    await _seed(db_session)
    GTFSService._service_id_cache.clear()
    overlap_end = ET.localize(datetime.combine(TOMORROW, time(2, 0)))

    response = await GTFSService().get_scheduled_departures(
        db=db_session,
        from_station=FROM_CODE,
        to_station=TO_CODE,
        target_date=TOMORROW,
        limit=200,
        data_sources=["LIRR"],
        time_from=ET.localize(datetime.combine(TODAY, time(22, 0))),
        time_to=overlap_end,
    )
    rows = [(d.train_id, d.departure.scheduled_time) for d in response.departures]
    print(f"bounded next-day rows={rows}")

    assert [d.train_id for d in response.departures] == [
        "L1002",
        "L1003",
    ], "Tomorrow's 02:30 and 06:00 trips are past time_to and must not be read"
    assert all(d.departure.scheduled_time < overlap_end for d in response.departures)


@pytest.mark.asyncio
async def test_time_to_before_service_day_start_returns_nothing(db_session):
    """A ``time_to`` at or before the service day's midnight admits no row of
    that day; it must not be read as "no bound" (which is what the lower-bound
    cutoff helper returns for such a time)."""
    await _seed(db_session)
    GTFSService._service_id_cache.clear()

    response = await GTFSService().get_scheduled_departures(
        db=db_session,
        from_station=FROM_CODE,
        to_station=TO_CODE,
        target_date=TOMORROW,
        data_sources=["LIRR"],
        time_to=ET.localize(datetime.combine(TOMORROW, time(0, 0))),
    )
    print(f"rows={[d.train_id for d in response.departures]}")

    assert response.departures == []


@pytest.mark.asyncio
async def test_next_service_day_skipped_when_today_fills_limit(db_session):
    """Issue #2084: skip the next_service_day GTFS query when today's surviving
    pre-midnight departures already fill ``limit``."""
    await _seed(db_session)
    # Add a second pre-midnight trip on TODAY so limit=2 is met before midnight.
    route = (
        await db_session.execute(
            GTFSRoute.__table__.select().where(GTFSRoute.data_source == "LIRR")
        )
    ).first()
    assert route is not None
    extra = GTFSTrip(
        data_source="LIRR",
        trip_id="GO103_26_1001b",
        route_id=route.id,
        service_id="TODAY",
        trip_headsign="Babylon",
        train_id="1001b",
        direction_id=0,
    )
    db_session.add(extra)
    await db_session.flush()
    for seq, code, stop_time in (
        (1, FROM_CODE, "23:15:00"),
        (2, TO_CODE, "23:35:00"),
    ):
        db_session.add(
            GTFSStopTime(
                trip_id=extra.id,
                stop_sequence=seq,
                gtfs_stop_id=code,
                station_code=code,
                arrival_time=stop_time,
                departure_time=stop_time,
            )
        )
    await db_session.flush()

    queried_dates: list[date] = []
    orig_get_scheduled = GTFSService.get_scheduled_departures

    async def spy_get_scheduled(self, *args, **kwargs):
        queried_dates.append(kwargs["target_date"])
        return await orig_get_scheduled(self, *args, **kwargs)

    now = ET.localize(datetime.combine(TODAY, time(22, 0)))
    GTFSService._service_id_cache.clear()
    with (
        patch("trackrat.services.departure.now_et", return_value=now),
        patch.object(GTFSService, "get_scheduled_departures", spy_get_scheduled),
    ):
        response = await DepartureService().get_departures(
            db_session,
            from_station=FROM_CODE,
            to_station=TO_CODE,
            data_sources=["LIRR"],
            limit=2,
        )

    print(
        f"queried_dates={queried_dates} "
        f"returned={[d.train_id for d in response.departures]}"
    )
    assert queried_dates == [TODAY], (
        "next_service_day must not be queried when today's surviving "
        "pre-midnight departures already fill limit"
    )
    assert [d.train_id for d in response.departures] == ["L1001", "L1001b"]


@pytest.mark.asyncio
async def test_next_service_day_still_queried_when_stale_filter_drops_below_limit(
    db_session,
):
    """If today's raw rows meet ``limit`` only because of a stale SCHEDULED
    train that ``_filter_stale_scheduled_trains`` will drop, next_service_day
    must still be queried so the response fills ``limit``."""
    await _seed(db_session)
    # At 22:28, L1001 (22:30) is inside LIRR's 5-min stale visibility threshold
    # and will be filtered out, leaving 0 surviving pre-midnight rows (< limit=1).
    queried_calls: list[tuple[date, datetime | None]] = []
    orig_get_scheduled = GTFSService.get_scheduled_departures

    async def spy_get_scheduled(self, *args, **kwargs):
        queried_calls.append((kwargs["target_date"], kwargs.get("time_to")))
        return await orig_get_scheduled(self, *args, **kwargs)

    now = ET.localize(datetime.combine(TODAY, time(22, 28)))
    GTFSService._service_id_cache.clear()
    with (
        patch("trackrat.services.departure.now_et", return_value=now),
        patch.object(GTFSService, "get_scheduled_departures", spy_get_scheduled),
    ):
        response = await DepartureService().get_departures(
            db_session,
            from_station=FROM_CODE,
            to_station=TO_CODE,
            data_sources=["LIRR"],
            limit=1,
        )

    print(
        f"queried_calls={queried_calls} "
        f"returned={[d.train_id for d in response.departures]}"
    )
    assert queried_calls == [
        (TODAY, None),
        (TOMORROW, ET.localize(datetime.combine(TOMORROW, time(2, 0)))),
    ]
    assert [d.train_id for d in response.departures] == ["L1002"]


@pytest.mark.asyncio
async def test_path_cutoff_not_queried_without_path_candidates_and_logs_gtfs_merge_ms(
    db_session, caplog
):
    """Issue #2084: unscoped boards at non-PATH stations must not run
    ``_get_path_cutoff_time``, and ``departures_query_complete`` must log
    ``gtfs_merge_ms``."""
    await _seed(db_session)
    now = ET.localize(datetime.combine(TODAY, time(22, 0)))
    GTFSService._service_id_cache.clear()

    service = DepartureService()
    cutoff_called = False
    orig_cutoff = service._get_path_cutoff_time

    async def spy_cutoff(*args, **kwargs):
        nonlocal cutoff_called
        cutoff_called = True
        return await orig_cutoff(*args, **kwargs)

    caplog.clear()
    with (
        patch("trackrat.services.departure.now_et", return_value=now),
        patch.object(service, "_get_path_cutoff_time", side_effect=spy_cutoff),
    ):
        response = await service.get_departures(
            db_session,
            from_station=FROM_CODE,
            to_station=TO_CODE,
            data_sources=None,
            limit=50,
        )

    assert [d.train_id for d in response.departures] == ["L1001", "L1002", "L1003"]
    assert (
        not cutoff_called
    ), "_get_path_cutoff_time must not run when no PATH GTFS candidates exist"
    complete_logs = [
        rec.getMessage()
        for rec in caplog.records
        if "departures_query_complete" in rec.getMessage()
    ]
    print(f"departures_query_complete logs={complete_logs}")
    assert complete_logs, "Expected departures_query_complete log entry"
    assert "gtfs_merge_ms" in complete_logs[-1]
    assert "gtfs_next_day_ms" in complete_logs[-1]


@pytest.mark.asyncio
async def test_to_station_exists_in_sql_avoids_branch_cap_truncation(db_session):
    """Issue #2084: pushing ``to_station`` into the SQL ``EXISTS`` clause keeps
    non-matching hub branches from consuming the 250-row cap before Python
    filters ``to_station``."""
    route = GTFSRoute(
        data_source="LIRR",
        route_id="9",
        route_short_name="",
        route_long_name="Port Washington Branch",
        route_color="C60C30",
    )
    db_session.add(route)
    db_session.add(
        GTFSCalendar(
            data_source="LIRR",
            service_id="TODAY",
            monday=True,
            tuesday=True,
            wednesday=True,
            thursday=True,
            friday=True,
            saturday=True,
            sunday=True,
            start_date=TODAY,
            end_date=TODAY,
        )
    )
    await db_session.flush()

    # Seed 255 earlier trips departing NY for Flushing (FLS), NOT Jamaica (JAM),
    # followed by 1 later trip departing NY for Jamaica (JAM).
    for idx in range(255):
        dep_minutes = 6 * 60 + idx * 2
        dep_time = f"{dep_minutes // 60:02d}:{dep_minutes % 60:02d}:00"
        arr_time = f"{(dep_minutes + 15) // 60:02d}:{(dep_minutes + 15) % 60:02d}:00"
        trip = GTFSTrip(
            data_source="LIRR",
            trip_id=f"PW_{idx}",
            route_id=route.id,
            service_id="TODAY",
            trip_headsign="Port Washington",
            train_id=f"4{idx:03d}",
            direction_id=0,
        )
        db_session.add(trip)
        await db_session.flush()
        db_session.add_all(
            [
                GTFSStopTime(
                    trip_id=trip.id,
                    stop_sequence=1,
                    gtfs_stop_id="NY",
                    station_code="NY",
                    arrival_time=dep_time,
                    departure_time=dep_time,
                ),
                GTFSStopTime(
                    trip_id=trip.id,
                    stop_sequence=2,
                    gtfs_stop_id="FLS",
                    station_code="FLS",
                    arrival_time=arr_time,
                    departure_time=arr_time,
                ),
            ]
        )

    target_trip = GTFSTrip(
        data_source="LIRR",
        trip_id="JAM_AFTER_CAP",
        route_id=route.id,
        service_id="TODAY",
        trip_headsign="Jamaica",
        train_id="9999",
        direction_id=0,
    )
    db_session.add(target_trip)
    await db_session.flush()
    db_session.add_all(
        [
            GTFSStopTime(
                trip_id=target_trip.id,
                stop_sequence=1,
                gtfs_stop_id="NY",
                station_code="NY",
                arrival_time="18:00:00",
                departure_time="18:00:00",
            ),
            GTFSStopTime(
                trip_id=target_trip.id,
                stop_sequence=2,
                gtfs_stop_id="JAM",
                station_code="JAM",
                arrival_time="18:20:00",
                departure_time="18:20:00",
            ),
        ]
    )
    await db_session.flush()

    GTFSService._service_id_cache.clear()
    response = await GTFSService().get_scheduled_departures(
        db=db_session,
        from_station="NY",
        to_station="JAM",
        target_date=TODAY,
        limit=50,
        data_sources=["LIRR"],
    )
    print(f"returned={[d.train_id for d in response.departures]}")
    assert [d.train_id for d in response.departures] == ["L9999"]
