"""Integration tests for issue #2103:
- Cross-source train_id deduplication in DepartureService (get_departures &
  get_recent_departures)
- /predictions/delay ordered fallback, boarding-stop departure time, and
  optional data_source disambiguation (plus /predictions/track data_source)
- Disabled-source exclusion in GTFSService.get_train_details and /trains/{id}
- Future-date / schedule_only time_to forwarding in DepartureService.get_departures
"""

from datetime import date, datetime, time, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from trackrat.api.predictions import predict_delay, predict_track
from trackrat.api.trains import get_train_details
from trackrat.models.database import (
    GTFSCalendar,
    GTFSRoute,
    GTFSStopTime,
    GTFSTrip,
    JourneyStop,
    TrainJourney,
)
from trackrat.services.delay_forecaster import DelayForecast, delay_forecaster
from trackrat.services.departure import DepartureService
from trackrat.services.gtfs import GTFSService
from trackrat.services.historical_track_predictor import historical_track_predictor
from trackrat.settings import get_settings
from trackrat.utils.time import ET, now_et


def _make_journey(
    *,
    train_id: str,
    data_source: str,
    journey_date: date,
    origin: str,
    terminal: str,
    stops: list[tuple[str, str, int, datetime, bool]],
    line_code: str = "NE",
    line_name: str = "Northeast Corridor",
    destination: str = "New York Penn",
    observation_type: str = "OBSERVED",
) -> TrainJourney:
    journey = TrainJourney(
        train_id=train_id,
        journey_date=journey_date,
        data_source=data_source,
        line_code=line_code,
        line_name=line_name,
        line_color="#F7505E",
        destination=destination,
        origin_station_code=origin,
        terminal_station_code=terminal,
        scheduled_departure=stops[0][3],
        observation_type=observation_type,
        first_seen_at=now_et() - timedelta(hours=1),
        last_updated_at=now_et() - timedelta(minutes=1),
        has_complete_journey=True,
        stops_count=len(stops),
        update_count=1,
        is_cancelled=False,
        is_completed=False,
        is_expired=False,
    )
    journey.stops = [
        JourneyStop(
            station_code=code,
            station_name=name,
            stop_sequence=seq,
            scheduled_departure=dep_time,
            scheduled_arrival=dep_time,
            updated_departure=dep_time,
            has_departed_station=departed,
            actual_departure=dep_time if departed else None,
        )
        for code, name, seq, dep_time, departed in stops
    ]
    return journey


@pytest.mark.asyncio
class TestCrossSourceTrainIdDedup:
    """Two providers sharing a train_id at a hub must both appear on unscoped boards."""

    async def test_get_departures_keeps_both_sources_sharing_train_id_at_trenton(
        self, db_session: AsyncSession
    ) -> None:
        now = now_et()
        today = now.date()
        dep_njt = now + timedelta(minutes=20)
        dep_septa = now + timedelta(minutes=25)

        njt = _make_journey(
            train_id="409",
            data_source="NJT",
            journey_date=today,
            origin="TR",
            terminal="NY",
            line_code="NE",
            destination="New York Penn",
            stops=[
                ("TR", "Trenton", 0, dep_njt, False),
                ("NY", "New York Penn", 1, dep_njt + timedelta(minutes=70), False),
            ],
        )
        septa = _make_journey(
            train_id="409",
            data_source="SEPTA_RR",
            journey_date=today,
            origin="TR",
            terminal="PH",
            line_code="TRE",
            destination="Philadelphia",
            stops=[
                ("TR", "Trenton", 0, dep_septa, False),
                (
                    "PH",
                    "30th Street Station",
                    1,
                    dep_septa + timedelta(minutes=45),
                    False,
                ),
            ],
        )
        # Also seed a stale yesterday NJT 409 whose stop falls in the query window
        # to prove same-source deduplication across journey_dates still works.
        stale_njt = _make_journey(
            train_id="409",
            data_source="NJT",
            journey_date=today - timedelta(days=1),
            origin="TR",
            terminal="NY",
            line_code="NE",
            destination="New York Penn",
            stops=[
                ("TR", "Trenton", 0, dep_njt + timedelta(minutes=1), False),
                ("NY", "New York Penn", 1, dep_njt + timedelta(minutes=71), False),
            ],
        )
        db_session.add_all([njt, septa, stale_njt])
        await db_session.commit()

        response = await DepartureService().get_departures(
            db_session,
            from_station="TR",
            date=today,
            skip_gtfs_merge=True,
            skip_inline_refresh=True,
            skip_individual_refresh=True,
        )

        keys = [
            (d.data_source, d.train_id, d.journey_date) for d in response.departures
        ]
        assert ("NJT", "409", today) in keys
        assert ("SEPTA_RR", "409", today) in keys
        assert ("NJT", "409", today - timedelta(days=1)) not in keys
        assert len(keys) == 2

    async def test_get_recent_departures_keeps_both_sources_sharing_train_id(
        self, db_session: AsyncSession
    ) -> None:
        now = now_et()
        today = now.date()
        dep_njt = now - timedelta(minutes=15)
        dep_septa = now - timedelta(minutes=20)

        njt = _make_journey(
            train_id="409",
            data_source="NJT",
            journey_date=today,
            origin="TR",
            terminal="NY",
            line_code="NE",
            destination="New York Penn",
            stops=[
                ("TR", "Trenton", 0, dep_njt, True),
                ("NY", "New York Penn", 1, dep_njt + timedelta(minutes=70), False),
            ],
        )
        septa = _make_journey(
            train_id="409",
            data_source="SEPTA_RR",
            journey_date=today,
            origin="TR",
            terminal="PH",
            line_code="TRE",
            destination="Philadelphia",
            stops=[
                ("TR", "Trenton", 0, dep_septa, True),
                (
                    "PH",
                    "30th Street Station",
                    1,
                    dep_septa + timedelta(minutes=45),
                    False,
                ),
            ],
        )
        db_session.add_all([njt, septa])
        await db_session.commit()

        response = await DepartureService().get_recent_departures(
            db_session,
            from_station="TR",
            window_minutes=120,
        )

        pairs = {(d.data_source, d.train_id) for d in response.departures}
        assert pairs == {("NJT", "409"), ("SEPTA_RR", "409")}


