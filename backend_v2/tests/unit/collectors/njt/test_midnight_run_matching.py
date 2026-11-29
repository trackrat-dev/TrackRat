"""NJT board sightings across midnight land on their own run's row (#2066).

NJT reuses a train number across days, and rows are dated by the run's origin
departure (#1499): 3888 leaves Trenton at 23:23 and reaches New York at 01:08,
so its run is filed under the day it left. Both the station-board refresh
(``DepartureService``) and discovery (``TrainDiscoveryCollector``) share
``njt_row_for_board_item``:

- Candidates with scheduled stops must match at the polled station within
  ``BOARD_STOP_MATCH_TOLERANCE_SECONDS`` (2 min), comparing scheduled times
  only (never ``updated_departure`` / ``updated_arrival``), with no fallback to
  the 6h origin offset.
- Only candidates with no scheduled stops yet (freshly discovered rows before
  collection) fall back to ``njt_run_offset_seconds``.

These tests run against real Postgres through ``process_discovered_trains`` and
``DepartureService._ensure_fresh_station_data``.
"""

from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from trackrat.collectors.njt.discovery import TrainDiscoveryCollector
from trackrat.collectors.njt.journey import (
    njt_row_for_board_item,
    njt_run_offset_seconds,
)
from trackrat.models.api import NJTransitStopData, NJTransitTrainData
from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.services.departure import DepartureService
from trackrat.utils.time import ET, now_et

NIGHT = date(2026, 11, 20)
NEXT_NIGHT = NIGHT + timedelta(days=1)


def _at(day: date, hh: int, mm: int, ss: int = 0) -> datetime:
    return ET.localize(datetime.combine(day, datetime.min.time())).replace(
        hour=hh, minute=mm, second=ss
    )


def _njt(dt: datetime) -> str:
    """NJT's board timestamp format, e.g. '21-Nov-2026 01:08:00 AM'."""
    return dt.strftime("%d-%b-%Y %I:%M:%S %p")


def _row(
    train_id: str,
    journey_date: date,
    departure: datetime,
    *,
    observation_type: str = "SCHEDULED",
    origin: str = "TR",
    terminal: str = "NY",
    last_updated_at: datetime | None = None,
    has_complete_journey: bool = True,
) -> TrainJourney:
    ts = last_updated_at or _at(journey_date, 0, 30)
    return TrainJourney(
        train_id=train_id,
        journey_date=journey_date,
        data_source="NJT",
        observation_type=observation_type,
        line_code="NE",
        line_name="Northeast Corridor",
        destination="New York",
        origin_station_code=origin,
        terminal_station_code=terminal,
        scheduled_departure=departure,
        first_seen_at=ts,
        last_updated_at=ts,
        has_complete_journey=has_complete_journey,
        update_count=1,
    )


def _stop(
    journey: TrainJourney,
    station_code: str,
    station_name: str,
    stop_sequence: int | None,
    *,
    scheduled_departure: datetime | None = None,
    scheduled_arrival: datetime | None = None,
    updated_departure: datetime | None = None,
    updated_arrival: datetime | None = None,
) -> JourneyStop:
    return JourneyStop(
        journey=journey,
        station_code=station_code,
        station_name=station_name,
        stop_sequence=stop_sequence,
        scheduled_departure=scheduled_departure,
        scheduled_arrival=scheduled_arrival,
        updated_departure=updated_departure,
        updated_arrival=updated_arrival,
    )


def _add_3888_stops(journey: TrainJourney, run_date: date) -> None:
    """Attach representative scheduled stops for 3888 (TR 23:23 → MU 00:00 → NY 01:08)."""
    next_day = run_date + timedelta(days=1)
    _stop(
        journey,
        "TR",
        "Trenton",
        0,
        scheduled_departure=_at(run_date, 23, 23),
        scheduled_arrival=_at(run_date, 23, 23),
    )
    _stop(
        journey,
        "MU",
        "Metuchen",
        1,
        scheduled_departure=_at(next_day, 0, 0),
        scheduled_arrival=_at(next_day, 0, 0),
    )
    _stop(
        journey,
        "NY",
        "New York Penn Station",
        2,
        scheduled_departure=None,
        scheduled_arrival=_at(next_day, 1, 8),
    )


