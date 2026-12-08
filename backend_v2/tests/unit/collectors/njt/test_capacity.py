"""Tests for NJT crowding from the CAPACITY block (collectors/njt/capacity.py).

CAPACITY blocks are real, from NJT station boards captured 2026-12-03
(tests/fixtures/njt_capacity.json); tests run against real PostgreSQL.
"""

import json
from collections.abc import AsyncGenerator
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from trackrat.collectors.njt.capacity import apply_njt_capacity
from trackrat.collectors.njt.client import NJTransitClient
from trackrat.collectors.njt.discovery import TrainDiscoveryCollector
from trackrat.collectors.njt.journey import JourneyCollector
from trackrat.models.api import NJTransitStopData, NJTransitTrainData
from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.utils.time import ET, now_et

FIXTURE: dict[str, Any] = json.loads(
    (Path(__file__).parents[3] / "fixtures" / "njt_capacity.json").read_text()
)
NJT_TIME_FORMAT = "%d-%b-%Y %I:%M:%S %p"


def _capacity(train_id: str) -> list[dict[str, Any]]:
    return json.loads(json.dumps(FIXTURE[train_id]))  # a copy each test may edit


def _et(hour: int, minute: int, second: int = 0) -> datetime:
    return ET.localize(datetime(2026, 12, 3, hour, minute, second))


async def _add_3872(session: AsyncSession) -> TrainJourney:
    """NEC 3872 to New York, counted at 19:55:05 between Rahway and Linden."""
    journey = TrainJourney(
        train_id="3872",
        journey_date=date(2026, 12, 3),
        data_source="NJT",
        observation_type="OBSERVED",
        line_code="NE",
        destination="New York",
        origin_station_code="TR",
        terminal_station_code="NY",
        scheduled_departure=_et(19, 2),
    )
    session.add(journey)
    for sequence, (code, arrived, departed) in enumerate(
        [
            ("MP", _et(19, 48), _et(19, 49)),
            ("RH", _et(19, 53, 30), _et(19, 54, 30)),
            ("LI", None, None),
        ]
    ):
        journey.stops.append(
            JourneyStop(
                station_code=code,
                station_name=code,
                stop_sequence=sequence,
                actual_arrival=arrived,
                actual_departure=departed,
            )
        )
    await session.commit()
    return journey


async def _observed(session: AsyncSession, journey_id: int) -> dict[str, str | None]:
    stops = await session.scalars(
        select(JourneyStop).where(JourneyStop.journey_id == journey_id)
    )
    return {stop.station_code: stop.crowding_observed for stop in stops}