@pytest.mark.asyncio
class TestPredictionsOrderingDataSourceAndStopDeparture:
    """Issue #2103 fixes in /predictions/delay and /predictions/track."""

    @staticmethod
    def _dummy_forecast() -> DelayForecast:
        return DelayForecast(
            cancellation_probability=0.02,
            on_time_probability=0.80,
            slight_delay_probability=0.12,
            significant_delay_probability=0.05,
            major_delay_probability=0.03,
            expected_delay_minutes=3,
            confidence="medium",
            sample_count=20,
            factors=["train_history"],
        )

    async def test_predict_delay_fallback_uses_most_recent_row_and_boarding_stop_time(
        self, db_session: AsyncSession
    ) -> None:
        """Fallback must pick newest journey_date (DESC) and pass boarding stop time."""
        older_date = date(2026, 5, 1)
        newer_date = date(2026, 5, 10)
        future_date = date(2026, 5, 20)

        older_origin_dep = ET.localize(datetime.combine(older_date, time(6, 0)))
        newer_origin_dep = ET.localize(datetime.combine(newer_date, time(8, 0)))
        newer_boarding_dep = ET.localize(datetime.combine(newer_date, time(11, 30)))

        # Insert the OLDER row first so an unordered LIMIT 1 would return it.
        older = _make_journey(
            train_id="A174",
            data_source="AMTRAK",
            journey_date=older_date,
            origin="WAS",
            terminal="BOS",
            line_code="OLD_LINE",
            destination="Boston",
            stops=[
                ("WAS", "Washington Union", 0, older_origin_dep, True),
                ("NY", "New York Penn", 1, older_origin_dep + timedelta(hours=3), True),
            ],
        )
        newer = _make_journey(
            train_id="A174",
            data_source="AMTRAK",
            journey_date=newer_date,
            origin="WAS",
            terminal="BOS",
            line_code="NEC",
            destination="Boston",
            stops=[
                ("WAS", "Washington Union", 0, newer_origin_dep, True),
                ("NY", "New York Penn", 1, newer_boarding_dep, True),
                (
                    "BOS",
                    "Boston South",
                    2,
                    newer_boarding_dep + timedelta(hours=4),
                    True,
                ),
            ],
        )
        db_session.add(older)
        await db_session.commit()
        db_session.add(newer)
        await db_session.commit()

        mock_forecast = AsyncMock(return_value=self._dummy_forecast())
        with patch.object(delay_forecaster, "forecast", mock_forecast):
            await predict_delay(
                train_id="A174",
                station_code="NY",
                journey_date=future_date,
                db=db_session,
            )

        mock_forecast.assert_awaited_once()
        kwargs = mock_forecast.await_args.kwargs
        assert kwargs["line_code"] == "NEC"
        assert kwargs["data_source"] == "AMTRAK"
        assert kwargs["scheduled_departure"] == newer_boarding_dep

    async def test_predict_delay_and_track_honor_data_source_disambiguation(
        self, db_session: AsyncSession
    ) -> None:
        today = date(2026, 5, 10)
        dep_njt = ET.localize(datetime.combine(today, time(9, 0)))
        dep_septa = ET.localize(datetime.combine(today, time(9, 15)))

        njt = _make_journey(
            train_id="521",
            data_source="NJT",
            journey_date=today,
            origin="TR",
            terminal="NY",
            line_code="NE",
            destination="New York Penn",
            stops=[
                ("TR", "Trenton", 0, dep_njt, False),
                ("NY", "New York Penn", 1, dep_njt + timedelta(minutes=70), False),
            ],
        )
        septa = _make_journey(
            train_id="521",
            data_source="SEPTA_RR",
            journey_date=today,
            origin="TR",
            terminal="PH",
            line_code="TRE",
            destination="Philadelphia",
            stops=[
                ("TR", "Trenton", 0, dep_septa, False),
                (
                    "PH",
                    "30th Street Station",
                    1,
                    dep_septa + timedelta(minutes=45),
                    False,
                ),
            ],
        )
        db_session.add_all([njt, septa])
        await db_session.commit()

        mock_forecast = AsyncMock(return_value=self._dummy_forecast())
        with patch.object(delay_forecaster, "forecast", mock_forecast):
            await predict_delay(
                train_id="521",
                station_code="TR",
                journey_date=today,
                data_source="SEPTA_RR",
                db=db_session,
            )
        assert mock_forecast.await_args.kwargs["data_source"] == "SEPTA_RR"
        assert mock_forecast.await_args.kwargs["line_code"] == "TRE"
        assert mock_forecast.await_args.kwargs["scheduled_departure"] == dep_septa

        mock_track = AsyncMock(
            return_value={
                "platform_probabilities": {"1": 0.8, "2": 0.2},
                "primary_prediction": "1",
                "confidence": 0.8,
                "top_3": ["1", "2"],
                "model_version": "test",
                "features_used": {},
            }
        )
        with patch.object(historical_track_predictor, "predict_track", mock_track):
            await predict_track(
                station_code="TR",
                train_id="521",
                journey_date=today,
                data_source="SEPTA_RR",
                db=db_session,
            )
        assert mock_track.await_args.kwargs["data_source"] == "SEPTA_RR"
        assert mock_track.await_args.kwargs["line_code"] == "TRE"
        assert mock_track.await_args.kwargs["scheduled_departure"] == dep_septa

    async def test_predictions_reject_disabled_explicit_data_source(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TRACKRAT_DISABLED_DATA_SOURCES", "SEPTA_RR")
        get_settings.cache_clear()
        try:
            with pytest.raises(HTTPException) as delay_exc:
                await predict_delay(
                    train_id="521",
                    station_code="TR",
                    journey_date=date(2026, 5, 10),
                    data_source="SEPTA_RR",
                    db=db_session,
                )
            assert delay_exc.value.status_code == 404

            with pytest.raises(HTTPException) as track_exc:
                await predict_track(
                    station_code="TR",
                    train_id="521",
                    journey_date=date(2026, 5, 10),
                    data_source="SEPTA_RR",
                    db=db_session,
                )
            assert track_exc.value.status_code == 404
        finally:
            get_settings.cache_clear()


@pytest.mark.asyncio
class TestGTFSDisabledSourceAndTimeTo:
    """Disabled-source exclusion in GTFS get_train_details and time_to forwarding."""

    async def _seed_gtfs_trip(
        self,
        db: AsyncSession,
        *,
        data_source: str,
        route_id: str,
        trip_id: str,
        train_id: str,
        target_date: date,
        from_code: str,
        to_code: str,
        dep_time: str,
        arr_time: str,
    ) -> None:
        from sqlalchemy import select

        route = await db.scalar(
            select(GTFSRoute).where(
                GTFSRoute.data_source == data_source,
                GTFSRoute.route_id == route_id,
            )
        )
        if route is None:
            route = GTFSRoute(
                data_source=data_source,
                route_id=route_id,
                route_short_name=route_id,
                route_long_name=f"{data_source} Line",
                route_color="0039A6",
            )
            db.add(route)
        db.add(
            GTFSCalendar(
                data_source=data_source,
                service_id=f"SVC_{data_source}_{trip_id}",
                monday=True,
                tuesday=True,
                wednesday=True,
                thursday=True,
                friday=True,
                saturday=True,
                sunday=True,
                start_date=target_date,
                end_date=target_date,
            )
        )
        await db.flush()
        trip = GTFSTrip(
            data_source=data_source,
            trip_id=trip_id,
            route_id=route.id,
            service_id=f"SVC_{data_source}_{trip_id}",
            trip_headsign="Terminal",
            train_id=train_id,
            direction_id=0,
        )
        db.add(trip)
        await db.flush()
        db.add_all(
            [
                GTFSStopTime(
                    trip_id=trip.id,
                    stop_sequence=1,
                    gtfs_stop_id=from_code,
                    station_code=from_code,
                    arrival_time=dep_time,
                    departure_time=dep_time,
                ),
                GTFSStopTime(
                    trip_id=trip.id,
                    stop_sequence=2,
                    gtfs_stop_id=to_code,
                    station_code=to_code,
                    arrival_time=arr_time,
                    departure_time=arr_time,
                ),
            ]
        )
        await db.flush()

    async def test_gtfs_get_train_details_excludes_disabled_sources(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        future_date = now_et().date() + timedelta(days=5)
        await self._seed_gtfs_trip(
            db_session,
            data_source="BART",
            route_id="YELLOW",
            trip_id="BART_T1",
            train_id="8801",
            target_date=future_date,
            from_code="SFO",
            to_code="ANTC",
            dep_time="08:00:00",
            arr_time="09:00:00",
        )
        await self._seed_gtfs_trip(
            db_session,
            data_source="NJT",
            route_id="NE",
            trip_id="NJT_T1",
            train_id="8802",
            target_date=future_date,
            from_code="TR",
            to_code="NY",
            dep_time="08:15:00",
            arr_time="09:25:00",
        )
        await db_session.commit()

        GTFSService._service_id_cache.clear()
        monkeypatch.setenv("TRACKRAT_DISABLED_DATA_SOURCES", "BART")
        get_settings.cache_clear()
        try:
            service = GTFSService()
            assert (
                await service.get_train_details(
                    db_session, "8801", future_date, data_source=None
                )
                is None
            )
            assert (
                await service.get_train_details(
                    db_session, "8801", future_date, data_source="BART"
                )
                is None
            )
            njt_details = await service.get_train_details(
                db_session, "8802", future_date, data_source=None
            )
            assert njt_details is not None
            assert njt_details.data_source == "NJT"

            # Future-date /trains/{train_id} also rejects the disabled-source train
            with pytest.raises(HTTPException) as exc_info:
                await get_train_details(
                    train_id="8801",
                    date=future_date,
                    refresh=False,
                    include_predictions=False,
                    from_station=None,
                    data_source=None,
                    db=db_session,
                )
            assert exc_info.value.status_code == 404
        finally:
            get_settings.cache_clear()

    async def test_future_date_and_schedule_only_departures_honor_time_to(
        self, db_session: AsyncSession
    ) -> None:
        today = now_et().date()
        future_date = today + timedelta(days=3)
        for day, prefix in ((future_date, "FUT"), (today, "TOD")):
            for train_id, dep_time, arr_time in (
                ("3101", "08:00:00", "09:00:00"),
                ("3102", "09:30:00", "10:30:00"),
                ("3103", "11:00:00", "12:00:00"),
            ):
                await self._seed_gtfs_trip(
                    db_session,
                    data_source="NJT",
                    route_id="NE",
                    trip_id=f"NJT_{prefix}_{train_id}",
                    train_id=train_id,
                    target_date=day,
                    from_code="TR",
                    to_code="NY",
                    dep_time=dep_time,
                    arr_time=arr_time,
                )
        await db_session.commit()

        GTFSService._service_id_cache.clear()
        future_resp = await DepartureService().get_departures(
            db_session,
            from_station="TR",
            to_station="NY",
            date=future_date,
            time_from=ET.localize(datetime.combine(future_date, time(8, 0))),
            time_to=ET.localize(datetime.combine(future_date, time(10, 0))),
            data_sources=["NJT"],
        )
        assert [d.train_id for d in future_resp.departures] == ["3101", "3102"]

        schedule_only_resp = await DepartureService().get_departures(
            db_session,
            from_station="TR",
            to_station="NY",
            date=today,
            time_from=ET.localize(datetime.combine(today, time(8, 0))),
            time_to=ET.localize(datetime.combine(today, time(10, 0))),
            data_sources=["NJT"],
            schedule_only=True,
        )
        assert [d.train_id for d in schedule_only_resp.departures] == ["3101", "3102"]
