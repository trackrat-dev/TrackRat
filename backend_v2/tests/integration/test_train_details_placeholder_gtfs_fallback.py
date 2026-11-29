"""
Integration tests (real Postgres) for issue #2020: /trains/{train_id} served a
1-stop SCHEDULED NJT placeholder instead of the GTFS stop list.

Production 2026-11-27 ~08:05 ET: the HB -> DV board listed train 1091
(Montclair-Boonton) as SCHEDULED, and the detail call returned HTTP 200 with
one stop. The nightly schedule collector creates each NJT row with
``has_complete_journey=False`` and a single unsequenced placeholder stop;
getTrainStopList has no data for the train until it is live (and since #2011 a
prior-run response is skipped), so the placeholder survives JIT. The GTFS
fallback only ran when no row existed at all, so the row hid GTFS's 21 stops.

JIT gets a real ``NJTransitClient`` aimed at a closed local port: the refresh
genuinely fails, as it does upstream before the train is live, without any
test reaching the NJT API.
"""

from datetime import date, datetime, time, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from trackrat.api.trains import get_train_details
from trackrat.models.database import (
    GTFSCalendar,
    GTFSRoute,
    GTFSStopTime,
    GTFSTrip,
    JourneyStop,
    TrainJourney,
)
from trackrat.services.gtfs import GTFSService
from trackrat.settings import get_settings
from trackrat.utils.time import ET, now_et

TRAIN_ID = "1091"
# Montclair-Boonton, Hoboken -> Lake Hopatcong (trimmed from the real 21 stops)
GTFS_STOPS = [
    ("HB", "07:10:00"),
    ("ND", "07:24:00"),
    ("WT", "07:30:00"),
    ("BM", "07:33:00"),
    ("GG", "07:36:00"),
    ("MC", "07:39:00"),
    ("UV", "07:49:00"),
    ("DV", "08:15:00"),
    ("HP", "08:31:00"),
]


@pytest.fixture(autouse=True)
def _unreachable_njt_api(monkeypatch):
    """Point the real NJT client at a closed port so JIT refresh fails fast."""
    monkeypatch.setenv("TRACKRAT_NJT_API_URL", "http://127.0.0.1:9")
    get_settings.cache_clear()
    GTFSService._service_id_cache.clear()
    yield
    get_settings.cache_clear()
    GTFSService._service_id_cache.clear()


async def _seed_gtfs(
    db: AsyncSession, today: date, stops: list[tuple[str, str]] = GTFS_STOPS
) -> None:
    route = GTFSRoute(
        data_source="NJT",
        route_id="8",
        route_short_name="MNBTN",
        route_long_name="Montclair-Boonton Line",
        route_color="E66B5B",
    )
    db.add(route)
    db.add(
        GTFSCalendar(
            data_source="NJT",
            service_id="1",
            monday=True,
            tuesday=True,
            wednesday=True,
            thursday=True,
            friday=True,
            saturday=True,
            sunday=True,
            start_date=today - timedelta(days=1),
            end_date=today + timedelta(days=2),
        )
    )
    await db.flush()
    trip = GTFSTrip(
        data_source="NJT",
        trip_id="3017",
        route_id=route.id,
        service_id="1",
        trip_headsign="LAKE HOPATCONG",
        train_id=TRAIN_ID,
        direction_id=1,
    )
    db.add(trip)
    await db.flush()
    for sequence, (station_code, clock) in enumerate(stops, start=1):
        db.add(
            GTFSStopTime(
                trip_id=trip.id,
                stop_sequence=sequence,
                gtfs_stop_id=station_code,
                station_code=station_code,
                arrival_time=clock,
                departure_time=clock,
            )
        )


def _journey(journey_date: date, *, complete: bool) -> TrainJourney:
    departure = ET.localize(datetime.combine(journey_date, time(7, 10)))
    return TrainJourney(
        train_id=TRAIN_ID,
        journey_date=journey_date,
        data_source="NJT",
        observation_type="OBSERVED" if complete else "SCHEDULED",
        line_code="MC",
        line_name="Montclair-Boonton",
        line_color="#E66B5B",
        destination="Lake Hopatcong",
        origin_station_code="HB",
        terminal_station_code="HP",
        scheduled_departure=departure,
        first_seen_at=now_et(),
        last_updated_at=now_et(),
        has_complete_journey=complete,
        stops_count=2 if complete else 1,
        is_cancelled=False,
        is_completed=False,
        is_expired=False,
    )


def _placeholder_stop(journey: TrainJourney) -> JourneyStop:
    """Exactly what ``_process_schedule_item`` writes: one unsequenced stop."""
    return JourneyStop(
        journey=journey,
        station_code="HB",
        station_name="Hoboken",
        stop_sequence=None,
        scheduled_departure=journey.scheduled_departure,
    )


