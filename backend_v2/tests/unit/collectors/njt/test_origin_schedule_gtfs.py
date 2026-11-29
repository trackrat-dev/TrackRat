"""NJT origin schedule resolved from GTFS when SCHED_DEP_DATE is absent (#2041).

getTrainStopList often omits SCHED_DEP_DATE at the origin, and the origin's
TIME is then not the scheduled departure: it runs a fixed amount early for a
given train. Train 5719 (NP -> HG) is the reference case from production:
overnight TIME 09:41:15, timetable and daytime DEP_TIME 10:02. Storing TIME made
every daytime collection fail ``_is_same_journey`` with a 20-minute
``journey_mismatch_departure_time``, so the train was never collected again.

Runs on the Postgres ``db_session`` fixture against real GTFS rows; the NJT
client is constructed but never called.
"""

from datetime import date, datetime, timedelta

import pytest

from trackrat.collectors.njt.client import NJTransitClient
from trackrat.collectors.njt.journey import JourneyCollector, JourneyMatchResult
from trackrat.models.api import NJTransitStopData, NJTransitTrainData
from trackrat.models.database import (
    GTFSCalendar,
    GTFSRoute,
    GTFSStopTime,
    GTFSTrip,
    JourneyStop,
    TrainJourney,
)
from trackrat.services.departure import apply_njt_board_endpoints
from trackrat.services.gtfs import GTFSService
from trackrat.utils.time import ET, now_et

# Tomorrow, so no stop is in the past and departure inference stays inert.
SERVICE_DATE = now_et().date() + timedelta(days=1)


def _et(clock: str, day: date = SERVICE_DATE) -> datetime:
    return ET.localize(
        datetime.combine(day, datetime.strptime(clock, "%H:%M:%S").time())
    )


def _njt(clock: str) -> str:
    """NJT wire format, e.g. '30-Nov-2026 10:02:00 AM'."""
    return _et(clock).strftime("%d-%b-%Y %I:%M:%S %p")


async def _seed_gtfs_5719(db) -> None:
    """Static timetable for 5719: NP 10:02, US 10:11:45, HG 11:40."""
    route = GTFSRoute(
        data_source="NJT",
        route_id="RARV",
        route_short_name="RARV",
        route_long_name="Raritan Valley Line",
        route_color="FAA634",
    )
    db.add(route)
    await db.flush()
    db.add(
        GTFSCalendar(
            data_source="NJT",
            service_id="ALL",
            monday=True,
            tuesday=True,
            wednesday=True,
            thursday=True,
            friday=True,
            saturday=True,
            sunday=True,
            start_date=SERVICE_DATE - timedelta(days=30),
            end_date=SERVICE_DATE + timedelta(days=30),
        )
    )
    trip = GTFSTrip(
        data_source="NJT",
        trip_id="trip-5719",
        route_id=route.id,
        service_id="ALL",
        trip_headsign="High Bridge",
        train_id="5719",
        direction_id=1,
    )
    db.add(trip)
    await db.flush()
    for code, seq, clock in [
        ("NP", 1, "10:02:00"),
        ("US", 2, "10:11:45"),
        ("HG", 3, "11:40:00"),
    ]:
        db.add(
            GTFSStopTime(
                trip_id=trip.id,
                stop_sequence=seq,
                gtfs_stop_id=code,
                station_code=code,
                arrival_time=clock,
                departure_time=clock,
            )
        )
    await db.flush()


async def _seed_extra_5719_trip(db, trip_id: str, stops: list[tuple[str, str]]):
    """Another active trip carrying train number 5719 (train_id isn't unique)."""
    route_id = await db.scalar(
        GTFSRoute.__table__.select()
        .where(GTFSRoute.route_id == "RARV")
        .with_only_columns(GTFSRoute.id)
    )
    trip = GTFSTrip(
        data_source="NJT",
        trip_id=trip_id,
        route_id=route_id,
        service_id="ALL",
        trip_headsign="High Bridge",
        train_id="5719",
        direction_id=1,
    )
    db.add(trip)
    await db.flush()
    for seq, (code, clock) in enumerate(stops, start=1):
        db.add(
            GTFSStopTime(
                trip_id=trip.id,
                stop_sequence=seq,
                gtfs_stop_id=code,
                station_code=code,
                arrival_time=clock,
                departure_time=clock,
            )
        )
    await db.flush()