class TestRunOffset:
    """Fallback offset helper used only for candidates with no scheduled stops."""

    def test_tail_after_midnight_is_the_run_that_left_before(self):
        offset = njt_run_offset_seconds(_at(NIGHT, 23, 23), _at(NEXT_NIGHT, 1, 8))
        print(f"23:23 run vs 01:08 sighting: offset={offset}s")
        assert offset == 105 * 60

    def test_next_nights_run_is_another_run(self):
        offset = njt_run_offset_seconds(_at(NEXT_NIGHT, 23, 23), _at(NEXT_NIGHT, 1, 8))
        print(f"next night's 23:23 vs 01:08 sighting: offset={offset}")
        assert offset is None

    def test_row_discovered_downstream_still_matches_an_upstream_sighting(self):
        """A discovery row carries the polled station's later departure."""
        offset = njt_run_offset_seconds(_at(NEXT_NIGHT, 0, 30), _at(NIGHT, 23, 23))
        assert offset == 67 * 60


class TestBoardItemRow:
    """Shared row selection used by both board refresh and discovery."""

    def test_after_midnight_tail_goes_to_the_run_that_left_last_night(self):
        last_night = _row("3888", NIGHT, _at(NIGHT, 23, 23))
        _add_3888_stops(last_night, NIGHT)
        tonight = _row("3888", NEXT_NIGHT, _at(NEXT_NIGHT, 23, 23))
        _add_3888_stops(tonight, NEXT_NIGHT)
        item = {"TRAIN_ID": "3888", "SCHED_DEP_DATE": _njt(_at(NEXT_NIGHT, 1, 8))}

        picked = njt_row_for_board_item(
            [tonight, last_night], item, NEXT_NIGHT, station_code="NY"
        )

        print(f"picked journey_date={picked and picked.journey_date}")
        assert picked is last_night

    def test_before_midnight_tomorrows_early_run_goes_to_tomorrows_row(self):
        """3892: at 23:59 the board lists tomorrow's 00:02 run from Trenton."""
        this_morning = _row("3892", NIGHT, _at(NIGHT, 0, 2))
        _stop(this_morning, "TR", "Trenton", 0, scheduled_departure=_at(NIGHT, 0, 2))
        tomorrow = _row("3892", NEXT_NIGHT, _at(NEXT_NIGHT, 0, 2))
        _stop(tomorrow, "TR", "Trenton", 0, scheduled_departure=_at(NEXT_NIGHT, 0, 2))
        item = {"TRAIN_ID": "3892", "SCHED_DEP_DATE": _njt(_at(NEXT_NIGHT, 0, 2))}

        picked = njt_row_for_board_item(
            [this_morning, tomorrow], item, NIGHT, station_code="TR"
        )

        assert picked is tomorrow

    def test_candidate_with_stops_within_6h_is_rejected_without_offset_fallback(self):
        """A 20:00 run on D must not absorb a 00:30 run on D+1 even when alone."""
        evening = _row("3892", NIGHT, _at(NIGHT, 20, 0))
        _stop(evening, "TR", "Trenton", 0, scheduled_departure=_at(NIGHT, 20, 0))
        _stop(
            evening,
            "NY",
            "New York Penn Station",
            1,
            scheduled_arrival=_at(NIGHT, 21, 30),
        )
        item = {"TRAIN_ID": "3892", "SCHED_DEP_DATE": _njt(_at(NEXT_NIGHT, 0, 30))}

        picked = njt_row_for_board_item([evening], item, NEXT_NIGHT, station_code="TR")

        print(f"evening-only candidate vs 00:30 sighting -> {picked}")
        assert picked is None

    def test_stop_matching_never_reads_updated_times(self):
        """Only scheduled_departure / scheduled_arrival count — never updated_*."""
        evening = _row("3892", NIGHT, _at(NIGHT, 20, 0))
        _stop(
            evening,
            "TR",
            "Trenton",
            0,
            scheduled_departure=_at(NIGHT, 20, 0),
            updated_departure=_at(NEXT_NIGHT, 0, 30),
            updated_arrival=_at(NEXT_NIGHT, 0, 30),
        )
        item = {"TRAIN_ID": "3892", "SCHED_DEP_DATE": _njt(_at(NEXT_NIGHT, 0, 30))}

        assert (
            njt_row_for_board_item([evening], item, NEXT_NIGHT, station_code="TR")
            is None
        )

    def test_stopless_discovery_row_falls_back_to_offset(self):
        """Freshly discovered rows with no scheduled stops yet use the 6h offset."""
        last_night = _row("3888", NIGHT, _at(NIGHT, 23, 23), has_complete_journey=False)
        tonight = _row(
            "3888", NEXT_NIGHT, _at(NEXT_NIGHT, 23, 23), has_complete_journey=False
        )
        item = {"TRAIN_ID": "3888", "SCHED_DEP_DATE": _njt(_at(NEXT_NIGHT, 1, 8))}

        picked = njt_row_for_board_item(
            [tonight, last_night], item, NEXT_NIGHT, station_code="NY"
        )
        assert picked is last_night

    def test_no_row_for_the_run_means_no_refresh(self):
        """Better skip the item than write it onto another night's row."""
        tonight = _row("3888", NEXT_NIGHT, _at(NEXT_NIGHT, 23, 23))
        _add_3888_stops(tonight, NEXT_NIGHT)
        item = {"TRAIN_ID": "3888", "SCHED_DEP_DATE": _njt(_at(NEXT_NIGHT, 1, 8))}

        assert (
            njt_row_for_board_item([tonight], item, NEXT_NIGHT, station_code="NY")
            is None
        )

    def test_item_without_departure_keeps_todays_row(self):
        yesterday = _row("3888", NIGHT, _at(NIGHT, 23, 23))
        today = _row("3888", NEXT_NIGHT, _at(NEXT_NIGHT, 23, 23))

        picked = njt_row_for_board_item(
            [yesterday, today], {}, NEXT_NIGHT, station_code="NY"
        )

        assert picked is today


