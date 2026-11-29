"""NJT board sightings across midnight land on their own run's row (#2066).

NJT reuses a train number every night, and rows are dated by the run's origin
departure (#1499): 3888 leaves Trenton at 23:23 and reaches New York at 01:08,
so its run is filed under the day it left. Both the station-board refresh and
discovery used to file a sighting by the polled station's calendar date, so
after midnight 3888's tail landed on the *next* night's row, mixing two runs'
stops in one journey. These tests use real TrainJourney rows (and Postgres for
discovery) with the production 3888 / 3892 timings.
"""

from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from trackrat.collectors.njt.discovery import TrainDiscoveryCollector
from trackrat.collectors.njt.journey import (
    njt_row_for_board_item,
    njt_run_offset_seconds,
)
from trackrat.models.database import TrainJourney
from trackrat.utils.time import ET

NIGHT = date(2026, 11, 20)
NEXT_NIGHT = NIGHT + timedelta(days=1)


def _at(day: date, hh: int, mm: int) -> datetime:
    return ET.localize(datetime.combine(day, datetime.min.time())).replace(
        hour=hh, minute=mm
    )


def _njt(dt: datetime) -> str:
    """NJT's board timestamp format, e.g. '21-Nov-2026 01:08:00 AM'."""
    return dt.strftime("%d-%b-%Y %I:%M:%S %p")


def _row(train_id: str, journey_date: date, departure: datetime | None):
    return TrainJourney(
        train_id=train_id,
        journey_date=journey_date,
        data_source="NJT",
        observation_type="SCHEDULED",
        line_code="NE",
        line_name="Northeast Corridor",
        destination="New York",
        origin_station_code="TR",
        terminal_station_code="NY",
        scheduled_departure=departure,
        first_seen_at=_at(journey_date, 0, 30),
        last_updated_at=_at(journey_date, 0, 30),
        has_complete_journey=True,
    )


class TestRunOffset:
    def test_tail_after_midnight_is_the_run_that_left_before(self):
        offset = njt_run_offset_seconds(
            NIGHT, _at(NIGHT, 23, 23), _at(NEXT_NIGHT, 1, 8)
        )
        print(f"23:23 run vs 01:08 sighting: offset={offset}s")
        assert offset == 105 * 60

    def test_next_nights_run_is_another_run(self):
        offset = njt_run_offset_seconds(
            NEXT_NIGHT, _at(NEXT_NIGHT, 23, 23), _at(NEXT_NIGHT, 1, 8)
        )
        print(f"next night's 23:23 vs 01:08 sighting: offset={offset}")
        assert offset is None

    def test_row_discovered_downstream_still_matches_an_upstream_sighting(self):
        """A discovery row carries the polled station's later departure."""
        offset = njt_run_offset_seconds(
            NIGHT, _at(NEXT_NIGHT, 0, 30), _at(NIGHT, 23, 23)
        )
        assert offset == 67 * 60

    def test_row_without_departure_falls_back_to_its_date(self):
        assert njt_run_offset_seconds(NIGHT, None, _at(NIGHT, 23, 23)) == 0.0
        assert njt_run_offset_seconds(NIGHT, None, _at(NEXT_NIGHT, 1, 8)) is None


class TestBoardItemRow:
    """The station-board refresh picks among a number's rows for {±1 day}."""

    def test_after_midnight_tail_goes_to_the_run_that_left_last_night(self):
        last_night = _row("3888", NIGHT, _at(NIGHT, 23, 23))
        tonight = _row("3888", NEXT_NIGHT, _at(NEXT_NIGHT, 23, 23))
        item = {"TRAIN_ID": "3888", "SCHED_DEP_DATE": _njt(_at(NEXT_NIGHT, 1, 8))}

        picked = njt_row_for_board_item([tonight, last_night], item, NEXT_NIGHT)

        print(f"picked journey_date={picked and picked.journey_date}")
        assert picked is last_night

    def test_before_midnight_tomorrows_early_run_goes_to_tomorrows_row(self):
        """3892: at 23:59 the board lists tomorrow's 00:09 run."""
        this_morning = _row("3892", NIGHT, _at(NIGHT, 0, 9))
        tomorrow = _row("3892", NEXT_NIGHT, _at(NEXT_NIGHT, 0, 9))
        item = {"TRAIN_ID": "3892", "SCHED_DEP_DATE": _njt(_at(NEXT_NIGHT, 0, 9))}

        picked = njt_row_for_board_item([this_morning, tomorrow], item, NIGHT)

        assert picked is tomorrow

    def test_no_row_for_the_run_means_no_refresh(self):
        """Better skip the item than write it onto another night's row."""
        tonight = _row("3888", NEXT_NIGHT, _at(NEXT_NIGHT, 23, 23))
        item = {"TRAIN_ID": "3888", "SCHED_DEP_DATE": _njt(_at(NEXT_NIGHT, 1, 8))}

        assert njt_row_for_board_item([tonight], item, NEXT_NIGHT) is None

    def test_item_without_departure_keeps_todays_row(self):
        yesterday = _row("3888", NIGHT, _at(NIGHT, 23, 23))
        today = _row("3888", NEXT_NIGHT, _at(NEXT_NIGHT, 23, 23))

        picked = njt_row_for_board_item([yesterday, today], {}, NEXT_NIGHT)

        assert picked is today


class TestDiscoveryDatesByRun:
    """Discovery files a sighting under the run's own row (real Postgres)."""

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
        db_session.add(_row("3888", NIGHT, _at(NIGHT, 23, 23)))
        db_session.add(_row("3888", NEXT_NIGHT, _at(NEXT_NIGHT, 23, 23)))
        await db_session.commit()
        # The NJT client is not called by process_discovered_trains.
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
    async def test_overnight_run_seen_after_midnight_stays_on_its_own_day(
        self, db_session
    ):
        """A run that *leaves* at 00:30 is dated that day, not the night before."""
        db_session.add(_row("3896", NIGHT, _at(NIGHT, 0, 30)))
        db_session.add(_row("3896", NEXT_NIGHT, _at(NEXT_NIGHT, 0, 30)))
        await db_session.commit()
        collector = TrainDiscoveryCollector(AsyncMock())

        await collector.process_discovered_trains(
            db_session,
            "TR",
            [
                {
                    "TRAIN_ID": "3896",
                    "LINE": "NEC",
                    "LINE_NAME": "Northeast Corridor",
                    "DESTINATION": "New York",
                    "SCHED_DEP_DATE": _njt(_at(NEXT_NIGHT, 0, 40)),
                }
            ],
        )
        await db_session.commit()

        types = await self._observation_types(db_session, "3896")
        print(f"3896 rows after a 00:40 sighting: {types}")
        assert types == {NIGHT: "SCHEDULED", NEXT_NIGHT: "OBSERVED"}