def _stop_list(origin_sched_dep_date: str | None = None) -> NJTransitTrainData:
    """getTrainStopList for 5719 as production returned it (no SCHED_DEP_DATE).

    At the origin TIME is the early 09:41:15 and DEP_TIME the true 10:02.
    """
    stops = [
        ("NP", "Newark Penn Station", "09:41:15", "10:02:00"),
        ("US", "Union", "10:11:45", "10:11:45"),
        ("HG", "High Bridge", "11:40:00", None),
    ]
    return NJTransitTrainData(
        TRAIN_ID="5719",
        LINECODE="RV",
        BACKCOLOR="#FAA634",
        FORECOLOR="black",
        SHADOWCOLOR="",
        DESTINATION="High Bridge",
        STOPS=[
            NJTransitStopData(
                STATION_2CHAR=code,
                STATIONNAME=name,
                TIME=_njt(time),
                DEP_TIME=_njt(dep) if dep else None,
                SCHED_DEP_DATE=origin_sched_dep_date if i == 0 else None,
                DEPARTED="NO",
                STOP_STATUS="OnTime",
            )
            for i, (code, name, time, dep) in enumerate(stops)
        ],
    )


async def _seed_journey(db) -> TrainJourney:
    """5719 as discovery left it: placeholder origin DN with DN's time."""
    journey = TrainJourney(
        train_id="5719",
        journey_date=SERVICE_DATE,
        line_code="RV",
        line_name="Raritan Valley",
        destination="High Bridge",
        origin_station_code="DN",
        terminal_station_code="HG",
        data_source="NJT",
        observation_type="SCHEDULED",
        scheduled_departure=_et("10:42:30"),
        has_complete_journey=False,
        is_cancelled=False,
        is_completed=False,
    )
    db.add(journey)
    await db.flush()
    return journey


@pytest.fixture
async def collector(test_settings):
    client = NJTransitClient(test_settings)
    yield JourneyCollector(client)
    await client.close()


async def _overnight_collection(
    db, collector: JourneyCollector, journey: TrainJourney, stop_list
) -> JourneyStop:
    """Apply an overnight stop list the way collect_journey_details does."""
    await collector.update_journey_metadata(db, journey, stop_list)
    await collector.update_journey_stops(db, journey, stop_list.STOPS)
    await db.flush()
    origin = await db.scalar(
        JourneyStop.__table__.select()
        .where(JourneyStop.journey_id == journey.id, JourneyStop.station_code == "NP")
        .with_only_columns(JourneyStop.scheduled_departure)
    )
    print(
        f"\nstored: journey.scheduled_departure={journey.scheduled_departure} "
        f"NP stop scheduled_departure={origin}"
    )
    return origin