class TestApplyNjtCapacity:
    async def test_train_level_colour_becomes_the_live_reading(
        self, db_session: AsyncSession
    ) -> None:
        journey = await _add_3872(db_session)
        await apply_njt_capacity(db_session, journey, _capacity("3872"))
        await db_session.commit()

        print(f"crowding={journey.crowding}")
        # Green train; the per-car list (car 5255 twice) is not used.
        assert journey.crowding == {
            "observed_at": "2026-12-03T19:55:05-05:00",
            "level": "MANY_SEATS",
            "quieter_section": None,
        }
        assert journey.car_count is None
        observed = await _observed(db_session, journey.id)
        print(f"observed={observed}")
        assert observed == {"MP": None, "RH": "MANY_SEATS", "LI": None}

    async def test_repeated_or_older_count_changes_nothing(
        self, db_session: AsyncSession
    ) -> None:
        journey = await _add_3872(db_session)
        await apply_njt_capacity(db_session, journey, _capacity("3872"))
        stored = dict(journey.crowding)

        yellow = _capacity("3872")
        yellow[0]["CUR_CAPACITY_COLOR"] = "#FFD300"
        await apply_njt_capacity(db_session, journey, yellow)
        assert journey.crowding == stored

        yellow[0]["CREATED_TIME"] = "03-Dec-2026 07:58:00 PM"
        await apply_njt_capacity(db_session, journey, yellow)
        print(f"crowding={journey.crowding}")
        assert journey.crowding["level"] == "FEW_SEATS"

    async def test_red_reads_as_standing_room(self, db_session: AsyncSession) -> None:
        # Staging logged #FF0000 for train 7816 on 2026-12-04.
        journey = await _add_3872(db_session)
        capacity = _capacity("3872")
        capacity[0]["CUR_CAPACITY_COLOR"] = "#FF0000"
        await apply_njt_capacity(db_session, journey, capacity)
        await db_session.commit()
        print(f"crowding={journey.crowding}")
        assert journey.crowding["level"] == "STANDING"
        assert (await _observed(db_session, journey.id))["RH"] == "STANDING"

    async def test_unknown_colour_is_not_stored(self, db_session: AsyncSession) -> None:
        journey = await _add_3872(db_session)
        capacity = _capacity("3872")
        capacity[0]["CUR_CAPACITY_COLOR"] = "#B22222"
        await apply_njt_capacity(db_session, journey, capacity)
        assert journey.crowding is None

    async def test_unparseable_count_time_is_not_stored(
        self, db_session: AsyncSession
    ) -> None:
        journey = await _add_3872(db_session)
        capacity = _capacity("3872")
        capacity[0]["CREATED_TIME"] = "not a time"
        await apply_njt_capacity(db_session, journey, capacity)
        print(f"crowding={journey.crowding}")
        assert journey.crowding is None

    async def test_day_old_count_is_stored_but_not_on_todays_stops(
        self, db_session: AsyncSession
    ) -> None:
        # 6270's block on 2026-12-03 was counted the evening before; the cue
        # ignores a reading that old, and it predates every departure.
        journey = await _add_3872(db_session)
        await apply_njt_capacity(db_session, journey, _capacity("6270"))
        print(f"crowding={journey.crowding}")
        assert journey.crowding["observed_at"] == "2026-12-02T22:02:18-05:00"
        assert set((await _observed(db_session, journey.id)).values()) == {None}

    async def test_no_block_changes_nothing(self, db_session: AsyncSession) -> None:
        journey = await _add_3872(db_session)
        await apply_njt_capacity(db_session, journey, [])
        await apply_njt_capacity(db_session, journey, None)
        assert journey.crowding is None

    async def test_malformed_entry_and_overflow_timestamp_are_ignored(
        self, db_session: AsyncSession
    ) -> None:
        journey = await _add_3872(db_session)
        await apply_njt_capacity(db_session, journey, ["not a dict"])  # type: ignore[list-item]
        assert journey.crowding is None

        capacity = _capacity("3872")
        capacity[0]["CREATED_TIME"] = "99999999999999999999"
        await apply_njt_capacity(db_session, journey, capacity)
        assert journey.crowding is None

        capacity[0]["CREATED_TIME"] = 12345  # non-string timestamp
        await apply_njt_capacity(db_session, journey, capacity)
        assert journey.crowding is None

    async def test_preloaded_stops_are_reused_directly(
        self, db_session: AsyncSession
    ) -> None:
        journey = await _add_3872(db_session)
        preloaded = list(
            await db_session.scalars(
                select(JourneyStop).where(JourneyStop.journey_id == journey.id)
            )
        )
        await apply_njt_capacity(
            db_session, journey, _capacity("3872"), stops=preloaded
        )
        observed = {stop.station_code: stop.crowding_observed for stop in preloaded}
        print(f"preloaded observed={observed}")
        assert observed == {"MP": None, "RH": "MANY_SEATS", "LI": None}


def test_stop_list_parses_with_and_without_capacity() -> None:
    empty = NJTransitTrainData(**FIXTURE["3883_stop_list"])
    assert empty.CAPACITY == []
    null_cap = NJTransitTrainData(**{**FIXTURE["3883_stop_list"], "CAPACITY": None})
    assert null_cap.CAPACITY == []
    bad_cap = NJTransitTrainData(
        **{**FIXTURE["3883_stop_list"], "CAPACITY": ["not a dict"]}
    )
    assert bad_cap.CAPACITY == []
    counted = NJTransitTrainData(
        **{**FIXTURE["3883_stop_list"], "CAPACITY": _capacity("5150")}
    )
    assert counted.CAPACITY[0]["CUR_CAPACITY_COLOR"] == "#0B6623"