@pytest.mark.asyncio
class TestPlaceholderGtfsFallback:
    @pytest.mark.parametrize("day_offset", [0, 1], ids=["today", "tomorrow"])
    async def test_placeholder_row_returns_gtfs_stop_list(
        self, db_session: AsyncSession, day_offset: int
    ):
        """The #2020 shape. "tomorrow" pins the tomorrow-dated placeholders the
        #2011 prior-run guard leaves unfilled: requested for tomorrow they take
        the future-date GTFS branch, and once that date is today, this one."""
        today = now_et().date()
        journey_date = today + timedelta(days=day_offset)
        await _seed_gtfs(db_session, today)
        journey = _journey(journey_date, complete=False)
        db_session.add(journey)
        db_session.add(_placeholder_stop(journey))
        # Committed: JIT's failure path rolls the session back.
        await db_session.commit()

        response = await get_train_details(
            train_id=TRAIN_ID,
            date=journey_date,
            refresh=False,
            include_predictions=False,
            from_station=None,
            data_source="NJT",
            db=db_session,
        )

        codes = [s.station.code for s in response.train.stops]
        print(
            f"{journey_date}: observation_type={response.train.observation_type} "
            f"stops={codes}"
        )
        assert codes == [code for code, _ in GTFS_STOPS], (
            "Train details still served the placeholder instead of the GTFS "
            f"stop list: {codes}"
        )
        assert response.train.observation_type == "SCHEDULED"
        assert response.train.stops[0].scheduled_departure == ET.localize(
            datetime.combine(journey_date, time(7, 10))
        )

    async def test_placeholder_without_gtfs_keeps_db_response(
        self, db_session: AsyncSession
    ):
        """No GTFS trip for the train: the current 1-stop response, not a 404."""
        today = now_et().date()
        journey = _journey(today, complete=False)
        db_session.add(journey)
        db_session.add(_placeholder_stop(journey))
        await db_session.commit()

        response = await get_train_details(
            train_id=TRAIN_ID,
            date=today,
            refresh=False,
            include_predictions=False,
            from_station=None,
            data_source="NJT",
            db=db_session,
        )

        codes = [s.station.code for s in response.train.stops]
        print(f"stops={codes}")
        assert codes == ["HB"]

    async def test_cancelled_placeholder_keeps_db_response(
        self, db_session: AsyncSession
    ):
        """A placeholder cancelled by unobserved-train reconciliation stays
        cancelled: GTFS details would report it as running (PR #2032 review)."""
        today = now_et().date()
        await _seed_gtfs(db_session, today)
        journey = _journey(today, complete=False)
        journey.is_cancelled = True
        journey.cancellation_reason = "not_observed"
        db_session.add(journey)
        db_session.add(_placeholder_stop(journey))
        await db_session.commit()

        response = await get_train_details(
            train_id=TRAIN_ID,
            date=today,
            refresh=False,
            include_predictions=False,
            from_station=None,
            data_source="NJT",
            db=db_session,
        )

        codes = [s.station.code for s in response.train.stops]
        print(
            f"is_cancelled={response.train.is_cancelled} "
            f"reason={response.train.cancellation_reason} stops={codes}"
        )
        assert response.train.is_cancelled is True
        assert response.train.cancellation_reason == "not_observed"
        assert codes == ["HB"]

    async def test_complete_db_journey_preferred_over_gtfs(
        self, db_session: AsyncSession
    ):
        """Control: a collected journey is served from the DB even with GTFS
        data for the same train present."""
        today = now_et().date()
        await _seed_gtfs(db_session, today)
        journey = _journey(today, complete=True)
        db_session.add(journey)
        for sequence, (code, name, minutes) in enumerate(
            [("HB", "Hoboken", 0), ("HP", "Lake Hopatcong", 81)], start=1
        ):
            db_session.add(
                JourneyStop(
                    journey=journey,
                    station_code=code,
                    station_name=name,
                    stop_sequence=sequence,
                    scheduled_departure=journey.scheduled_departure
                    + timedelta(minutes=minutes),
                    track="2" if code == "HB" else None,
                )
            )
        await db_session.commit()

        response = await get_train_details(
            train_id=TRAIN_ID,
            date=today,
            refresh=False,
            include_predictions=False,
            from_station=None,
            data_source="NJT",
            db=db_session,
        )

        codes = [s.station.code for s in response.train.stops]
        print(
            f"observation_type={response.train.observation_type} stops={codes} "
            f"tracks={[s.track for s in response.train.stops]}"
        )
        assert codes == ["HB", "HP"]
        assert response.train.observation_type == "OBSERVED"
        assert response.train.stops[0].track == "2"

    async def test_observed_incomplete_row_keeps_db_track(
        self, db_session: AsyncSession
    ):
        """NJT discovery creates an OBSERVED, incomplete, 1-stop row with the
        track it saw on the board. GTFS would serve it as SCHEDULED and drop
        the track, so only SCHEDULED placeholders fall back."""
        today = now_et().date()
        await _seed_gtfs(db_session, today)
        journey = _journey(today, complete=False)
        journey.observation_type = "OBSERVED"
        journey.discovery_station_code = "HB"
        journey.discovery_track = "3"
        db_session.add(journey)
        db_session.add(
            JourneyStop(
                journey=journey,
                station_code="HB",
                station_name="Hoboken",
                stop_sequence=None,
                scheduled_departure=journey.scheduled_departure,
                track="3",
            )
        )
        await db_session.commit()

        response = await get_train_details(
            train_id=TRAIN_ID,
            date=today,
            refresh=False,
            include_predictions=False,
            from_station=None,
            data_source="NJT",
            db=db_session,
        )

        codes = [s.station.code for s in response.train.stops]
        tracks = [s.track for s in response.train.stops]
        print(
            f"observation_type={response.train.observation_type} stops={codes} "
            f"tracks={tracks}"
        )
        assert (
            response.train.observation_type == "OBSERVED"
        ), "an observed train was downgraded to the GTFS SCHEDULED response"
        assert codes == ["HB"]
        assert tracks == ["3"], f"the discovery track was dropped: {tracks}"

    async def test_gtfs_failure_keeps_db_response(self, db_session: AsyncSession):
        """A GTFS lookup that raises must fall back to the DB row, not 500,
        like the no-journey GTFS fallback earlier in the same function.

        The failure is real: a minute of 75 passes _parse_gtfs_time's int()
        guard and then fails in datetime.time()."""
        today = now_et().date()
        await _seed_gtfs(
            db_session, today, stops=[("HB", "07:10:00"), ("HP", "08:75:00")]
        )
        journey = _journey(today, complete=False)
        db_session.add(journey)
        db_session.add(_placeholder_stop(journey))
        await db_session.commit()

        with pytest.raises(ValueError) as precondition:
            await GTFSService().get_train_details(
                db_session, TRAIN_ID, today, data_source="NJT"
            )
        print(f"precondition: GTFS lookup raises {precondition.value!r}")

        with capture_logs() as entries:
            response = await get_train_details(
                train_id=TRAIN_ID,
                date=today,
                refresh=False,
                include_predictions=False,
                from_station=None,
                data_source="NJT",
                db=db_session,
            )

        codes = [s.station.code for s in response.train.stops]
        failures = [
            e
            for e in entries
            if e.get("event") == "train_details_placeholder_gtfs_fallback_failed"
        ]
        print(f"stops={codes} failure_logs={failures}")
        assert codes == ["HB"]
        assert response.train.observation_type == "SCHEDULED"
        assert len(failures) == 1, [e.get("event") for e in entries]
        assert failures[0]["log_level"] == "warning"
        assert failures[0]["error_type"] == "ValueError"

    async def test_gtfs_database_error_keeps_request_transaction_usable(
        self, db_session: AsyncSession, db_engine
    ):
        """A *database* error in the GTFS lookup aborts the request's
        transaction unless it is contained, and get_db's closing commit then
        becomes a ROLLBACK that drops the JIT writes flushed earlier in the
        request (PR #2062 review). The lookup runs in a savepoint, so the
        request's own writes still commit.

        The failure is real: gtfs_stop_times is renamed away from another
        connection, so the lookup's stop query raises UndefinedTable."""
        today = now_et().date()
        await _seed_gtfs(db_session, today)
        journey = _journey(today, complete=False)
        seeded_updated_at = now_et() - timedelta(hours=1)
        journey.last_updated_at = seeded_updated_at
        db_session.add(journey)
        db_session.add(_placeholder_stop(journey))
        await db_session.commit()
        journey_id = journey.id

        async with db_engine.begin() as conn:
            await conn.execute(
                text("ALTER TABLE gtfs_stop_times RENAME TO gtfs_stop_times_away")
            )
        try:
            with capture_logs() as entries:
                response = await get_train_details(
                    train_id=TRAIN_ID,
                    date=today,
                    refresh=False,
                    include_predictions=False,
                    from_station=None,
                    data_source="NJT",
                    db=db_session,
                )
            # What get_db does once the endpoint returns.
            await db_session.commit()
        finally:
            async with db_engine.begin() as conn:
                await conn.execute(
                    text("ALTER TABLE gtfs_stop_times_away RENAME TO gtfs_stop_times")
                )

        codes = [s.station.code for s in response.train.stops]
        failures = [
            e
            for e in entries
            if e.get("event") == "train_details_placeholder_gtfs_fallback_failed"
        ]
        async with async_sessionmaker(db_engine)() as fresh:
            stored_updated_at = (
                await fresh.execute(
                    select(TrainJourney.last_updated_at).where(
                        TrainJourney.id == journey_id
                    )
                )
            ).scalar_one()
        print(
            f"stops={codes} failure_logs={failures} "
            f"seeded_updated_at={seeded_updated_at} stored={stored_updated_at}"
        )
        assert codes == ["HB"]
        assert len(failures) == 1, [e.get("event") for e in entries]
        assert failures[0]["error_type"] == "ProgrammingError", failures[0]
        assert stored_updated_at > seeded_updated_at, (
            "the JIT refresh stamp flushed before the GTFS lookup was lost: "
            "the lookup's database error rolled back the request transaction"
        )
