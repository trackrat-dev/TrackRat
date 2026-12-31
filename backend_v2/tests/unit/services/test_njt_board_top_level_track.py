"""NJT station-board bulk refresh captures top-level TRACK at the queried
station (issue #2190).

Penn Station Control posts pre-departure NY Penn tracks ~10-15 minutes before
departure on the top-level ``getTrainSchedule`` item (``train_data["TRACK"]``)
while ``STOPS[0]["TRACK"]`` often remains blank until at or after departure.
``TrainDiscoveryCollector`` polls ``getTrainSchedule("NY")`` only every 30
minutes and scheduled hot/periodic updates pass ``skip_enhancement=True``, so
trains departing NY Penn between discovery ticks previously left with
``track = None`` even though ``DepartureService._ensure_fresh_station_data``
polls NY Penn every 90 seconds via departure-cache precompute.

These tests run against real Postgres, stubbing only ``NJTransitClient`` at the
HTTP client boundary.
"""

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from trackrat.collectors.njt.journey import JourneyCollector
from trackrat.models.api import NJTransitStopData, NJTransitTrainData
from trackrat.models.database import JourneyStop, TrainJourney
import trackrat.services.departure as departure_module
from trackrat.services.departure import DepartureService
from trackrat.utils.time import now_et


def _njt(dt: datetime) -> str:
    return dt.strftime("%d-%b-%Y %I:%M:%S %p")


class _StubScheduleClient:
    def __init__(
        self,
        items: list[dict],
        stop_list_data: NJTransitTrainData | None = None,
    ) -> None:
        self.items = items
        self.stop_list_data = stop_list_data

    async def get_train_schedule_with_stops(self, station_code: str) -> dict:
        return {"ITEMS": self.items}

    async def get_train_stop_list(self, train_id: str) -> NJTransitTrainData:
        assert self.stop_list_data is not None
        return self.stop_list_data

    async def close(self) -> None:
        return None


async def _seed_ny_to_mw_journey(
    db_session,
    *,
    train_id: str = "6933",
    dep: datetime,
    arr: datetime,
    with_ny_stop: bool = True,
) -> TrainJourney:
    stale_at = now_et() - timedelta(minutes=10)
    journey = TrainJourney(
        train_id=train_id,
        journey_date=dep.date(),
        data_source="NJT",
        observation_type="SCHEDULED",
        line_code="MC",
        line_name="Morris & Essex",
        destination="Maplewood",
        origin_station_code="NY",
        terminal_station_code="MW",
        scheduled_departure=dep,
        first_seen_at=stale_at,
        last_updated_at=stale_at,
        has_complete_journey=with_ny_stop,
        stops_count=2 if with_ny_stop else 1,
    )
    stops: list[JourneyStop] = []
    if with_ny_stop:
        stops.append(
            JourneyStop(
                station_code="NY",
                station_name="New York Penn Station",
                stop_sequence=0,
                scheduled_departure=dep,
            )
        )
    stops.append(
        JourneyStop(
            station_code="MW",
            station_name="Maplewood",
            stop_sequence=1,
            scheduled_arrival=arr,
            scheduled_departure=arr,
        )
    )
    journey.stops = stops
    db_session.add(journey)
    await db_session.commit()
    return journey


async def _load_stops_by_code(
    db_session, journey_id: int
) -> tuple[TrainJourney, dict[str, JourneyStop]]:
    db_session.expire_all()
    result = await db_session.execute(
        select(TrainJourney)
        .where(TrainJourney.id == journey_id)
        .options(selectinload(TrainJourney.stops))
    )
    journey = result.scalar_one()
    return journey, {s.station_code: s for s in journey.stops if s.station_code}