@pytest.fixture
async def njt_client() -> AsyncGenerator[NJTransitClient, None]:
    # Never called: collection receives its API data via prefetched_train_data.
    client = NJTransitClient()
    try:
        yield client
    finally:
        await client.close()


async def test_journey_collection_stores_the_count(
    db_session: AsyncSession, njt_client: NJTransitClient
) -> None:
    """collect_journey_details reads CAPACITY from getTrainStopList."""
    departure = now_et().replace(second=0, microsecond=0) + timedelta(minutes=10)
    stops = [("RA", departure), ("NP", departure + timedelta(minutes=45))]
    journey = TrainJourney(
        train_id="5150",
        journey_date=departure.date(),
        data_source="NJT",
        observation_type="OBSERVED",
        line_code="RV",
        destination="New York",
        origin_station_code="RA",
        terminal_station_code="NP",
        scheduled_departure=departure,
        has_complete_journey=True,
        api_error_count=0,
        stops=[
            JourneyStop(
                station_code=code,
                station_name=code,
                stop_sequence=sequence,
                scheduled_departure=at,
                scheduled_arrival=at,
            )
            for sequence, (code, at) in enumerate(stops)
        ],
    )
    db_session.add(journey)
    await db_session.flush()

    counted_at = now_et().replace(microsecond=0) - timedelta(minutes=1)
    capacity = _capacity("5150")
    capacity[0]["CREATED_TIME"] = counted_at.strftime(NJT_TIME_FORMAT)
    train_data = NJTransitTrainData(
        TRAIN_ID="5150",
        LINECODE="RV",
        BACKCOLOR="#FAA634",
        FORECOLOR="black",
        SHADOWCOLOR="black",
        DESTINATION="New York",
        STOPS=[
            NJTransitStopData(
                STATION_2CHAR=code,
                STATIONNAME=code,
                TIME=at.strftime(NJT_TIME_FORMAT),
                DEP_TIME=at.strftime(NJT_TIME_FORMAT),
                SCHED_ARR_DATE=at.strftime(NJT_TIME_FORMAT),
                SCHED_DEP_DATE=at.strftime(NJT_TIME_FORMAT),
            )
            for code, at in stops
        ],
        CAPACITY=capacity,
    )

    await JourneyCollector(njt_client).collect_journey_details(
        db_session, journey, skip_enhancement=True, prefetched_train_data=train_data
    )
    await db_session.refresh(journey)
    print(f"crowding={journey.crowding}")
    assert journey.crowding == {
        "observed_at": counted_at.isoformat(),
        "level": "MANY_SEATS",
        "quieter_section": None,
    }


def _board_item(
    train_id: str, departure: datetime, counted_at: datetime
) -> dict[str, Any]:
    """A getTrainSchedule item for a Raritan Valley train seen at Raritan."""
    capacity = _capacity("5150")
    capacity[0]["CREATED_TIME"] = counted_at.strftime(NJT_TIME_FORMAT)
    return {
        "TRAIN_ID": train_id,
        "LINE": "RARV",
        "LINE_NAME": "Raritan Valley",
        "DESTINATION": "Newark Penn",
        "SCHED_DEP_DATE": departure.strftime(NJT_TIME_FORMAT),
        "STOPS": [
            {
                "STATION_2CHAR": code,
                "TIME": at.strftime(NJT_TIME_FORMAT),
                "DEP_TIME": at.strftime(NJT_TIME_FORMAT),
            }
            for code, at in [
                ("RA", departure),
                ("NP", departure + timedelta(minutes=45)),
            ]
        ],
        "CAPACITY": capacity,
    }


