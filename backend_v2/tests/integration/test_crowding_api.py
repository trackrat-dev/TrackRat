"""Integration test: car count and crowding reach the departures board and the
train details endpoint, against real PostgreSQL.

A Metro-North train out of Grand Central, as the MNR and TrainTime collectors
leave it: a fresh live reading on the journey and a forecast per stop.
"""

from datetime import datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from trackrat.api.trains import get_train_details
from trackrat.db.engine import close_engine
from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.services.crowding import LIVE_MAX_AGE, live_reading
from trackrat.services.departure import DepartureService
from trackrat.utils.time import now_et

TRAIN_649 = ["FEW_SEATS"] * 3 + ["MANY_SEATS"] * 3


@pytest.fixture(autouse=True)
async def _fresh_app_engine():
    # get_train_details opens a session on the process-global engine for its
    # predictions; keep its pooled connections on this test's event loop.
    await close_engine()
    yield
    await close_engine()


async def _add_train(
    db_session: AsyncSession, observed_at: datetime | None
) -> datetime:
    """Train M282868: GCT now+5 min, Katonah now+70 min."""
    now = now_et().replace(microsecond=0)
    gct, katonah = now + timedelta(minutes=5), now + timedelta(minutes=70)
    journey = TrainJourney(
        train_id="M282868",
        journey_date=gct.date(),
        data_source="MNR",
        observation_type="OBSERVED",
        line_code="MNR-HARLEM",
        line_name="Harlem",
        destination="Southeast",
        origin_station_code="GCT",
        terminal_station_code="MKAT",
        scheduled_departure=gct,
        scheduled_arrival=katonah,
        first_seen_at=now,
        last_updated_at=now,
        has_complete_journey=True,
        is_cancelled=False,
        is_completed=False,
        is_expired=False,
        car_count=6,
        crowding=(
            live_reading("FEW_SEATS", observed_at, TRAIN_649) if observed_at else None
        ),
    )
    journey.stops = [
        JourneyStop(
            station_code=code,
            station_name=code,
            stop_sequence=sequence,
            scheduled_departure=at,
            scheduled_arrival=at,
            crowding_forecast=forecast,
        )
        for sequence, (code, at, forecast) in enumerate(
            [("GCT", gct, "MANY_SEATS"), ("MKAT", katonah, "EMPTY")]
        )
    ]
    db_session.add(journey)
    await db_session.commit()
    return now


async def _departure(db_session: AsyncSession, now: datetime):
    response = await DepartureService().get_departures(
        db=db_session,
        from_station="GCT",
        to_station="MKAT",
        time_from=now,
        time_to=now + timedelta(hours=2),
        data_sources=["MNR"],
    )
    print(
        f"departures={[d.model_dump(include={'train_id', 'car_count', 'crowding'}) for d in response.departures]}"
    )
    assert [d.train_id for d in response.departures] == ["M282868"]
    return response.departures[0]


async def test_board_shows_cars_and_fresh_live_reading(
    db_session: AsyncSession,
) -> None:
    now = await _add_train(db_session, now_et() - timedelta(minutes=2))
    departure = await _departure(db_session, now)
    assert departure.car_count == 6
    assert departure.crowding is not None
    assert departure.crowding.source == "live"
    assert departure.crowding.summary == "Few seats left · more room in the back"


async def test_board_falls_back_to_the_boarding_stops_forecast(
    db_session: AsyncSession,
) -> None:
    stale = now_et() - LIVE_MAX_AGE - timedelta(minutes=1)
    now = await _add_train(db_session, stale)
    departure = await _departure(db_session, now)
    assert departure.crowding is not None
    assert departure.crowding.source == "forecast"
    assert departure.crowding.summary == "Expected: plenty of seats"


async def test_train_details_use_the_riders_boarding_stop(
    db_session: AsyncSession,
) -> None:
    now = await _add_train(db_session, None)
    details = await get_train_details(
        train_id="M282868",
        date=now.date(),
        refresh=False,
        include_predictions=False,
        from_station="MKAT",
        data_source="MNR",
        db=db_session,
    )
    train = details.train
    print(f"car_count={train.car_count} crowding={train.crowding}")
    assert train.car_count == 6
    assert train.crowding is not None
    assert train.crowding.source == "forecast"
    assert train.crowding.level == "EMPTY"


async def test_nothing_known_leaves_crowding_out(db_session: AsyncSession) -> None:
    now = await _add_train(db_session, None)
    details = await get_train_details(
        train_id="M282868",
        date=now.date(),
        refresh=False,
        include_predictions=False,
        from_station=None,
        data_source="MNR",
        db=db_session,
    )
    assert details.train.crowding is None
    assert details.model_dump(mode="json")["train"]["crowding"] is None