@pytest.mark.asyncio
async def test_bulk_refresh_records_top_level_track_when_embedded_stop_track_is_blank(
    db_session,
):
    """NY Penn pre-departure board items carry TRACK='7' at the top level while
    STOPS[0]['TRACK'] is '', and a later getTrainStopList with blank TRACK must
    preserve it."""
    dep = now_et() + timedelta(minutes=12)
    arr = dep + timedelta(minutes=40)
    seeded = await _seed_ny_to_mw_journey(db_session, dep=dep, arr=arr)

    board_item = {
        "TRAIN_ID": "6933",
        "DESTINATION": "Maplewood",
        "LINE": "Morris & Essex",
        "TRACK": "7",
        "SCHED_DEP_DATE": _njt(dep),
        "STOPS": [
            {
                "STATION_2CHAR": "NY",
                "STATIONNAME": "New York Penn",
                "SCHED_DEP_DATE": _njt(dep),
                "DEP_TIME": _njt(dep),
                "TIME": _njt(dep),
                "DEPARTED": "NO",
                "TRACK": "",
            },
            {
                "STATION_2CHAR": "MW",
                "STATIONNAME": "Maplewood",
                "SCHED_DEP_DATE": _njt(arr),
                "DEP_TIME": _njt(arr),
                "TIME": _njt(arr),
                "DEPARTED": "NO",
                "TRACK": "",
            },
        ],
    }
    client = _StubScheduleClient([board_item])
    with patch("trackrat.services.departure.NJTransitClient", return_value=client):
        await DepartureService()._ensure_fresh_station_data(
            db_session, "NY", dep.date(), skip_individual_refresh=True
        )

    journey, stops = await _load_stops_by_code(db_session, seeded.id)
    print(
        f"after Pass 1: NY track={stops['NY'].track!r}, MW track={stops['MW'].track!r}"
    )
    assert journey.observation_type == "OBSERVED"
    assert stops["NY"].track == "7"
    assert stops["NY"].track_assigned_at is not None
    assert stops["MW"].track is None

    # A subsequent scheduled stop-list sweep (skip_enhancement=True) whose
    # STOPS[0].TRACK is still blank must keep the recorded NY Penn track.
    stop_list_payload = NJTransitTrainData(
        TRAIN_ID="6933",
        LINECODE="MC",
        BACKCOLOR="#00A850",
        FORECOLOR="#FFFFFF",
        SHADOWCOLOR="#000000",
        DESTINATION="Maplewood",
        STOPS=[
            NJTransitStopData(
                STATION_2CHAR="NY",
                STATIONNAME="New York Penn",
                TIME=_njt(dep),
                DEP_TIME=_njt(dep),
                SCHED_DEP_DATE=_njt(dep),
                DEPARTED="NO",
                TRACK="",
            ),
            NJTransitStopData(
                STATION_2CHAR="MW",
                STATIONNAME="Maplewood",
                TIME=_njt(arr),
                DEP_TIME=_njt(arr),
                SCHED_DEP_DATE=_njt(arr),
                DEPARTED="NO",
                TRACK="",
            ),
        ],
    )
    collector = JourneyCollector(
        _StubScheduleClient([], stop_list_data=stop_list_payload)
    )
    await collector.collect_journey_details(db_session, journey, skip_enhancement=True)
    await db_session.commit()

    _, stops_after = await _load_stops_by_code(db_session, seeded.id)
    print(f"after getTrainStopList blank TRACK: NY track={stops_after['NY'].track!r}")
    assert stops_after["NY"].track == "7"


@pytest.mark.asyncio
async def test_bulk_refresh_updates_changed_top_level_track_and_preserves_assigned_at(
    db_session,
):
    """If Penn Station Control reassigns a train from Track 7 to Track 8 on the
    top-level board item while STOPS[0]['TRACK'] still lags, Pass 1 updates the
    track and keeps the original track_assigned_at timestamp."""
    dep = now_et() + timedelta(minutes=10)
    arr = dep + timedelta(minutes=40)
    seeded = await _seed_ny_to_mw_journey(db_session, dep=dep, arr=arr)

    def _item(top_track: str, stop_track: str, downstream_track: str) -> dict:
        return {
            "TRAIN_ID": "6933",
            "DESTINATION": "Maplewood",
            "TRACK": top_track,
            "SCHED_DEP_DATE": _njt(dep),
            "STOPS": [
                {
                    "STATION_2CHAR": "NY",
                    "STATIONNAME": "New York Penn",
                    "SCHED_DEP_DATE": _njt(dep),
                    "DEP_TIME": _njt(dep),
                    "TIME": _njt(dep),
                    "DEPARTED": "NO",
                    "TRACK": stop_track,
                },
                {
                    "STATION_2CHAR": "MW",
                    "STATIONNAME": "Maplewood",
                    "SCHED_DEP_DATE": _njt(arr),
                    "DEP_TIME": _njt(arr),
                    "TIME": _njt(arr),
                    "DEPARTED": "NO",
                    "TRACK": downstream_track,
                },
            ],
        }

    with patch(
        "trackrat.services.departure.NJTransitClient",
        return_value=_StubScheduleClient([_item("7", "7", "2")]),
    ):
        await DepartureService()._ensure_fresh_station_data(
            db_session, "NY", dep.date(), skip_individual_refresh=True
        )

    journey, stops = await _load_stops_by_code(db_session, seeded.id)
    first_assigned_at = stops["NY"].track_assigned_at
    assert stops["NY"].track == "7"
    assert stops["MW"].track == "2"

    # Age last_updated_at and the board's bulk-refresh cooldown past the 60s
    # station gate (#2197), then deliver a board track change.
    journey.last_updated_at = now_et() - timedelta(minutes=2)
    await db_session.commit()
    departure_module._njt_board_refreshed_at["NY"] -= (
        departure_module.NJT_BOARD_REFRESH_COOLDOWN_SECONDS + 1
    )

    with patch(
        "trackrat.services.departure.NJTransitClient",
        return_value=_StubScheduleClient([_item("Track 8", "7", "2")]),
    ):
        await DepartureService()._ensure_fresh_station_data(
            db_session, "NY", dep.date(), skip_individual_refresh=True
        )

    _, stops_updated = await _load_stops_by_code(db_session, seeded.id)
    print(
        f"after track change: NY={stops_updated['NY'].track!r}, "
        f"MW={stops_updated['MW'].track!r}"
    )
    assert stops_updated["NY"].track == "8"
    assert stops_updated["NY"].track_assigned_at == first_assigned_at
    assert stops_updated["MW"].track == "2"


