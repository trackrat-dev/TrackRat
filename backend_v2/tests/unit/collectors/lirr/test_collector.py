"""
Unit tests for LIRRCollector.

Tests unified LIRR train discovery and journey update logic.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from trackrat.collectors.base import FeedFetchError
from trackrat.collectors.lirr.collector import (
    LIRRCollector,
    _generate_train_id,
)
from trackrat.collectors.lirr.client import LirrArrival, LIRRClient
from trackrat.models.database import JourneyStop, TrainJourney

# =============================================================================
# HELPER FUNCTION TESTS
# =============================================================================


class TestGenerateTrainId:
    """Tests for the train ID generation function.

    _generate_train_id accepts only trip_id and extracts the train number
    from the 3rd underscore-delimited segment (e.g., "GO103_25_181" -> "L181").
    """

    def test_standard_trip_id_extracts_third_segment(self):
        """Standard GTFS trip_id 'GO103_25_181' -> 'L181'."""
        assert _generate_train_id("GO103_25_181") == "L181"

    def test_event_trip_id_extracts_third_segment(self):
        """Event trip_id 'GO103_25_367_2891_METS' -> 'L367'."""
        assert _generate_train_id("GO103_25_367_2891_METS") == "L367"

    def test_date_suffix_trip_id_uses_first_segment(self):
        """Date-suffix trip_id '7597_2026-02-22' -> 'L7597'."""
        assert _generate_train_id("7597_2026-02-22") == "L7597"

    def test_date_suffix_different_dates_produce_different_ids(self):
        """Different trains on same date get unique IDs (not date-based)."""
        id1 = _generate_train_id("7597_2026-02-22")
        id2 = _generate_train_id("6574_2026-02-22")
        assert id1 != id2
        assert id1 == "L7597"
        assert id2 == "L6574"

    def test_two_segment_trip_id_falls_back_to_digits(self):
        """Trip_id with 2 segments but no date falls back to digit extraction."""
        assert _generate_train_id("LIRR_123456") == "L123456"

    def test_short_numeric_trip_id(self):
        """Short all-numeric trip_id with no underscores."""
        assert _generate_train_id("1234") == "L1234"

    def test_no_digits_falls_back_to_first_6_chars(self):
        """Trip_id with no digits and <3 segments uses first 6 chars."""
        assert _generate_train_id("ABCDEFGH") == "LABCDEF"

    def test_different_trip_ids_produce_different_train_ids(self):
        """Different trip IDs produce different train IDs."""
        id1 = _generate_train_id("GO103_25_111")
        id2 = _generate_train_id("GO103_25_222")
        assert id1 != id2
        assert id1 == "L111"
        assert id2 == "L222"


# =============================================================================
# COLLECTOR TESTS
# =============================================================================


class TestLIRRCollectorInit:
    """Tests for LIRRCollector initialization."""

    def test_creates_client_if_not_provided(self):
        """Test collector creates its own client if none provided."""
        collector = LIRRCollector()

        assert collector.client is not None
        assert isinstance(collector.client, LIRRClient)
        assert collector._owns_client is True

    def test_uses_provided_client(self):
        """Test collector uses provided client."""
        client = LIRRClient()
        collector = LIRRCollector(client=client)

        assert collector.client is client
        assert collector._owns_client is False

    @pytest.mark.asyncio
    async def test_close_closes_owned_client(self):
        """Test close() closes client when collector owns it."""
        collector = LIRRCollector()
        collector.client = AsyncMock(spec=LIRRClient)
        collector._owns_client = True

        await collector.close()

        collector.client.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_close_does_not_close_external_client(self):
        """Test close() does not close externally provided client."""
        client = AsyncMock(spec=LIRRClient)
        collector = LIRRCollector(client=client)

        await collector.close()

        client.close.assert_not_called()


class TestLIRRCollectorCollect:
    """Tests for LIRRCollector.collect() method."""

    @pytest.fixture
    def mock_session(self):
        """Create a mock database session."""
        session = AsyncMock(spec=AsyncSession)
        session.execute = AsyncMock()
        session.scalar = AsyncMock()
        session.add = MagicMock()
        session.flush = AsyncMock()
        session.commit = AsyncMock()
        return session

    @pytest.fixture
    def mock_client(self):
        """Create a mock LIRR client."""
        client = AsyncMock(spec=LIRRClient)
        client.get_all_arrivals = AsyncMock(return_value=[])
        client.close = AsyncMock()
        return client

    @pytest.fixture
    def collector(self, mock_client):
        """Create a collector with mock client."""
        collector = LIRRCollector(client=mock_client)
        return collector

    @pytest.mark.asyncio
    async def test_collect_returns_stats_on_empty_arrivals(
        self, collector, mock_session
    ):
        """Test collect returns correct stats when no arrivals."""
        result = await collector.collect(mock_session)

        assert result["discovered"] == 0
        assert result["updated"] == 0
        assert result["errors"] == 0
        assert result["total_arrivals"] == 0

    @pytest.mark.asyncio
    async def test_collect_groups_arrivals_by_trip_id(
        self, collector, mock_client, mock_session
    ):
        """Test arrivals are grouped by trip_id."""
        now = datetime.now(timezone.utc)
        arrivals = [
            LirrArrival(
                station_code="JAM",
                gtfs_stop_id="102",
                trip_id="trip_123",
                route_id="1",
                direction_id=0,
                headsign="Penn Station",
                arrival_time=now,
                departure_time=now + timedelta(minutes=1),
                delay_seconds=0,
                track=None,
            ),
            LirrArrival(
                station_code="NY",
                gtfs_stop_id="237",
                trip_id="trip_123",
                route_id="1",
                direction_id=0,
                headsign="Penn Station",
                arrival_time=now + timedelta(minutes=30),
                departure_time=None,
                delay_seconds=0,
                track=None,
            ),
            LirrArrival(
                station_code="JAM",
                gtfs_stop_id="102",
                trip_id="trip_456",
                route_id="2",
                direction_id=1,
                headsign="Huntington",
                arrival_time=now,
                departure_time=now + timedelta(minutes=1),
                delay_seconds=0,
                track=None,
            ),
        ]
        mock_client.get_all_arrivals.return_value = arrivals

        # Mock no existing journeys
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_session.execute.return_value = mock_result

        result = await collector.collect(mock_session)

        assert result["total_arrivals"] == 3
        # Two trips should be processed (trip_123 and trip_456)
        mock_session.commit.assert_called_once()


class TestLIRRCollectorProcessTrip:
    """Tests for _process_trip method."""

    @pytest.fixture
    def mock_session(self):
        """Create a mock database session."""
        session = AsyncMock(spec=AsyncSession)
        session.execute = AsyncMock()
        session.scalar = AsyncMock()
        session.add = MagicMock()
        session.flush = AsyncMock()
        session.commit = AsyncMock()
        return session

    @pytest.fixture
    def mock_client(self):
        """Create a mock LIRR client."""
        client = AsyncMock(spec=LIRRClient)
        client.close = AsyncMock()
        return client

    @pytest.fixture
    def collector(self, mock_client):
        """Create a collector with mock client."""
        return LIRRCollector(client=mock_client)

    @pytest.fixture
    def sample_arrivals(self):
        """Create sample arrivals for a trip."""
        now = datetime.now(timezone.utc)
        return [
            LirrArrival(
                station_code="JAM",
                gtfs_stop_id="102",
                trip_id="trip_123456",
                route_id="1",
                direction_id=0,
                headsign="Penn Station",
                arrival_time=now,
                departure_time=now + timedelta(minutes=1),
                delay_seconds=60,
                track="5",
            ),
            LirrArrival(
                station_code="NY",
                gtfs_stop_id="237",
                trip_id="trip_123456",
                route_id="1",
                direction_id=0,
                headsign="Penn Station",
                arrival_time=now + timedelta(minutes=30),
                departure_time=None,
                delay_seconds=120,
                track="17",
            ),
        ]

    @pytest.mark.asyncio
    async def test_process_trip_creates_new_journey(
        self, collector, mock_session, sample_arrivals
    ):
        """Test _process_trip creates new journey when none exists."""
        # Mock no existing journey
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_session.execute.return_value = mock_result

        result, journey = await collector._process_trip(
            mock_session, "trip_123456", sample_arrivals
        )

        assert result == "discovered"
        assert journey is not None
        # Should add journey and stops
        assert mock_session.add.call_count >= 1
        mock_session.flush.assert_called()

    @pytest.mark.asyncio
    async def test_process_trip_updates_existing_journey(
        self, collector, mock_session, sample_arrivals
    ):
        """Test _process_trip updates an existing journey without issuing
        per-arrival JourneyStop SELECTs (uses the eagerly-loaded stops)."""
        # Mock existing journey — station codes must match sample_arrivals
        # (JAM, NY) since the update path looks stops up by station_code.
        now = datetime.now(timezone.utc)
        mock_stop_jam = MagicMock(spec=JourneyStop)
        mock_stop_jam.station_code = "JAM"
        mock_stop_jam.track = None
        mock_stop_jam.actual_departure = now
        mock_stop_jam.actual_arrival = now
        mock_stop_jam.scheduled_arrival = now
        mock_stop_jam.has_departed_station = False
        mock_stop_jam.departure_source = None
        mock_stop_jam.stop_sequence = 1
        mock_stop_ny = MagicMock(spec=JourneyStop)
        mock_stop_ny.station_code = "NY"
        mock_stop_ny.track = None
        mock_stop_ny.actual_departure = None
        mock_stop_ny.actual_arrival = now + timedelta(minutes=30)
        mock_stop_ny.scheduled_arrival = now + timedelta(minutes=30)
        mock_stop_ny.has_departed_station = False
        mock_stop_ny.departure_source = None
        mock_stop_ny.stop_sequence = 2

        existing_journey = MagicMock(spec=TrainJourney)
        existing_journey.id = 1
        existing_journey.train_id = "L123456"
        existing_journey.data_source = "LIRR"
        existing_journey.stops = [mock_stop_jam, mock_stop_ny]

        # Only two queries expected: existence check + the bulk segment
        # analyzer's stops query via analyze_new_segments. No per-arrival
        # JourneyStop SELECTs and no re-query of journey.stops.
        journey_result = MagicMock()
        journey_result.scalar_one_or_none.return_value = existing_journey

        empty_result = MagicMock()
        empty_scalars = MagicMock()
        empty_scalars.all.return_value = []
        empty_result.scalars.return_value = empty_scalars
        empty_result.scalar_one_or_none.return_value = None
        empty_result.scalar.return_value = None

        mock_session.execute = AsyncMock(
            side_effect=[journey_result] + [empty_result] * 10
        )

        result, journey = await collector._process_trip(
            mock_session, "trip_123456", sample_arrivals
        )

        assert result == "updated"
        assert journey is existing_journey
        # Stops must be updated in memory — actual_arrival assigned from the arrivals
        assert mock_stop_jam.actual_arrival == sample_arrivals[0].arrival_time
        assert mock_stop_ny.actual_arrival == sample_arrivals[1].arrival_time
        # The N+1 SELECT pattern emitted one `select(JourneyStop).where(
        # journey_id, station_code)` per arrival. That query shape must not
        # be issued anymore — only the existence check and downstream
        # analyzer queries remain.
        per_arrival_select_calls = [
            call
            for call in mock_session.execute.call_args_list
            if "station_code =" in str(call).replace("\n", " ")
            and "stop_sequence" not in str(call).replace("\n", " ")
        ]
        assert (
            len(per_arrival_select_calls) == 0
        ), f"N+1 query pattern detected: {per_arrival_select_calls}"

    @pytest.mark.asyncio
    async def test_process_trip_returns_none_for_empty_arrivals(
        self, collector, mock_session
    ):
        """Test _process_trip returns (None, None) for empty arrivals list."""
        result, journey = await collector._process_trip(mock_session, "trip_123", [])

        assert result is None
        assert journey is None

    @pytest.mark.asyncio
    async def test_process_trip_sorts_arrivals_by_time(self, collector, mock_session):
        """Test arrivals are sorted by arrival time to determine origin."""
        now = datetime.now(timezone.utc)
        # Intentionally out of order
        arrivals = [
            LirrArrival(
                station_code="NY",
                gtfs_stop_id="237",
                trip_id="trip_123",
                route_id="1",
                direction_id=0,
                headsign=None,
                arrival_time=now + timedelta(minutes=30),
                departure_time=None,
                delay_seconds=0,
                track=None,
            ),
            LirrArrival(
                station_code="JAM",
                gtfs_stop_id="102",
                trip_id="trip_123",
                route_id="1",
                direction_id=0,
                headsign=None,
                arrival_time=now,
                departure_time=None,
                delay_seconds=0,
                track=None,
            ),
        ]

        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_session.execute.return_value = mock_result

        result, journey = await collector._process_trip(
            mock_session, "trip_123", arrivals
        )

        assert result == "discovered"
        assert journey is not None
        # Origin should be JAM (earlier time)
        # This is implicitly tested by the journey being created correctly


class TestLIRRCollectorJourneyDetails:
    """Tests for collect_journey_details (JIT update) method."""

    @pytest.fixture
    def mock_session(self):
        """Create a mock database session."""
        session = AsyncMock(spec=AsyncSession)
        session.execute = AsyncMock()
        session.flush = AsyncMock()
        return session

    @pytest.fixture
    def mock_client(self):
        """Create a mock LIRR client."""
        client = AsyncMock(spec=LIRRClient)
        client.get_all_arrivals = AsyncMock(return_value=[])
        client.close = AsyncMock()
        return client

    @pytest.fixture
    def collector(self, mock_client):
        """Create a collector with mock client."""
        return LIRRCollector(client=mock_client)

    @pytest.mark.asyncio
    async def test_collect_journey_details_skips_non_lirr(
        self, collector, mock_session
    ):
        """Test JIT update skips non-LIRR journeys."""
        journey = MagicMock(spec=TrainJourney)
        journey.data_source = "NJT"

        await collector.collect_journey_details(mock_session, journey)

        # Should return early without fetching arrivals
        collector.client.get_all_arrivals.assert_not_called()

    @pytest.mark.asyncio
    async def test_collect_journey_details_updates_stops(
        self, collector, mock_client, mock_session
    ):
        """Test JIT update fetches and updates stop data."""
        now = datetime.now(timezone.utc)

        # Create journey with stops
        journey = MagicMock(spec=TrainJourney)
        journey.id = 1
        journey.train_id = "L123456"
        journey.data_source = "LIRR"

        stop1 = MagicMock(spec=JourneyStop)
        stop1.station_code = "JAM"
        stop1.stop_sequence = 1
        stop1.actual_departure = None
        stop1.actual_arrival = None
        stop1.scheduled_arrival = now
        stop1.has_departed_station = False
        stop1.departure_source = None

        stop2 = MagicMock(spec=JourneyStop)
        stop2.station_code = "NY"
        stop2.stop_sequence = 2
        stop2.actual_departure = None
        stop2.actual_arrival = None
        stop2.scheduled_arrival = now + timedelta(minutes=30)
        stop2.has_departed_station = False
        stop2.departure_source = None

        journey.stops = [stop1, stop2]
        journey.is_completed = False
        journey.update_count = 0

        # Mock arrivals that match the journey
        arrivals = [
            LirrArrival(
                station_code="JAM",
                gtfs_stop_id="102",
                trip_id="trip_123456",
                route_id="1",
                direction_id=0,
                headsign=None,
                arrival_time=now,
                departure_time=now + timedelta(minutes=1),
                delay_seconds=120,
                track="5",
            ),
            LirrArrival(
                station_code="NY",
                gtfs_stop_id="237",
                trip_id="trip_123456",
                route_id="1",
                direction_id=0,
                headsign=None,
                arrival_time=now + timedelta(minutes=30),
                departure_time=None,
                delay_seconds=180,
                track="17",
            ),
        ]
        mock_client.get_all_arrivals.return_value = arrivals

        # Mock finding stops
        stop_result = MagicMock()
        stop_result.scalar_one_or_none.side_effect = [stop1, stop2]
        mock_session.execute.return_value = stop_result

        await collector.collect_journey_details(mock_session, journey)

        # Should fetch arrivals
        mock_client.get_all_arrivals.assert_called_once()

    @pytest.mark.asyncio
    async def test_collect_journey_details_handles_no_matching_trip(
        self, collector, mock_client, mock_session
    ):
        """Test JIT update handles case where no matching trip is found."""
        journey = MagicMock(spec=TrainJourney)
        journey.id = 1
        journey.train_id = "L999999"
        journey.data_source = "LIRR"

        stop = MagicMock(spec=JourneyStop)
        stop.station_code = "JAM"
        journey.stops = [stop]

        # No arrivals match this journey
        mock_client.get_all_arrivals.return_value = []

        await collector.collect_journey_details(mock_session, journey)

        # Should complete without error
        mock_client.get_all_arrivals.assert_called_once()

    @pytest.mark.asyncio
    async def test_exact_match_picks_correct_trip_over_closer_time(
        self, collector, mock_client, mock_session
    ):
        """Regression test: when two trips share the same stations (same branch),
        the JIT must use exact train_id matching (regenerating from trip_id) instead
        of fuzzy time proximity.

        Scenario: journey was created from GO103_25_181 (train L181). The feed has
        two trips on the same branch. trip_wrong has a closer departure time, but
        trip_correct is the actual train. The exact match must win.
        """
        now = datetime.now(timezone.utc)
        trip_correct = "GO103_25_181"  # -> L181
        trip_wrong = "GO103_25_183"  # -> L183

        correct_train_id = _generate_train_id(trip_correct)
        assert correct_train_id == "L181"

        journey = MagicMock(spec=TrainJourney)
        journey.id = 1
        journey.train_id = correct_train_id
        journey.data_source = "LIRR"
        journey.scheduled_departure = now - timedelta(minutes=5)
        journey.is_completed = False
        journey.update_count = 0

        stop1 = MagicMock(spec=JourneyStop)
        stop1.station_code = "JAM"
        stop1.stop_sequence = 1
        stop1.actual_departure = now - timedelta(minutes=5)
        stop1.actual_arrival = now - timedelta(minutes=5)
        stop1.scheduled_arrival = now - timedelta(minutes=5)
        stop1.has_departed_station = True
        stop1.departure_source = None

        stop2 = MagicMock(spec=JourneyStop)
        stop2.station_code = "NY"
        stop2.stop_sequence = 2
        stop2.actual_departure = None
        stop2.actual_arrival = None
        stop2.scheduled_arrival = now + timedelta(minutes=25)
        stop2.has_departed_station = False
        stop2.departure_source = None

        journey.stops = [stop1, stop2]

        correct_time = now + timedelta(minutes=2)
        wrong_time = now - timedelta(minutes=4)

        arrivals = [
            # trip_wrong: closer departure time to scheduled_departure
            LirrArrival(
                station_code="JAM",
                gtfs_stop_id="102",
                trip_id=trip_wrong,
                route_id="1",
                direction_id=0,
                headsign=None,
                arrival_time=wrong_time,
                departure_time=wrong_time + timedelta(minutes=1),
                delay_seconds=0,
                track="3",
            ),
            LirrArrival(
                station_code="NY",
                gtfs_stop_id="237",
                trip_id=trip_wrong,
                route_id="1",
                direction_id=0,
                headsign=None,
                arrival_time=wrong_time + timedelta(minutes=30),
                departure_time=None,
                delay_seconds=0,
                track="18",
            ),
            # trip_correct: the actual train
            LirrArrival(
                station_code="JAM",
                gtfs_stop_id="102",
                trip_id=trip_correct,
                route_id="1",
                direction_id=0,
                headsign=None,
                arrival_time=correct_time,
                departure_time=correct_time + timedelta(minutes=1),
                delay_seconds=0,
                track="5",
            ),
            LirrArrival(
                station_code="NY",
                gtfs_stop_id="237",
                trip_id=trip_correct,
                route_id="1",
                direction_id=0,
                headsign=None,
                arrival_time=correct_time + timedelta(minutes=30),
                departure_time=None,
                delay_seconds=0,
                track="17",
            ),
        ]
        mock_client.get_all_arrivals.return_value = arrivals

        mock_stop_result = MagicMock()
        mock_stop_result.scalar_one_or_none.side_effect = [stop1, stop2]
        mock_stops_list = MagicMock()
        mock_stops_list.scalars.return_value.all.return_value = [stop1, stop2]
        mock_session.execute.side_effect = [
            mock_stop_result,
            mock_stop_result,
            mock_stops_list,
        ]

        await collector.collect_journey_details(mock_session, journey)

        # Must use trip_correct times, NOT trip_wrong. The departure is the
        # origin stop's own actual_departure (issue #1750) — JAM is stop 1 and
        # the feed observed it, so the journey departed when it left JAM, not
        # when it arrived there. trip_wrong would put this 30 minutes earlier.
        assert journey.actual_departure == correct_time + timedelta(minutes=1)
        assert journey.actual_arrival == correct_time + timedelta(minutes=30)

    @pytest.mark.asyncio
    async def test_fuzzy_fallback_when_trip_id_changed(
        self, collector, mock_client, mock_session
    ):
        """When the original trip_id is no longer in the feed, the JIT falls
        back to fuzzy matching by station overlap and time proximity."""
        now = datetime.now(timezone.utc)

        journey = MagicMock(spec=TrainJourney)
        journey.id = 1
        journey.train_id = "L999"  # No trip in feed will generate this
        journey.data_source = "LIRR"
        journey.scheduled_departure = now
        journey.is_completed = False
        journey.update_count = 0

        stop1 = MagicMock(spec=JourneyStop)
        stop1.station_code = "JAM"
        stop1.stop_sequence = 1
        stop1.actual_departure = now
        stop1.actual_arrival = now
        stop1.scheduled_arrival = now
        stop1.has_departed_station = False
        stop1.departure_source = None

        journey.stops = [stop1]

        arrivals = [
            LirrArrival(
                station_code="JAM",
                gtfs_stop_id="102",
                trip_id="new_trip_reassigned",
                route_id="1",
                direction_id=0,
                headsign=None,
                arrival_time=now + timedelta(seconds=30),
                departure_time=now + timedelta(seconds=60),
                delay_seconds=0,
                track="5",
            ),
        ]
        mock_client.get_all_arrivals.return_value = arrivals

        mock_stop_result = MagicMock()
        mock_stop_result.scalar_one_or_none.return_value = stop1
        mock_stops_list = MagicMock()
        mock_stops_list.scalars.return_value.all.return_value = [stop1]
        mock_session.execute.side_effect = [
            mock_stop_result,
            mock_stops_list,
        ]

        await collector.collect_journey_details(mock_session, journey)

        # Fuzzy fallback should still update the journey. The value is the
        # observed origin's actual_departure (issue #1750), not its arrival.
        assert journey.actual_departure == now + timedelta(seconds=60)


class TestLIRRCollectorRun:
    """Tests for the run() entry point method."""

    @pytest.fixture
    def mock_client(self):
        """Create a mock LIRR client."""
        client = AsyncMock(spec=LIRRClient)
        client.get_all_arrivals = AsyncMock(return_value=[])
        client.close = AsyncMock()
        return client

    @pytest.mark.asyncio
    async def test_run_creates_session_and_collects(self, mock_client):
        """Test run() creates a session and calls collect()."""
        collector = LIRRCollector(client=mock_client)

        with patch(
            "trackrat.collectors.lirr.collector.get_session"
        ) as mock_get_session:
            mock_session = AsyncMock(spec=AsyncSession)
            mock_session.execute = AsyncMock()
            mock_session.commit = AsyncMock()

            # Mock the async context manager
            mock_get_session.return_value.__aenter__ = AsyncMock(
                return_value=mock_session
            )
            mock_get_session.return_value.__aexit__ = AsyncMock()

            result = await collector.run()

            assert "discovered" in result
            assert "updated" in result
            assert "errors" in result


class TestLIRRCollectorFailFast:
    """Tests for LIRR fail-fast on upstream 5xx / hang (#960)."""

    @pytest.fixture
    def mock_session(self):
        session = AsyncMock(spec=AsyncSession)
        session.execute = AsyncMock()
        session.add = MagicMock()
        session.flush = AsyncMock()
        session.commit = AsyncMock()
        session.rollback = AsyncMock()
        return session

    @pytest.mark.asyncio
    async def test_collect_bails_when_feed_fetch_hangs_past_timeout(self, mock_session):
        """If the upstream feed hangs indefinitely, the collector must bail
        quickly via asyncio.wait_for instead of consuming the scheduler budget.
        """
        import asyncio as _asyncio

        hang_event = _asyncio.Event()  # never set, so the fetch hangs forever

        async def hang_forever():
            await hang_event.wait()
            return []

        hung_client = AsyncMock(spec=LIRRClient)
        hung_client.get_all_arrivals = hang_forever
        hung_client.close = AsyncMock()

        collector = LIRRCollector(client=hung_client)

        # Patch the timeout constant to something small so the test is fast
        with patch(
            "trackrat.collectors.lirr.collector._FEED_FETCH_TIMEOUT_SECONDS",
            0.05,
        ):
            import time

            t0 = time.monotonic()
            with pytest.raises(FeedFetchError, match="LIRR feed fetch timed out"):
                await collector.collect(mock_session)
            elapsed = time.monotonic() - t0

        # Must abort well within 1s, not hang forever
        assert elapsed < 1.0, f"collect() took {elapsed:.2f}s — fail-fast broken"
        # No DB commit should be attempted; session must be rolled back
        mock_session.commit.assert_not_called()
        mock_session.rollback.assert_awaited()

    @pytest.mark.asyncio
    async def test_collect_propagates_feed_fetch_error(self, mock_session):
        """FeedFetchError from client must propagate after rollback (#2099)."""
        client = AsyncMock(spec=LIRRClient)
        client.get_all_arrivals = AsyncMock(
            side_effect=FeedFetchError("HTTP 503 fetching LIRR feed")
        )
        collector = LIRRCollector(client=client)

        with pytest.raises(FeedFetchError, match="503"):
            await collector.collect(mock_session)

        mock_session.commit.assert_not_called()
        mock_session.rollback.assert_awaited()

    @pytest.mark.asyncio
    async def test_collect_propagates_outer_db_error(self, mock_session):
        """Outer DB errors must propagate after rollback instead of returning stats."""
        now = datetime.now(timezone.utc)
        client = AsyncMock(spec=LIRRClient)
        client.get_all_arrivals = AsyncMock(
            return_value=[
                LirrArrival(
                    station_code="JAM",
                    gtfs_stop_id="102",
                    trip_id="t1",
                    route_id="1",
                    direction_id=0,
                    headsign=None,
                    arrival_time=now,
                    departure_time=None,
                    delay_seconds=0,
                    track=None,
                )
            ]
        )
        stale_result = MagicMock()
        stale_result.scalars.return_value = []
        mock_session.execute = AsyncMock(return_value=stale_result)
        mock_session.commit = AsyncMock(side_effect=OSError("db connection lost"))
        collector = LIRRCollector(client=client)
        collector._process_trip = AsyncMock(return_value=("discovered", None))

        with pytest.raises(OSError, match="db connection lost"):
            await collector.collect(mock_session)

        mock_session.rollback.assert_awaited()


class TestLIRRSyntheticOriginNotServed:
    """Issue #1689 — the LIRR twin of the subway synthetic-origin guard.

    When GTFS static backfill fails (feed unavailable or unmapped codes), the
    collector infers Penn Station as the origin of an outbound train whose
    terminal was dropped from RT. That inference assumes the train has
    *already passed* the terminal. For a trip whose first visible stop is
    further out than ORIGIN_TRAVEL_BUFFER — e.g. a not-yet-departed train
    published ahead of time — the old code wrote NY as a departed stop with a
    *future* actual_departure, which the `hide_departed` filter serves as a
    boardable departure at a fabricated time.
    """

    @pytest.fixture
    def mock_session(self):
        session = AsyncMock(spec=AsyncSession)
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None  # no existing journey
        session.execute = AsyncMock(return_value=mock_result)
        session.add = MagicMock()
        session.flush = AsyncMock()
        session.commit = AsyncMock()
        return session

    @pytest.fixture
    def collector(self):
        client = AsyncMock(spec=LIRRClient)
        client.close = AsyncMock()
        collector = LIRRCollector(client=client)
        # No static backfill — the degraded path where origin inference runs.
        collector._gtfs_service = MagicMock()
        collector._gtfs_service.get_static_stop_times = AsyncMock(return_value=None)
        return collector

    @staticmethod
    def _outbound_from_penn(first_stop_minutes_out: int):
        """An outbound (direction_id=0) train whose first visible stop is
        Jamaica; infer_missing_origin resolves the dropped origin to NY.
        `first_stop_minutes_out` controls whether the train could plausibly
        already have left Penn."""
        now = datetime.now(timezone.utc)
        first = now + timedelta(minutes=first_stop_minutes_out)
        return [
            LirrArrival(
                station_code="JAM",
                gtfs_stop_id="102",
                trip_id="GO506_2405_9001",
                route_id="1",
                direction_id=0,
                headsign="Ronkonkoma",
                arrival_time=first,
                departure_time=first + timedelta(minutes=1),
                delay_seconds=0,
                track="8",
            ),
            LirrArrival(
                station_code="RON",
                gtfs_stop_id="179",
                trip_id="GO506_2405_9001",
                route_id="1",
                direction_id=0,
                headsign="Ronkonkoma",
                arrival_time=first + timedelta(minutes=50),
                departure_time=None,
                delay_seconds=0,
                track=None,
            ),
        ]

    @staticmethod
    def _added_stops(mock_session):
        return [
            call.args[0]
            for call in mock_session.add.call_args_list
            if isinstance(call.args[0], JourneyStop)
        ]

    @pytest.mark.asyncio
    async def test_far_future_first_stop_does_not_invent_penn(
        self, collector, mock_session
    ):
        """A trip 18 minutes from Jamaica cannot already have left Penn, so
        no synthetic NY stop may be written."""
        arrivals = self._outbound_from_penn(first_stop_minutes_out=18)

        result, journey = await collector._process_trip(
            mock_session, "GO506_2405_9001", arrivals
        )

        assert result == "discovered"
        codes = [s.station_code for s in self._added_stops(mock_session)]
        assert "NY" not in codes, (
            "Penn Station must not be fabricated for a train whose first "
            f"visible stop is 18 minutes away at Jamaica; got {codes}"
        )
        assert codes == ["JAM", "RON"], f"Expected only the feed's stops, got {codes}"
        assert journey.origin_station_code == "JAM", (
            "Origin should fall back to the first stop actually in the feed, "
            f"got {journey.origin_station_code}"
        )
        assert journey.stops_count == 2, (
            "stops_count must not count the rejected synthetic origin, got "
            f"{journey.stops_count}"
        )

    @pytest.mark.asyncio
    async def test_imminent_first_stop_still_backfills_penn(
        self, collector, mock_session
    ):
        """A train two minutes from Jamaica did already leave Penn — the
        inference this fallback exists for still works, and the stop it writes
        is never an upcoming departure (the invariant behind #1689)."""
        arrivals = self._outbound_from_penn(first_stop_minutes_out=2)

        result, journey = await collector._process_trip(
            mock_session, "GO506_2405_9001", arrivals
        )

        assert result == "discovered"
        stops = self._added_stops(mock_session)
        codes = [s.station_code for s in stops]
        assert codes == [
            "NY",
            "JAM",
            "RON",
        ], f"Penn Station should still be backfilled as the origin; got {codes}"
        origin_stop = stops[0]
        now = datetime.now(timezone.utc)
        assert origin_stop.stop_sequence == 1
        assert origin_stop.departure_source == "synthetic_origin"
        assert origin_stop.has_departed_station is True
        assert origin_stop.actual_departure < now, (
            "A stop flagged as departed must have a past departure time, "
            f"got {origin_stop.actual_departure} vs now={now}"
        )
        assert origin_stop.updated_departure < now, (
            "updated_departure feeds the departure board directly; "
            f"got {origin_stop.updated_departure} vs now={now}"
        )
        assert journey.origin_station_code == "NY"
        assert journey.stops_count == 3
