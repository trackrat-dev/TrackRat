"""
Unit tests for NJT schedule collector journey_date derivation (issue #1499).

The nightly schedule run covers a ~27-hour window, so it includes trains
departing after the next midnight. Those must be dated by their scheduled
departure date (the convention discovery uses: journey_date =
SCHED_DEP_DATE.date(), see discovery.py), NOT by the nightly run date.

The bug: every item was stamped journey_date = now_et().date() (the 00:30
run date). An after-midnight departure (visible in the window only as a
next-day occurrence) got a SCHEDULED row dated day D while discovery later
looked for day D+1 — both the exact match and the fuzzy match missed, a
duplicate OBSERVED journey was created, and the D-dated SCHEDULED row sat
as a permanent zombie on time-windowed departure queries.

Cross-midnight runs (origin departs before midnight, later stops after) are
the subtle case: each station's schedule item carries that station's own
departure date, so a naive per-item derivation would split one train across
two journey rows. The fix derives each train's journey_date from its
EARLIEST departure across all stations (= the origin), keeping one row.
"""

from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.fixtures.njt_api_responses import (
    NJT_TIME_FORMAT,
    StopBuilder,
    create_stop_list_response,
)
from trackrat.collectors.njt.client import NJTransitClient
from trackrat.collectors.njt.journey import is_prior_run_response
from trackrat.collectors.njt.schedule import NJTScheduleCollector
from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.utils.time import ET, now_et


@pytest.fixture
def mock_njt_client():
    return AsyncMock(spec=NJTransitClient)


@pytest.fixture
def schedule_collector(mock_njt_client):
    return NJTScheduleCollector(mock_njt_client)


def _station(code: str, name: str, items: list[dict]) -> dict:
    return {"STATION_2CHAR": code, "STATIONNAME": name, "ITEMS": items}


def _item(train_id: str, sched_dep, destination: str = "New York") -> dict:
    return {
        "TRAIN_ID": train_id,
        "SCHED_DEP_DATE": sched_dep.strftime(NJT_TIME_FORMAT),
        "DESTINATION": destination,
        "LINE": "Northeast Corridor",
        "TRACK": None,
    }


