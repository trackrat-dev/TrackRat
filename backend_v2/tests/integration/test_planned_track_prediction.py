"""
Integration tests for static GTFS planned track storage and fallback prediction.

Issue #2078:
- GTFS ``stop_times.txt`` ``track`` column is parsed and stored on ``gtfs_stop_times``.
- ``GTFSService.get_planned_track_at_station`` resolves the planned track for the
  active service on ``target_date`` (stripping display prefixes like ``M671`` -> ``671``).
- ``HistoricalTrackPredictor.predict_track`` uses ``planned_track`` between
  ``train_id`` and ``time_line_code`` when same-train history is below threshold.
"""

import io
import zipfile
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from trackrat.models.api import OccupiedTracksResponse
from trackrat.models.database import (
    GTFSCalendar,
    GTFSRoute,
    GTFSStopTime,
    GTFSTrip,
    JourneyStop,
    TrainJourney,
)
from trackrat.services.gtfs import GTFSService
from trackrat.services.historical_track_predictor import (
    MIN_TRAIN_ID_RECORDS,
    HistoricalTrackPredictor,
)
from trackrat.utils.time import now_et


class _EmptyOccupancyService:
    async def get_occupied_tracks(self, station_code: str) -> OccupiedTracksResponse:
        return OccupiedTracksResponse(
            station_code=station_code,
            station_name=station_code,
            occupied_tracks=[],
            last_updated=datetime.now(UTC),
            cache_expires_at=datetime.now(UTC),
        )