class TestDiscoveryDatesByRun:
    """Discovery files sightings under their own run (real Postgres, no DB mocks)."""

    @staticmethod
    async def _observation_types(db_session, train_id: str) -> dict[date, str]:
        rows = await db_session.execute(
            select(TrainJourney.journey_date, TrainJourney.observation_type).where(
                TrainJourney.train_id == train_id
            )
        )
        return {row.journey_date: row.observation_type for row in rows}

    @pytest.mark.asyncio
    async def test_tail_seen_after_midnight_upgrades_last_nights_row(self, db_session):
        last_night = _row("3888", NIGHT, _at(NIGHT, 23, 23))
        _add_3888_stops(last_night, NIGHT)
        tonight = _row("3888", NEXT_NIGHT, _at(NEXT_NIGHT, 23, 23))
        _add_3888_stops(tonight, NEXT_NIGHT)
        db_session.add_all([last_night, tonight])
        await db_session.commit()
        collector = TrainDiscoveryCollector(AsyncMock())

        await collector.process_discovered_trains(
            db_session,
            "NY",
            [
                {
                    "TRAIN_ID": "3888",
                    "LINE": "NEC",
                    "LINE_NAME": "Northeast Corridor",
                    "DESTINATION": "New York",
                    "SCHED_DEP_DATE": _njt(_at(NEXT_NIGHT, 1, 8)),
                }
            ],
        )
        await db_session.commit()

        types = await self._observation_types(db_session, "3888")
        print(f"3888 rows after a 01:08 NY sighting: {types}")
        assert types == {NIGHT: "OBSERVED", NEXT_NIGHT: "SCHEDULED"}

    @pytest.mark.asyncio
    async def test_both_rows_within_6h_updates_own_day_row(self, db_session):
        """D at 20:00 and D+1 at 00:30: sighting of 00:30 updates D+1, not D."""
        evening = _row("3892", NIGHT, _at(NIGHT, 20, 0))
        _stop(evening, "TR", "Trenton", 0, scheduled_departure=_at(NIGHT, 20, 0))
        _stop(
            evening,
            "NY",
            "New York Penn Station",
            1,
            scheduled_arrival=_at(NIGHT, 21, 30),
        )
        early = _row("3892", NEXT_NIGHT, _at(NEXT_NIGHT, 0, 30))
        _stop(early, "TR", "Trenton", 0, scheduled_departure=_at(NEXT_NIGHT, 0, 30))
        _stop(
            early,
            "NY",
            "New York Penn Station",
            1,
            scheduled_arrival=_at(NEXT_NIGHT, 2, 0),
        )
        db_session.add_all([evening, early])
        await db_session.commit()
        collector = TrainDiscoveryCollector(AsyncMock())

        await collector.process_discovered_trains(
            db_session,
            "TR",
            [
                {
                    "TRAIN_ID": "3892",
                    "LINE": "NEC",
                    "LINE_NAME": "Northeast Corridor",
                    "DESTINATION": "New York",
                    "SCHED_DEP_DATE": _njt(_at(NEXT_NIGHT, 0, 30)),
                }
            ],
        )
        await db_session.commit()

        types = await self._observation_types(db_session, "3892")
        print(f"3892 both-within-6h rows after 00:30 TR sighting: {types}")
        assert types == {NIGHT: "SCHEDULED", NEXT_NIGHT: "OBSERVED"}

    @pytest.mark.asyncio
    async def test_both_rows_within_6h_without_stops_picks_closest_offset(
        self, db_session
    ):
        """Even before stops exist, closest offset picks D+1 (0s) over D (4.5h)."""
        evening = _row("3892", NIGHT, _at(NIGHT, 20, 0), has_complete_journey=False)
        early = _row(
            "3892", NEXT_NIGHT, _at(NEXT_NIGHT, 0, 30), has_complete_journey=False
        )
        db_session.add_all([evening, early])
        await db_session.commit()
        collector = TrainDiscoveryCollector(AsyncMock())

        await collector.process_discovered_trains(
            db_session,
            "TR",
            [
                {
                    "TRAIN_ID": "3892",
                    "LINE": "NEC",
                    "LINE_NAME": "Northeast Corridor",
                    "DESTINATION": "New York",
                    "SCHED_DEP_DATE": _njt(_at(NEXT_NIGHT, 0, 30)),
                }
            ],
        )
        await db_session.commit()

        types = await self._observation_types(db_session, "3892")
        print(f"3892 stop-less both-within-6h rows after 00:30 sighting: {types}")
        assert types == {NIGHT: "SCHEDULED", NEXT_NIGHT: "OBSERVED"}

    @pytest.mark.asyncio
    async def test_only_previous_day_row_within_6h_creates_own_day_row(
        self, db_session
    ):
        """Only D's 20:00 row exists (with stops): 00:30 creates D+1, leaves D untouched."""
        evening = _row("3892", NIGHT, _at(NIGHT, 20, 0))
        _stop(evening, "TR", "Trenton", 0, scheduled_departure=_at(NIGHT, 20, 0))
        _stop(
            evening,
            "NY",
            "New York Penn Station",
            1,
            scheduled_arrival=_at(NIGHT, 21, 30),
        )
        db_session.add(evening)
        await db_session.commit()
        collector = TrainDiscoveryCollector(AsyncMock())

        new_ids = await collector.process_discovered_trains(
            db_session,
            "TR",
            [
                {
                    "TRAIN_ID": "3892",
                    "LINE": "NEC",
                    "LINE_NAME": "Northeast Corridor",
                    "DESTINATION": "New York",
                    "SCHED_DEP_DATE": _njt(_at(NEXT_NIGHT, 0, 30)),
                }
            ],
        )
        await db_session.commit()

        types = await self._observation_types(db_session, "3892")
        print(f"3892 rows when only D existed (new_ids={new_ids}): {types}")
        assert new_ids == {"3892"}
        assert types == {NIGHT: "SCHEDULED", NEXT_NIGHT: "OBSERVED"}

    @pytest.mark.asyncio
    async def test_only_next_day_row_exists_tail_sighting_is_skipped(self, db_session):
        """Only D+1's 23:23 row exists: last night's 01:08 tail must not corrupt it."""
        tonight = _row("3888", NEXT_NIGHT, _at(NEXT_NIGHT, 23, 23))
        _add_3888_stops(tonight, NEXT_NIGHT)
        db_session.add(tonight)
        await db_session.commit()
        collector = TrainDiscoveryCollector(AsyncMock())

        new_ids = await collector.process_discovered_trains(
            db_session,
            "NY",
            [
                {
                    "TRAIN_ID": "3888",
                    "LINE": "NEC",
                    "LINE_NAME": "Northeast Corridor",
                    "DESTINATION": "New York",
                    "SCHED_DEP_DATE": _njt(_at(NEXT_NIGHT, 1, 8)),
                }
            ],
        )
        await db_session.commit()

        types = await self._observation_types(db_session, "3888")
        print(f"3888 rows when only D+1 existed (new_ids={new_ids}): {types}")
        assert new_ids == set()
        assert types == {NEXT_NIGHT: "SCHEDULED"}


