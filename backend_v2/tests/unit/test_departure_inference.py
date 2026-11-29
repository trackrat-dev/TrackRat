"""
Unit tests for the three-tier departure inference system.

Tests the core logic without making real API calls.
"""

import pytest
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from trackrat.collectors.njt.journey import JourneyCollector
from trackrat.models.database import TrainJourney, JourneyStop
from trackrat.utils.time import now_et, ET


class TestDepartureInference:
    """Test the three-tier departure inference system."""

    @pytest.fixture
    def mock_njt_client(self):
        """Create a mock NJT client."""
        client = MagicMock()
        client.get_train_stop_list = AsyncMock()
        return client

    @pytest.fixture
    def collector(self, mock_njt_client):
        """Create a JourneyCollector with mock client."""
        return JourneyCollector(mock_njt_client)

    @pytest.fixture
    def mock_session(self):
        """Create a properly mocked AsyncSession."""
        from unittest.mock import AsyncMock, Mock

        session = AsyncMock(spec=AsyncSession)

        # Mock dialect detection for INSERT ON CONFLICT DO NOTHING
        mock_dialect = Mock()
        mock_dialect.name = "postgresql"
        mock_bind = Mock()
        mock_bind.dialect = mock_dialect
        session.bind = mock_bind

        # Mock the result object that SQLAlchemy returns
        mock_result = Mock()
        # Handle the full chain: result.scalars().unique().all()
        mock_scalars = Mock()
        mock_scalars.unique.return_value.all.return_value = []  # Empty list for no data
        mock_scalars.all.return_value = []  # For direct .scalars().all() calls
        mock_scalars.first.return_value = None  # For .first() calls
        mock_result.scalars.return_value = mock_scalars
        mock_result.scalar.return_value = None
        mock_result.scalar_one_or_none.return_value = None
        mock_result.fetchone.return_value = None
        mock_result.fetchall.return_value = []
        # Direct .all() calls: no GTFS services, so an origin without
        # SCHED_DEP_DATE falls back to TIME (issue #2041).
        mock_result.all.return_value = []

        session.execute = AsyncMock(return_value=mock_result)

        # scalar returns a fresh mock JourneyStop for each call by default.
        # Tests that need specific stop objects override this with side_effect.
        def _make_mock_stop():
            s = Mock()
            s.scheduled_arrival = None
            s.scheduled_departure = None
            s.actual_departure = None
            s.actual_arrival = None
            s.has_departed_station = False
            s.departure_source = None
            s.updated_arrival = None
            s.updated_departure = None
            s.stop_sequence = 0
            s.station_code = ""
            s.pickup_only = False
            s.dropoff_only = False
            s.track = None
            s.track_assigned_at = None
            s.raw_njt_departed_flag = None
            return s

        session.scalar = AsyncMock(side_effect=lambda stmt: _make_mock_stop())
        session.commit = AsyncMock()
        session.flush = AsyncMock()
        session.rollback = AsyncMock()
        session.delete = AsyncMock()  # Async in newer SQLAlchemy
        session.add = Mock()  # Non-async
        session.add_all = Mock()  # Non-async

        return session

    @pytest.fixture
    def sample_journey(self):
        """Create a sample journey for testing."""
        journey = TrainJourney(
            id=1,
            train_id="TEST_123",
            journey_date=datetime.now().date(),
            line_code="TE",
            destination="Test Destination",
            origin_station_code="NY",
            terminal_station_code="TR",
            data_source="NJT",
            scheduled_departure=now_et() - timedelta(hours=2),
            has_complete_journey=True,
        )

        # Add stops with various scenarios
        journey.stops = [
            JourneyStop(
                journey_id=1,
                station_code="NY",
                station_name="New York",
                stop_sequence=0,
                scheduled_departure=now_et() - timedelta(hours=2),
                has_departed_station=False,
            ),
            JourneyStop(
                journey_id=1,
                station_code="NP",
                station_name="Newark Penn",
                stop_sequence=1,
                scheduled_departure=now_et() - timedelta(hours=1, minutes=30),
                scheduled_arrival=now_et() - timedelta(hours=1, minutes=35),
                has_departed_station=False,
            ),
            JourneyStop(
                journey_id=1,
                station_code="MP",
                station_name="Metropark",
                stop_sequence=2,
                scheduled_departure=now_et() - timedelta(hours=1),
                scheduled_arrival=now_et() - timedelta(hours=1, minutes=5),
                has_departed_station=False,
            ),
            JourneyStop(
                journey_id=1,
                station_code="TR",
                station_name="Trenton",
                stop_sequence=3,
                scheduled_departure=now_et() + timedelta(hours=1),
                scheduled_arrival=now_et() + timedelta(minutes=55),
                has_departed_station=False,
            ),
        ]

        return journey

    @pytest.mark.skip(reason="Complex database mocking - covered by integration tests")
    async def test_tier1_api_explicit(self, collector, sample_journey, mock_session):
        """Test Tier 1: API explicit DEPARTED flag."""
        session = mock_session

        # Set up the mock to return the stops from sample_journey when queried
        def mock_execute_side_effect(stmt):
            # Create a mock result that returns the relevant stop
            mock_result = Mock()
            mock_scalars = Mock()

            # Check if this is a query for a specific stop
            # For simplicity, we'll return the matching stop from sample_journey
            for stop in sample_journey.stops:
                if hasattr(stmt, "whereclause") and stop.station_code in str(stmt):
                    mock_scalars.scalar_one_or_none.return_value = stop
                    mock_result.scalar_one_or_none.return_value = stop
                    break
            else:
                mock_scalars.scalar_one_or_none.return_value = None
                mock_result.scalar_one_or_none.return_value = None

            mock_result.scalars.return_value = mock_scalars
            mock_result.scalar.return_value = None
            return mock_result

        session.execute.side_effect = mock_execute_side_effect

        # Create API response with DEPARTED="YES" for Newark
        api_stops = [
            MagicMock(
                ITEM="NY | New York",
                STATION_2CHAR="NY",
                STATIONNAME="New York Penn Station",
                DEPARTED="NO",
                TIME="10:00:00 AM",
                DEP_TIME="10:00:00 AM",
                ARR_TIME=None,
                TRACK=None,
            ),
            MagicMock(
                ITEM="NP | Newark Penn",
                STATION_2CHAR="NP",
                STATIONNAME="Newark Penn Station",
                DEPARTED="YES",  # Explicitly departed
                TIME="10:30:00 AM",
                DEP_TIME="10:35:00 AM",
                ARR_TIME="10:30:00 AM",
                TRACK="2",
            ),
            MagicMock(
                ITEM="MP | Metropark",
                STATION_2CHAR="MP",
                STATIONNAME="Metropark",
                DEPARTED="NO",
                TIME="11:00:00 AM",
                DEP_TIME="11:05:00 AM",
                ARR_TIME="11:00:00 AM",
                TRACK=None,
            ),
            MagicMock(
                ITEM="TR | Trenton",
                STATION_2CHAR="TR",
                STATIONNAME="Trenton",
                DEPARTED="NO",
                TIME="12:00:00 PM",
                DEP_TIME=None,
                ARR_TIME="12:00:00 PM",
                TRACK=None,
            ),
        ]

        await collector.update_journey_stops(session, sample_journey, api_stops)

        # Verify Newark marked as departed with api_explicit
        np_stop = next(s for s in sample_journey.stops if s.station_code == "NP")
        assert np_stop.has_departed_station == True
        assert np_stop.departure_source == "api_explicit"
        assert np_stop.actual_departure is not None
        assert np_stop.actual_arrival is not None

    @pytest.mark.skip(reason="Complex database mocking - covered by integration tests")
    async def test_tier2_sequential_inference(
        self, collector, sample_journey, mock_session
    ):
        """Test Tier 2: Sequential inference from later departed stop."""
        session = mock_session

        # API says Metropark (seq 2) has departed, so NY (seq 0) and NP (seq 1) must have too
        api_stops = [
            MagicMock(
                ITEM="NY | New York",
                STATION_2CHAR="NY",
                STATIONNAME="New York Penn Station",
                DEPARTED="NO",  # API doesn't say departed
                TIME="10:00:00 AM",
                DEP_TIME="10:00:00 AM",
                ARR_TIME=None,
                TRACK="7",
            ),
            MagicMock(
                ITEM="NP | Newark Penn",
                STATION_2CHAR="NP",
                STATIONNAME="Newark Penn Station",
                DEPARTED="NO",  # API doesn't say departed
                TIME="10:30:00 AM",
                DEP_TIME="10:35:00 AM",
                ARR_TIME="10:30:00 AM",
                TRACK="2",
            ),
            MagicMock(
                ITEM="MP | Metropark",
                STATION_2CHAR="MP",
                STATIONNAME="Metropark",
                DEPARTED="YES",  # This one has departed
                TIME="11:00:00 AM",
                DEP_TIME="11:05:00 AM",
                ARR_TIME="11:00:00 AM",
                TRACK="1",
            ),
            MagicMock(
                ITEM="TR | Trenton",
                STATION_2CHAR="TR",
                STATIONNAME="Trenton",
                DEPARTED="NO",
                TIME="12:00:00 PM",
                DEP_TIME=None,
                ARR_TIME="12:00:00 PM",
                TRACK=None,
            ),
        ]

        await collector.update_journey_stops(session, sample_journey, api_stops)

        # Verify NY and NP marked as departed with sequential_inference
        ny_stop = next(s for s in sample_journey.stops if s.station_code == "NY")
        assert ny_stop.has_departed_station == True
        assert ny_stop.departure_source == "sequential_inference"
        assert ny_stop.actual_departure is not None

        np_stop = next(s for s in sample_journey.stops if s.station_code == "NP")
        assert np_stop.has_departed_station == True
        assert np_stop.departure_source == "sequential_inference"
        assert np_stop.actual_departure is not None

    async def test_tier3_time_inference(self, collector, sample_journey, mock_session):
        """Test Tier 3: Time-based inference for old stops.

        Verifies that stops whose scheduled_departure is >5min in the past
        AND whose NJT live estimate (TIME) is also in the past get
        has_departed_station=True and departure_source='time_inference',
        but do NOT get actual_departure or actual_arrival set.
        """
        session = mock_session

        # Make session.scalar return matching stops from sample_journey
        # so update_journey_stops modifies existing stops in-place.
        # Stops are sorted by time (NY, NP, MP, TR), so scalar is called
        # in that order — one call per stop.
        stops_by_code = {s.station_code: s for s in sample_journey.stops}
        stop_order = ["NY", "NP", "MP", "TR"]
        scalar_calls = iter(stop_order)

        async def scalar_side_effect(stmt):
            try:
                code = next(scalar_calls)
                return stops_by_code[code]
            except StopIteration:
                return None

        session.scalar = AsyncMock(side_effect=scalar_side_effect)

        # Build TIME/DEP_TIME strings deterministically from now_et() so
        # Tier 3's live-estimate guard (added for issue #1221) sees them
        # in the past regardless of when the test runs.
        def njt_time(offset: timedelta) -> str:
            return (now_et() + offset).strftime("%d-%b-%Y %I:%M:%S %p")

        # No stops marked as departed by API — all DEPARTED="NO".
        # TIME values are in the past for NY/NP/MP (matches the fixture's
        # past scheduled departures) and in the future for TR.
        api_stops = [
            MagicMock(
                ITEM="NY | New York",
                STATION_2CHAR="NY",
                STATIONNAME="New York Penn Station",
                DEPARTED="NO",
                TIME=njt_time(-timedelta(hours=2)),
                DEP_TIME=njt_time(-timedelta(hours=2)),
                ARR_TIME=None,
                TRACK="7",
                SCHED_ARR_DATE=None,
                SCHED_DEP_DATE=None,
                PICKUP=None,
                DROPOFF=None,
            ),
            MagicMock(
                ITEM="NP | Newark Penn",
                STATION_2CHAR="NP",
                STATIONNAME="Newark Penn Station",
                DEPARTED="NO",
                TIME=njt_time(-timedelta(hours=1, minutes=30)),
                DEP_TIME=njt_time(-timedelta(hours=1, minutes=25)),
                ARR_TIME=njt_time(-timedelta(hours=1, minutes=30)),
                TRACK="2",
                SCHED_ARR_DATE=None,
                SCHED_DEP_DATE=None,
                PICKUP=None,
                DROPOFF=None,
            ),
            MagicMock(
                ITEM="MP | Metropark",
                STATION_2CHAR="MP",
                STATIONNAME="Metropark",
                DEPARTED="NO",
                TIME=njt_time(-timedelta(hours=1)),
                DEP_TIME=njt_time(-timedelta(minutes=55)),
                ARR_TIME=njt_time(-timedelta(hours=1)),
                TRACK="1",
                SCHED_ARR_DATE=None,
                SCHED_DEP_DATE=None,
                PICKUP=None,
                DROPOFF=None,
            ),
            MagicMock(
                ITEM="TR | Trenton",
                STATION_2CHAR="TR",
                STATIONNAME="Trenton",
                DEPARTED="NO",
                TIME=njt_time(timedelta(hours=1)),
                DEP_TIME=None,
                ARR_TIME=njt_time(timedelta(hours=1)),
                TRACK=None,
                SCHED_ARR_DATE=None,
                SCHED_DEP_DATE=None,
                PICKUP=None,
                DROPOFF=None,
            ),
        ]

        await collector.update_journey_stops(session, sample_journey, api_stops)

        # Verify old stops marked as departed with time_inference,
        # but actual_departure is NOT set (no real data to use).
        ny_stop = stops_by_code["NY"]
        assert ny_stop.has_departed_station == True
        assert ny_stop.departure_source == "time_inference"
        assert (
            ny_stop.actual_departure is None
        ), "Tier 3 must not set actual_departure from schedule data"
        assert (
            ny_stop.actual_arrival is None
        ), "Tier 3 must not set actual_arrival for time-inferred stops"

        np_stop = stops_by_code["NP"]
        assert np_stop.has_departed_station == True
        assert np_stop.departure_source == "time_inference"
        assert (
            np_stop.actual_departure is None
        ), "Tier 3 must not set actual_departure from schedule data"

        mp_stop = stops_by_code["MP"]
        assert mp_stop.has_departed_station == True
        assert mp_stop.departure_source == "time_inference"
        assert (
            mp_stop.actual_departure is None
        ), "Tier 3 must not set actual_departure from schedule data"

        # Trenton is in the future, should NOT be marked departed
        tr_stop = stops_by_code["TR"]
        assert tr_stop.has_departed_station == False
        assert tr_stop.departure_source is None

    @pytest.mark.skip(reason="Complex database mocking - covered by integration tests")
    async def test_swapped_times_correction(
        self, collector, sample_journey, mock_session
    ):
        """Test detection and correction of swapped arrival/departure times."""
        session = mock_session

        # API with swapped times (arrival > departure for intermediate stop)
        api_stops = [
            MagicMock(
                ITEM="NY | New York",
                STATION_2CHAR="NY",
                STATIONNAME="New York Penn Station",
                DEPARTED="YES",
                TIME="10:00:00 AM",
                DEP_TIME="10:00:00 AM",
                ARR_TIME=None,  # Origin has no arrival
                TRACK="7",
            ),
            MagicMock(
                ITEM="NP | Newark Penn",
                STATION_2CHAR="NP",
                STATIONNAME="Newark Penn Station",
                DEPARTED="YES",
                TIME="10:30:00 AM",
                # SWAPPED: Arrival after departure (NJT API bug)
                DEP_TIME="10:30:00 AM",  # Earlier
                ARR_TIME="10:35:00 AM",  # Later (should be earlier!)
                TRACK="2",
            ),
            MagicMock(
                ITEM="TR | Trenton",
                STATION_2CHAR="TR",
                STATIONNAME="Trenton",
                DEPARTED="NO",
                TIME="12:00:00 PM",
                DEP_TIME=None,  # Terminal has no departure
                ARR_TIME="12:00:00 PM",
                TRACK=None,
            ),
        ]

        # Mock the logger to capture warning
        with patch("trackrat.collectors.njt.journey.logger") as mock_logger:
            await collector.update_journey_stops(session, sample_journey, api_stops[:3])

            # Verify swap was detected and logged
            mock_logger.warning.assert_called()
            warning_calls = [
                call
                for call in mock_logger.warning.call_args_list
                if "swapped_arrival_departure_times" in str(call)
            ]
            assert len(warning_calls) > 0

        # Verify times were corrected (arrival should be before departure)
        np_stop = next(s for s in sample_journey.stops if s.station_code == "NP")
        if np_stop.actual_arrival and np_stop.actual_departure:
            assert np_stop.actual_arrival <= np_stop.actual_departure

    @pytest.mark.asyncio
    async def test_scheduled_times_immutable(
        self, collector, sample_journey, mock_session
    ):
        """Test that scheduled times are never modified after initial set."""
        session = mock_session

        # Return existing stops so update_journey_stops modifies them in-place
        stops_by_code = {s.station_code: s for s in sample_journey.stops}
        stop_iter = iter(["NY", "NP"])

        async def _scalar(stmt):
            try:
                return stops_by_code[next(stop_iter)]
            except StopIteration:
                return None

        session.scalar = AsyncMock(side_effect=_scalar)

        # Save original scheduled times
        original_scheduled = {
            stop.station_code: {
                "departure": stop.scheduled_departure,
                "arrival": stop.scheduled_arrival,
            }
            for stop in sample_journey.stops
        }

        # API with different times
        api_stops = [
            MagicMock(
                ITEM="NY | New York",
                STATION_2CHAR="NY",
                STATIONNAME="New York Penn Station",
                DEPARTED="YES",
                TIME="11:00:00 AM",  # Different time
                DEP_TIME="11:00:00 AM",
                ARR_TIME=None,
                TRACK="7",
                SCHED_ARR_DATE=None,
                SCHED_DEP_DATE=None,
                PICKUP=None,
                DROPOFF=None,
            ),
            MagicMock(
                ITEM="NP | Newark Penn",
                STATION_2CHAR="NP",
                STATIONNAME="Newark Penn Station",
                DEPARTED="YES",
                TIME="11:30:00 AM",  # Different time
                DEP_TIME="11:35:00 AM",
                ARR_TIME="11:30:00 AM",
                TRACK="2",
                SCHED_ARR_DATE=None,
                SCHED_DEP_DATE=None,
                PICKUP=None,
                DROPOFF=None,
            ),
        ]

        await collector.update_journey_stops(session, sample_journey, api_stops[:2])

        # Verify scheduled times unchanged
        for stop in sample_journey.stops:
            if stop.station_code in original_scheduled:
                assert (
                    stop.scheduled_departure
                    == original_scheduled[stop.station_code]["departure"]
                )
                assert (
                    stop.scheduled_arrival
                    == original_scheduled[stop.station_code]["arrival"]
                )

    @pytest.mark.skip(reason="Complex database mocking - covered by integration tests")
    async def test_all_tiers_combined(self, collector, sample_journey, mock_session):
        """Test all three tiers working together in priority order."""
        session = mock_session

        # Complex scenario with all three tiers applicable
        api_stops = [
            MagicMock(
                ITEM="NY | New York",
                STATION_2CHAR="NY",
                STATIONNAME="New York Penn Station",
                DEPARTED="NO",  # Will get sequential inference
                TIME="10:00:00 AM",
                DEP_TIME="10:00:00 AM",
                ARR_TIME=None,
                TRACK="7",
            ),
            MagicMock(
                ITEM="NP | Newark Penn",
                STATION_2CHAR="NP",
                STATIONNAME="Newark Penn Station",
                DEPARTED="YES",  # Explicit API flag (Tier 1)
                TIME="10:30:00 AM",
                DEP_TIME="10:35:00 AM",
                ARR_TIME="10:30:00 AM",
                TRACK="2",
            ),
            MagicMock(
                ITEM="MP | Metropark",
                STATION_2CHAR="MP",
                STATIONNAME="Metropark",
                DEPARTED="NO",  # Will get time inference
                TIME="11:00:00 AM",
                DEP_TIME="11:05:00 AM",
                ARR_TIME="11:00:00 AM",
                TRACK="1",
            ),
            MagicMock(
                ITEM="TR | Trenton",
                STATION_2CHAR="TR",
                STATIONNAME="Trenton",
                DEPARTED="NO",  # Future, won't be marked
                TIME="12:00:00 PM",
                DEP_TIME=None,
                ARR_TIME="12:00:00 PM",
                TRACK=None,
            ),
        ]

        await collector.update_journey_stops(session, sample_journey, api_stops)

        # Verify correct tier was used for each stop
        ny_stop = next(s for s in sample_journey.stops if s.station_code == "NY")
        assert (
            ny_stop.departure_source == "sequential_inference"
        )  # Before explicit stop

        np_stop = next(s for s in sample_journey.stops if s.station_code == "NP")
        assert np_stop.departure_source == "api_explicit"  # Has DEPARTED=YES

        mp_stop = next(s for s in sample_journey.stops if s.station_code == "MP")
        assert mp_stop.departure_source == "time_inference"  # Old enough
        assert (
            mp_stop.actual_departure is None
        ), "Tier 3 must not set actual_departure from schedule data"

        tr_stop = next(s for s in sample_journey.stops if s.station_code == "TR")
        assert tr_stop.departure_source is None  # Future stop

    @pytest.mark.asyncio
    async def test_edge_case_no_stops(self, collector, mock_session):
        """Test handling of journey with no stops."""
        session = mock_session
        journey = TrainJourney(
            id=1, train_id="EMPTY", journey_date=datetime.now().date(), stops=[]
        )

        # Should handle gracefully
        await collector.update_journey_stops(session, journey, [])
        assert len(journey.stops) == 0

    @pytest.mark.asyncio
    async def test_edge_case_all_future(self, collector, mock_session):
        """Test when all stops are in the future."""
        session = mock_session

        future_time = now_et() + timedelta(hours=2)
        journey = TrainJourney(
            id=1,
            train_id="FUTURE",
            journey_date=datetime.now().date(),
            stops=[
                JourneyStop(
                    journey_id=1,
                    station_code="NY",
                    station_name="New York",
                    stop_sequence=0,
                    scheduled_departure=future_time,
                    has_departed_station=False,
                ),
                JourneyStop(
                    journey_id=1,
                    station_code="TR",
                    station_name="Trenton",
                    stop_sequence=1,
                    scheduled_departure=future_time + timedelta(hours=1),
                    has_departed_station=False,
                ),
            ],
        )

        # Return existing stops so update_journey_stops modifies them in-place
        stops_by_code = {s.station_code: s for s in journey.stops}
        stop_iter = iter(["NY", "TR"])

        async def _scalar(stmt):
            try:
                return stops_by_code[next(stop_iter)]
            except StopIteration:
                return None

        session.scalar = AsyncMock(side_effect=_scalar)

        api_stops = [
            MagicMock(
                ITEM="NY | New York",
                STATION_2CHAR="NY",
                STATIONNAME="New York Penn Station",
                DEPARTED="NO",
                TIME="02:00:00 PM",
                DEP_TIME="02:00:00 PM",
                ARR_TIME=None,
                TRACK=None,
                SCHED_ARR_DATE=None,
                SCHED_DEP_DATE=None,
                PICKUP=None,
                DROPOFF=None,
            ),
            MagicMock(
                ITEM="TR | Trenton",
                STATION_2CHAR="TR",
                STATIONNAME="Trenton",
                DEPARTED="NO",
                TIME="03:00:00 PM",
                DEP_TIME=None,
                ARR_TIME="03:00:00 PM",
                TRACK=None,
                SCHED_ARR_DATE=None,
                SCHED_DEP_DATE=None,
                PICKUP=None,
                DROPOFF=None,
            ),
        ]

        await collector.update_journey_stops(session, journey, api_stops)

        # No stops should be marked as departed
        for stop in journey.stops:
            assert stop.has_departed_station == False
            assert stop.departure_source is None

    # ------------------------------------------------------------------
    # Regression tests for issue #1221:
    #   "Showing the train is in progress when it hasn't departed yet."
    #
    # NJT's DEPARTED flag is unreliable for severely delayed trains — it
    # stays "NO" while the train sits at the origin waiting. Without
    # corroboration, Tier 3 time-inference fires after the 5-minute grace
    # window and (next cycle) Tier 2 propagates the lie backward, writing
    # NJT's *future* live-estimate TIME values into actual_departure.
    # The cascade is locked in by the never-overwrite freeze.
    #
    # These tests exercise each of the three inference tiers against the
    # specific failure mode and assert the cascade is blocked.
    # ------------------------------------------------------------------

    async def test_tier3_skipped_when_live_estimate_is_future(
        self, collector, sample_journey, mock_session
    ):
        """Tier 3 must NOT fire when NJT's live TIME estimate is in the future.

        Reproduces issue #1221: train 6671 sat at NY Penn ~35 min late with
        DEPARTED='NO' for every stop and updated_arrival (TIME) pushed into
        the future. Before the fix, Tier 3 marked NY/SE/ND as departed
        purely from the clock, which then cascaded via Tier 2 on later
        cycles.
        """
        session = mock_session

        stops_by_code = {s.station_code: s for s in sample_journey.stops}
        # sample_journey has NY/NP/MP scheduled in the past and TR in the future
        stop_order = ["NY", "NP", "MP", "TR"]
        scalar_calls = iter(stop_order)

        async def scalar_side_effect(stmt):
            try:
                return stops_by_code[next(scalar_calls)]
            except StopIteration:
                return None

        session.scalar = AsyncMock(side_effect=scalar_side_effect)

        def njt_time(offset: timedelta) -> str:
            return (now_et() + offset).strftime("%d-%b-%Y %I:%M:%S %p")

        # All stops report DEPARTED=NO. Every stop's live TIME is in the
        # future — NJT is saying "train hasn't reached this stop yet,
        # estimated to arrive at..." — even for stops past their schedule.
        future_15m = njt_time(timedelta(minutes=15))
        future_45m = njt_time(timedelta(minutes=45))
        future_75m = njt_time(timedelta(minutes=75))
        future_120m = njt_time(timedelta(minutes=120))

        api_stops = [
            MagicMock(
                ITEM="NY | New York",
                STATION_2CHAR="NY",
                STATIONNAME="New York Penn Station",
                DEPARTED="NO",
                TIME=future_15m,
                DEP_TIME=future_15m,
                ARR_TIME=None,
                TRACK=None,
                SCHED_ARR_DATE=None,
                SCHED_DEP_DATE=None,
                PICKUP=None,
                DROPOFF=None,
            ),
            MagicMock(
                ITEM="NP | Newark Penn",
                STATION_2CHAR="NP",
                STATIONNAME="Newark Penn Station",
                DEPARTED="NO",
                TIME=future_45m,
                DEP_TIME=njt_time(-timedelta(hours=1, minutes=30)),
                ARR_TIME=future_45m,
                TRACK=None,
                SCHED_ARR_DATE=None,
                SCHED_DEP_DATE=None,
                PICKUP=None,
                DROPOFF=None,
            ),
            MagicMock(
                ITEM="MP | Metropark",
                STATION_2CHAR="MP",
                STATIONNAME="Metropark",
                DEPARTED="NO",
                TIME=future_75m,
                DEP_TIME=njt_time(-timedelta(hours=1)),
                ARR_TIME=future_75m,
                TRACK=None,
                SCHED_ARR_DATE=None,
                SCHED_DEP_DATE=None,
                PICKUP=None,
                DROPOFF=None,
            ),
            MagicMock(
                ITEM="TR | Trenton",
                STATION_2CHAR="TR",
                STATIONNAME="Trenton",
                DEPARTED="NO",
                TIME=future_120m,
                DEP_TIME=None,
                ARR_TIME=future_120m,
                TRACK=None,
                SCHED_ARR_DATE=None,
                SCHED_DEP_DATE=None,
                PICKUP=None,
                DROPOFF=None,
            ),
        ]

        await collector.update_journey_stops(session, sample_journey, api_stops)

        # Every stop must remain undeparted — Tier 3 should be suppressed
        # because NJT's live estimate disagrees that the stop is in the past.
        for code in ["NY", "NP", "MP", "TR"]:
            stop = stops_by_code[code]
            assert (
                stop.has_departed_station is False
            ), f"{code} must not be marked departed when live TIME is in the future"
            assert (
                stop.departure_source is None
            ), f"{code} must have no departure_source"
            assert (
                stop.actual_departure is None
            ), f"{code} must have no actual_departure"

    async def test_tier2_refuses_to_write_future_actual_departure(
        self, collector, sample_journey, mock_session
    ):
        """Tier 2 must NOT poison actual_departure with a future timestamp.

        Setup: a real DEPARTED='YES' arrives for stop MP (Tier 1 fires).
        Tier 2 then fires for earlier stops NY and NP. NJT's TIME at NP is
        in the future (the train clearly hasn't reached it, but DEPARTED=YES
        downstream means we still cascade-mark it). Pre-fix, Tier 2 wrote
        time_field (future) into actual_departure. Post-fix, the future
        candidate is rejected and we fall back to the past scheduled time.
        """
        session = mock_session

        stops_by_code = {s.station_code: s for s in sample_journey.stops}
        stop_order = ["NY", "NP", "MP", "TR"]
        scalar_calls = iter(stop_order)

        async def scalar_side_effect(stmt):
            try:
                return stops_by_code[next(scalar_calls)]
            except StopIteration:
                return None

        session.scalar = AsyncMock(side_effect=scalar_side_effect)

        def njt_time(offset: timedelta) -> str:
            return (now_et() + offset).strftime("%d-%b-%Y %I:%M:%S %p")

        past_ny = njt_time(-timedelta(hours=2))
        past_mp = njt_time(-timedelta(hours=1))
        # NP's live TIME is in the future — contradictory with MP being
        # already departed, but this is the exact bug shape: NJT API is
        # internally inconsistent.
        future_np = njt_time(timedelta(minutes=30))

        api_stops = [
            MagicMock(
                ITEM="NY | New York",
                STATION_2CHAR="NY",
                STATIONNAME="New York Penn Station",
                DEPARTED="NO",
                TIME=past_ny,
                DEP_TIME=past_ny,
                ARR_TIME=None,
                TRACK=None,
                SCHED_ARR_DATE=None,
                SCHED_DEP_DATE=None,
                PICKUP=None,
                DROPOFF=None,
            ),
            MagicMock(
                ITEM="NP | Newark Penn",
                STATION_2CHAR="NP",
                STATIONNAME="Newark Penn Station",
                DEPARTED="NO",
                TIME=future_np,
                DEP_TIME=njt_time(-timedelta(hours=1, minutes=30)),
                ARR_TIME=future_np,
                TRACK=None,
                SCHED_ARR_DATE=None,
                SCHED_DEP_DATE=None,
                PICKUP=None,
                DROPOFF=None,
            ),
            MagicMock(
                ITEM="MP | Metropark",
                STATION_2CHAR="MP",
                STATIONNAME="Metropark",
                DEPARTED="YES",
                TIME=past_mp,
                DEP_TIME=njt_time(-timedelta(minutes=55)),
                ARR_TIME=past_mp,
                TRACK="2",
                SCHED_ARR_DATE=None,
                SCHED_DEP_DATE=None,
                PICKUP=None,
                DROPOFF=None,
            ),
            MagicMock(
                ITEM="TR | Trenton",
                STATION_2CHAR="TR",
                STATIONNAME="Trenton",
                DEPARTED="NO",
                TIME=njt_time(timedelta(hours=1)),
                DEP_TIME=None,
                ARR_TIME=njt_time(timedelta(hours=1)),
                TRACK=None,
                SCHED_ARR_DATE=None,
                SCHED_DEP_DATE=None,
                PICKUP=None,
                DROPOFF=None,
            ),
        ]

        await collector.update_journey_stops(session, sample_journey, api_stops)

        ny_stop = stops_by_code["NY"]
        np_stop = stops_by_code["NP"]
        mp_stop = stops_by_code["MP"]

        # MP is the explicit departure
        assert mp_stop.has_departed_station is True
        assert mp_stop.departure_source == "api_explicit"

        # NY and NP cascade-mark via Tier 2
        assert ny_stop.has_departed_station is True
        assert ny_stop.departure_source == "sequential_inference"
        assert np_stop.has_departed_station is True
        assert np_stop.departure_source == "sequential_inference"

        # Critical invariant (#1221): actual_departure is never in the future.
        now = now_et()
        for stop in (ny_stop, np_stop):
            assert stop.actual_departure is None or stop.actual_departure <= now, (
                f"{stop.station_code}.actual_departure must never be in the "
                f"future, got {stop.actual_departure!r}"
            )

        # NP's only candidate was 30 minutes ahead, so there is nothing
        # admissible to record and the stop records nothing. It must NOT fall
        # back to its scheduled departure the way this tier originally did: a
        # schedule in the actuals column is indistinguishable from a train that
        # ran on time, which is what issue #1768 traced the vanishing delay
        # badges (and false on-time percentages) to.
        assert np_stop.actual_departure is None, (
            "NP must record no actual departure rather than its schedule "
            f"({np_stop.scheduled_departure!r}), got {np_stop.actual_departure!r}"
        )

        # NY's own candidate — DEP_TIME, which is the live departure at the
        # origin — is two hours in the past, so it is recorded normally.
        assert (
            ny_stop.actual_departure is not None
        ), "NY had an admissible live reading and must record it, got None"

    async def test_tier1_refuses_to_write_future_actual_departure(
        self, collector, sample_journey, mock_session
    ):
        """Tier 1 must NOT poison actual_departure when DEPARTED=YES but TIME is future.

        Defense in depth: NJT can briefly flip DEPARTED=YES while still
        serving a stale future TIME field (likely the original trigger for
        issue #1221). Once written, the freeze guard prevents correction
        on later cycles, so the future-time guard rejects the bogus candidate.

        This originally fell back to ``scheduled_departure`` when the candidate
        was rejected. That fallback became issue #1768: for a delayed train the
        live estimate is routinely still ahead of now at the moment NJT flips
        the flag, so the fallback fired constantly and stamped the timetable
        into the actuals column, where nothing can tell it apart from a train
        that ran on time. The stop now records nothing instead — #1221's
        invariant is "never a future timestamp", which ``None`` satisfies.
        """
        session = mock_session

        stops_by_code = {s.station_code: s for s in sample_journey.stops}
        stop_order = ["NY", "NP", "MP", "TR"]
        scalar_calls = iter(stop_order)

        async def scalar_side_effect(stmt):
            try:
                return stops_by_code[next(scalar_calls)]
            except StopIteration:
                return None

        session.scalar = AsyncMock(side_effect=scalar_side_effect)

        def njt_time(offset: timedelta) -> str:
            return (now_et() + offset).strftime("%d-%b-%Y %I:%M:%S %p")

        # NP says DEPARTED=YES but its TIME (live estimate) is in the
        # future — a phantom flip with stale TIME field. Pre-fix, Tier 1
        # would write the future TIME into actual_departure and freeze it.
        api_stops = [
            MagicMock(
                ITEM="NY | New York",
                STATION_2CHAR="NY",
                STATIONNAME="New York Penn Station",
                DEPARTED="NO",
                TIME=njt_time(-timedelta(hours=2)),
                DEP_TIME=njt_time(-timedelta(hours=2)),
                ARR_TIME=None,
                TRACK=None,
                SCHED_ARR_DATE=None,
                SCHED_DEP_DATE=None,
                PICKUP=None,
                DROPOFF=None,
            ),
            MagicMock(
                ITEM="NP | Newark Penn",
                STATION_2CHAR="NP",
                STATIONNAME="Newark Penn Station",
                DEPARTED="YES",
                TIME=njt_time(timedelta(minutes=20)),
                DEP_TIME=njt_time(-timedelta(hours=1, minutes=30)),
                ARR_TIME=njt_time(timedelta(minutes=20)),
                TRACK="2",
                SCHED_ARR_DATE=None,
                SCHED_DEP_DATE=None,
                PICKUP=None,
                DROPOFF=None,
            ),
            MagicMock(
                ITEM="MP | Metropark",
                STATION_2CHAR="MP",
                STATIONNAME="Metropark",
                DEPARTED="NO",
                TIME=njt_time(timedelta(minutes=40)),
                DEP_TIME=njt_time(-timedelta(hours=1)),
                ARR_TIME=njt_time(timedelta(minutes=40)),
                TRACK=None,
                SCHED_ARR_DATE=None,
                SCHED_DEP_DATE=None,
                PICKUP=None,
                DROPOFF=None,
            ),
            MagicMock(
                ITEM="TR | Trenton",
                STATION_2CHAR="TR",
                STATIONNAME="Trenton",
                DEPARTED="NO",
                TIME=njt_time(timedelta(hours=1)),
                DEP_TIME=None,
                ARR_TIME=njt_time(timedelta(hours=1)),
                TRACK=None,
                SCHED_ARR_DATE=None,
                SCHED_DEP_DATE=None,
                PICKUP=None,
                DROPOFF=None,
            ),
        ]

        await collector.update_journey_stops(session, sample_journey, api_stops)

        np_stop = stops_by_code["NP"]
        now = now_et()

        # NP gets api_explicit because NJT said DEPARTED=YES
        assert np_stop.has_departed_station is True
        assert np_stop.departure_source == "api_explicit"

        # Its actual_departure must not be in the future (#1221)...
        assert np_stop.actual_departure is None or np_stop.actual_departure <= now, (
            f"NP.actual_departure must not be in the future, got "
            f"{np_stop.actual_departure!r}"
        )
        # ...and must not be the schedule standing in for one (#1768). The flag
        # still marks the stop departed; only the timestamp is withheld.
        assert np_stop.actual_departure is None, (
            "NP must record no actual departure rather than its schedule "
            f"({np_stop.scheduled_departure!r}), got {np_stop.actual_departure!r}"
        )

    async def test_tier3_skipped_when_only_dep_time_is_future(
        self, collector, sample_journey, mock_session
    ):
        """Tier 3 must also gate on DEP_TIME, not just TIME (PR #1222 review).

        The normalize_njt_stop_times docstring claims that at the origin,
        TIME carries the immutable schedule while DEP_TIME carries the
        live updated departure estimate (the opposite of intermediate
        stops). Under that semantic, a delayed origin can have TIME in
        the past (= scheduled, 5+ min ago) while DEP_TIME is still in
        the future (live updated departure has not yet happened).

        Without the dep_time_field guard, Tier 3 would fire for the
        origin and the user-visible "in progress when not departed"
        symptom of issue #1221 returns at the origin stop. With the
        guard, no stop is marked departed.
        """
        session = mock_session

        stops_by_code = {s.station_code: s for s in sample_journey.stops}
        stop_order = ["NY", "NP", "MP", "TR"]
        scalar_calls = iter(stop_order)

        async def scalar_side_effect(stmt):
            try:
                return stops_by_code[next(scalar_calls)]
            except StopIteration:
                return None

        session.scalar = AsyncMock(side_effect=scalar_side_effect)

        def njt_time(offset: timedelta) -> str:
            return (now_et() + offset).strftime("%d-%b-%Y %I:%M:%S %p")

        past_30m = njt_time(-timedelta(minutes=30))
        future_20m = njt_time(timedelta(minutes=20))

        # Docstring-semantic origin: TIME=scheduled (past), DEP_TIME=live
        # updated departure (future). The earlier single-field guard
        # (`time_field <= now`) would pass and Tier 3 would fire — this
        # test pins down that the new dep_time_field gate prevents it.
        api_stops = [
            MagicMock(
                ITEM="NY | New York",
                STATION_2CHAR="NY",
                STATIONNAME="New York Penn Station",
                DEPARTED="NO",
                TIME=past_30m,
                DEP_TIME=future_20m,
                ARR_TIME=None,
                TRACK=None,
                SCHED_ARR_DATE=None,
                SCHED_DEP_DATE=None,
                PICKUP=None,
                DROPOFF=None,
            ),
            # Other stops also undeparted and not yet reached.
            MagicMock(
                ITEM="NP | Newark Penn",
                STATION_2CHAR="NP",
                STATIONNAME="Newark Penn Station",
                DEPARTED="NO",
                TIME=njt_time(timedelta(minutes=30)),
                DEP_TIME=njt_time(-timedelta(hours=1, minutes=30)),
                ARR_TIME=njt_time(timedelta(minutes=30)),
                TRACK=None,
                SCHED_ARR_DATE=None,
                SCHED_DEP_DATE=None,
                PICKUP=None,
                DROPOFF=None,
            ),
            MagicMock(
                ITEM="MP | Metropark",
                STATION_2CHAR="MP",
                STATIONNAME="Metropark",
                DEPARTED="NO",
                TIME=njt_time(timedelta(minutes=45)),
                DEP_TIME=njt_time(-timedelta(hours=1)),
                ARR_TIME=njt_time(timedelta(minutes=45)),
                TRACK=None,
                SCHED_ARR_DATE=None,
                SCHED_DEP_DATE=None,
                PICKUP=None,
                DROPOFF=None,
            ),
            MagicMock(
                ITEM="TR | Trenton",
                STATION_2CHAR="TR",
                STATIONNAME="Trenton",
                DEPARTED="NO",
                TIME=njt_time(timedelta(hours=1)),
                DEP_TIME=None,
                ARR_TIME=njt_time(timedelta(hours=1)),
                TRACK=None,
                SCHED_ARR_DATE=None,
                SCHED_DEP_DATE=None,
                PICKUP=None,
                DROPOFF=None,
            ),
        ]

        await collector.update_journey_stops(session, sample_journey, api_stops)

        # No stop should be marked departed when any live-estimate field
        # is still in the future.
        for code in ["NY", "NP", "MP", "TR"]:
            stop = stops_by_code[code]
            assert (
                stop.has_departed_station is False
            ), f"{code} must not be marked departed (DEP_TIME guard, issue #1221)"
            assert stop.departure_source is None
            assert stop.actual_departure is None