def _build_mnr_gtfs_zip(
    stop_time_rows: list[str], *, include_track_col: bool = True
) -> bytes:
    """Build a minimal MNR GTFS zip with GCT (stop_id=1) and an optional track column."""
    st_header = (
        "trip_id,arrival_time,departure_time,stop_id,stop_sequence,track\n"
        if include_track_col
        else "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
    )
    files = {
        "routes.txt": "route_id,route_short_name,route_long_name,route_type,route_color\n1,HUD,Hudson,2,009B3A\n",
        "calendar.txt": (
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
            "WKDY,1,1,1,1,1,0,0,20260101,20271231\n"
            "SAT,0,0,0,0,0,1,0,20260101,20271231\n"
        ),
        "stops.txt": (
            "stop_id,stop_name,stop_lat,stop_lon\n"
            "1,Grand Central,40.7527,-73.9772\n"
            "4,Harlem-125 St,40.8051,-73.9391\n"
        ),
        "trips.txt": (
            "trip_id,service_id,route_id,trip_short_name,trip_headsign,direction_id\n"
            "T_WKDY_671,WKDY,1,671,Croton-Harmon,0\n"
            "T_SAT_671,SAT,1,671,Croton-Harmon,0\n"
        ),
        "stop_times.txt": st_header + "\n".join(stop_time_rows) + "\n",
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, body in files.items():
            zf.writestr(name, body)
    return buf.getvalue()


@pytest.mark.asyncio
async def test_gtfs_parser_stores_stop_times_track_column(db_session: AsyncSession):
    """_parse_and_store_gtfs persists sanitized tracks from stop_times.txt and NULL when blank/absent."""
    gtfs = GTFSService()
    zip_bytes = _build_mnr_gtfs_zip(
        [
            "T_WKDY_671,08:15:00,08:15:00,1,1,23",
            "T_WKDY_671,08:26:00,08:26:00,4,2,",
            "T_SAT_671,08:15:00,08:15:00,1,1,Track 39",
        ]
    )
    await gtfs._parse_and_store_gtfs(db_session, "MNR", zip_bytes)
    await db_session.commit()

    rows = (
        await db_session.execute(
            select(GTFSTrip.trip_id, GTFSStopTime.station_code, GTFSStopTime.track)
            .join(GTFSTrip, GTFSStopTime.trip_id == GTFSTrip.id)
            .where(GTFSTrip.data_source == "MNR")
            .order_by(GTFSTrip.trip_id, GTFSStopTime.stop_sequence)
        )
    ).all()

    by_trip_station = {(r[0], r[1]): r[2] for r in rows}
    assert by_trip_station[("T_WKDY_671", "GCT")] == "23"
    assert by_trip_station[("T_WKDY_671", "M125")] is None
    assert by_trip_station[("T_SAT_671", "GCT")] == "39"

    # Lookup resolves active service per target_date and strips MNR "M" prefix
    monday = date(2026, 12, 7)
    saturday = date(2026, 12, 12)
    sunday = date(2026, 12, 13)

    assert (
        await gtfs.get_planned_track_at_station(
            db_session, "MNR", "M671", monday, "GCT"
        )
        == "23"
    )
    assert (
        await gtfs.get_planned_track_at_station(
            db_session, "MNR", "M671", saturday, "GCT"
        )
        == "39"
    )
    assert (
        await gtfs.get_planned_track_at_station(
            db_session, "MNR", "M671", sunday, "GCT"
        )
        is None
    )


@pytest.mark.asyncio
async def test_gtfs_parser_handles_missing_track_column(db_session: AsyncSession):
    """Feeds without a track column in stop_times.txt parse cleanly with track=None."""
    gtfs = GTFSService()
    zip_bytes = _build_mnr_gtfs_zip(
        [
            "T_WKDY_671,08:15:00,08:15:00,1,1",
            "T_WKDY_671,08:26:00,08:26:00,4,2",
        ],
        include_track_col=False,
    )
    await gtfs._parse_and_store_gtfs(db_session, "MNR", zip_bytes)
    await db_session.commit()

    assert (
        await gtfs.get_planned_track_at_station(
            db_session, "MNR", "M671", date(2026, 12, 7), "GCT"
        )
        is None
    )


@pytest.mark.asyncio
async def test_gtfs_planned_track_returns_none_when_ambiguous(db_session: AsyncSession):
    """Multiple active trips with the same train_id but conflicting tracks return None."""
    route = GTFSRoute(
        data_source="MNR",
        route_id="1",
        route_short_name="HUD",
        route_long_name="Hudson",
    )
    db_session.add(route)
    await db_session.flush()

    db_session.add(
        GTFSCalendar(
            data_source="MNR",
            service_id="WKDY",
            monday=True,
            tuesday=True,
            wednesday=True,
            thursday=True,
            friday=True,
            saturday=False,
            sunday=False,
            start_date=date(2026, 1, 1),
            end_date=date(2027, 12, 31),
        )
    )
    t1 = GTFSTrip(
        data_source="MNR",
        trip_id="T_A",
        route_id=route.id,
        service_id="WKDY",
        train_id="671",
    )
    t2 = GTFSTrip(
        data_source="MNR",
        trip_id="T_B",
        route_id=route.id,
        service_id="WKDY",
        train_id="671",
    )
    db_session.add_all([t1, t2])
    await db_session.flush()

    db_session.add_all(
        [
            GTFSStopTime(
                trip_id=t1.id,
                stop_sequence=1,
                gtfs_stop_id="1",
                station_code="GCT",
                departure_time="08:15:00",
                track="23",
            ),
            GTFSStopTime(
                trip_id=t2.id,
                stop_sequence=1,
                gtfs_stop_id="1",
                station_code="GCT",
                departure_time="08:15:00",
                track="29",
            ),
        ]
    )
    await db_session.commit()

    gtfs = GTFSService()
    assert (
        await gtfs.get_planned_track_at_station(
            db_session, "MNR", "M671", date(2026, 12, 7), "GCT"
        )
        is None
    )


@pytest.mark.asyncio
async def test_predict_track_uses_planned_track_fallback_then_prefers_train_id(
    db_session: AsyncSession,
):
    """End-to-end: thin same-train history falls back to GTFS planned track at GCT
    (mapped to island platform); once >= MIN_TRAIN_ID_RECORDS exist, train_id wins."""
    gtfs = GTFSService()
    zip_bytes = _build_mnr_gtfs_zip(
        [
            "T_WKDY_671,08:15:00,08:15:00,1,1,23",
            "T_WKDY_671,08:26:00,08:26:00,4,2,",
        ]
    )
    await gtfs._parse_and_store_gtfs(db_session, "MNR", zip_bytes)
    await db_session.commit()

    now = now_et()
    days_until_weekday = (7 - now.weekday()) if now.weekday() >= 5 else 0
    target_weekday = (now + timedelta(days=days_until_weekday)).date()
    dep = datetime(
        target_weekday.year,
        target_weekday.month,
        target_weekday.day,
        13,
        15,
        tzinfo=UTC,
    )

    predictor = HistoricalTrackPredictor()
    predictor._occupancy_service = _EmptyOccupancyService()

    # 1. No train_id history -> falls back to planned_track (track 23 -> platform "23 & 24")
    result_planned = await predictor.predict_track(
        station_code="GCT",
        train_id="M671",
        line_code="HUD",
        data_source="MNR",
        scheduled_departure=dep,
        db=db_session,
        target_date=target_weekday,
    )
    assert result_planned is not None
    assert result_planned["features_used"]["prediction_level"] == "planned_track"
    assert result_planned["model_version"] == "historical_v1_planned_track"
    assert result_planned["primary_prediction"] == "23 & 24"
    assert result_planned["platform_probabilities"] == {"23 & 24": pytest.approx(1.0)}

    # 2. Seed MIN_TRAIN_ID_RECORDS historical weekday runs on track 30 -> train_id wins
    weekdays: list[datetime] = []
    cursor = now - timedelta(days=3)
    while len(weekdays) < MIN_TRAIN_ID_RECORDS:
        if cursor.weekday() < 5:
            weekdays.append(cursor)
        cursor -= timedelta(days=1)

    for day in weekdays:
        journey = TrainJourney(
            train_id="M671",
            journey_date=day.date(),
            line_code="HUD",
            destination="Croton-Harmon",
            origin_station_code="GCT",
            terminal_station_code="CRH",
            data_source="MNR",
            scheduled_departure=day,
        )
        db_session.add(journey)
        await db_session.flush()
        db_session.add(
            JourneyStop(
                journey_id=journey.id,
                journey_date=journey.journey_date,
                station_code="GCT",
                station_name="Grand Central",
                stop_sequence=1,
                scheduled_departure=day,
                track="30",
            )
        )
    await db_session.commit()

    result_history = await predictor.predict_track(
        station_code="GCT",
        train_id="M671",
        line_code="HUD",
        data_source="MNR",
        scheduled_departure=dep,
        db=db_session,
        target_date=target_weekday,
    )
    assert result_history is not None
    assert result_history["features_used"]["prediction_level"] == "train_id"
    assert result_history["primary_prediction"] == "29 & 30"
