"""NJT board sightings across midnight land on their own run's row (#2066).

NJT reuses a train number across days, and rows are dated by the run's origin
departure (#1499): 3888 leaves Trenton at 23:23 and reaches New York at 01:08,
so its run is filed under the day it left. Both the station-board refresh
(``DepartureService``) and discovery (``TrainDiscoveryCollector``) share
``njt_row_for_board_item``:

- Candidates with a scheduled stop at the polled station (including equivalent
  codes like SC/SE/TS) must match within ``BOARD_STOP_MATCH_TOLERANCE_SECONDS``
  (2 min), comparing scheduled times only (never ``updated_departure`` /
  ``updated_arrival``), with no fallback to the 6h origin offset — even when
  ``has_complete_journey=False``.
- Candidates without a scheduled stop at the polled station are rejected when
  ``has_complete_journey=True``, and fall back to ``njt_run_offset_seconds``
  only when ``has_complete_journey=False`` (freshly discovered rows before
  collection, or 1-stop ``schedule.py`` placeholders at another station).

These tests run against real Postgres through ``process_discovered_trains``,
``DepartureService._ensure_fresh_station_data``,
``DepartureService._has_imminent_scheduled_njt``, and
``_stale_njt_station_conditions``.
"""

from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import and_, select
from sqlalchemy.orm import selectinload

