"""NJT station-board refresh gates (issue #2197).

Three defects in ``DepartureService``'s getTrainSchedule bulk pass:

1. Its 60s gate was a DB staleness check over every active NJT row at the
   station. The bulk pass stamps only trains on NJT's board, so later-in-the-day
   rows kept the check true all day and every board view or precompute route
   re-called getTrainSchedule. A per-board 60s cooldown now bounds the calls.
2. ``update_count`` was bumped for every board item, even one with empty STOPS.
3. The refresh was keyed and sent on the raw station code, so PATH's PHO/PNK
   called getTrainSchedule("PHO") and could run beside an HB refresh.

These run against real Postgres; only the NJT client is stubbed, at the
``NJTransitClient`` boundary, as in test_njt_board_second_pass_bound.py.
"""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

import trackrat.services.departure as departure_module
from tests.unit.services.test_njt_board_top_level_track import (
    _njt,
    _seed_ny_to_mw_journey,
    _StubScheduleClient,
)
from tests.unit.services.test_njt_upstream_error_freshness import (
    _persist_journey,
    _UpstreamErrorNJTClient,
)
from trackrat.models.database import TrainJourney
from trackrat.services.departure import DepartureService, njt_board_station_code
from trackrat.settings import get_settings
from trackrat.utils.time import now_et


class _CountingBoardClient(_UpstreamErrorNJTClient):
    """Empty board, failing stop lists; records both kinds of call."""

    def __init__(self) -> None:
        super().__init__(with_schedule=True)
        self.board_calls: list[str] = []

    async def get_train_schedule_with_stops(self, station_code: str) -> dict:
        self.board_calls.append(station_code)
        return await super().get_train_schedule_with_stops(station_code)


async def _refresh(db_session, client, station: str, **kwargs) -> None:
    with patch("trackrat.services.departure.NJTransitClient", return_value=client):
        await DepartureService()._ensure_fresh_station_data(
            db_session, station, now_et().date(), **kwargs
        )


def _expire_board_cooldown(station: str) -> None:
    departure_module._njt_board_refreshed_at[station] -= (
        departure_module.NJT_BOARD_REFRESH_COOLDOWN_SECONDS + 1
    )


@pytest.mark.parametrize(
    "station, expected",
    [
        ("NY", "NY"),
        ("HB", "HB"),
        ("PHO", "HB"),
        ("PNK", "NP"),
        ("SE", "SE"),
        ("TS", "TS"),
        ("S101", None),
        ("GCT", None),
    ],
)
def test_njt_board_station_code(station, expected):
    resolved = njt_board_station_code(station)
    print(f"{station} -> {resolved}")
    assert resolved == expected


@pytest.mark.asyncio
async def test_bulk_pass_runs_once_per_cooldown(db_session):
    """A row the bulk pass never stamps keeps the DB gate true; the cooldown,
    not that gate, now bounds getTrainSchedule calls."""
    await _persist_journey(
        db_session,
        train_id="3930",
        last_updated_at=now_et() - timedelta(hours=1),
        with_stop_at="NP",
    )
    client = _CountingBoardClient()

    for _ in range(3):
        await _refresh(db_session, client, "NP", skip_individual_refresh=True)
    print(f"board calls after 3 views inside the cooldown: {client.board_calls}")
    assert client.board_calls == ["NP"]

    _expire_board_cooldown("NP")
    await _refresh(db_session, client, "NP", skip_individual_refresh=True)
    print(f"board calls after the cooldown expired: {client.board_calls}")
    assert client.board_calls == ["NP", "NP"]


@pytest.mark.asyncio
async def test_second_pass_still_runs_inside_board_cooldown(db_session):
    """Precompute's bulk-only pass must not suppress a board view's second
    pass for trains the sweep has not reached."""
    interval = get_settings().journey_update_interval_minutes
    await _persist_journey(
        db_session,
        train_id="3931",
        last_updated_at=now_et() - timedelta(minutes=interval + 5),
        with_stop_at="NP",
    )
    client = _CountingBoardClient()

    await _refresh(db_session, client, "NP", skip_individual_refresh=True)
    await _refresh(db_session, client, "NP")
    print(f"board calls={client.board_calls} stop-list calls={client.calls}")
    assert client.board_calls == ["NP"]
    assert client.calls == ["3931"]


@pytest.mark.asyncio
async def test_update_count_counts_only_board_items_with_stops(db_session):
    dep = now_et() + timedelta(minutes=12)
    arr = dep + timedelta(minutes=40)
    for train_id in ("6941", "6943"):
        await _seed_ny_to_mw_journey(db_session, train_id=train_id, dep=dep, arr=arr)
    board = [
        {
            "TRAIN_ID": "6941",
            "DESTINATION": "Maplewood",
            "SCHED_DEP_DATE": _njt(dep),
            "STOPS": [
                {
                    "STATION_2CHAR": "NY",
                    "STATIONNAME": "New York Penn",
                    "SCHED_DEP_DATE": _njt(dep),
                    "DEP_TIME": _njt(dep),
                    "TIME": _njt(dep),
                    "DEPARTED": "NO",
                },
                {
                    "STATION_2CHAR": "MW",
                    "STATIONNAME": "Maplewood",
                    "SCHED_DEP_DATE": _njt(arr),
                    "DEP_TIME": _njt(arr),
                    "TIME": _njt(arr),
                    "DEPARTED": "NO",
                },
            ],
        },
        {
            "TRAIN_ID": "6943",
            "DESTINATION": "Maplewood",
            "SCHED_DEP_DATE": _njt(dep),
            "STOPS": [],
        },
    ]

    await _refresh(
        db_session, _StubScheduleClient(board), "NY", skip_individual_refresh=True
    )

    db_session.expire_all()
    counts = dict(
        (
            await db_session.execute(
                select(TrainJourney.train_id, TrainJourney.update_count).where(
                    TrainJourney.train_id.in_(["6941", "6943"])
                )
            )
        ).all()
    )
    print(f"update_count after one board refresh: {counts}")
    # Seeded rows start at the column default of 1.
    assert counts == {"6941": 2, "6943": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "from_station, expected_board",
    [("PHO", "HB"), ("HB", "HB"), ("S101", None)],
)
async def test_departures_refresh_the_njt_board_code(
    db_session, from_station, expected_board
):
    """A board view refreshes NJT under the code NJT knows, or not at all."""
    await _persist_journey(
        db_session,
        train_id="3932",
        last_updated_at=now_et() - timedelta(hours=1),
        with_stop_at="HB",
    )
    refresh = AsyncMock()
    with patch("trackrat.services.departure._background_refresh_station", refresh):
        await DepartureService().get_departures(
            db=db_session, from_station=from_station, to_station=None
        )
        await asyncio.gather(*departure_module._background_tasks)

    refreshed = [call.args[1] for call in refresh.call_args_list]
    print(f"{from_station}: refreshed NJT boards {refreshed}")
    assert refreshed == ([expected_board] if expected_board else [])
    assert expected_board not in departure_module._refreshing_stations