class TestGetScheduledDepartureAtStation:
    @pytest.mark.asyncio
    async def test_returns_static_departure_at_station(self, db_session):
        GTFSService._service_id_cache.clear()
        await _seed_gtfs_5719(db_session)
        result = await GTFSService().get_scheduled_departure_at_station(
            db_session, "NJT", "5719", SERVICE_DATE, "NP"
        )
        print(f"\nGTFS 5719 @ NP on {SERVICE_DATE}: {result}")
        assert result == _et("10:02:00")

    @pytest.mark.asyncio
    async def test_station_not_on_trip_returns_none(self, db_session):
        GTFSService._service_id_cache.clear()
        await _seed_gtfs_5719(db_session)
        result = await GTFSService().get_scheduled_departure_at_station(
            db_session, "NJT", "5719", SERVICE_DATE, "NY"
        )
        assert result is None, f"5719 never calls at NY, got {result}"

    @pytest.mark.asyncio
    async def test_unknown_train_returns_none(self, db_session):
        GTFSService._service_id_cache.clear()
        await _seed_gtfs_5719(db_session)
        result = await GTFSService().get_scheduled_departure_at_station(
            db_session, "NJT", "9999", SERVICE_DATE, "NP"
        )
        assert result is None, f"no trip for train 9999, got {result}"

    @pytest.mark.asyncio
    async def test_date_without_active_service_returns_none(self, db_session):
        GTFSService._service_id_cache.clear()
        await _seed_gtfs_5719(db_session)
        outside = SERVICE_DATE + timedelta(days=60)
        result = await GTFSService().get_scheduled_departure_at_station(
            db_session, "NJT", "5719", outside, "NP"
        )
        assert result is None, f"calendar does not cover {outside}, got {result}"

    @pytest.mark.asyncio
    async def test_duplicate_train_number_trip_off_station_is_ignored(self, db_session):
        """A same-numbered trip that skips NP must not hide the one that calls there.

        Picking a trip by train number before filtering by station depends on
        unordered row order; filtering inside the trip match does not.
        """
        GTFSService._service_id_cache.clear()
        await _seed_gtfs_5719(db_session)
        await _seed_extra_5719_trip(
            db_session, "trip-5719-short", [("RL", "10:30:00"), ("HG", "11:40:00")]
        )
        result = await GTFSService().get_scheduled_departure_at_station(
            db_session, "NJT", "5719", SERVICE_DATE, "NP"
        )
        print(f"\nGTFS 5719 @ NP with an off-station duplicate trip: {result}")
        assert result == _et("10:02:00")

    @pytest.mark.asyncio
    async def test_conflicting_trips_at_station_return_none(self, db_session):
        """Two active 5719 trips disagreeing at NP: no time is trusted."""
        GTFSService._service_id_cache.clear()
        await _seed_gtfs_5719(db_session)
        await _seed_extra_5719_trip(
            db_session, "trip-5719-alt", [("NP", "10:20:00"), ("HG", "11:58:00")]
        )
        result = await GTFSService().get_scheduled_departure_at_station(
            db_session, "NJT", "5719", SERVICE_DATE, "NP"
        )
        print(f"\nGTFS 5719 @ NP with conflicting trips: {result}")
        assert result is None, f"10:02 vs 10:20 is ambiguous, got {result}"

    @pytest.mark.asyncio
    async def test_identical_duplicate_trips_resolve(self, db_session):
        """Duplicate trips that agree at NP (e.g. split service ids) still resolve."""
        GTFSService._service_id_cache.clear()
        await _seed_gtfs_5719(db_session)
        await _seed_extra_5719_trip(
            db_session, "trip-5719-dup", [("NP", "10:02:00"), ("HG", "11:40:00")]
        )
        result = await GTFSService().get_scheduled_departure_at_station(
            db_session, "NJT", "5719", SERVICE_DATE, "NP"
        )
        assert result == _et("10:02:00")


class TestOriginScheduleFromGtfs:
    @pytest.mark.asyncio
    async def test_gtfs_origin_schedule_keeps_daytime_collection_matching(
        self, db_session, collector
    ):
        """The 5719 lock-out: both writers store GTFS 10:02, not TIME 09:41:15."""
        GTFSService._service_id_cache.clear()
        await _seed_gtfs_5719(db_session)
        journey = await _seed_journey(db_session)

        origin_sched = await _overnight_collection(
            db_session, collector, journey, _stop_list()
        )

        assert journey.origin_station_code == "NP"
        assert journey.scheduled_departure == _et("10:02:00")
        assert origin_sched == _et("10:02:00")

        # Daytime: the stored journey is complete, and NJT still omits
        # SCHED_DEP_DATE, so identity is checked against DEP_TIME 10:02.
        journey.has_complete_journey = True
        result = await collector._is_same_journey(db_session, journey, _stop_list())
        print(f"daytime identity check: {result}")
        assert result is JourneyMatchResult.MATCH

    @pytest.mark.asyncio
    async def test_without_gtfs_trip_falls_back_to_origin_time(
        self, db_session, collector
    ):
        """No GTFS trip: TIME is still stored, and the mismatch it causes remains.

        Pins the fallback, and shows the production failure the GTFS lookup
        exists to prevent.
        """
        GTFSService._service_id_cache.clear()
        journey = await _seed_journey(db_session)

        origin_sched = await _overnight_collection(
            db_session, collector, journey, _stop_list()
        )

        assert journey.scheduled_departure == _et("09:41:15")
        assert origin_sched == _et("09:41:15")

        journey.has_complete_journey = True
        result = await collector._is_same_journey(db_session, journey, _stop_list())
        print(f"daytime identity check without GTFS: {result}")
        assert result is JourneyMatchResult.DEPARTURE_TIME_MISMATCH

    @pytest.mark.asyncio
    async def test_gtfs_from_wrong_service_day_falls_back_to_origin_time(
        self, db_session, collector
    ):
        """A GTFS time a day off TIME is rejected rather than stored.

        Models an after-midnight departure resolved against the wrong service
        day: the only active 5719 trip calls at NP at 34:02 (10:02 the next
        day). Storing it would put the schedule 24h from DEP_TIME and lock the
        train out, so TIME is kept as before the GTFS lookup existed.
        """
        GTFSService._service_id_cache.clear()
        await _seed_gtfs_5719(db_session)
        await db_session.execute(
            GTFSStopTime.__table__.update()
            .where(GTFSStopTime.station_code == "NP")
            .values(departure_time="34:02:00", arrival_time="34:02:00")
        )
        journey = await _seed_journey(db_session)

        origin_sched = await _overnight_collection(
            db_session, collector, journey, _stop_list()
        )

        assert journey.scheduled_departure == _et(
            "09:41:15"
        ), "a GTFS time 24h from TIME must not be stored as the schedule"
        assert origin_sched == _et("09:41:15")

    @pytest.mark.asyncio
    async def test_sched_dep_date_takes_precedence_over_gtfs(
        self, db_session, collector
    ):
        """A present SCHED_DEP_DATE stays authoritative over the static feed."""
        GTFSService._service_id_cache.clear()
        await _seed_gtfs_5719(db_session)
        journey = await _seed_journey(db_session)

        origin_sched = await _overnight_collection(
            db_session,
            collector,
            journey,
            _stop_list(origin_sched_dep_date=_njt("10:05:00")),
        )

        assert journey.scheduled_departure == _et("10:05:00")
        assert origin_sched == _et("10:05:00")