class TestBoardRefreshByRun:
    """DepartureService board refresh and stale per-train pass (real Postgres)."""

    @staticmethod
    async def _rows_by_date(db_session, train_id: str) -> dict[date, TrainJourney]:
        result = await db_session.execute(
            select(TrainJourney)
            .where(TrainJourney.train_id == train_id, TrainJourney.data_source == "NJT")
            .options(selectinload(TrainJourney.stops))
            .execution_options(populate_existing=True)
        )
        return {j.journey_date: j for j in result.scalars().all()}

    @pytest.mark.asyncio
    async def test_both_rows_within_6h_board_refresh_updates_own_day_row(
        self, db_session
    ):
        """Board refresh agrees with discovery: 00:30 sighting updates D+1, leaves D alone."""
        today = now_et().date()
        yesterday = today - timedelta(days=1)
        stale_at = now_et() - timedelta(minutes=5)

        evening = _row(
            "3892", yesterday, _at(yesterday, 20, 0), last_updated_at=stale_at
        )
        _stop(evening, "TR", "Trenton", 0, scheduled_departure=_at(yesterday, 20, 0))
        _stop(
            evening,
            "NY",
            "New York Penn Station",
            1,
            scheduled_arrival=_at(yesterday, 21, 30),
        )
        early = _row("3892", today, _at(today, 0, 30), last_updated_at=stale_at)
        _stop(early, "TR", "Trenton", 0, scheduled_departure=_at(today, 0, 30))
        _stop(
            early,
            "NY",
            "New York Penn Station",
            1,
            scheduled_arrival=_at(today, 2, 0),
        )
        db_session.add_all([evening, early])
        await db_session.commit()

        board_item = {
            "TRAIN_ID": "3892",
            "LINE": "NEC",
            "LINE_NAME": "Northeast Corridor",
            "DESTINATION": "New York",
            "SCHED_DEP_DATE": _njt(_at(today, 0, 30)),
            "STOPS": [
                {
                    "STATION_2CHAR": "TR",
                    "STATIONNAME": "Trenton",
                    "SCHED_DEP_DATE": _njt(_at(today, 0, 30)),
                    "TIME": _njt(_at(today, 0, 30)),
                    "DEP_TIME": _njt(_at(today, 0, 30)),
                    "DEPARTED": "NO",
                },
                {
                    "STATION_2CHAR": "NY",
                    "STATIONNAME": "New York Penn Station",
                    "SCHED_ARR_DATE": _njt(_at(today, 2, 0)),
                    "TIME": _njt(_at(today, 2, 0)),
                    "DEPARTED": "NO",
                },
            ],
        }

        service = DepartureService()
        stub_client = AsyncMock()
        stub_client.get_train_schedule_with_stops = AsyncMock(
            return_value={"ITEMS": [board_item]}
        )
        stub_client.close = AsyncMock()

        with patch(
            "trackrat.services.departure.NJTransitClient", return_value=stub_client
        ):
            await service._ensure_fresh_station_data(
                db_session, "TR", today, skip_individual_refresh=True
            )

        rows = await self._rows_by_date(db_session, "3892")
        print(
            "board refresh both-within-6h:",
            {d: (j.observation_type, j.update_count) for d, j in rows.items()},
        )
        assert rows[today].observation_type == "OBSERVED"
        assert rows[today].update_count == 2
        assert rows[yesterday].observation_type == "SCHEDULED"
        assert rows[yesterday].update_count == 1

    @pytest.mark.asyncio
    async def test_only_previous_day_row_within_6h_board_refresh_skips_it(
        self, db_session
    ):
        """Board refresh must not overwrite D's 20:00 row when D+1 has no row yet."""
        today = now_et().date()
        yesterday = today - timedelta(days=1)
        stale_at = now_et() - timedelta(minutes=5)

        evening = _row(
            "3892", yesterday, _at(yesterday, 20, 0), last_updated_at=stale_at
        )
        _stop(evening, "TR", "Trenton", 0, scheduled_departure=_at(yesterday, 20, 0))
        _stop(
            evening,
            "NY",
            "New York Penn Station",
            1,
            scheduled_arrival=_at(yesterday, 21, 30),
        )
        db_session.add(evening)
        await db_session.commit()

        board_item = {
            "TRAIN_ID": "3892",
            "LINE": "NEC",
            "LINE_NAME": "Northeast Corridor",
            "DESTINATION": "New York",
            "SCHED_DEP_DATE": _njt(_at(today, 0, 30)),
            "STOPS": [
                {
                    "STATION_2CHAR": "TR",
                    "STATIONNAME": "Trenton",
                    "SCHED_DEP_DATE": _njt(_at(today, 0, 30)),
                    "TIME": _njt(_at(today, 0, 30)),
                    "DEP_TIME": _njt(_at(today, 0, 30)),
                    "DEPARTED": "NO",
                },
            ],
        }

        service = DepartureService()
        stub_client = AsyncMock()
        stub_client.get_train_schedule_with_stops = AsyncMock(
            return_value={"ITEMS": [board_item]}
        )
        stub_client.close = AsyncMock()

        with patch(
            "trackrat.services.departure.NJTransitClient", return_value=stub_client
        ):
            await service._ensure_fresh_station_data(
                db_session, "TR", today, skip_individual_refresh=True
            )

        rows = await self._rows_by_date(db_session, "3892")
        print(
            "board refresh evening-only:",
            {d: (j.observation_type, j.update_count) for d, j in rows.items()},
        )
        assert list(rows.keys()) == [yesterday]
        assert rows[yesterday].observation_type == "SCHEDULED"
        assert rows[yesterday].update_count == 1

    @pytest.mark.asyncio
    async def test_after_midnight_tail_board_refresh_updates_last_nights_row(
        self, db_session
    ):
        """3888 seen at NY at 01:08 updates yesterday's row, leaving today's alone."""
        today = now_et().date()
        yesterday = today - timedelta(days=1)
        stale_at = now_et() - timedelta(minutes=5)

        last_night = _row(
            "3888", yesterday, _at(yesterday, 23, 23), last_updated_at=stale_at
        )
        _add_3888_stops(last_night, yesterday)
        tonight = _row("3888", today, _at(today, 23, 23), last_updated_at=stale_at)
        _add_3888_stops(tonight, today)
        db_session.add_all([last_night, tonight])
        await db_session.commit()

        board_item = {
            "TRAIN_ID": "3888",
            "LINE": "NEC",
            "LINE_NAME": "Northeast Corridor",
            "DESTINATION": "New York",
            "SCHED_DEP_DATE": _njt(_at(today, 1, 8)),
            "STOPS": [
                {
                    "STATION_2CHAR": "TR",
                    "STATIONNAME": "Trenton",
                    "SCHED_DEP_DATE": _njt(_at(yesterday, 23, 23)),
                    "TIME": _njt(_at(yesterday, 23, 23)),
                    "DEP_TIME": _njt(_at(yesterday, 23, 23)),
                    "DEPARTED": "YES",
                },
                {
                    "STATION_2CHAR": "MU",
                    "STATIONNAME": "Metuchen",
                    "SCHED_DEP_DATE": _njt(_at(today, 0, 0)),
                    "TIME": _njt(_at(today, 0, 0)),
                    "DEP_TIME": _njt(_at(today, 0, 0)),
                    "DEPARTED": "YES",
                },
                {
                    "STATION_2CHAR": "NY",
                    "STATIONNAME": "New York Penn Station",
                    "SCHED_ARR_DATE": _njt(_at(today, 1, 8)),
                    "TIME": _njt(_at(today, 1, 8)),
                    "DEPARTED": "NO",
                },
            ],
        }

        service = DepartureService()
        stub_client = AsyncMock()
        stub_client.get_train_schedule_with_stops = AsyncMock(
            return_value={"ITEMS": [board_item]}
        )
        stub_client.close = AsyncMock()

        with patch(
            "trackrat.services.departure.NJTransitClient", return_value=stub_client
        ):
            await service._ensure_fresh_station_data(
                db_session, "NY", today, skip_individual_refresh=True
            )

        rows = await self._rows_by_date(db_session, "3888")
        print(
            "board refresh 3888 after midnight:",
            {d: (j.observation_type, j.update_count) for d, j in rows.items()},
        )
        assert rows[yesterday].observation_type == "OBSERVED"
        assert rows[yesterday].update_count == 2
        assert rows[today].observation_type == "SCHEDULED"
        assert rows[today].update_count == 1

    @pytest.mark.asyncio
    async def test_stale_per_train_refresh_refreshes_yesterday_in_progress_run(
        self, db_session
    ):
        """After midnight, the second pass refreshes yesterday-dated runs still in progress."""
        today = now_et().date()
        yesterday = today - timedelta(days=1)
        stale_at = now_et() - timedelta(minutes=5)

        in_progress = _row(
            "3888",
            yesterday,
            _at(yesterday, 23, 23),
            observation_type="OBSERVED",
            last_updated_at=stale_at,
        )
        _add_3888_stops(in_progress, yesterday)
        db_session.add(in_progress)
        await db_session.commit()

        stop_list_response = NJTransitTrainData(
            TRAIN_ID="3888",
            LINECODE="NE",
            BACKCOLOR="#EE3A43",
            FORECOLOR="#FFFFFF",
            SHADOWCOLOR="#000000",
            DESTINATION="New York",
            STOPS=[
                NJTransitStopData(
                    STATION_2CHAR="TR",
                    STATIONNAME="Trenton",
                    SCHED_DEP_DATE=_njt(_at(yesterday, 23, 23)),
                    TIME=_njt(_at(yesterday, 23, 23)),
                    DEP_TIME=_njt(_at(yesterday, 23, 25)),
                    DEPARTED="YES",
                ),
                NJTransitStopData(
                    STATION_2CHAR="MU",
                    STATIONNAME="Metuchen",
                    SCHED_DEP_DATE=_njt(_at(today, 0, 0)),
                    TIME=_njt(_at(today, 0, 2)),
                    DEP_TIME=_njt(_at(today, 0, 0)),
                    DEPARTED="YES",
                ),
                NJTransitStopData(
                    STATION_2CHAR="NY",
                    STATIONNAME="New York Penn Station",
                    SCHED_ARR_DATE=_njt(_at(today, 1, 8)),
                    TIME=_njt(_at(today, 1, 10)),
                    DEPARTED="NO",
                ),
            ],
        )

        service = DepartureService()
        stub_client = AsyncMock()
        # Train 3888 has already passed MU, so the upcoming board is empty;
        # the second pass must pick up yesterday's row and call getTrainStopList.
        stub_client.get_train_schedule_with_stops = AsyncMock(
            return_value={"ITEMS": []}
        )
        stub_client.get_train_stop_list = AsyncMock(return_value=stop_list_response)
        stub_client.close = AsyncMock()

        with patch(
            "trackrat.services.departure.NJTransitClient", return_value=stub_client
        ):
            await service._ensure_fresh_station_data(
                db_session,
                "MU",
                today,
                skip_individual_refresh=False,
                hide_departed=False,
            )

        rows = await self._rows_by_date(db_session, "3888")
        refreshed = rows[yesterday]
        print(
            f"stale per-train refresh of yesterday 3888: "
            f"get_train_stop_list calls={stub_client.get_train_stop_list.await_count}, "
            f"last_updated_at={refreshed.last_updated_at} (was {stale_at})"
        )
        stub_client.get_train_stop_list.assert_awaited_once_with("3888")
        assert refreshed.last_updated_at > stale_at