@pytest.mark.asyncio
async def test_bulk_refresh_matches_equivalent_station_codes_for_top_level_track(
    db_session,
):
    """Refreshing Secaucus via 'SC' applies top-level TRACK to a journey stop
    stored under equivalent code 'TS'."""
    dep = now_et() + timedelta(minutes=15)
    stale_at = now_et() - timedelta(minutes=10)
    journey = TrainJourney(
        train_id="1155",
        journey_date=dep.date(),
        data_source="NJT",
        observation_type="OBSERVED",
        line_code="MN",
        line_name="Main Line",
        destination="Suffern",
        origin_station_code="HB",
        terminal_station_code="SF",
        scheduled_departure=dep - timedelta(minutes=10),
        first_seen_at=stale_at,
        last_updated_at=stale_at,
        has_complete_journey=True,
        stops_count=2,
    )
    journey.stops = [
        JourneyStop(
            station_code="HB",
            station_name="Hoboken",
            stop_sequence=0,
            scheduled_departure=dep - timedelta(minutes=10),
        ),
        JourneyStop(
            station_code="TS",
            station_name="Secaucus Lower Level",
            stop_sequence=1,
            scheduled_departure=dep,
        ),
    ]
    db_session.add(journey)
    await db_session.commit()

    board_item = {
        "TRAIN_ID": "1155",
        "DESTINATION": "Suffern",
        "TRACK": "G",
        "SCHED_DEP_DATE": _njt(dep),
        "STOPS": [
            {
                "STATION_2CHAR": "HB",
                "STATIONNAME": "Hoboken",
                "SCHED_DEP_DATE": _njt(dep - timedelta(minutes=10)),
                "DEP_TIME": _njt(dep - timedelta(minutes=10)),
                "TIME": _njt(dep - timedelta(minutes=10)),
                "DEPARTED": "NO",
                "TRACK": "4",
            },
            {
                "STATION_2CHAR": "TS",
                "STATIONNAME": "Secaucus",
                "SCHED_DEP_DATE": _njt(dep),
                "DEP_TIME": _njt(dep),
                "TIME": _njt(dep),
                "DEPARTED": "NO",
                "TRACK": "",
            },
        ],
    }
    with patch(
        "trackrat.services.departure.NJTransitClient",
        return_value=_StubScheduleClient([board_item]),
    ):
        await DepartureService()._ensure_fresh_station_data(
            db_session, "SC", dep.date(), skip_individual_refresh=True
        )

    _, stops = await _load_stops_by_code(db_session, journey.id)
    print(f"SC refresh -> HB={stops['HB'].track!r}, TS={stops['TS'].track!r}")
    assert stops["HB"].track == "4"
    assert stops["TS"].track == "G"


@pytest.mark.asyncio
async def test_bulk_refresh_records_top_level_track_even_when_embedded_stops_empty(
    db_session,
):
    """When NJT returns STOPS=[] on a departure board item that already carries
    top-level TRACK='11', the track is recorded without marking last_updated_at
    fresh so Pass 2 still backfills full stop times."""
    dep = now_et() + timedelta(minutes=8)
    arr = dep + timedelta(minutes=40)
    seeded = await _seed_ny_to_mw_journey(db_session, dep=dep, arr=arr)
    stale_before = seeded.last_updated_at

    empty_stops_item = {
        "TRAIN_ID": "6933",
        "DESTINATION": "Maplewood",
        "TRACK": "11",
        "SCHED_DEP_DATE": _njt(dep),
        "STOPS": [],
    }
    with patch(
        "trackrat.services.departure.NJTransitClient",
        return_value=_StubScheduleClient([empty_stops_item]),
    ):
        await DepartureService()._ensure_fresh_station_data(
            db_session, "NY", dep.date(), skip_individual_refresh=True
        )

    journey, stops = await _load_stops_by_code(db_session, seeded.id)
    print(
        f"empty STOPS item: NY track={stops['NY'].track!r}, "
        f"last_updated_at={journey.last_updated_at} (was {stale_before})"
    )
    assert stops["NY"].track == "11"
    assert stops["NY"].track_assigned_at is not None
    assert journey.last_updated_at == stale_before