class TestScheduleJourneyDate:
    @pytest.mark.asyncio
    async def test_after_midnight_train_dated_by_departure_not_run_date(
        self, db_session: AsyncSession, schedule_collector
    ):
        """A train departing after the next midnight must get journey_date =
        its departure date (matching discovery's convention), not tonight's
        run date. Before the fix this produced a nightly zombie duplicate for
        every 00:00-00:30 departure (issue #1499).
        """
        run_date = now_et().date()
        # Tomorrow 00:15 — inside the 27h window, next service date.
        after_midnight_departure = (now_et() + timedelta(days=1)).replace(
            hour=0, minute=15, second=0, microsecond=0
        )

        schedule_data = [
            _station(
                "TR",
                "Trenton",
                [_item("9001", after_midnight_departure)],
            )
        ]

        await schedule_collector._process_schedule_data(db_session, schedule_data)

        journey = await db_session.scalar(
            select(TrainJourney).where(
                TrainJourney.train_id == "9001",
                TrainJourney.data_source == "NJT",
            )
        )
        assert journey is not None, "SCHEDULED journey must be created"
        assert journey.journey_date == after_midnight_departure.date(), (
            "journey_date must be the scheduled departure's date (what "
            "discovery derives from SCHED_DEP_DATE), not the nightly run date"
        )
        assert journey.journey_date != run_date or (
            after_midnight_departure.date() == run_date
        ), "After-midnight departures must not be stamped with the run date"

    @pytest.mark.asyncio
    async def test_cross_midnight_train_keeps_single_row_dated_by_origin(
        self, db_session: AsyncSession, schedule_collector
    ):
        """A train departing its origin before midnight with later stops
        after midnight must stay ONE journey row, dated by the origin
        departure — even when the post-midnight station is processed first.
        Each station's item carries that station's own departure date, so a
        naive per-item journey_date would split this train into two rows.
        """
        origin_departure = now_et().replace(hour=23, minute=50, second=0, microsecond=0)
        post_midnight_stop_departure = origin_departure + timedelta(minutes=30)
        assert post_midnight_stop_departure.date() != origin_departure.date()

        # Post-midnight station FIRST to prove order-independence: the
        # per-train earliest-departure pre-pass must supply the origin date
        # regardless of which station's item creates the row.
        schedule_data = [
            _station(
                "NP",
                "Newark Penn",
                [_item("9002", post_midnight_stop_departure)],
            ),
            _station(
                "NY",
                "New York Penn",
                [_item("9002", origin_departure)],
            ),
        ]

        await schedule_collector._process_schedule_data(db_session, schedule_data)

        journeys = (
            (
                await db_session.execute(
                    select(TrainJourney).where(
                        TrainJourney.train_id == "9002",
                        TrainJourney.data_source == "NJT",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(journeys) == 1, (
            "A cross-midnight train must produce exactly one journey row, "
            f"got {len(journeys)}: "
            f"{[(j.journey_date, j.scheduled_departure) for j in journeys]}"
        )
        journey = journeys[0]
        assert journey.journey_date == origin_departure.date(), (
            "The single row must be dated by the ORIGIN departure date, not "
            "a post-midnight intermediate stop's date"
        )
        assert journey.scheduled_departure == origin_departure, (
            "earliest-wins must converge scheduled_departure to the origin "
            "time even when a later station's item created the row"
        )

    @pytest.mark.asyncio
    async def test_same_date_train_unchanged_by_fix(
        self, db_session: AsyncSession, schedule_collector
    ):
        """A normal same-day train keeps run-date behavior: journey_date =
        departure date = today (regression guard for the common case).
        """
        departure = now_et().replace(hour=23, minute=0, second=0, microsecond=0)

        schedule_data = [_station("NY", "New York Penn", [_item("9003", departure)])]

        await schedule_collector._process_schedule_data(db_session, schedule_data)

        journey = await db_session.scalar(
            select(TrainJourney).where(
                TrainJourney.train_id == "9003",
                TrainJourney.data_source == "NJT",
            )
        )
        assert journey is not None
        assert journey.journey_date == departure.date()

    @pytest.mark.asyncio
    async def test_far_future_departure_date_rejected(
        self, db_session: AsyncSession, schedule_collector
    ):
        """A malformed-but-parseable SCHED_DEP_DATE that lands far in the
        future must be rejected before persisting, mirroring discovery's
        validate_journey_date guard. parse_njt_time is lenient and journey_date
        has no DB backstop, so otherwise a bad provider timestamp would create
        an out-of-window zombie SCHEDULED row.
        """
        far_future = now_et().replace(second=0, microsecond=0) + timedelta(days=400)

        schedule_data = [_station("NY", "New York Penn", [_item("9005", far_future)])]

        await schedule_collector._process_schedule_data(db_session, schedule_data)

        journey = await db_session.scalar(
            select(TrainJourney).where(
                TrainJourney.train_id == "9005",
                TrainJourney.data_source == "NJT",
            )
        )
        assert journey is None, (
            "A far-future (out-of-window) journey_date must be rejected, not "
            "persisted as a zombie SCHEDULED row"
        )

    @pytest.mark.asyncio
    async def test_stop_list_collection_covers_next_date_rows(
        self, db_session: AsyncSession, schedule_collector, mock_njt_client
    ):
        """The follow-up stop-list pass must pick up SCHEDULED rows dated
        tomorrow (after-midnight departures), not only run-date rows — a
        run-date-only filter would leave next-date rows without stop lists
        until observed.
        """
        tomorrow = now_et().date() + timedelta(days=1)
        departure = (now_et() + timedelta(days=1)).replace(
            hour=0, minute=15, second=0, microsecond=0
        )

        journey = TrainJourney(
            train_id="9004",
            journey_date=tomorrow,
            line_code="NE",
            line_name="Northeast Corridor",
            destination="New York",
            origin_station_code="TR",
            terminal_station_code="TR",
            data_source="NJT",
            observation_type="SCHEDULED",
            scheduled_departure=departure,
            has_complete_journey=False,
            stops_count=0,
        )
        db_session.add(journey)
        await db_session.flush()

        builder = StopBuilder()
        mock_njt_client.get_train_stop_list.return_value = create_stop_list_response(
            train_id="9004",
            line_code="NE",
            destination="New York",
            stops=[
                builder.build_stop(
                    "TR",
                    "Trenton",
                    departure.strftime(NJT_TIME_FORMAT),
                ),
                builder.build_stop(
                    "NY",
                    "New York Penn",
                    (departure + timedelta(minutes=75)).strftime(NJT_TIME_FORMAT),
                ),
            ],
        )

        stats = await schedule_collector._collect_stop_lists_for_scheduled_trains(
            db_session
        )

        assert stats["stop_collections_attempted"] == 1, (
            "A next-date SCHEDULED row must be included in the stop-list "
            "collection window"
        )
        assert stats["stop_collections_successful"] == 1

        await db_session.refresh(journey)
        assert journey.has_complete_journey is True
        stop_count = len(
            (
                await db_session.execute(
                    select(JourneyStop).where(JourneyStop.journey_id == journey.id)
                )
            )
            .scalars()
            .all()
        )
        assert stop_count == 2, "Full stop list must replace the placeholder"

    @pytest.mark.asyncio
    async def test_two_same_numbered_runs_in_one_window_get_separate_rows(
        self, db_session: AsyncSession, schedule_collector
    ):
        """The 27h window can contain BOTH service days' occurrence of an
        overnight train (~00:30-03:30 departures): today's 01:00 run AND
        tomorrow's 01:00 run share a TRAIN_ID. A single earliest-per-train
        date collapsed them onto the earlier date, so tomorrow's run lost
        its SCHEDULED row until the next nightly pass (PR #1510 review).
        Run clustering must date each occurrence by its own run's origin,
        producing two rows.
        """
        first_run_origin = now_et().replace(hour=1, minute=0, second=0, microsecond=0)
        first_run_later_stop = first_run_origin + timedelta(minutes=40)
        second_run_origin = first_run_origin + timedelta(days=1)

        schedule_data = [
            # One station's 27h board legitimately lists the train twice.
            _station(
                "NY",
                "New York Penn",
                [
                    _item("9006", first_run_origin),
                    _item("9006", second_run_origin),
                ],
            ),
            # A later stop chains into the FIRST run (40-min gap), proving
            # clustering keeps intra-run stops on the origin's date.
            _station(
                "NP",
                "Newark Penn",
                [_item("9006", first_run_later_stop)],
            ),
        ]

        await schedule_collector._process_schedule_data(db_session, schedule_data)

        journeys = (
            (
                await db_session.execute(
                    select(TrainJourney)
                    .where(
                        TrainJourney.train_id == "9006",
                        TrainJourney.data_source == "NJT",
                    )
                    .order_by(TrainJourney.journey_date)
                )
            )
            .scalars()
            .all()
        )
        assert len(journeys) == 2, (
            "Two same-numbered runs in one window must produce two rows, "
            f"got {[(j.journey_date, j.scheduled_departure) for j in journeys]}"
        )
        first_row, second_row = journeys
        assert (
            first_row.journey_date == first_run_origin.date()
        ), "Today's run must be dated by its own origin"
        assert first_row.scheduled_departure == first_run_origin, (
            "The intra-run later stop must converge to the run origin's "
            "departure, not fork a row or shift the date"
        )
        assert second_row.journey_date == second_run_origin.date(), (
            "Tomorrow's run must keep its own SCHEDULED row dated by its "
            "own origin — not collapse onto today's run"
        )
        assert second_row.scheduled_departure == second_run_origin


def _at(day: date, hh: int, mm: int, ss: int = 0) -> datetime:
    return ET.localize(datetime(day.year, day.month, day.day, hh, mm, ss))


def _prior_journey(
    train_id: str,
    run_date: date,
    departure: datetime,
    *,
    observation_type: str = "OBSERVED",
    has_complete_journey: bool = True,
    is_completed: bool = False,
) -> TrainJourney:
    return TrainJourney(
        train_id=train_id,
        journey_date=run_date,
        line_code="NE",
        line_name="Northeast Corridor",
        destination="New York",
        origin_station_code="TR",
        terminal_station_code="NY",
        data_source="NJT",
        observation_type=observation_type,
        scheduled_departure=departure,
        has_complete_journey=has_complete_journey,
        is_completed=is_completed,
        stops_count=0,
    )


def _add_stop(
    journey: TrainJourney,
    station_code: str,
    station_name: str,
    stop_sequence: int | None,
    *,
    scheduled_departure: datetime | None = None,
    scheduled_arrival: datetime | None = None,
) -> JourneyStop:
    return JourneyStop(
        journey=journey,
        station_code=station_code,
        station_name=station_name,
        stop_sequence=stop_sequence,
        scheduled_departure=scheduled_departure,
        scheduled_arrival=scheduled_arrival,
        has_departed_station=False,
    )


class TestSchedulePriorDayTail:
    """Issue #2157: 00:30 schedule job must not date last night's tail as today."""

    @pytest.mark.asyncio
    async def test_prior_night_tail_skipped_when_train_also_runs_tonight(
        self, db_session: AsyncSession, schedule_collector
    ):
        """Exact 7876 scenario: Saturday's 22:57→00:32 run is still in progress
        at Sunday 00:30, and Sunday's 22:57→00:32 run is also in the 27h window.
        Yesterday's post-midnight tail must be skipped so today's row gets
        tonight's 22:57 scheduled_departure (and is_prior_run_response catches
        yesterday's stop list).
        """
        today = now_et().date()
        yesterday = today - timedelta(days=1)
        tomorrow = today + timedelta(days=1)

        prior = _prior_journey("7876", yesterday, _at(yesterday, 22, 57))
        _add_stop(prior, "TR", "Trenton", 0, scheduled_departure=_at(yesterday, 22, 57))
        _add_stop(
            prior,
            "NZ",
            "North Elizabeth",
            1,
            scheduled_departure=_at(today, 0, 2, 15),
        )
        _add_stop(prior, "NP", "Newark Penn", 2, scheduled_departure=_at(today, 0, 12))
        _add_stop(
            prior,
            "NY",
            "New York Penn",
            3,
            scheduled_departure=None,
            scheduled_arrival=_at(today, 0, 32),
        )
        db_session.add(prior)
        await db_session.flush()

        # 00:30 schedule snapshot: yesterday's tail + tonight's full run
        schedule_data = [
            _station(
                "NZ",
                "North Elizabeth",
                [
                    _item("7876", _at(today, 0, 2, 15)),
                    _item("7876", _at(tomorrow, 0, 2, 15)),
                ],
            ),
            _station(
                "NP",
                "Newark Penn",
                [_item("7876", _at(today, 0, 12))],
            ),
            _station(
                "NY",
                "New York Penn",
                [
                    _item("7876", _at(today, 0, 32)),
                    _item("7876", _at(tomorrow, 0, 32)),
                ],
            ),
            _station(
                "TR",
                "Trenton",
                [_item("7876", _at(today, 22, 57))],
            ),
        ]

        stats = await schedule_collector._process_schedule_data(
            db_session, schedule_data
        )
        print(f"7876 stats={stats}")

        assert stats["skipped_prior_run"] == 3
        assert stats["errors"] == 0

        journeys = (
            (
                await db_session.execute(
                    select(TrainJourney)
                    .where(
                        TrainJourney.train_id == "7876",
                        TrainJourney.data_source == "NJT",
                    )
                    .order_by(TrainJourney.journey_date)
                )
            )
            .scalars()
            .all()
        )
        print(
            f"7876 journeys={[(j.journey_date, j.scheduled_departure, j.observation_type) for j in journeys]}"
        )
        assert [j.journey_date for j in journeys] == [yesterday, today]
        yesterday_row, today_row = journeys
        assert yesterday_row.scheduled_departure == _at(yesterday, 22, 57)
        assert yesterday_row.observation_type == "OBSERVED"
        assert today_row.scheduled_departure == _at(today, 22, 57), (
            "Today's row must carry tonight's 22:57 origin time, not "
            "yesterday's 00:02:15 tail stop"
        )
        assert today_row.observation_type == "SCHEDULED"

        # Verify is_prior_run_response now recognizes yesterday's stop list as
        # a prior run (24h earlier, not 65 min earlier).
        builder = StopBuilder()
        prior_stop_list = create_stop_list_response(
            train_id="7876",
            line_code="NE",
            destination="New York",
            stops=[
                builder.build_stop(
                    "TR",
                    "Trenton",
                    _at(yesterday, 22, 57).strftime(NJT_TIME_FORMAT),
                    sched_dep_date=_at(yesterday, 22, 57).strftime(NJT_TIME_FORMAT),
                )
            ],
        )
        assert is_prior_run_response(today_row.scheduled_departure, prior_stop_list)

    @pytest.mark.asyncio
    async def test_prior_night_tail_skipped_when_train_does_not_run_tonight(
        self, db_session: AsyncSession, schedule_collector
    ):
        """Exact 3888 Saturday phantom-row scenario: Friday's 23:23→01:08 run
        leaves post-midnight stops in Saturday's 00:30 window, and 3888 does
        not run on Saturday. No Saturday row may be created.
        """
        today = now_et().date()
        yesterday = today - timedelta(days=1)

        prior = _prior_journey("3888", yesterday, _at(yesterday, 23, 23))
        _add_stop(prior, "TR", "Trenton", 0, scheduled_departure=_at(yesterday, 23, 23))
        _add_stop(prior, "MP", "Metropark", 1, scheduled_departure=_at(today, 0, 5))
        _add_stop(
            prior,
            "NY",
            "New York Penn",
            2,
            scheduled_departure=None,
            scheduled_arrival=_at(today, 1, 8),
        )
        db_session.add(prior)
        await db_session.flush()

        schedule_data = [
            _station("MP", "Metropark", [_item("3888", _at(today, 0, 5))]),
            _station("NY", "New York Penn", [_item("3888", _at(today, 1, 8))]),
        ]

        stats = await schedule_collector._process_schedule_data(
            db_session, schedule_data
        )
        print(f"3888 stats={stats}")

        assert stats["skipped_prior_run"] == 2
        assert stats["new_schedules"] == 0

        today_row = await db_session.scalar(
            select(TrainJourney).where(
                TrainJourney.train_id == "3888",
                TrainJourney.journey_date == today,
                TrainJourney.data_source == "NJT",
            )
        )
        assert today_row is None, "Must not create a phantom row for a prior-day tail"

    @pytest.mark.asyncio
    async def test_single_terminal_stop_tail_still_ahead_at_fetch_time_is_skipped(
        self, db_session: AsyncSession, schedule_collector
    ):
        """Even a lone terminal stop still ahead of 00:30 (e.g. NY 00:32) must
        match yesterday's row via scheduled_arrival fallback and be skipped.
        """
        today = now_et().date()
        yesterday = today - timedelta(days=1)

        prior = _prior_journey("7877", yesterday, _at(yesterday, 22, 57))
        _add_stop(
            prior,
            "NY",
            "New York Penn",
            1,
            scheduled_departure=None,
            scheduled_arrival=_at(today, 0, 32),
        )
        db_session.add(prior)
        await db_session.flush()

        schedule_data = [
            _station("NY", "New York Penn", [_item("7877", _at(today, 0, 32))]),
        ]

        stats = await schedule_collector._process_schedule_data(
            db_session, schedule_data
        )
        assert stats["skipped_prior_run"] == 1
        assert stats["new_schedules"] == 0

        today_row = await db_session.scalar(
            select(TrainJourney).where(
                TrainJourney.train_id == "7877",
                TrainJourney.journey_date == today,
                TrainJourney.data_source == "NJT",
            )
        )
        assert today_row is None

    @pytest.mark.asyncio
    async def test_completed_prior_day_row_still_suppresses_tail(
        self, db_session: AsyncSession, schedule_collector
    ):
        """If last night's run already completed before 00:30, its stops in the
        schedule window must still be recognized and skipped.
        """
        today = now_et().date()
        yesterday = today - timedelta(days=1)

        prior = _prior_journey(
            "7878", yesterday, _at(yesterday, 22, 57), is_completed=True
        )
        _add_stop(
            prior,
            "NY",
            "New York Penn",
            1,
            scheduled_departure=None,
            scheduled_arrival=_at(today, 0, 25),
        )
        db_session.add(prior)
        await db_session.flush()

        schedule_data = [
            _station("NY", "New York Penn", [_item("7878", _at(today, 0, 25))]),
        ]

        stats = await schedule_collector._process_schedule_data(
            db_session, schedule_data
        )
        assert stats["skipped_prior_run"] == 1
        assert (
            await db_session.scalar(
                select(TrainJourney).where(
                    TrainJourney.train_id == "7878",
                    TrainJourney.journey_date == today,
                    TrainJourney.data_source == "NJT",
                )
            )
            is None
        )

    @pytest.mark.asyncio
    async def test_equivalent_station_code_matches_prior_day_stop(
        self, db_session: AsyncSession, schedule_collector
    ):
        """Secaucus equivalent codes (SE vs SC) and 30s board rounding must
        still match the prior day's stop.
        """
        today = now_et().date()
        yesterday = today - timedelta(days=1)

        prior = _prior_journey("7879", yesterday, _at(yesterday, 22, 57))
        _add_stop(
            prior,
            "SE",
            "Secaucus Junction",
            1,
            scheduled_departure=_at(today, 0, 20),
        )
        db_session.add(prior)
        await db_session.flush()

        schedule_data = [
            _station(
                "SC",
                "Secaucus Junction",
                [_item("7879", _at(today, 0, 20, 30))],
            ),
        ]

        stats = await schedule_collector._process_schedule_data(
            db_session, schedule_data
        )
        assert stats["skipped_prior_run"] == 1
        assert (
            await db_session.scalar(
                select(TrainJourney).where(
                    TrainJourney.train_id == "7879",
                    TrainJourney.journey_date == today,
                    TrainJourney.data_source == "NJT",
                )
            )
            is None
        )

    @pytest.mark.asyncio
    async def test_incomplete_prior_day_row_without_overlapping_stop_falls_back_to_offset(
        self, db_session: AsyncSession, schedule_collector
    ):
        """If yesterday's row only has a 1-stop origin placeholder (stop
        collection failed last night), a post-midnight tail at downstream
        stations falls back to njt_run_offset_seconds and is still skipped.
        """
        today = now_et().date()
        yesterday = today - timedelta(days=1)

        prior = _prior_journey(
            "3889",
            yesterday,
            _at(yesterday, 23, 23),
            observation_type="SCHEDULED",
            has_complete_journey=False,
        )
        _add_stop(
            prior, "TR", "Trenton", None, scheduled_departure=_at(yesterday, 23, 23)
        )
        db_session.add(prior)
        await db_session.flush()

        schedule_data = [
            _station("MP", "Metropark", [_item("3889", _at(today, 0, 5))]),
            _station("NY", "New York Penn", [_item("3889", _at(today, 1, 8))]),
        ]

        stats = await schedule_collector._process_schedule_data(
            db_session, schedule_data
        )
        assert stats["skipped_prior_run"] == 2
        assert (
            await db_session.scalar(
                select(TrainJourney).where(
                    TrainJourney.train_id == "3889",
                    TrainJourney.journey_date == today,
                    TrainJourney.data_source == "NJT",
                )
            )
            is None
        )

    @pytest.mark.asyncio
    async def test_genuine_post_midnight_origin_train_is_not_skipped(
        self, db_session: AsyncSession, schedule_collector
    ):
        """Regression guard (3892: TR 00:02 → NY 01:35 daily): yesterday's 00:02
        row is 24h earlier, so neither today's nor tomorrow's 00:02 run may be
        skipped.
        """
        today = now_et().date()
        yesterday = today - timedelta(days=1)
        tomorrow = today + timedelta(days=1)

        prior = _prior_journey("3892", yesterday, _at(yesterday, 0, 2))
        _add_stop(prior, "TR", "Trenton", 0, scheduled_departure=_at(yesterday, 0, 2))
        _add_stop(
            prior,
            "NY",
            "New York Penn",
            1,
            scheduled_departure=None,
            scheduled_arrival=_at(yesterday, 1, 35),
        )
        db_session.add(prior)
        await db_session.flush()

        schedule_data = [
            _station(
                "TR",
                "Trenton",
                [
                    _item("3892", _at(today, 0, 2)),
                    _item("3892", _at(tomorrow, 0, 2)),
                ],
            ),
            _station(
                "NY",
                "New York Penn",
                [
                    _item("3892", _at(today, 1, 35)),
                    _item("3892", _at(tomorrow, 1, 35)),
                ],
            ),
        ]

        stats = await schedule_collector._process_schedule_data(
            db_session, schedule_data
        )
        assert stats["skipped_prior_run"] == 0

        journeys = (
            (
                await db_session.execute(
                    select(TrainJourney)
                    .where(
                        TrainJourney.train_id == "3892",
                        TrainJourney.data_source == "NJT",
                    )
                    .order_by(TrainJourney.journey_date)
                )
            )
            .scalars()
            .all()
        )
        assert [j.journey_date for j in journeys] == [yesterday, today, tomorrow]
        assert journeys[1].scheduled_departure == _at(today, 0, 2)
        assert journeys[2].scheduled_departure == _at(tomorrow, 0, 2)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("has_complete_journey", [True, False])
    async def test_distinct_run_within_6h_of_prior_evening_run_is_not_skipped(
        self,
        db_session: AsyncSession,
        schedule_collector,
        has_complete_journey: bool,
    ):
        """A 20:00 run on yesterday (complete or 1-stop placeholder at TR) must
        not absorb a distinct 00:02 run on today even though the gap is < 6h.
        """
        today = now_et().date()
        yesterday = today - timedelta(days=1)
        train_id = "3893" if has_complete_journey else "3894"

        prior = _prior_journey(
            train_id,
            yesterday,
            _at(yesterday, 20, 0),
            has_complete_journey=has_complete_journey,
        )
        _add_stop(prior, "TR", "Trenton", 0, scheduled_departure=_at(yesterday, 20, 0))
        if has_complete_journey:
            _add_stop(
                prior,
                "NY",
                "New York Penn",
                1,
                scheduled_departure=None,
                scheduled_arrival=_at(yesterday, 21, 30),
            )
        db_session.add(prior)
        await db_session.flush()

        schedule_data = [
            _station("TR", "Trenton", [_item(train_id, _at(today, 0, 2))]),
            _station("NP", "Newark Penn", [_item(train_id, _at(today, 1, 15))]),
            _station("NY", "New York Penn", [_item(train_id, _at(today, 1, 35))]),
        ]

        stats = await schedule_collector._process_schedule_data(
            db_session, schedule_data
        )
        assert stats["skipped_prior_run"] == 0

        today_row = await db_session.scalar(
            select(TrainJourney).where(
                TrainJourney.train_id == train_id,
                TrainJourney.journey_date == today,
                TrainJourney.data_source == "NJT",
            )
        )
        assert today_row is not None
        assert today_row.scheduled_departure == _at(today, 0, 2)

    @pytest.mark.asyncio
    async def test_prior_night_tail_skipped_via_same_date_collision_when_prior_row_absent(
        self, db_session: AsyncSession, schedule_collector
    ):
        """Cold-start / missing prior row guard: even when yesterday's row is
        absent from the DB, a post-midnight cluster followed by a later run
        starting on the same date cannot both occupy (train_id, today). The
        post-midnight tail is skipped so tonight's run keeps its 22:57 origin.
        """
        today = now_et().date()
        tomorrow = today + timedelta(days=1)

        schedule_data = [
            _station(
                "NZ",
                "North Elizabeth",
                [
                    _item("7276", _at(today, 0, 7, 15)),
                    _item("7276", _at(tomorrow, 0, 7, 15)),
                ],
            ),
            _station(
                "NY",
                "New York Penn",
                [
                    _item("7276", _at(today, 1, 17)),
                    _item("7276", _at(tomorrow, 1, 17)),
                ],
            ),
            _station("LB", "Long Branch", [_item("7276", _at(today, 23, 31, 30))]),
        ]

        stats = await schedule_collector._process_schedule_data(
            db_session, schedule_data
        )
        assert stats["skipped_prior_run"] == 2
        assert stats["errors"] == 0

        journeys = (
            (
                await db_session.execute(
                    select(TrainJourney)
                    .where(
                        TrainJourney.train_id == "7276",
                        TrainJourney.data_source == "NJT",
                    )
                    .order_by(TrainJourney.journey_date)
                )
            )
            .scalars()
            .all()
        )
        assert [j.journey_date for j in journeys] == [today]
        assert journeys[0].scheduled_departure == _at(today, 23, 31, 30)
