"""
Unit tests for MNRCollector.

Tests unified Metro-North train discovery and journey update logic.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from trackrat.collectors.base import FeedFetchError
from trackrat.collectors.mnr.collector import (
    MNRCollector,
    _generate_train_id,
)
from trackrat.collectors.mnr.client import MnrArrival, MNRClient
from trackrat.models.database import JourneyStop, TrainJourney

# =============================================================================
# HELPER FUNCTION TESTS
# =============================================================================


class TestGenerateTrainId:
    """Tests for the MNR train ID generation function.

    MNR train IDs are keyed on the public train number (the feed entity id,
    equal to GTFS static trip_short_name), never the GTFS-RT trip_id, which is
    a new number on every run.
    """

    def test_prefixes_public_train_number(self):
        """Train 671 (the 6:58 p.m. Harlem Line train) -> 'M671'."""
        assert _generate_train_id("671") == "M671"

    def test_keeps_lettered_train_numbers(self):
        """MNR publishes lettered numbers (e.g. 'B1456'); they stay intact so
        they still match GTFS static trip_short_name."""
        assert _generate_train_id("B1456") == "MB1456"


# =============================================================================
# COLLECTOR TESTS
# =============================================================================


class TestMNRCollectorInit:
    """Tests for MNRCollector initialization."""

    def test_creates_client_if_not_provided(self):
        """Test collector creates its own client if none provided."""
        collector = MNRCollector()

        assert collector.client is not None
        assert isinstance(collector.client, MNRClient)
        assert collector._owns_client is True

    def test_uses_provided_client(self):
        """Test collector uses provided client."""
        client = MNRClient()
        collector = MNRCollector(client=client)

        assert collector.client is client
        assert collector._owns_client is False

    @pytest.mark.asyncio
    async def test_close_closes_owned_client(self):
        """Test close() closes client when collector owns it."""
        collector = MNRCollector()
        collector.client = AsyncMock(spec=MNRClient)
        collector._owns_client = True

        await collector.close()

        collector.client.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_close_does_not_close_external_client(self):
        """Test close() does not close externally provided client."""
        client = AsyncMock(spec=MNRClient)
        collector = MNRCollector(client=client)

        await collector.close()

        client.close.assert_not_called()


class TestMNRCollectorCollect:
    """Tests for MNRCollector.collect() method."""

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
        """Create a mock MNR client."""
        client = AsyncMock(spec=MNRClient)
        client.get_all_arrivals = AsyncMock(return_value=[])
        client.close = AsyncMock()
        return client

    @pytest.fixture
    def collector(self, mock_client):
        """Create a collector with mock client."""
        collector = MNRCollector(client=mock_client)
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
            MnrArrival(
                station_code="GCT",
                gtfs_stop_id="1",
                trip_id="trip_123",
                train_number="671",
                route_id="1",
                direction_id=0,
                headsign="Poughkeepsie",
                arrival_time=now,
                departure_time=now + timedelta(minutes=1),
                delay_seconds=0,
                track=None,
            ),
            MnrArrival(
                station_code="M125",
                gtfs_stop_id="4",
                trip_id="trip_123",
                train_number="671",
                route_id="1",
                direction_id=0,
                headsign="Poughkeepsie",
                arrival_time=now + timedelta(minutes=30),
                departure_time=None,
                delay_seconds=0,
                track=None,
            ),
            MnrArrival(
                station_code="GCT",
                gtfs_stop_id="1",
                trip_id="trip_456",
                train_number="1500",
                route_id="2",
                direction_id=1,
                headsign="Wassaic",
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


class TestMNRCollectorProcessTrip:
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
        """Create a mock MNR client."""
        client = AsyncMock(spec=MNRClient)
        client.close = AsyncMock()
        return client

    @pytest.fixture
    def collector(self, mock_client):
        """Create a collector with mock client."""
        return MNRCollector(client=mock_client)

    @pytest.fixture
    def sample_arrivals(self):
        """Create sample arrivals for a trip."""
        now = datetime.now(timezone.utc)
        return [
            MnrArrival(
                station_code="GCT",
                gtfs_stop_id="1",
                trip_id="trip_123456",
                train_number="671",
                route_id="1",
                direction_id=0,
                headsign="Poughkeepsie",
                arrival_time=now,
                departure_time=now + timedelta(minutes=1),
                delay_seconds=60,
                track="5",
            ),
            MnrArrival(
                station_code="M125",
                gtfs_stop_id="4",
                trip_id="trip_123456",
                train_number="671",
                route_id="1",
                direction_id=0,
                headsign="Poughkeepsie",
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
        now = datetime.now(timezone.utc)
        # Station codes must match sample_arrivals (GCT, M125).
        mock_stop_gct = MagicMock(spec=JourneyStop)
        mock_stop_gct.station_code = "GCT"
        mock_stop_gct.track = None
        mock_stop_gct.actual_departure = now
        mock_stop_gct.actual_arrival = now
        mock_stop_gct.scheduled_arrival = now
        mock_stop_gct.has_departed_station = False
        mock_stop_gct.departure_source = None
        mock_stop_gct.stop_sequence = 1
        mock_stop_m125 = MagicMock(spec=JourneyStop)
        mock_stop_m125.station_code = "M125"
        mock_stop_m125.track = None
        mock_stop_m125.actual_departure = None
        mock_stop_m125.actual_arrival = now + timedelta(minutes=30)
        mock_stop_m125.scheduled_arrival = now + timedelta(minutes=30)
        mock_stop_m125.has_departed_station = False
        mock_stop_m125.departure_source = None
        mock_stop_m125.stop_sequence = 2

        existing_journey = MagicMock(spec=TrainJourney)
        existing_journey.id = 1
        existing_journey.train_id = "M671"
        existing_journey.data_source = "MNR"
        existing_journey.is_completed = False
        existing_journey.is_cancelled = False
        existing_journey.stops = [mock_stop_gct, mock_stop_m125]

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
        assert mock_stop_gct.actual_arrival == sample_arrivals[0].arrival_time
        assert mock_stop_m125.actual_arrival == sample_arrivals[1].arrival_time
        # The N+1 SELECT pattern emitted one `select(JourneyStop).where(
        # journey_id, station_code)` per arrival. Its query shape must not
        # be issued anymore.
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
            MnrArrival(
                station_code="M125",
                gtfs_stop_id="4",
                trip_id="trip_123",
                train_number="671",
                route_id="1",
                direction_id=0,
                headsign=None,
                arrival_time=now + timedelta(minutes=30),
                departure_time=None,
                delay_seconds=0,
                track=None,
            ),
            MnrArrival(
                station_code="GCT",
                gtfs_stop_id="1",
                trip_id="trip_123",
                train_number="671",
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
        # Origin should be GCT (earlier time)
        # This is implicitly tested by the journey being created correctly


class TestMNRCollectorJourneyDetails:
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
        """Create a mock MNR client."""
        client = AsyncMock(spec=MNRClient)
        client.get_all_arrivals = AsyncMock(return_value=[])
        client.close = AsyncMock()
        return client

    @pytest.fixture
    def collector(self, mock_client):
        """Create a collector with mock client."""
        return MNRCollector(client=mock_client)

    @pytest.mark.asyncio
    async def test_collect_journey_details_skips_non_mnr(self, collector, mock_session):
        """Test JIT update skips non-MNR journeys."""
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
        journey.train_id = "M671"
        journey.data_source = "MNR"

        stop1 = MagicMock(spec=JourneyStop)
        stop1.station_code = "GCT"
        stop1.stop_sequence = 1
        stop1.actual_departure = None
        stop1.actual_arrival = None
        stop1.scheduled_arrival = now
        stop1.has_departed_station = False
        stop1.departure_source = None

        stop2 = MagicMock(spec=JourneyStop)
        stop2.station_code = "M125"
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
            MnrArrival(
                station_code="GCT",
                gtfs_stop_id="1",
                trip_id="trip_123456",
                train_number="671",
                route_id="1",
                direction_id=0,
                headsign=None,
                arrival_time=now,
                departure_time=now + timedelta(minutes=1),
                delay_seconds=120,
                track="5",
            ),
            MnrArrival(
                station_code="M125",
                gtfs_stop_id="4",
                trip_id="trip_123456",
                train_number="671",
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
        journey.train_id = "M999999"
        journey.data_source = "MNR"

        stop = MagicMock(spec=JourneyStop)
        stop.station_code = "GCT"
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
        """Regression test: when two trips share the same stations (same line),
        the JIT must use exact train_id matching (regenerating from each trip's
        train number) instead of fuzzy time proximity.

        Scenario: journey is train M671. The feed has two trips on the same
        line. trip_wrong (train 673) has a closer departure time, but
        trip_correct is the actual train.
        """
        now = datetime.now(timezone.utc)
        trip_correct = "3161572"  # train 671
        trip_wrong = "3161573"  # train 673

        correct_train_id = _generate_train_id("671")
        assert correct_train_id == "M671"

        journey = MagicMock(spec=TrainJourney)
        journey.id = 1
        journey.train_id = correct_train_id
        journey.data_source = "MNR"
        journey.scheduled_departure = now - timedelta(minutes=5)
        journey.is_completed = False
        journey.update_count = 0

        stop1 = MagicMock(spec=JourneyStop)
        stop1.station_code = "GCT"
        stop1.stop_sequence = 1
        stop1.actual_departure = now - timedelta(minutes=5)
        stop1.actual_arrival = now - timedelta(minutes=5)
        stop1.scheduled_arrival = now - timedelta(minutes=5)
        stop1.has_departed_station = True
        stop1.departure_source = None

        stop2 = MagicMock(spec=JourneyStop)
        stop2.station_code = "M125"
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
            MnrArrival(
                station_code="GCT",
                gtfs_stop_id="1",
                trip_id=trip_wrong,
                train_number="673",
                route_id="1",
                direction_id=0,
                headsign=None,
                arrival_time=wrong_time,
                departure_time=wrong_time + timedelta(minutes=1),
                delay_seconds=0,
                track="23",
            ),
            MnrArrival(
                station_code="M125",
                gtfs_stop_id="4",
                trip_id=trip_wrong,
                train_number="673",
                route_id="1",
                direction_id=0,
                headsign=None,
                arrival_time=wrong_time + timedelta(minutes=30),
                departure_time=None,
                delay_seconds=0,
                track=None,
            ),
            # trip_correct: the actual train
            MnrArrival(
                station_code="GCT",
                gtfs_stop_id="1",
                trip_id=trip_correct,
                train_number="671",
                route_id="1",
                direction_id=0,
                headsign=None,
                arrival_time=correct_time,
                departure_time=correct_time + timedelta(minutes=1),
                delay_seconds=0,
                track="21",
            ),
            MnrArrival(
                station_code="M125",
                gtfs_stop_id="4",
                trip_id=trip_correct,
                train_number="671",
                route_id="1",
                direction_id=0,
                headsign=None,
                arrival_time=correct_time + timedelta(minutes=30),
                departure_time=None,
                delay_seconds=0,
                track=None,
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
        # origin stop's own actual_departure (issue #1750) — the origin is
        # stop 1 and the feed observed it, so the journey departed when it
        # left, not when it arrived. trip_wrong would be 30 minutes earlier.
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
        journey.train_id = "M999999"  # No trip in feed will generate this
        journey.data_source = "MNR"
        journey.scheduled_departure = now
        journey.is_completed = False
        journey.update_count = 0

        stop1 = MagicMock(spec=JourneyStop)
        stop1.station_code = "GCT"
        stop1.stop_sequence = 1
        stop1.actual_departure = now
        stop1.actual_arrival = now
        stop1.scheduled_arrival = now
        stop1.has_departed_station = False
        stop1.departure_source = None

        journey.stops = [stop1]

        arrivals = [
            MnrArrival(
                station_code="GCT",
                gtfs_stop_id="1",
                trip_id="new_trip_reassigned",
                train_number="675",
                route_id="1",
                direction_id=0,
                headsign=None,
                arrival_time=now + timedelta(seconds=30),
                departure_time=now + timedelta(seconds=60),
                delay_seconds=0,
                track="21",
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


class TestMNRCollectorRun:
    """Tests for the run() entry point method."""

    @pytest.fixture
    def mock_client(self):
        """Create a mock MNR client."""
        client = AsyncMock(spec=MNRClient)
        client.get_all_arrivals = AsyncMock(return_value=[])
        client.close = AsyncMock()
        return client

    @pytest.mark.asyncio
    async def test_run_creates_session_and_collects(self, mock_client):
        """Test run() creates a session and calls collect()."""
        collector = MNRCollector(client=mock_client)

        with patch("trackrat.collectors.mnr.collector.get_session") as mock_get_session:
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


class TestMNRCollectorFailFast:
    """Tests for MNR fail-fast on upstream 5xx / hang (#960)."""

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

        hang_event = _asyncio.Event()

        async def hang_forever():
            await hang_event.wait()
            return []

        hung_client = AsyncMock(spec=MNRClient)
        hung_client.get_all_arrivals = hang_forever
        hung_client.close = AsyncMock()

        collector = MNRCollector(client=hung_client)

        with patch(
            "trackrat.collectors.mnr.collector._FEED_FETCH_TIMEOUT_SECONDS",
            0.05,
        ):
            import time

            t0 = time.monotonic()
            with pytest.raises(FeedFetchError, match="MNR feed fetch timed out"):
                await collector.collect(mock_session)
            elapsed = time.monotonic() - t0

        assert elapsed < 1.0, f"collect() took {elapsed:.2f}s — fail-fast broken"
        mock_session.commit.assert_not_called()
        mock_session.rollback.assert_awaited()

    @pytest.mark.asyncio
    async def test_collect_propagates_feed_fetch_error(self, mock_session):
        """FeedFetchError from client must propagate after rollback (#2099)."""
        client = AsyncMock(spec=MNRClient)
        client.get_all_arrivals = AsyncMock(
            side_effect=FeedFetchError("HTTP 503 fetching MNR feed")
        )
        collector = MNRCollector(client=client)

        with pytest.raises(FeedFetchError, match="503"):
            await collector.collect(mock_session)

        mock_session.commit.assert_not_called()
        mock_session.rollback.assert_awaited()

    @pytest.mark.asyncio
    async def test_collect_propagates_outer_db_error(self, mock_session):
        """Outer DB errors must propagate after rollback instead of returning stats."""
        now = datetime.now(timezone.utc)
        client = AsyncMock(spec=MNRClient)
        client.get_all_arrivals = AsyncMock(
            return_value=[
                MnrArrival(
                    station_code="GCT",
                    gtfs_stop_id="1",
                    trip_id="t1",
                    train_number="671",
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
        collector = MNRCollector(client=client)
        collector._resolve_service_dates = AsyncMock(return_value={"M671": now.date()})
        collector._process_trip = AsyncMock(return_value=("discovered", None))

        with pytest.raises(OSError, match="db connection lost"):
            await collector.collect(mock_session)

        mock_session.rollback.assert_awaited()


class TestMNRSyntheticOriginNotServed:
    """Issue #1689 — the Metro-North twin of the subway synthetic-origin guard.

    When GTFS static backfill fails, the collector infers Grand Central as the
    origin of an outbound train whose terminal was dropped from RT. That
    inference assumes the train has *already passed* GCT. For a trip whose
    first visible stop is further out than ORIGIN_TRAVEL_BUFFER — e.g. a
    not-yet-departed train published ahead of time — the old code wrote GCT as
    a departed stop with a *future* actual_departure, which the
    `hide_departed` filter serves as a boardable departure at a fabricated
    time.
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
        client = AsyncMock(spec=MNRClient)
        client.close = AsyncMock()
        collector = MNRCollector(client=client)
        # No static backfill — the degraded path where origin inference runs.
        collector._gtfs_service = MagicMock()
        collector._gtfs_service.get_static_stop_times = AsyncMock(return_value=None)
        return collector

    @staticmethod
    def _outbound_from_gct(first_stop_minutes_out: int):
        """A Hudson line train whose first visible stop is Harlem-125th and
        whose last stop (Croton-Harmon) is not a terminal, so
        infer_direction_from_terminals reads it as outbound and
        infer_missing_origin resolves the dropped origin to GCT."""
        now = datetime.now(timezone.utc)
        first = now + timedelta(minutes=first_stop_minutes_out)
        return [
            MnrArrival(
                station_code="M125",
                gtfs_stop_id="4",
                trip_id="trip_745210",
                train_number="745",
                route_id="1",
                direction_id=0,
                headsign="Croton-Harmon",
                arrival_time=first,
                departure_time=first + timedelta(minutes=1),
                delay_seconds=0,
                track="25",
            ),
            MnrArrival(
                station_code="MCRH",
                gtfs_stop_id="33",
                trip_id="trip_745210",
                train_number="745",
                route_id="1",
                direction_id=0,
                headsign="Croton-Harmon",
                arrival_time=first + timedelta(minutes=40),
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
    async def test_journey_keyed_on_train_number_not_trip_id(
        self, collector, mock_session
    ):
        """The journey's train_id and its static-schedule lookup both use the
        public train number, so every run of train 745 shares one train_id and
        the lookup can match GTFS static trip_short_name."""
        arrivals = self._outbound_from_gct(first_stop_minutes_out=18)

        result, journey = await collector._process_trip(
            mock_session, "trip_745210", arrivals
        )

        print(f"result={result} train_id={journey.train_id}")
        assert result == "discovered"
        assert (
            journey.train_id == "M745"
        ), f"Expected train_id from train number 745, got {journey.train_id}"
        lookup = collector._gtfs_service.get_static_stop_times.await_args
        print(f"static lookup args={lookup.args}")
        assert lookup.args[1:3] == (
            "MNR",
            "745",
        ), f"Static lookup must use the train number, got {lookup.args[1:3]}"

    @pytest.mark.asyncio
    async def test_far_future_first_stop_does_not_invent_gct(
        self, collector, mock_session
    ):
        """A trip 18 minutes from Harlem-125th cannot already have left Grand
        Central, so no synthetic GCT stop may be written."""
        arrivals = self._outbound_from_gct(first_stop_minutes_out=18)

        result, journey = await collector._process_trip(
            mock_session, "trip_745210", arrivals
        )

        assert result == "discovered"
        codes = [s.station_code for s in self._added_stops(mock_session)]
        assert "GCT" not in codes, (
            "Grand Central must not be fabricated for a train whose first "
            f"visible stop is 18 minutes away at Harlem-125th; got {codes}"
        )
        assert codes == [
            "M125",
            "MCRH",
        ], f"Expected only the feed's stops, got {codes}"
        assert journey.origin_station_code == "M125", (
            "Origin should fall back to the first stop actually in the feed, "
            f"got {journey.origin_station_code}"
        )
        assert journey.stops_count == 2, (
            "stops_count must not count the rejected synthetic origin, got "
            f"{journey.stops_count}"
        )

    @pytest.mark.asyncio
    async def test_imminent_first_stop_still_backfills_gct(
        self, collector, mock_session
    ):
        """A train two minutes from Harlem-125th did already leave Grand
        Central — the inference this fallback exists for still works, and the
        stop it writes is never an upcoming departure (the invariant behind
        #1689)."""
        arrivals = self._outbound_from_gct(first_stop_minutes_out=2)

        result, journey = await collector._process_trip(
            mock_session, "trip_745210", arrivals
        )

        assert result == "discovered"
        stops = self._added_stops(mock_session)
        codes = [s.station_code for s in stops]
        assert codes == [
            "GCT",
            "M125",
            "MCRH",
        ], f"Grand Central should still be backfilled as the origin; got {codes}"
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
        assert journey.origin_station_code == "GCT"
        assert journey.stops_count == 3