def _board_stops(origin_time: str, origin_sched_dep: str | None = None) -> list[dict]:
    """getTrainSchedule STOPS for 5719: origin SCHED_DEP_DATE is null in production."""
    return [
        {
            "STATION_2CHAR": "NP",
            "TIME": _njt(origin_time),
            "DEP_TIME": _njt("10:02:00"),
            "SCHED_DEP_DATE": origin_sched_dep,
        },
        {"STATION_2CHAR": "US", "TIME": _njt("10:11:45")},
        {
            "STATION_2CHAR": "HG",
            "TIME": _njt("11:40:00"),
            "SCHED_DEP_DATE": _njt("11:40:00"),
        },
    ]


def _journey(origin: str, departure: str) -> TrainJourney:
    return TrainJourney(
        train_id="5719",
        journey_date=SERVICE_DATE,
        origin_station_code=origin,
        terminal_station_code="HG",
        data_source="NJT",
        scheduled_departure=_et(departure),
    )


class TestApplyNjtBoardEndpoints:
    """The board refresh must not fight the collector's origin schedule (#2041)."""

    def test_origin_time_does_not_overwrite_resolved_departure(self):
        """Origin unchanged: the collector's GTFS 10:02 survives the board's TIME."""
        journey = _journey("NP", "10:02:00")
        apply_njt_board_endpoints(journey, _board_stops("09:41:15"))
        print(f"\nafter board refresh: {journey.scheduled_departure}")
        assert journey.scheduled_departure == _et(
            "10:02:00"
        ), "board TIME 09:41:15 must not replace the resolved origin schedule"

    def test_origin_time_replaces_placeholder_station_departure(self):
        """Origin moves off discovery's placeholder: TIME replaces DN's time."""
        journey = _journey("DN", "10:42:30")
        apply_njt_board_endpoints(journey, _board_stops("09:41:15"))
        print(
            f"\norigin={journey.origin_station_code} dep={journey.scheduled_departure}"
        )
        assert journey.origin_station_code == "NP"
        assert journey.scheduled_departure == _et("09:41:15")

    def test_sched_dep_date_is_written_even_when_origin_unchanged(self):
        journey = _journey("NP", "10:02:00")
        apply_njt_board_endpoints(
            journey, _board_stops("09:41:15", origin_sched_dep=_njt("10:04:00"))
        )
        assert journey.scheduled_departure == _et("10:04:00")

    def test_terminal_arrival_set_only_when_missing(self):
        journey = _journey("NP", "10:02:00")
        apply_njt_board_endpoints(journey, _board_stops("09:41:15"))
        assert journey.terminal_station_code == "HG"
        assert journey.scheduled_arrival == _et("11:40:00")

        journey.scheduled_arrival = _et("11:38:00")
        apply_njt_board_endpoints(journey, _board_stops("09:41:15"))
        assert journey.scheduled_arrival == _et("11:38:00")