from trackrat.collectors.njt.discovery import TrainDiscoveryCollector
from trackrat.collectors.njt.journey import (
    njt_row_for_board_item,
    njt_run_offset_seconds,
)
from trackrat.models.api import NJTransitStopData, NJTransitTrainData
from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.services.departure import DepartureService, _stale_njt_station_conditions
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

    def test_incomplete_one_stop_placeholder_matches_at_different_station(self):
        """A schedule.py 1-stop placeholder falls back to 6h offset at other stations."""
        placeholder = _row(
            "3810", NEXT_NIGHT, _at(NEXT_NIGHT, 5, 0), has_complete_journey=False
        )
        _stop(
            placeholder,
            "MP",
            "Metropark",
            None,
            scheduled_departure=_at(NEXT_NIGHT, 5, 15),
            scheduled_arrival=_at(NEXT_NIGHT, 5, 15),
        )
        item = {"TRAIN_ID": "3810", "SCHED_DEP_DATE": _njt(_at(NEXT_NIGHT, 5, 45))}

        picked = njt_row_for_board_item(
            [placeholder], item, NEXT_NIGHT, station_code="NY"
        )
        assert picked is placeholder

    def test_incomplete_one_stop_placeholder_rejects_mismatched_time_at_same_station(
        self,
    ):
        """Even with has_complete_journey=False, a stop at station_code must agree."""
        placeholder = _row("3892", NIGHT, _at(NIGHT, 20, 0), has_complete_journey=False)
        _stop(
            placeholder,
            "TR",
            "Trenton",
            None,
            scheduled_departure=_at(NIGHT, 20, 0),
            scheduled_arrival=_at(NIGHT, 20, 0),
        )
        item = {"TRAIN_ID": "3892", "SCHED_DEP_DATE": _njt(_at(NEXT_NIGHT, 0, 30))}

        assert (
            njt_row_for_board_item([placeholder], item, NEXT_NIGHT, station_code="TR")
            is None
        )

    def test_complete_journey_without_polled_station_is_rejected(self):
        """A complete journey missing station_code never falls back to the 6h offset."""
        evening = _row("3892", NIGHT, _at(NIGHT, 20, 0), has_complete_journey=True)
        _stop(evening, "TR", "Trenton", 0, scheduled_departure=_at(NIGHT, 20, 0))
        _stop(
            evening,
            "NY",
            "New York Penn Station",
            1,
            scheduled_arrival=_at(NIGHT, 21, 30),
        )
        item = {"TRAIN_ID": "3892", "SCHED_DEP_DATE": _njt(_at(NEXT_NIGHT, 0, 30))}

        assert (
            njt_row_for_board_item([evening], item, NEXT_NIGHT, station_code="MU")
            is None
        )

    def test_equivalent_station_codes_match_and_enforce_tolerance(self):
        """SC matches stops stored as SE or TS, and enforces 2-min tolerance across them."""
        for stored_code in ("SE", "TS"):
            last_night = _row("3888", NIGHT, _at(NIGHT, 23, 23))
            _stop(
                last_night,
                stored_code,
                "Secaucus Junction",
                1,
                scheduled_departure=_at(NEXT_NIGHT, 0, 55),
            )
            item = {"TRAIN_ID": "3888", "SCHED_DEP_DATE": _njt(_at(NEXT_NIGHT, 0, 55))}
            assert (
                njt_row_for_board_item(
                    [last_night], item, NEXT_NIGHT, station_code="SC"
                )
                is last_night
            )

        # Mismatched time at SE queried as SC is rejected even on an incomplete row.
        incomplete = _row("3892", NIGHT, _at(NIGHT, 20, 0), has_complete_journey=False)
        _stop(
            incomplete,
            "SE",
            "Secaucus Junction",
            None,
            scheduled_departure=_at(NIGHT, 20, 45),
        )
        mismatched_item = {
            "TRAIN_ID": "3892",
            "SCHED_DEP_DATE": _njt(_at(NEXT_NIGHT, 0, 30)),
        }
        assert (
            njt_row_for_board_item(
                [incomplete], mismatched_item, NEXT_NIGHT, station_code="SC"
            )
            is None
        )

    def test_malformed_sched_dep_date_returns_none(self):
        row = _row("3888", NEXT_NIGHT, _at(NEXT_NIGHT, 23, 23))
        item = {"TRAIN_ID": "3888", "SCHED_DEP_DATE": "not-a-timestamp"}

        assert (
            njt_row_for_board_item([row], item, NEXT_NIGHT, station_code="NY") is None
        )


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

    @pytest.mark.asyncio
    async def test_incomplete_one_stop_placeholder_discovered_at_different_station(
        self, db_session
    ):
        """A 1-stop schedule.py placeholder (has_complete_journey=False) upgrades at other stations."""
        # Mirrors 04:30 schedule run creating tomorrow's 05:00 train with 1 stop at MP.
        placeholder = _row(
            "3810",
            NEXT_NIGHT,
            _at(NEXT_NIGHT, 5, 0),
            observation_type="SCHEDULED",
            origin="MP",
            terminal="MP",
            has_complete_journey=False,
        )
        _stop(
            placeholder,
            "MP",
            "Metropark",
            None,
            scheduled_departure=_at(NEXT_NIGHT, 5, 15),
            scheduled_arrival=_at(NEXT_NIGHT, 5, 15),
        )
        db_session.add(placeholder)
        await db_session.commit()
        collector = TrainDiscoveryCollector(AsyncMock())

        await collector.process_discovered_trains(
            db_session,
            "NY",
            [
                {
                    "TRAIN_ID": "3810",
                    "LINE": "NEC",
                    "LINE_NAME": "Northeast Corridor",
                    "DESTINATION": "New York",
                    "SCHED_DEP_DATE": _njt(_at(NEXT_NIGHT, 5, 45)),
                }
            ],
        )
        await db_session.commit()

        types = await self._observation_types(db_session, "3810")
        print(f"3810 1-stop placeholder discovered at NY: {types}")
        assert types == {NEXT_NIGHT: "OBSERVED"}

    @pytest.mark.asyncio
    async def test_incomplete_one_stop_placeholder_mismatched_same_station_creates_own_day_row(
        self, db_session
    ):
        """A 1-stop placeholder at TR (20:00 D) must not absorb 00:30 D+1 at TR."""
        evening = _row(
            "3892",
            NIGHT,
            _at(NIGHT, 20, 0),
            observation_type="SCHEDULED",
            origin="TR",
            terminal="TR",
            has_complete_journey=False,
        )
        _stop(
            evening,
            "TR",
            "Trenton",
            None,
            scheduled_departure=_at(NIGHT, 20, 0),
            scheduled_arrival=_at(NIGHT, 20, 0),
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
        print(
            f"3892 1-stop placeholder same-station mismatch (new_ids={new_ids}): {types}"
        )
        assert new_ids == {"3892"}
        assert types == {NIGHT: "SCHEDULED", NEXT_NIGHT: "OBSERVED"}

    @pytest.mark.asyncio
    async def test_equivalent_station_code_discovery_upgrades_last_nights_row(
        self, db_session
    ):
        """Polling SC matches a stop stored as SE on last night's cross-midnight run."""
        last_night = _row("3888", NIGHT, _at(NIGHT, 23, 23))
        _stop(
            last_night,
            "SE",
            "Secaucus Junction",
            1,
            scheduled_departure=_at(NEXT_NIGHT, 0, 55),
        )
        tonight = _row("3888", NEXT_NIGHT, _at(NEXT_NIGHT, 23, 23))
        _stop(
            tonight,
            "SE",
            "Secaucus Junction",
            1,
            scheduled_departure=_at(NEXT_NIGHT + timedelta(days=1), 0, 55),
        )
        db_session.add_all([last_night, tonight])
        await db_session.commit()
        collector = TrainDiscoveryCollector(AsyncMock())

        await collector.process_discovered_trains(
            db_session,
            "SC",
            [
                {
                    "TRAIN_ID": "3888",
                    "LINE": "NEC",
                    "LINE_NAME": "Northeast Corridor",
                    "DESTINATION": "New York",
                    "SCHED_DEP_DATE": _njt(_at(NEXT_NIGHT, 0, 55)),
                }
            ],
        )
        await db_session.commit()

        types = await self._observation_types(db_session, "3888")
        print(f"3888 SC discovery against SE stop: {types}")
        assert types == {NIGHT: "OBSERVED", NEXT_NIGHT: "SCHEDULED"}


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
        # A stale today row at TR ensures the bulk board refresh executes
        # rather than short-circuiting on _stale_njt_station_conditions.
        trigger = _row("3800", today, _at(today, 6, 0), last_updated_at=stale_at)
        _stop(trigger, "TR", "Trenton", 0, scheduled_departure=_at(today, 6, 0))
        db_session.add_all([evening, trigger])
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

        stub_client.get_train_schedule_with_stops.assert_awaited_once_with("TR")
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
        # Past the sweep interval the second pass now requires (#2192).
        stale_at = now_et() - timedelta(minutes=30)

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

    @pytest.mark.asyncio
    async def test_incomplete_one_stop_placeholder_refreshed_at_different_station_promotes(
        self, db_session
    ):
        """A schedule.py 1-stop placeholder (e.g. NJTransitNullDataError) promotes from another station's board."""
        today = now_et().date()
        stale_at = now_et() - timedelta(minutes=5)

        placeholder = _row(
            "3810",
            today,
            _at(today, 8, 0),
            observation_type="SCHEDULED",
            origin="TR",
            terminal="TR",
            last_updated_at=stale_at,
            has_complete_journey=False,
        )
        _stop(
            placeholder,
            "TR",
            "Trenton",
            None,
            scheduled_departure=_at(today, 8, 0),
            scheduled_arrival=_at(today, 8, 0),
        )
        # Another stale train stopping at MU triggers MU's station board refresh.
        trigger = _row("3800", today, _at(today, 8, 10), last_updated_at=stale_at)
        _stop(trigger, "MU", "Metuchen", 0, scheduled_departure=_at(today, 8, 10))
        db_session.add_all([placeholder, trigger])
        await db_session.commit()

        board_item = {
            "TRAIN_ID": "3810",
            "LINE": "NEC",
            "LINE_NAME": "Northeast Corridor",
            "DESTINATION": "New York",
            "SCHED_DEP_DATE": _njt(_at(today, 8, 35)),
            "STOPS": [
                {
                    "STATION_2CHAR": "TR",
                    "STATIONNAME": "Trenton",
                    "SCHED_DEP_DATE": _njt(_at(today, 8, 0)),
                    "TIME": _njt(_at(today, 8, 0)),
                    "DEP_TIME": _njt(_at(today, 8, 0)),
                    "DEPARTED": "YES",
                },
                {
                    "STATION_2CHAR": "MU",
                    "STATIONNAME": "Metuchen",
                    "SCHED_DEP_DATE": _njt(_at(today, 8, 35)),
                    "TIME": _njt(_at(today, 8, 35)),
                    "DEP_TIME": _njt(_at(today, 8, 35)),
                    "DEPARTED": "NO",
                },
                {
                    "STATION_2CHAR": "NY",
                    "STATIONNAME": "New York Penn Station",
                    "SCHED_ARR_DATE": _njt(_at(today, 9, 25)),
                    "TIME": _njt(_at(today, 9, 25)),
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
                db_session, "MU", today, skip_individual_refresh=True
            )

        rows = await self._rows_by_date(db_session, "3810")
        updated = rows[today]
        print(
            f"1-stop placeholder refreshed at MU: obs={updated.observation_type}, "
            f"complete={updated.has_complete_journey}, stops={len(updated.stops)}"
        )
        assert updated.observation_type == "OBSERVED"
        assert updated.has_complete_journey is True
        assert updated.stops_count == 3
        assert {s.station_code for s in updated.stops} == {"TR", "MU", "NY"}

    @pytest.mark.asyncio
    async def test_incomplete_one_stop_placeholder_mismatched_same_station_skipped(
        self, db_session
    ):
        """A 1-stop placeholder at TR (20:00 yesterday) is NOT overwritten by 00:30 today at TR."""
        today = now_et().date()
        yesterday = today - timedelta(days=1)
        stale_at = now_et() - timedelta(minutes=5)

        placeholder = _row(
            "3892",
            yesterday,
            _at(yesterday, 20, 0),
            observation_type="SCHEDULED",
            origin="TR",
            terminal="TR",
            last_updated_at=stale_at,
            has_complete_journey=False,
        )
        _stop(
            placeholder,
            "TR",
            "Trenton",
            None,
            scheduled_departure=_at(yesterday, 20, 0),
            scheduled_arrival=_at(yesterday, 20, 0),
        )
        trigger = _row("3800", today, _at(today, 6, 0), last_updated_at=stale_at)
        _stop(trigger, "TR", "Trenton", 0, scheduled_departure=_at(today, 6, 0))
        db_session.add_all([placeholder, trigger])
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

        stub_client.get_train_schedule_with_stops.assert_awaited_once_with("TR")
        rows = await self._rows_by_date(db_session, "3892")
        assert list(rows.keys()) == [yesterday]
        assert rows[yesterday].observation_type == "SCHEDULED"
        assert rows[yesterday].update_count == 1
        assert rows[yesterday].has_complete_journey is False

    @pytest.mark.asyncio
    async def test_equivalent_station_code_board_refresh_updates_matching_run(
        self, db_session
    ):
        """Refreshing SC matches stops stored as SE on last night's run, leaving today's alone."""
        today = now_et().date()
        yesterday = today - timedelta(days=1)
        stale_at = now_et() - timedelta(minutes=5)

        last_night = _row(
            "3888", yesterday, _at(yesterday, 23, 23), last_updated_at=stale_at
        )
        _stop(
            last_night,
            "SE",
            "Secaucus Junction",
            1,
            scheduled_departure=_at(today, 0, 55),
        )
        tonight = _row("3888", today, _at(today, 23, 23), last_updated_at=stale_at)
        _stop(
            tonight,
            "SE",
            "Secaucus Junction",
            1,
            scheduled_departure=_at(today + timedelta(days=1), 0, 55),
        )
        db_session.add_all([last_night, tonight])
        await db_session.commit()

        board_item = {
            "TRAIN_ID": "3888",
            "LINE": "NEC",
            "LINE_NAME": "Northeast Corridor",
            "DESTINATION": "New York",
            "SCHED_DEP_DATE": _njt(_at(today, 0, 55)),
            "STOPS": [
                {
                    "STATION_2CHAR": "SE",
                    "STATIONNAME": "Secaucus Junction",
                    "SCHED_DEP_DATE": _njt(_at(today, 0, 55)),
                    "TIME": _njt(_at(today, 0, 55)),
                    "DEP_TIME": _njt(_at(today, 0, 55)),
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
                db_session, "SC", today, skip_individual_refresh=True
            )

        rows = await self._rows_by_date(db_session, "3888")
        print(
            "board refresh SC against SE:",
            {d: (j.observation_type, j.update_count) for d, j in rows.items()},
        )
        assert rows[yesterday].observation_type == "OBSERVED"
        assert rows[yesterday].update_count == 2
        assert rows[today].observation_type == "SCHEDULED"
        assert rows[today].update_count == 1

    @pytest.mark.asyncio
    async def test_malformed_sched_dep_date_does_not_abort_bulk_refresh(
        self, db_session
    ):
        """One malformed SCHED_DEP_DATE item is skipped without crashing the rest of the board."""
        today = now_et().date()
        stale_at = now_et() - timedelta(minutes=5)

        bad_row = _row("3801", today, _at(today, 8, 0), last_updated_at=stale_at)
        _stop(bad_row, "TR", "Trenton", 0, scheduled_departure=_at(today, 8, 0))
        good_row = _row("3802", today, _at(today, 8, 15), last_updated_at=stale_at)
        _stop(good_row, "TR", "Trenton", 0, scheduled_departure=_at(today, 8, 15))
        db_session.add_all([bad_row, good_row])
        await db_session.commit()

        bad_item = {
            "TRAIN_ID": "3801",
            "LINE": "NEC",
            "DESTINATION": "New York",
            "SCHED_DEP_DATE": "NOT-A-DATE",
            "STOPS": [],
        }
        good_item = {
            "TRAIN_ID": "3802",
            "LINE": "NEC",
            "LINE_NAME": "Northeast Corridor",
            "DESTINATION": "New York",
            "SCHED_DEP_DATE": _njt(_at(today, 8, 15)),
            "STOPS": [
                {
                    "STATION_2CHAR": "TR",
                    "STATIONNAME": "Trenton",
                    "SCHED_DEP_DATE": _njt(_at(today, 8, 15)),
                    "TIME": _njt(_at(today, 8, 15)),
                    "DEP_TIME": _njt(_at(today, 8, 15)),
                    "DEPARTED": "NO",
                },
            ],
        }

        service = DepartureService()
        stub_client = AsyncMock()
        stub_client.get_train_schedule_with_stops = AsyncMock(
            return_value={"ITEMS": [bad_item, good_item]}
        )
        stub_client.close = AsyncMock()

        with patch(
            "trackrat.services.departure.NJTransitClient", return_value=stub_client
        ):
            await service._ensure_fresh_station_data(
                db_session, "TR", today, skip_individual_refresh=True
            )

        bad_rows = await self._rows_by_date(db_session, "3801")
        good_rows = await self._rows_by_date(db_session, "3802")
        assert bad_rows[today].observation_type == "SCHEDULED"
        assert bad_rows[today].update_count == 1
        assert good_rows[today].observation_type == "OBSERVED"
        assert good_rows[today].update_count == 2

    @pytest.mark.asyncio
    async def test_stale_conditions_exclude_yesterday_daytime_and_include_cross_midnight(
        self, db_session
    ):
        """Yesterday's daytime uncompleted row is excluded today; cross-midnight runs stay included."""
        today = now_et().date()
        yesterday = today - timedelta(days=1)
        stale_at = now_et() - timedelta(minutes=5)
        cutoff_time = now_et() - timedelta(seconds=60)

        # Yesterday's 14:00 daytime uncompleted row (e.g. NJTransitNullDataError):
        # must NOT match _stale_njt_station_conditions today.
        yesterday_daytime = _row(
            "3840",
            yesterday,
            _at(yesterday, 14, 0),
            observation_type="SCHEDULED",
            last_updated_at=stale_at,
            has_complete_journey=False,
        )
        _stop(
            yesterday_daytime,
            "MU",
            "Metuchen",
            None,
            scheduled_departure=_at(yesterday, 14, 0),
            scheduled_arrival=_at(yesterday, 14, 0),
        )
        db_session.add(yesterday_daytime)
        await db_session.commit()

        # Verify _ensure_fresh_station_data skips API calls when only yesterday's daytime row exists.
        service = DepartureService()
        stub_client = AsyncMock()
        stub_client.get_train_schedule_with_stops = AsyncMock(
            return_value={"ITEMS": []}
        )
        stub_client.close = AsyncMock()
        with patch(
            "trackrat.services.departure.NJTransitClient", return_value=stub_client
        ):
            await service._ensure_fresh_station_data(
                db_session, "MU", today, skip_individual_refresh=True
            )
        stub_client.get_train_schedule_with_stops.assert_not_awaited()

        # Now add yesterday's cross-midnight run (23:30 origin, 00:15 today at MU,
        # 01:08 today terminal arrival-only at NY).
        cross_midnight = _row(
            "3888",
            yesterday,
            _at(yesterday, 23, 30),
            observation_type="OBSERVED",
            last_updated_at=stale_at,
        )
        _stop(
            cross_midnight,
            "TR",
            "Trenton",
            0,
            scheduled_departure=_at(yesterday, 23, 30),
        )
        _stop(
            cross_midnight,
            "MU",
            "Metuchen",
            1,
            scheduled_departure=_at(today, 0, 15),
        )
        _stop(
            cross_midnight,
            "NY",
            "New York Penn Station",
            2,
            scheduled_departure=None,
            scheduled_arrival=_at(today, 1, 8),
        )
        db_session.add(cross_midnight)
        await db_session.commit()

        mu_result = await db_session.execute(
            select(TrainJourney.train_id)
            .join(JourneyStop, JourneyStop.journey_id == TrainJourney.id)
            .where(and_(*_stale_njt_station_conditions("MU", today, cutoff_time)))
        )
        mu_train_ids = list(mu_result.scalars().all())
        print(f"stale MU trains on {today}: {mu_train_ids}")
        assert mu_train_ids == ["3888"]

        # Terminal stop with scheduled_departure=None, scheduled_arrival=01:08 today also matches.
        ny_result = await db_session.execute(
            select(TrainJourney.train_id)
            .join(JourneyStop, JourneyStop.journey_id == TrainJourney.id)
            .where(and_(*_stale_njt_station_conditions("NY", today, cutoff_time)))
        )
        ny_train_ids = list(ny_result.scalars().all())
        print(f"stale NY trains on {today}: {ny_train_ids}")
        assert ny_train_ids == ["3888"]

    @pytest.mark.asyncio
    async def test_has_imminent_scheduled_njt_includes_cross_midnight_prior_day_run(
        self, db_session
    ):
        """An imminent SCHEDULED cross-midnight run dated yesterday triggers inline JIT refresh."""
        current = now_et()
        today = current.date()
        yesterday = today - timedelta(days=1)
        stale_at = current - timedelta(minutes=5)

        # Yesterday's daytime row with a past departure must not trigger.
        past_daytime = _row(
            "3840",
            yesterday,
            _at(yesterday, 14, 0),
            observation_type="SCHEDULED",
            last_updated_at=stale_at,
        )
        _stop(
            past_daytime,
            "MU",
            "Metuchen",
            0,
            scheduled_departure=_at(yesterday, 14, 0),
        )
        db_session.add(past_daytime)
        await db_session.commit()

        service = DepartureService()
        assert (
            await service._has_imminent_scheduled_njt(db_session, "MU", today) is False
        )

        # A yesterday-dated cross-midnight SCHEDULED run departing MU in 5 minutes MUST trigger.
        imminent_cross_midnight = _row(
            "3888",
            yesterday,
            _at(yesterday, 23, 30),
            observation_type="SCHEDULED",
            last_updated_at=stale_at,
        )
        _stop(
            imminent_cross_midnight,
            "MU",
            "Metuchen",
            1,
            scheduled_departure=current + timedelta(minutes=5),
        )
        db_session.add(imminent_cross_midnight)
        await db_session.commit()

        assert (
            await service._has_imminent_scheduled_njt(db_session, "MU", today) is True
        )