async def _discovered(
    session: AsyncSession, njt_client: NJTransitClient, item: dict[str, Any]
) -> TrainJourney:
    await TrainDiscoveryCollector(njt_client).process_discovered_trains(
        session, "RA", [item]
    )
    await session.commit()
    journey = await session.scalar(
        select(TrainJourney).where(TrainJourney.train_id == item["TRAIN_ID"])
    )
    assert journey is not None, f"discovery stored no row for {item['TRAIN_ID']}"
    await session.refresh(journey)
    print(
        f"train={journey.train_id} observation={journey.observation_type} "
        f"crowding={journey.crowding}"
    )
    return journey


class TestDiscoveryStoresTheCount:
    """Discovery reads the same board as the board refresh, so it must keep
    CAPACITY too: it marks the row fresh, which delays the next collection."""

    # Midday, so the sighting cannot belong to a run dated the day before.
    departure = now_et().replace(hour=13, minute=0, second=0, microsecond=0)
    counted_at = departure - timedelta(minutes=1)
    expected = {
        "observed_at": counted_at.isoformat(),
        "level": "MANY_SEATS",
        "quieter_section": None,
    }

    def _scheduled(self, train_id: str) -> TrainJourney:
        return TrainJourney(
            train_id=train_id,
            journey_date=self.departure.date(),
            data_source="NJT",
            observation_type="SCHEDULED",
            line_code="RV",
            destination="Newark Penn",
            origin_station_code="RA",
            terminal_station_code="NP",
            scheduled_departure=self.departure,
            has_complete_journey=True,
            stops=[
                JourneyStop(
                    station_code=code,
                    station_name=code,
                    stop_sequence=sequence,
                    scheduled_departure=at,
                    scheduled_arrival=at,
                )
                for sequence, (code, at) in enumerate(
                    [
                        ("RA", self.departure),
                        ("NP", self.departure + timedelta(minutes=45)),
                    ]
                )
            ],
        )

    async def test_on_a_train_already_on_record(
        self, db_session: AsyncSession, njt_client: NJTransitClient
    ) -> None:
        db_session.add(self._scheduled("5150"))
        await db_session.commit()

        journey = await _discovered(
            db_session,
            njt_client,
            _board_item("5150", self.departure, self.counted_at),
        )
        assert journey.observation_type == "OBSERVED"
        assert journey.crowding == self.expected

    async def test_on_a_scheduled_train_matched_under_another_number(
        self, db_session: AsyncSession, njt_client: NJTransitClient
    ) -> None:
        # The timetable called it 5148; the live board calls it 5150.
        db_session.add(self._scheduled("5148"))
        await db_session.commit()

        journey = await _discovered(
            db_session,
            njt_client,
            _board_item("5150", self.departure, self.counted_at),
        )
        assert journey.observation_type == "OBSERVED"
        assert journey.crowding == self.expected

    async def test_on_a_train_seen_for_the_first_time(
        self, db_session: AsyncSession, njt_client: NJTransitClient
    ) -> None:
        journey = await _discovered(
            db_session,
            njt_client,
            _board_item("5150", self.departure, self.counted_at),
        )
        assert journey.crowding == self.expected

    async def test_board_without_a_count_stores_nothing(
        self, db_session: AsyncSession, njt_client: NJTransitClient
    ) -> None:
        db_session.add(self._scheduled("5150"))
        await db_session.commit()
        item = _board_item("5150", self.departure, self.counted_at)
        del item["CAPACITY"]

        journey = await _discovered(db_session, njt_client, item)
        assert journey.observation_type == "OBSERVED"
        assert journey.crowding is None

    async def test_count_is_kept_when_the_board_lists_no_stops(
        self, db_session: AsyncSession, njt_client: NJTransitClient
    ) -> None:
        # The fuzzy-match and new-train paths mark the row fresh with or
        # without STOPS, so the count must not depend on them.
        item = _board_item("5150", self.departure, self.counted_at)
        del item["STOPS"]

        journey = await _discovered(db_session, njt_client, item)
        assert journey.crowding == self.expected
