"""
Unit tests for Amtrak journey collector.

Tests the journey collection logic for Amtrak trains.
"""

from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from tests.factories.amtrak import create_amtrak_station_data, create_amtrak_train_data
from trackrat.collectors.amtrak.journey import AmtrakJourneyCollector
from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.utils.time import ET, now_et


@pytest.fixture
def journey_collector():
    """Create an AmtrakJourneyCollector instance."""
    return AmtrakJourneyCollector()


@pytest.fixture
def mock_db_session():
    """Create a mock database session."""
    session = AsyncMock(spec=AsyncSession)
    return session


@pytest.fixture
def sample_train_data():
    """Create sample Amtrak train data."""
    return create_amtrak_train_data(
        train_id="2150-4",
        train_num="2150",
        route="Northeast Regional",
        train_state="Active",
        stations=[
            create_amtrak_station_data(
                code="NYP",
                name="New York Penn Station",
                sch_dep="2025-07-05T14:30:00-05:00",
                status="Departed",
                platform="15",
            ),
            create_amtrak_station_data(
                code="NWK",
                name="Newark Penn Station",
                sch_arr="2025-07-05T14:45:00-05:00",
                sch_dep="2025-07-05T14:47:00-05:00",
                status="Enroute",
            ),
            create_amtrak_station_data(
                code="TRE",
                name="Trenton",
                sch_arr="2025-07-05T15:15:00-05:00",
                sch_dep="2025-07-05T15:17:00-05:00",
                status="Enroute",
            ),
            create_amtrak_station_data(
                code="PHL",  # Philadelphia - now tracked
                name="Philadelphia",
                sch_arr="2025-07-05T15:45:00-05:00",
                sch_dep="2025-07-05T15:50:00-05:00",
                status="Enroute",
            ),
        ],
    )


class TestAmtrakJourneyCollector:
    """Test suite for AmtrakJourneyCollector."""

    def test_init(self, journey_collector):
        """Test collector initialization."""
        assert journey_collector.client is not None

    @pytest.mark.asyncio
    async def test_collect_journey_success(
        self, journey_collector, mock_db_session, sample_train_data
    ):
        """Test successful journey collection."""
        train_id = "2150-4"

        # Mock the _get_train_data method
        with patch.object(journey_collector, "_get_train_data") as mock_get_train_data:
            mock_get_train_data.return_value = sample_train_data

            # Mock the _convert_to_journey method
            with patch.object(journey_collector, "_convert_to_journey") as mock_convert:
                mock_journey = Mock(spec=TrainJourney)
                mock_journey.train_id = "A2150"
                mock_journey.stops = []
                mock_convert.return_value = mock_journey

                # Mock get_session to return our mock session
                with patch(
                    "trackrat.collectors.amtrak.journey.get_session"
                ) as mock_get_session:
                    mock_get_session.return_value.__aenter__.return_value = (
                        mock_db_session
                    )

                    result = await journey_collector.collect_journey(train_id)

                    # Verify the journey was processed
                    assert result == mock_journey
                    mock_get_train_data.assert_called_once_with(train_id)
                    mock_convert.assert_called_once_with(
                        mock_db_session, sample_train_data
                    )
                    # Note: commit is handled by the session context manager
                    # and may not be visible in this mock setup

    @pytest.mark.asyncio
    async def test_collect_journey_train_not_found(
        self, journey_collector, mock_db_session
    ):
        """Test journey collection when train is not found."""
        train_id = "NONEXISTENT"

        with patch.object(journey_collector, "_get_train_data") as mock_get_train_data:
            mock_get_train_data.return_value = None

            with patch(
                "trackrat.collectors.amtrak.journey.get_session"
            ) as mock_get_session:
                mock_get_session.return_value.__aenter__.return_value = mock_db_session

                result = await journey_collector.collect_journey(train_id)

                assert result is None
                mock_get_train_data.assert_called_once_with(train_id)
                mock_db_session.add.assert_not_called()
                mock_db_session.commit.assert_not_called()

    @pytest.mark.asyncio
    async def test_collect_journey_conversion_failure(
        self, journey_collector, mock_db_session, sample_train_data
    ):
        """Test journey collection when conversion fails."""
        train_id = "2150-4"

        with patch.object(journey_collector, "_get_train_data") as mock_get_train_data:
            mock_get_train_data.return_value = sample_train_data

            with patch.object(journey_collector, "_convert_to_journey") as mock_convert:
                mock_convert.return_value = None

                with patch(
                    "trackrat.collectors.amtrak.journey.get_session"
                ) as mock_get_session:
                    mock_get_session.return_value.__aenter__.return_value = (
                        mock_db_session
                    )

                    result = await journey_collector.collect_journey(train_id)

                    assert result is None
                    mock_db_session.add.assert_not_called()
                    mock_db_session.commit.assert_not_called()

    @pytest.mark.asyncio
    async def test_collect_journey_database_error(
        self, journey_collector, mock_db_session, sample_train_data
    ):
        """Test journey collection with database error."""
        train_id = "2150-4"

        with patch.object(journey_collector, "_get_train_data") as mock_get_train_data:
            mock_get_train_data.return_value = sample_train_data

            with patch.object(journey_collector, "_convert_to_journey") as mock_convert:
                # Make _convert_to_journey raise a non-retryable exception
                mock_convert.side_effect = Exception("Connection pool exhausted")

                with patch(
                    "trackrat.collectors.amtrak.journey.get_session"
                ) as mock_get_session:
                    mock_get_session.return_value.__aenter__.return_value = (
                        mock_db_session
                    )

                    # With retry decorator, non-retryable exceptions are re-raised
                    with pytest.raises(Exception, match="Connection pool exhausted"):
                        await journey_collector.collect_journey(train_id)

    @pytest.mark.asyncio
    async def test_collect_journey_database_busy_error_retries(
        self, journey_collector, mock_db_session, sample_train_data
    ):
        """Test journey collection with database busy error that succeeds after retry."""
        train_id = "2150-4"

        with patch.object(journey_collector, "_get_train_data") as mock_get_train_data:
            mock_get_train_data.return_value = sample_train_data

            with patch.object(journey_collector, "_convert_to_journey") as mock_convert:
                mock_journey = Mock(spec=TrainJourney)

                # Make _convert_to_journey fail once with busy error, then succeed
                mock_convert.side_effect = [
                    Exception(
                        "deadlock detected"
                    ),  # First attempt fails (PostgreSQL error)
                    mock_journey,  # Second attempt succeeds
                ]

                with patch(
                    "trackrat.collectors.amtrak.journey.get_session"
                ) as mock_get_session:
                    mock_get_session.return_value.__aenter__.return_value = (
                        mock_db_session
                    )

                    with patch("asyncio.sleep") as mock_sleep:
                        result = await journey_collector.collect_journey(train_id)

                        # Should succeed after retry
                        assert result == mock_journey
                        # Should have slept once for the retry
                        assert mock_sleep.call_count == 1

    @pytest.mark.asyncio
    async def test_run_method(self, journey_collector):
        """Test the run method returns empty results."""
        result = await journey_collector.run()

        assert result == {
            "trains_processed": 0,
            "successful": 0,
            "failed": 0,
            "data_source": "AMTRAK",
        }

    @pytest.mark.asyncio
    async def test_get_train_data_found(self, journey_collector, sample_train_data):
        """Test _get_train_data when train is found."""
        train_id = "2150-4"

        # Mock the client's get_all_trains method
        mock_client = AsyncMock()
        mock_client.get_all_trains.return_value = {
            "station1": [sample_train_data],
            "station2": [create_amtrak_train_data(train_id="OTHER", train_num="OTHER")],
        }

        with patch.object(journey_collector, "client", mock_client):
            result = await journey_collector._get_train_data(train_id)

            assert result == sample_train_data
            mock_client.__aenter__.assert_called_once()
            mock_client.get_all_trains.assert_called_once()

    @pytest.mark.asyncio
    async def test_get_train_data_not_found(self, journey_collector):
        """Test _get_train_data when train is not found."""
        train_id = "NONEXISTENT"

        # Mock the client's get_all_trains method
        mock_client = AsyncMock()
        mock_client.get_all_trains.return_value = {
            "station1": [create_amtrak_train_data(train_id="OTHER", train_num="OTHER")]
        }

        with patch.object(journey_collector, "client", mock_client):
            result = await journey_collector._get_train_data(train_id)

            assert result is None
            mock_client.__aenter__.assert_called_once()
            mock_client.get_all_trains.assert_called_once()

    def test_parse_amtrak_time_success(self, journey_collector):
        """Test _parse_amtrak_time with valid time strings."""
        # Test ISO format with timezone
        time_str = "2025-07-05T14:30:00-05:00"
        result = journey_collector._parse_amtrak_time(time_str)

        assert result is not None
        assert isinstance(result, datetime)

    def test_parse_amtrak_time_with_z_suffix(self, journey_collector):
        """Test _parse_amtrak_time with Z suffix."""
        time_str = "2025-07-05T14:30:00Z"
        result = journey_collector._parse_amtrak_time(time_str)

        assert result is not None
        assert isinstance(result, datetime)

    def test_parse_amtrak_time_invalid(self, journey_collector):
        """Test _parse_amtrak_time with invalid time string."""
        time_str = "invalid-time"
        result = journey_collector._parse_amtrak_time(time_str)

        assert result is None

    @pytest.mark.asyncio
    async def test_convert_to_journey_new_journey(
        self, journey_collector, mock_db_session, sample_train_data
    ):
        """Test _convert_to_journey for a new journey."""

        # _convert_to_journey issues extra scalar() queries beyond the
        # existing-journey lookup: the preserved-sequence max(), the
        # stops_count count() recount (issue #1502), and the origin
        # actual_departure lookup (issue #1500). A single return_value can't
        # serve them all, so dispatch on the statement.
        async def scalar_dispatch(stmt, *args, **kwargs):
            sql = str(stmt).lower()
            if "count(" in sql:
                return 4  # four tracked stops persisted (NYP, NWK, TRE, PHL)
            if "max(" in sql:
                return None  # new journey has no preserved trimmed stops
            return None  # no existing journey/stops, no origin actual yet

        mock_db_session.scalar = AsyncMock(side_effect=scalar_dispatch)

        # Mock flush and refresh to do nothing
        mock_db_session.flush = AsyncMock()
        mock_db_session.refresh = AsyncMock()

        # Mock time functions
        with patch("trackrat.collectors.amtrak.journey.now_et") as mock_now:
            mock_now.return_value = ET.localize(datetime(2025, 7, 5, 14, 0, 0))

            result = await journey_collector._convert_to_journey(
                mock_db_session, sample_train_data
            )

            assert result is not None
            assert isinstance(result, TrainJourney)
            assert result.train_id == "A2150"
            assert result.data_source == "AMTRAK"
            assert result.line_code == "AM"
            assert result.line_name == "Amtrak"
            assert result.destination == "Washington Union Station"
            assert result.stops_count == 4  # Only tracked stations (NYP, NWK, TRE, PHL)
            assert result.has_complete_journey is True
            # Verify correct number of session.add calls:
            # 1 journey + 4 stops = 5 total
            assert mock_db_session.add.call_count == 5
            # Verify flush and refresh were called
            mock_db_session.flush.assert_called()
            mock_db_session.refresh.assert_called()

    @pytest.mark.asyncio
    async def test_convert_to_journey_existing_journey(
        self, journey_collector, mock_db_session, sample_train_data
    ):
        """Test _convert_to_journey for an existing journey."""
        # Mock existing journey
        existing_journey = Mock(spec=TrainJourney)
        existing_journey.id = 1
        existing_journey.stops = []
        existing_journey.update_count = 5
        existing_journey.observation_type = "SCHEDULED"
        existing_journey.is_expired = False
        existing_journey.api_error_count = 0
        existing_journey.actual_departure = None
        existing_journey.origin_station_code = "NY"

        # Dispatch scalar() per statement: the journey lookup returns the
        # existing row, while the preserved-sequence max(), stops_count
        # count() recount (issue #1502), and origin actual_departure lookup
        # (issue #1500) need type-appropriate results, and per-stop lookups
        # must return None so new stops are created.
        async def scalar_dispatch(stmt, *args, **kwargs):
            sql = str(stmt).lower()
            if "max(" in sql:
                return None  # no preserved trimmed stops
            if "count(" in sql:
                return 4  # recounted stops in the DB
            if sql.startswith("select journey_stops.actual_departure"):
                return None
            if "from train_journeys" in sql:
                return existing_journey
            return None  # per-stop existing-stop lookups -> create new

        mock_db_session.scalar = AsyncMock(side_effect=scalar_dispatch)

        # Mock flush, refresh, and execute to do nothing
        mock_db_session.flush = AsyncMock()
        mock_db_session.refresh = AsyncMock()
        mock_db_session.execute = AsyncMock()

        # Mock time functions
        with patch("trackrat.collectors.amtrak.journey.now_et") as mock_now:
            mock_now.return_value = ET.localize(datetime(2025, 7, 5, 14, 0, 0))

            result = await journey_collector._convert_to_journey(
                mock_db_session, sample_train_data
            )

            assert result == existing_journey
            assert result.update_count == 6  # Should increment
            # Verify flush and refresh were called
            mock_db_session.flush.assert_called()
            mock_db_session.refresh.assert_called()

    @pytest.mark.asyncio
    async def test_convert_to_journey_no_tracked_origin(
        self, journey_collector, mock_db_session
    ):
        """Test _convert_to_journey when no tracked origin station is found."""
        # Create train data with no tracked stations
        train_data = create_amtrak_train_data(
            train_id="2150-4",
            train_num="2150",
            stations=[
                create_amtrak_station_data(
                    code="XYZ",  # Non-existent station code - not tracked
                    name="Fake Station",
                    sch_dep="2025-07-05T14:30:00-05:00",
                    status="Departed",
                )
            ],
        )

        result = await journey_collector._convert_to_journey(
            mock_db_session, train_data
        )

        assert result is None

    @pytest.mark.asyncio
    async def test_convert_to_journey_conversion_error(
        self, journey_collector, mock_db_session
    ):
        """Test _convert_to_journey when conversion fails with exception."""
        # Create invalid train data that will cause an error
        train_data = Mock()
        train_data.trainNum = None  # This will cause an error

        result = await journey_collector._convert_to_journey(
            mock_db_session, train_data
        )

        assert result is None

    @pytest.mark.asyncio
    async def test_convert_to_journey_cancelled_train(
        self, journey_collector, mock_db_session, sample_train_data
    ):
        """Test journey conversion sets is_cancelled for a cancelled train."""
        sample_train_data.trainState = "Cancelled"

        with patch("trackrat.collectors.amtrak.journey.now_et") as mock_now:
            mock_now.return_value = ET.localize(datetime(2025, 7, 5, 14, 0, 0))

            result = await journey_collector._convert_to_journey(
                mock_db_session, sample_train_data
            )

            assert result is not None
            assert result.is_cancelled is True
            assert result.is_completed is False

    @pytest.mark.asyncio
    async def test_convert_to_journey_terminated_train(
        self, journey_collector, mock_db_session, sample_train_data
    ):
        """Test journey conversion sets is_completed for a terminated train."""
        sample_train_data.trainState = "Terminated"

        with patch("trackrat.collectors.amtrak.journey.now_et") as mock_now:
            mock_now.return_value = ET.localize(datetime(2025, 7, 5, 14, 0, 0))

            result = await journey_collector._convert_to_journey(
                mock_db_session, sample_train_data
            )

            assert result is not None
            assert result.is_completed is True
            assert result.is_cancelled is False


class TestComputeEstimatedTime:
    """Tests for _compute_estimated_time delay comment parsing."""

    SCHEDULED = ET.localize(datetime(2025, 7, 5, 14, 0, 0))

    @pytest.mark.parametrize(
        "comment,expected_offset_min,description",
        [
            ("5 Min Late", 5, "standard delay format"),
            ("64 Min Late", 64, "large delay"),
            ("1 min late", 1, "lowercase format"),
            ("120 MIN LATE", 120, "uppercase format"),
            ("5  min  late", 5, "extra whitespace"),
            ("10 Min Early", -10, "early arrival"),
            ("3 min early", -3, "lowercase early"),
        ],
    )
    def test_delay_comments(self, comment, expected_offset_min, description):
        """Test that delay/early comments correctly shift the scheduled time.

        Validates: {description}
        """
        from datetime import timedelta

        result = AmtrakJourneyCollector._compute_estimated_time(self.SCHEDULED, comment)
        expected = self.SCHEDULED + timedelta(minutes=expected_offset_min)
        assert (
            result == expected
        ), f"comment={comment!r}: expected {expected}, got {result}"

    @pytest.mark.parametrize(
        "comment,description",
        [
            ("On Time", "on-time returns scheduled"),
            ("Cancelled", "cancelled returns scheduled"),
            ("", "empty string returns scheduled"),
            ("Next Stop", "unrecognized comment returns scheduled"),
        ],
    )
    def test_no_shift_comments(self, comment, description):
        """Test that non-delay comments return scheduled time unchanged.

        Validates: {description}
        """
        result = AmtrakJourneyCollector._compute_estimated_time(self.SCHEDULED, comment)
        assert (
            result == self.SCHEDULED
        ), f"comment={comment!r}: expected scheduled time unchanged, got {result}"

    def test_none_scheduled_returns_none(self):
        """Test that None scheduled time returns None regardless of comment."""
        result = AmtrakJourneyCollector._compute_estimated_time(None, "5 Min Late")
        assert result is None

    def test_none_scheduled_empty_comment_returns_none(self):
        """Test that None scheduled with empty comment returns None."""
        result = AmtrakJourneyCollector._compute_estimated_time(None, "")
        assert result is None


class TestAmtrakOrphanStopRemoval:
    """Verifies that stops absent from the live API response are deleted.

    Regression test for the case where the pattern scheduler creates a
    SCHEDULED journey by copying stops from a prior OBSERVED journey, and
    those stops include stations the train no longer stops at on this run
    (e.g., Acela 2107 with a stale Metropark stop). Without cleanup, the
    stale stop persists with wrong times after SCHEDULED -> OBSERVED.
    """

    @pytest.mark.asyncio
    async def test_convert_removes_stops_not_in_api(self, db_session):
        """SCHEDULED journey with stale MP stop drops it on first observation."""
        from sqlalchemy import select

        from trackrat.models.database import JourneyStop

        journey_collector = AmtrakJourneyCollector()

        # Seed a SCHEDULED journey that includes a stale Metropark stop.
        # Mirrors what AmtrakPatternScheduler creates from past observations.
        sched_dep_ny = ET.localize(datetime(2026, 4, 30, 7, 35, 0))
        stale_mp_arrival = ET.localize(datetime(2026, 4, 30, 6, 56, 0))

        journey = TrainJourney(
            train_id="2107",
            journey_date=date(2026, 4, 30),
            data_source="AMTRAK",
            observation_type="SCHEDULED",
            line_code="AM",
            line_name="Amtrak",
            origin_station_code="NY",
            terminal_station_code="WS",
            destination="Washington Union",
            scheduled_departure=sched_dep_ny,
            has_complete_journey=False,
            stops_count=3,
            update_count=1,
        )
        db_session.add(journey)
        await db_session.flush()

        for seq, code, name, sched in [
            (0, "NY", "New York Penn Station", sched_dep_ny),
            (
                1,
                "MP",
                "Metropark",
                stale_mp_arrival,
            ),  # The stale stop the API never returns
            (
                2,
                "PH",
                "Philadelphia",
                ET.localize(datetime(2026, 4, 30, 8, 41, 0)),
            ),
        ]:
            db_session.add(
                JourneyStop(
                    journey_id=journey.id,
                    journey_date=journey.journey_date,
                    station_code=code,
                    station_name=name,
                    stop_sequence=seq,
                    scheduled_arrival=sched,
                    scheduled_departure=sched,
                    has_departed_station=False,
                )
            )
        await db_session.flush()

        # Now mimic the live API response for Acela 2107: NYP, NWK, PHL, WAS.
        # No Metropark — Acelas don't stop there.
        train_data = create_amtrak_train_data(
            train_id="2107-30",
            train_num="2107",
            route="Acela",
            train_state="Predeparture",
            stations=[
                create_amtrak_station_data(
                    code="NYP",
                    name="New York Penn",
                    sch_arr="2026-04-30T07:35:00-04:00",
                    sch_dep="2026-04-30T07:35:00-04:00",
                    actual_arr="2026-04-30T07:35:00-04:00",
                    actual_dep="2026-04-30T07:35:00-04:00",
                    status="Enroute",
                ),
                create_amtrak_station_data(
                    code="NWK",
                    name="Newark Penn",
                    sch_arr="2026-04-30T07:49:00-04:00",
                    sch_dep="2026-04-30T07:50:00-04:00",
                    status="Enroute",
                ),
                create_amtrak_station_data(
                    code="PHL",
                    name="Philadelphia",
                    sch_arr="2026-04-30T08:41:00-04:00",
                    sch_dep="2026-04-30T08:43:00-04:00",
                    status="Enroute",
                ),
                create_amtrak_station_data(
                    code="WAS",
                    name="Washington Union",
                    sch_arr="2026-04-30T10:30:00-04:00",
                    sch_dep="2026-04-30T10:30:00-04:00",
                    status="Enroute",
                ),
            ],
        )

        result = await journey_collector._convert_to_journey(db_session, train_data)
        await db_session.flush()

        assert result is not None
        assert result.observation_type == "OBSERVED"

        # Verify the surviving stops are exactly the stations from the API,
        # with sequential indices and no stale Metropark.
        stops = (
            (
                await db_session.execute(
                    select(JourneyStop)
                    .where(JourneyStop.journey_id == result.id)
                    .order_by(JourneyStop.stop_sequence)
                )
            )
            .scalars()
            .all()
        )

        codes = [s.station_code for s in stops]
        assert (
            "MP" not in codes
        ), f"Stale Metropark stop should have been deleted; got {codes}"
        assert codes == ["NY", "NP", "PH", "WS"]

        # Ensure stop_sequence is contiguous (no gaps from deleted stops)
        assert [s.stop_sequence for s in stops] == [0, 1, 2, 3]


class TestAmtrakCompletionOnExpiry:
    """Tests for the completion-on-expiry backstop in Amtrak's collector.

    When an Amtrak train disappears from the API after 3+ failed refreshes,
    we previously set ``is_expired = True`` and walked away — leaving any
    bound Live Activity hanging because the scheduler intentionally ignores
    ``is_expired`` for end-of-activity pushes (PR #1114). This backstop
    mirrors NJT's: if the penultimate stop has departed, the train almost
    certainly reached its terminal, so we mark ``is_completed = True``
    (which the scheduler *does* honor) and fall back to scheduled_arrival
    for the terminal stop's actual_arrival.
    """

    @pytest.mark.asyncio
    async def test_completes_journey_when_penultimate_departed(
        self, db_session: AsyncSession, journey_collector
    ):
        """Train disappears after 3 strikes WITH penultimate departed →
        should mark complete, not expired."""
        scheduled_departure = now_et().replace(
            hour=14, minute=30, second=0, microsecond=0
        )
        scheduled_arrival = scheduled_departure + timedelta(hours=1)

        journey = TrainJourney(
            train_id="A2150",
            journey_date=date.today(),
            line_code="NEC",
            line_name="Northeast Regional",
            destination="Washington",
            origin_station_code="NY",
            terminal_station_code="WS",
            data_source="AMTRAK",
            scheduled_departure=scheduled_departure,
            has_complete_journey=True,
            is_completed=False,
            is_expired=False,
            api_error_count=2,  # One more strike trips the threshold
            observation_type="OBSERVED",
        )
        db_session.add(journey)
        await db_session.flush()

        # Penultimate stop has departed — backstop's signal that the train
        # made it to its terminal.
        penultimate = JourneyStop(
            journey_id=journey.id,
            journey_date=journey.journey_date,
            station_code="BWI",
            station_name="Baltimore-Washington Intl",
            stop_sequence=0,
            scheduled_departure=scheduled_departure + timedelta(minutes=45),
            has_departed_station=True,
        )
        terminal = JourneyStop(
            journey_id=journey.id,
            journey_date=journey.journey_date,
            station_code="WS",
            station_name="Washington Union",
            stop_sequence=1,
            scheduled_arrival=scheduled_arrival,
            has_departed_station=False,
        )
        db_session.add_all([penultimate, terminal])
        await db_session.flush()

        # Mock the client with a healthy Amtrak feed that no longer contains A2150.
        other_train = create_amtrak_train_data(train_id="999-1", train_num="999")
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client.get_all_trains.return_value = {"999": [other_train]}
        journey_collector.client = mock_client

        await journey_collector.collect_journey_details(db_session, journey)
        await db_session.refresh(journey)
        await db_session.refresh(terminal)

        assert journey.api_error_count >= 3
        assert journey.is_completed is True, (
            "Penultimate-departed signal should trip the completion backstop "
            "instead of the expired-only fallback"
        )
        assert journey.is_expired is False, (
            "Once is_completed fires, is_expired should NOT also be set — "
            "the scheduler keys end-of-activity off is_completed"
        )
        assert terminal.actual_arrival == scheduled_arrival, (
            "Terminal stop should fall back to scheduled_arrival when no "
            "real arrival data is available"
        )
        assert terminal.arrival_source == "scheduled_fallback"

    @pytest.mark.asyncio
    async def test_expires_when_penultimate_not_departed(
        self, db_session: AsyncSession, journey_collector
    ):
        """Train that departed its origin then vanished mid-run after 3
        strikes, WITHOUT the penultimate stop departed → completion backstop
        cannot fire; falls through to is_expired."""
        scheduled_departure = now_et().replace(
            hour=14, minute=30, second=0, microsecond=0
        )

        journey = TrainJourney(
            train_id="A2150",
            journey_date=date.today(),
            line_code="NEC",
            line_name="Northeast Regional",
            destination="Washington",
            origin_station_code="NY",
            terminal_station_code="WS",
            data_source="AMTRAK",
            scheduled_departure=scheduled_departure,
            has_complete_journey=True,
            is_completed=False,
            is_expired=False,
            api_error_count=2,
            observation_type="OBSERVED",
        )
        db_session.add(journey)
        await db_session.flush()

        # Origin HAS departed (train is genuinely mid-run), so expiry is
        # allowed; but the penultimate stop has NOT departed, so the
        # completion backstop abstains and the row must fall through to
        # is_expired.
        origin = JourneyStop(
            journey_id=journey.id,
            journey_date=journey.journey_date,
            station_code="NY",
            station_name="New York Penn Station",
            stop_sequence=0,
            scheduled_departure=scheduled_departure,
            has_departed_station=True,
        )
        penultimate = JourneyStop(
            journey_id=journey.id,
            journey_date=journey.journey_date,
            station_code="BWI",
            station_name="Baltimore-Washington Intl",
            stop_sequence=1,
            scheduled_departure=scheduled_departure + timedelta(minutes=45),
            has_departed_station=False,
        )
        terminal = JourneyStop(
            journey_id=journey.id,
            journey_date=journey.journey_date,
            station_code="WS",
            station_name="Washington Union",
            stop_sequence=2,
            scheduled_arrival=scheduled_departure + timedelta(hours=1),
            has_departed_station=False,
        )
        db_session.add_all([origin, penultimate, terminal])
        await db_session.flush()

        other_train = create_amtrak_train_data(train_id="999-1", train_num="999")
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client.get_all_trains.return_value = {"999": [other_train]}
        journey_collector.client = mock_client

        await journey_collector.collect_journey_details(db_session, journey)
        await db_session.refresh(journey)

        assert journey.api_error_count >= 3
        assert (
            journey.is_completed is False
        ), "Without a departed penultimate stop, completion backstop must abstain"
        assert journey.is_expired is True, (
            "A train that departed its origin and then vanished mid-run must "
            "still expire when the completion backstop cannot fire"
        )

    @pytest.mark.asyncio
    async def test_does_not_expire_before_origin_departed(
        self, db_session: AsyncSession, journey_collector
    ):
        """Train missing from the feed while still at/before its origin must
        NOT be expired.

        Regression for Amtrak A129 (issue #1489): the feed drops trains during
        the normal pre-departure gap, and expiring here permanently blocks JIT
        refreshes (JustInTimeUpdateService.needs_refresh), so the row would
        never capture its real departure once it reappears.
        """
        scheduled_departure = now_et().replace(
            hour=16, minute=24, second=0, microsecond=0
        )

        journey = TrainJourney(
            train_id="A129",
            journey_date=date.today(),
            line_code="NEC",
            line_name="Northeast Regional",
            destination="Washington",
            origin_station_code="NY",
            terminal_station_code="WS",
            data_source="AMTRAK",
            scheduled_departure=scheduled_departure,
            has_complete_journey=True,
            is_completed=False,
            is_expired=False,
            api_error_count=2,  # one more strike trips the threshold
            observation_type="OBSERVED",
        )
        db_session.add(journey)
        await db_session.flush()

        # Origin has NOT departed — the train is still waiting to leave NYP.
        origin = JourneyStop(
            journey_id=journey.id,
            journey_date=journey.journey_date,
            station_code="NY",
            station_name="New York Penn Station",
            stop_sequence=0,
            scheduled_departure=scheduled_departure,
            has_departed_station=False,
        )
        terminal = JourneyStop(
            journey_id=journey.id,
            journey_date=journey.journey_date,
            station_code="WS",
            station_name="Washington Union",
            stop_sequence=1,
            scheduled_arrival=scheduled_departure + timedelta(hours=3),
            has_departed_station=False,
        )
        db_session.add_all([origin, terminal])
        await db_session.flush()

        # Train briefly absent from an otherwise healthy Amtraker feed.
        other_train = create_amtrak_train_data(train_id="999-1", train_num="999")
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client.get_all_trains.return_value = {"999": [other_train]}
        journey_collector.client = mock_client

        await journey_collector.collect_journey_details(db_session, journey)
        await db_session.refresh(journey)

        assert journey.api_error_count >= 3
        assert journey.is_completed is False
        assert journey.is_expired is False, (
            "A train that has not departed its origin must stay refreshable so "
            "a transient pre-departure feed gap cannot strand it"
        )

    @pytest.mark.asyncio
    async def test_expires_when_origin_stop_trimmed_but_actual_departure_set(
        self, db_session: AsyncSession, journey_collector
    ):
        """Mid-run train whose origin stop was trimmed from the feed must still
        expire when it vanishes.

        The Amtraker feed drops already-passed stations and this collector
        deletes stops no longer in the feed, so a genuinely-departed train can
        be left with only future stops in the DB — every remaining
        ``has_departed_station`` is ``False`` and the lowest ``stop_sequence``
        is an upcoming stop. Expiry must key off the durable
        ``journey.actual_departure`` (set at discovery), not the first remaining
        stop, or a lost mid-run train would look pre-departure and never retire.
        """
        scheduled_departure = now_et().replace(
            hour=14, minute=30, second=0, microsecond=0
        )

        journey = TrainJourney(
            train_id="A183",
            journey_date=date.today(),
            line_code="NEC",
            line_name="Acela",
            destination="Washington",
            origin_station_code="NY",
            terminal_station_code="WS",
            data_source="AMTRAK",
            scheduled_departure=scheduled_departure,
            # Origin departure captured earlier by discovery; persists on the
            # row even after the origin stop is trimmed from the feed.
            actual_departure=scheduled_departure + timedelta(minutes=2),
            has_complete_journey=True,
            is_completed=False,
            is_expired=False,
            api_error_count=2,  # one more strike trips the threshold
            observation_type="OBSERVED",
        )
        db_session.add(journey)
        await db_session.flush()

        # Only future stops survive in the DB — the feed trimmed the origin and
        # every already-departed station, so none has has_departed_station=True.
        upcoming_1 = JourneyStop(
            journey_id=journey.id,
            journey_date=journey.journey_date,
            station_code="PHL",
            station_name="Philadelphia",
            stop_sequence=3,
            scheduled_arrival=scheduled_departure + timedelta(hours=1),
            has_departed_station=False,
        )
        terminal = JourneyStop(
            journey_id=journey.id,
            journey_date=journey.journey_date,
            station_code="WS",
            station_name="Washington Union",
            stop_sequence=4,
            scheduled_arrival=scheduled_departure + timedelta(hours=3),
            has_departed_station=False,
        )
        db_session.add_all([upcoming_1, terminal])
        await db_session.flush()

        # Train has vanished from an otherwise healthy feed (genuinely lost mid-run).
        other_train = create_amtrak_train_data(train_id="999-1", train_num="999")
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client.get_all_trains.return_value = {"999": [other_train]}
        journey_collector.client = mock_client

        await journey_collector.collect_journey_details(db_session, journey)
        await db_session.refresh(journey)

        assert journey.api_error_count >= 3
        assert journey.is_completed is False
        assert journey.is_expired is True, (
            "A departed train whose origin stop was trimmed from the feed must "
            "still expire — actual_departure is the durable departed signal"
        )

    @pytest.mark.asyncio
    async def test_reobservation_clears_expiry(
        self, db_session: AsyncSession, journey_collector
    ):
        """A previously-expired journey that reappears in the feed is
        un-expired on the next successful collection, so JIT can resume
        refreshing it."""
        scheduled_departure = now_et().replace(
            hour=14, minute=30, second=0, microsecond=0
        )

        journey = TrainJourney(
            train_id="A2150",
            journey_date=date.today(),
            line_code="NEC",
            line_name="Northeast Regional",
            destination="Washington",
            origin_station_code="NY",
            terminal_station_code="WS",
            data_source="AMTRAK",
            scheduled_departure=scheduled_departure,
            has_complete_journey=True,
            is_completed=False,
            is_expired=True,  # stranded by an earlier transient feed gap
            api_error_count=5,
            update_count=2,
            observation_type="OBSERVED",
        )
        db_session.add(journey)
        await db_session.flush()

        # The train is back in the live feed, having departed NY Penn.
        train_data = create_amtrak_train_data(
            train_id="2150-13",
            train_num="2150",
            route="Northeast Regional",
            train_state="Active",
            stations=[
                create_amtrak_station_data(
                    code="NYP",
                    name="New York Penn Station",
                    sch_dep="2026-07-13T14:30:00-04:00",
                    actual_dep="2026-07-13T14:33:00-04:00",
                    status="Departed",
                ),
                create_amtrak_station_data(
                    code="WAS",
                    name="Washington Union",
                    sch_arr="2026-07-13T18:00:00-04:00",
                    status="Enroute",
                ),
            ],
        )
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client.get_all_trains.return_value = {"2150": [train_data]}
        journey_collector.client = mock_client

        await journey_collector.collect_journey_details(db_session, journey)
        await db_session.refresh(journey)

        assert journey.is_expired is False, (
            "A train seen in the feed again must be un-expired so JIT can keep "
            "refreshing it"
        )
        assert journey.api_error_count == 0
        assert journey.update_count == 3


class TestAmtrakEmptyFeedGuard:
    """Regression tests for issue #2127.

    When Amtraker returns HTTP 200 with an empty payload ({} / [] / null) or
    only VIA Rail / Brightline trains (0 provider == "Amtrak" trains), refreshing
    an active Amtrak journey must abort without accruing api_error_count strikes
    or prematurely expiring/completing the journey.
    """

    @staticmethod
    async def _create_mid_run_journey(
        db_session: AsyncSession,
        train_id: str = "A2150",
        api_error_count: int = 2,
    ) -> TrainJourney:
        """Create a mid-run Amtrak journey one strike away from expiry/completion."""
        scheduled_departure = now_et().replace(
            hour=14, minute=30, second=0, microsecond=0
        )
        journey = TrainJourney(
            train_id=train_id,
            journey_date=date.today(),
            line_code="NEC",
            line_name="Acela",
            destination="Washington",
            origin_station_code="NY",
            terminal_station_code="WS",
            data_source="AMTRAK",
            scheduled_departure=scheduled_departure,
            actual_departure=scheduled_departure,
            has_complete_journey=True,
            is_completed=False,
            is_expired=False,
            api_error_count=api_error_count,
            observation_type="OBSERVED",
        )
        db_session.add(journey)
        await db_session.flush()

        penultimate = JourneyStop(
            journey_id=journey.id,
            journey_date=journey.journey_date,
            station_code="BWI",
            station_name="Baltimore-Washington Intl",
            stop_sequence=0,
            scheduled_departure=scheduled_departure + timedelta(minutes=45),
            has_departed_station=True,
        )
        terminal = JourneyStop(
            journey_id=journey.id,
            journey_date=journey.journey_date,
            station_code="WS",
            station_name="Washington Union",
            stop_sequence=1,
            scheduled_arrival=scheduled_departure + timedelta(hours=1),
            has_departed_station=False,
        )
        db_session.add_all([penultimate, terminal])
        await db_session.flush()
        return journey

    @pytest.mark.asyncio
    @pytest.mark.parametrize("empty_payload", [{}, [], None])
    async def test_empty_http_200_leaves_journey_untouched(
        self, db_session: AsyncSession, journey_collector, empty_payload
    ):
        """Real AmtrakClient + collector: empty HTTP 200 payload must not strike or expire."""
        from trackrat.collectors.amtrak.client import AmtrakClient

        journey = await self._create_mid_run_journey(db_session)

        client = AmtrakClient()
        mock_http_session = AsyncMock()
        mock_resp = AsyncMock()
        mock_resp.json = Mock(return_value=empty_payload)
        mock_resp.raise_for_status = Mock(return_value=None)
        mock_http_session.get.return_value = mock_resp
        client._session = mock_http_session
        journey_collector.client = client

        await journey_collector.collect_journey_details(db_session, journey)
        await db_session.refresh(journey)

        assert journey.api_error_count == 2
        assert journey.is_expired is False
        assert journey.is_completed is False

    @pytest.mark.asyncio
    async def test_via_and_brightline_only_http_200_leaves_journey_untouched(
        self, db_session: AsyncSession, journey_collector
    ):
        """Real AmtrakClient + collector: VIA/Brightline-only payload must not strike or expire."""
        from tests.fixtures.amtrak_api_responses import AMTRAK_FULL_RESPONSE
        from trackrat.collectors.amtrak.client import AmtrakClient

        journey = await self._create_mid_run_journey(db_session, train_id="A2150")

        via_payload = {
            "v45": [
                {
                    **AMTRAK_FULL_RESPONSE["2150"][0],
                    "trainNum": "v45",
                    "trainID": "v45-5",
                    "provider": "Via",
                    "providerShort": "VIA",
                }
            ],
            "2150": [
                {
                    **AMTRAK_FULL_RESPONSE["141"][0],
                    "trainNum": "2150",  # Same train number, but Brightline
                    "trainID": "2150-5",
                    "provider": "Brightline",
                    "providerShort": "BL",
                }
            ],
        }

        client = AmtrakClient()
        mock_http_session = AsyncMock()
        mock_resp = AsyncMock()
        mock_resp.json = Mock(return_value=via_payload)
        mock_resp.raise_for_status = Mock(return_value=None)
        mock_http_session.get.return_value = mock_resp
        client._session = mock_http_session
        journey_collector.client = client

        await journey_collector.collect_journey_details(db_session, journey)
        await db_session.refresh(journey)

        assert journey.api_error_count == 2
        assert journey.is_expired is False
        assert journey.is_completed is False

    @pytest.mark.asyncio
    async def test_defense_in_depth_on_empty_or_non_amtrak_client_dict(
        self, db_session: AsyncSession, journey_collector
    ):
        """Collector itself refuses to strike if get_all_trains returns {} or only non-Amtrak rows."""
        journey = await self._create_mid_run_journey(db_session, train_id="A2150")

        via_train = create_amtrak_train_data(
            train_id="v45-5", train_num="v45"
        ).model_copy(update={"provider": "Via", "providerShort": "VIA"})
        brightline_train = create_amtrak_train_data(
            train_id="2150-5", train_num="2150"
        ).model_copy(update={"provider": "Brightline", "providerShort": "BL"})

        for snapshot in [{}, {"v45": [via_train], "2150": [brightline_train]}]:
            mock_client = AsyncMock()
            mock_client.__aenter__.return_value = mock_client
            mock_client.__aexit__.return_value = None
            mock_client.get_all_trains.return_value = snapshot
            journey_collector.client = mock_client

            await journey_collector.collect_journey_details(db_session, journey)
            await db_session.refresh(journey)

            assert journey.api_error_count == 2
            assert journey.is_expired is False
            assert journey.is_completed is False

    @pytest.mark.asyncio
    async def test_non_amtrak_train_never_matches_same_train_num_in_mixed_snapshot(
        self, db_session: AsyncSession, journey_collector
    ):
        """In a healthy Amtrak snapshot, a Brightline train sharing trainNum must not overwrite the Amtrak journey."""
        journey = await self._create_mid_run_journey(
            db_session, train_id="A701", api_error_count=0
        )

        other_amtrak = create_amtrak_train_data(train_id="999-1", train_num="999")
        brightline_collision = create_amtrak_train_data(
            train_id="701-1",
            train_num="701",
            route="Brightline",
            train_state="Terminated",
        ).model_copy(
            update={
                "provider": "Brightline",
                "providerShort": "BL",
                "destName": "MiamiCentral",
            }
        )

        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client.get_all_trains.return_value = {
            "999": [other_amtrak],
            "701": [brightline_collision],
        }
        journey_collector.client = mock_client

        await journey_collector.collect_journey_details(db_session, journey)
        await db_session.refresh(journey)

        # Brightline 701 must be ignored: destination stays Washington, not MiamiCentral,
        # and A701 takes the normal missing-from-healthy-feed strike (0 -> 1).
        assert journey.destination == "Washington"
        assert journey.is_completed is False
        assert journey.api_error_count == 1


class TestConvertReobservationReset:
    """_convert_to_journey's existing-row branch must mirror
    collect_journey_details' reobservation semantics (issue #1500).

    The batch path (schedule_amtrak_journey_collections -> collect_journey ->
    _convert_to_journey) is the only automatic route back to a wrongly
    expired OBSERVED row — JIT's needs_refresh() blocks expired rows. Before
    the fix, _convert_to_journey cleared neither is_expired nor
    api_error_count, so requeuing an expired train achieved nothing, and a
    SCHEDULED row promoted via this path could enter its run pre-loaded with
    strikes (pre-departure JIT misses), one transient mid-run miss from
    expiry.
    """

    @pytest.mark.asyncio
    async def test_convert_clears_expiry_and_strikes_on_reobservation(
        self, db_session: AsyncSession, journey_collector
    ):
        """An expired OBSERVED row processed by _convert_to_journey while its
        train is live in the feed must be un-expired with strikes reset."""
        origin_sched = now_et().replace(microsecond=0) - timedelta(hours=1)

        journey = TrainJourney(
            train_id="A2150",
            journey_date=origin_sched.date(),
            line_code="NEC",
            line_name="Northeast Regional",
            destination="Washington",
            origin_station_code="NY",
            terminal_station_code="WS",
            data_source="AMTRAK",
            scheduled_departure=origin_sched,
            has_complete_journey=True,
            is_completed=False,
            is_expired=True,  # stranded by an earlier transient feed gap
            api_error_count=5,
            update_count=2,
            observation_type="OBSERVED",
        )
        db_session.add(journey)
        await db_session.flush()

        train_data = create_amtrak_train_data(
            train_id="2150-13",
            train_num="2150",
            route="Northeast Regional",
            train_state="Active",
            stations=[
                create_amtrak_station_data(
                    code="NYP",
                    name="New York Penn Station",
                    sch_dep=origin_sched.isoformat(),
                    actual_dep=(origin_sched + timedelta(minutes=3)).isoformat(),
                    status="Departed",
                ),
                create_amtrak_station_data(
                    code="WAS",
                    name="Washington Union",
                    sch_arr=(origin_sched + timedelta(hours=3)).isoformat(),
                    status="Enroute",
                ),
            ],
        )

        result = await journey_collector._convert_to_journey(db_session, train_data)
        await db_session.flush()

        assert result is not None
        assert result.id == journey.id, "Must update the existing row, not fork"
        assert result.is_expired is False, (
            "Reobservation via the batch/_convert path must clear is_expired "
            "(issue #1500)"
        )
        assert result.api_error_count == 0, (
            "Reobservation must reset the strike counter so the row does not "
            "enter its run one transient miss away from expiry"
        )

    @pytest.mark.asyncio
    async def test_scheduled_promotion_resets_preloaded_strikes(
        self, db_session: AsyncSession, journey_collector
    ):
        """A SCHEDULED row that accumulated pre-departure strikes (each JIT
        miss before the train appears in the feed increments the counter)
        must be promoted with a clean slate."""
        origin_sched = now_et().replace(microsecond=0) - timedelta(minutes=30)

        journey = TrainJourney(
            train_id="A2150",
            journey_date=origin_sched.date(),
            line_code="NEC",
            line_name="Northeast Regional",
            destination="Washington",
            origin_station_code="NY",
            terminal_station_code="WS",
            data_source="AMTRAK",
            scheduled_departure=origin_sched,
            has_complete_journey=False,
            is_completed=False,
            is_expired=False,
            api_error_count=3,  # pre-departure JIT misses
            update_count=1,
            observation_type="SCHEDULED",
        )
        db_session.add(journey)
        await db_session.flush()

        train_data = create_amtrak_train_data(
            train_id="2150-13",
            train_num="2150",
            route="Northeast Regional",
            train_state="Active",
            stations=[
                create_amtrak_station_data(
                    code="NYP",
                    name="New York Penn Station",
                    sch_dep=origin_sched.isoformat(),
                    status="Enroute",
                ),
                create_amtrak_station_data(
                    code="WAS",
                    name="Washington Union",
                    sch_arr=(origin_sched + timedelta(hours=3)).isoformat(),
                    status="Enroute",
                ),
            ],
        )

        result = await journey_collector._convert_to_journey(db_session, train_data)
        await db_session.flush()

        assert result is not None
        assert result.id == journey.id
        assert result.observation_type == "OBSERVED"
        assert result.api_error_count == 0, (
            "Promotion must reset pre-departure strikes; otherwise the row "
            "starts its run at the 3-strike threshold and expires on the "
            "first transient mid-run feed miss"
        )


class TestConvertMidRunHardening:
    """_convert_to_journey must be safe for mid-run rows (issue #1500).

    The expired-row requeue routes OBSERVED mid-run rows through
    _convert_to_journey, whose stop sync historically assumed it only ran
    pre-run (new/SCHEDULED rows): it renumbered the trimmed feed from 0 and
    overwrote journey.actual_departure from the first surviving feed stop —
    which mid-run is a mid-route station, not the origin. That would have
    permanently recorded a false origin departure (write-once elsewhere
    means nothing ever repairs it) and collided sequences with preserved
    passed stops.
    """

    @staticmethod
    def _mid_run_base():
        """Origin departure ~2h ago, kept on the same service day as the
        first surviving feed stop (PHL, base+65min).

        _convert_to_journey derives journey_date from that first feed stop.
        Between ~00:55 and 02:00 ET a plain now-2h base falls on the prior
        day while PHL falls after midnight, so the derived date is D+1 and
        the prior-day fallback (which needs a shared stop at the same
        scheduled time) cannot match these rows — a new journey is created
        and the tests fail on the clock, not on the code. Pull base back to
        22:50 on the prior day in that window so PHL departs at 23:55.
        """
        base = now_et().replace(microsecond=0) - timedelta(hours=2)
        phl_departure = base + timedelta(hours=1, minutes=5)
        if phl_departure.date() != base.date():
            base = phl_departure.replace(hour=0, minute=0, second=0) - timedelta(
                hours=1, minutes=10
            )
        return base

    def _mid_run_feed(self, base):
        """Trimmed mid-run feed: origin NYP already dropped; PHL just
        departed (carries an actual departure), WAS ahead."""
        return create_amtrak_train_data(
            train_id="2150-13",
            train_num="2150",
            route="Northeast Regional",
            train_state="Active",
            stations=[
                create_amtrak_station_data(
                    code="PHL",
                    name="Philadelphia",
                    sch_arr=(base + timedelta(hours=1)).isoformat(),
                    sch_dep=(base + timedelta(hours=1, minutes=5)).isoformat(),
                    actual_dep=(base + timedelta(hours=1, minutes=7)).isoformat(),
                    status="Departed",
                ),
                create_amtrak_station_data(
                    code="WAS",
                    name="Washington Union",
                    sch_arr=(base + timedelta(hours=3)).isoformat(),
                    status="Enroute",
                ),
            ],
        )

    @pytest.mark.asyncio
    async def test_mid_run_convert_does_not_fake_origin_departure(
        self, db_session: AsyncSession, journey_collector
    ):
        """With the origin trimmed from the feed and journey.actual_departure
        unset, _convert must NOT record a mid-route stop's departure as the
        journey's origin departure."""
        base = self._mid_run_base()

        journey = TrainJourney(
            train_id="A2150",
            journey_date=base.date(),
            line_code="NEC",
            line_name="Northeast Regional",
            destination="Washington",
            origin_station_code="NY",
            terminal_station_code="WS",
            data_source="AMTRAK",
            scheduled_departure=base,
            actual_departure=None,
            has_complete_journey=True,
            is_completed=False,
            is_expired=True,
            api_error_count=3,
            observation_type="OBSERVED",
        )
        db_session.add(journey)
        await db_session.flush()

        result = await journey_collector._convert_to_journey(
            db_session, self._mid_run_feed(base)
        )
        await db_session.flush()

        assert result is not None and result.id == journey.id
        assert result.actual_departure is None, (
            "A mid-route feed stop's departure must not be recorded as the "
            "journey's origin actual_departure (issue #1500 hardening)"
        )
        assert result.is_expired is False, "Reobservation still clears expiry"

    @pytest.mark.asyncio
    async def test_mid_run_convert_preserves_recorded_origin_departure(
        self, db_session: AsyncSession, journey_collector
    ):
        """An already-recorded origin departure survives a mid-run _convert
        (write-once), and sequences stay unique with stops_count matching
        the DB."""
        base = self._mid_run_base()
        recorded_origin_dep = base + timedelta(minutes=4)

        journey = TrainJourney(
            train_id="A2150",
            journey_date=base.date(),
            line_code="NEC",
            line_name="Northeast Regional",
            destination="Washington",
            origin_station_code="NY",
            terminal_station_code="WS",
            data_source="AMTRAK",
            scheduled_departure=base,
            actual_departure=recorded_origin_dep,
            has_complete_journey=True,
            is_completed=False,
            is_expired=True,
            api_error_count=3,
            observation_type="OBSERVED",
        )
        db_session.add(journey)
        await db_session.flush()

        # A passed origin stop with recorded actuals, as preserved by the
        # issue #1502 deletion guard when both fixes are deployed together.
        db_session.add(
            JourneyStop(
                journey=journey,
                station_code="NY",
                station_name="New York Penn Station",
                stop_sequence=0,
                scheduled_departure=base,
                actual_departure=recorded_origin_dep,
                has_departed_station=True,
            )
        )
        await db_session.flush()

        result = await journey_collector._convert_to_journey(
            db_session, self._mid_run_feed(base)
        )
        await db_session.flush()

        assert result is not None and result.id == journey.id
        assert result.actual_departure == recorded_origin_dep, (
            "journey.actual_departure is write-once — a mid-run refresh must "
            "not replace the recorded origin departure"
        )

        from sqlalchemy import select as sa_select

        stops = (
            (
                await db_session.execute(
                    sa_select(JourneyStop)
                    .where(JourneyStop.journey_id == journey.id)
                    .order_by(JourneyStop.stop_sequence)
                )
            )
            .scalars()
            .all()
        )
        sequences = [s.stop_sequence for s in stops]
        assert len(sequences) == len(set(sequences)), (
            f"Stop sequences must be unique after a mid-run convert; got "
            f"{[(s.station_code, s.stop_sequence) for s in stops]}"
        )
        assert result.stops_count == len(
            stops
        ), "stops_count must match the DB after a mid-run convert"


class TestConvertCrossDayMatching:
    """_convert_to_journey must reuse an existing prior-day row when feed
    trimming pushes the derived journey_date past midnight (issue #1500
    follow-up).

    _convert_to_journey derives journey_date from the feed's first tracked
    stop's schDep. The Amtraker feed trims passed stops, so for an overnight
    train whose pre-midnight tracked stops are all trimmed, the derived date
    is D+1 — the exact-date lookup missed the existing day-D row, the #1500
    expired-row requeue silently no-oped, and a duplicate D+1 row shadowed
    the real one. The fallback matches the immediately prior service day
    (same train, not completed) before creating a new row.
    """

    def _overnight_trimmed_feed(self, post_midnight):
        """Feed for an overnight run with every pre-midnight stop trimmed:
        the first surviving tracked stop departs after midnight."""
        return create_amtrak_train_data(
            train_id="2150-13",
            train_num="2150",
            route="Northeast Regional",
            train_state="Active",
            stations=[
                create_amtrak_station_data(
                    code="PHL",
                    name="Philadelphia",
                    sch_arr=(post_midnight - timedelta(minutes=5)).isoformat(),
                    sch_dep=post_midnight.isoformat(),
                    status="Enroute",
                ),
                create_amtrak_station_data(
                    code="WAS",
                    name="Washington Union",
                    sch_arr=(post_midnight + timedelta(hours=2)).isoformat(),
                    status="Enroute",
                ),
            ],
        )

    def _day_d_journey(
        self, day_d, origin_sched, is_completed=False, phl_sched_dep=None
    ):
        """Day-D row; ``phl_sched_dep`` adds the PHL stop it already holds
        from earlier in the run (the stop the trimmed feed now starts at)."""
        journey = TrainJourney(
            train_id="A2150",
            journey_date=day_d,
            line_code="NEC",
            line_name="Northeast Regional",
            destination="Washington",
            origin_station_code="NY",
            terminal_station_code="WS",
            data_source="AMTRAK",
            scheduled_departure=origin_sched,
            has_complete_journey=True,
            is_completed=is_completed,
            is_expired=True,  # stranded by a transient feed gap mid-run
            api_error_count=3,
            update_count=1,
            observation_type="OBSERVED",
        )
        if phl_sched_dep is not None:
            journey.stops = [
                JourneyStop(
                    station_code="PH",
                    station_name="Philadelphia",
                    stop_sequence=3,
                    scheduled_departure=phl_sched_dep,
                    has_departed_station=False,
                )
            ]
        return journey

    @pytest.mark.asyncio
    async def test_overnight_trimmed_feed_reuses_prior_day_row(
        self, db_session: AsyncSession, journey_collector
    ):
        """The derived D+1 date must fall back to the existing day-D row:
        the expired row is reused and rescued, not shadowed by a duplicate."""
        # First surviving feed stop departs shortly after midnight "today";
        # the run's origin departed yesterday (day D) before midnight.
        post_midnight = now_et().replace(hour=0, minute=30, second=0, microsecond=0)
        day_d = post_midnight.date() - timedelta(days=1)
        origin_sched = post_midnight - timedelta(hours=2)  # 22:30 on day D

        journey = self._day_d_journey(day_d, origin_sched, phl_sched_dep=post_midnight)
        db_session.add(journey)
        await db_session.flush()

        result = await journey_collector._convert_to_journey(
            db_session, self._overnight_trimmed_feed(post_midnight)
        )
        await db_session.flush()

        assert result is not None
        assert result.id == journey.id, (
            "The overnight run's derived D+1 journey_date must fall back to "
            "the existing day-D row instead of creating a duplicate"
        )
        assert result.journey_date == day_d, "The row keeps its origin date"
        assert (
            result.is_expired is False
        ), "The requeue rescue must reach the day-D row and clear its expiry"
        assert result.api_error_count == 0

        from sqlalchemy import select as sa_select

        rows = (
            (
                await db_session.execute(
                    sa_select(TrainJourney).where(
                        TrainJourney.train_id == "A2150",
                        TrainJourney.data_source == "AMTRAK",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1, (
            f"Exactly one journey row must exist for the train; got "
            f"{[(r.journey_date, r.is_expired) for r in rows]}"
        )

    @pytest.mark.asyncio
    async def test_completed_prior_day_run_is_not_captured(
        self, db_session: AsyncSession, journey_collector
    ):
        """A COMPLETED prior-day run of the same daily train number is
        finalized history — the fallback must skip it and create a fresh
        row for the new service day."""
        post_midnight = now_et().replace(hour=0, minute=30, second=0, microsecond=0)
        day_d = post_midnight.date() - timedelta(days=1)
        origin_sched = post_midnight - timedelta(hours=2)

        finished = self._day_d_journey(day_d, origin_sched, is_completed=True)
        db_session.add(finished)
        await db_session.flush()

        result = await journey_collector._convert_to_journey(
            db_session, self._overnight_trimmed_feed(post_midnight)
        )
        await db_session.flush()

        assert result is not None
        assert result.id != finished.id, (
            "A completed prior-day run must not be captured by the cross-day "
            "fallback — this is a new service day's journey"
        )
        assert result.journey_date == post_midnight.date()
        assert finished.is_completed is True, "Finalized history untouched"

    @pytest.mark.asyncio
    async def test_previous_days_uncompleted_run_is_not_captured(
        self, db_session: AsyncSession, journey_collector
    ):
        """Issue #1919: yesterday's run of the same daily train that dropped
        out of the feed is expired, never completed. Today's run passes PHL at
        the same clock time, 24h later — it is a different physical run and
        must get its own row, or today's run is filed under yesterday's date
        and the pattern scheduler never sees a run on today's weekday."""
        today_phl = now_et().replace(hour=9, minute=0, second=0, microsecond=0)
        day_d = today_phl.date() - timedelta(days=1)
        yesterday_phl = today_phl - timedelta(days=1)

        yesterday = self._day_d_journey(
            day_d,
            yesterday_phl - timedelta(hours=1, minutes=30),
            phl_sched_dep=yesterday_phl,
        )
        db_session.add(yesterday)
        await db_session.flush()

        result = await journey_collector._convert_to_journey(
            db_session, self._overnight_trimmed_feed(today_phl)
        )
        await db_session.flush()

        assert result is not None
        assert result.id != yesterday.id, (
            f"Today's run (PHL {today_phl}) was merged into yesterday's "
            f"expired row (PHL {yesterday_phl}, journey_date {day_d})"
        )
        assert result.journey_date == today_phl.date(), (
            f"Expected today's journey_date {today_phl.date()}, "
            f"got {result.journey_date}"
        )
        assert (
            yesterday.is_expired is True
        ), "Yesterday's row must be left alone, not rescued by today's run"

    @pytest.mark.asyncio
    async def test_scheduled_row_matched_on_later_shared_stop(
        self, db_session: AsyncSession, journey_collector
    ):
        """A pattern-generated SCHEDULED row keeps only the stations common
        to every sampled run, so it can lack the feed's first surviving stop
        (PHL). It still holds WAS at the same scheduled arrival — the same
        physical run — so the fallback must promote it, not create a D+1
        duplicate beside it."""
        post_midnight = now_et().replace(hour=0, minute=30, second=0, microsecond=0)
        day_d = post_midnight.date() - timedelta(days=1)
        was_sched_arr = post_midnight + timedelta(hours=2)

        scheduled = self._day_d_journey(day_d, post_midnight - timedelta(hours=2))
        scheduled.observation_type = "SCHEDULED"
        scheduled.is_expired = False
        scheduled.stops = [
            JourneyStop(
                station_code="WS",
                station_name="Washington Union",
                stop_sequence=5,
                scheduled_arrival=was_sched_arr,
                has_departed_station=False,
            )
        ]
        db_session.add(scheduled)
        await db_session.flush()

        result = await journey_collector._convert_to_journey(
            db_session, self._overnight_trimmed_feed(post_midnight)
        )
        await db_session.flush()

        assert result is not None
        assert result.id == scheduled.id, (
            f"Expected the day-D SCHEDULED row (holds WS arriving "
            f"{was_sched_arr}) to be promoted; got a new row dated "
            f"{result.journey_date}"
        )
        assert result.journey_date == day_d
        assert result.observation_type == "OBSERVED"


class TestCollectJourneyDetailsNewStopFields:
    """Issue #2094: collect_journey_details must persist updated_arrival,
    updated_departure, and track_assigned_at on newly inserted stops on the
    first JIT refresh (e.g., when promoting/expanding a SCHEDULED journey)."""

    @pytest.mark.asyncio
    async def test_newly_inserted_stops_persist_estimates_and_track_assigned_at(
        self, db_session: AsyncSession, journey_collector
    ):
        from sqlalchemy import select as sa_select

        base = now_et().replace(second=0, microsecond=0) + timedelta(minutes=30)
        phl_sched_arr = base + timedelta(hours=1, minutes=15)
        phl_sched_dep = base + timedelta(hours=1, minutes=18)
        was_sched_arr = base + timedelta(hours=3)

        # Existing SCHEDULED journey missing downstream stops PH and WS
        journey = TrainJourney(
            train_id="A2150",
            journey_date=base.date(),
            line_code="AM",
            line_name="Amtrak",
            destination="Washington",
            origin_station_code="NY",
            terminal_station_code="NY",
            data_source="AMTRAK",
            scheduled_departure=base,
            has_complete_journey=False,
            is_completed=False,
            is_expired=False,
            api_error_count=0,
            update_count=0,
            observation_type="SCHEDULED",
        )
        journey.stops = [
            JourneyStop(
                station_code="NY",
                station_name="New York Penn Station",
                stop_sequence=0,
                scheduled_departure=base,
                has_departed_station=False,
            )
        ]
        db_session.add(journey)
        await db_session.flush()

        train_data = create_amtrak_train_data(
            train_num="2150",
            route="Acela",
            stations=[
                create_amtrak_station_data(
                    code="NYP",
                    name="New York Penn Station",
                    sch_dep=base.isoformat(),
                    dep_cmnt="45 Min Late",
                    status="Enroute",
                    platform="9",
                ),
                create_amtrak_station_data(
                    code="PHL",
                    name="Philadelphia 30th Street",
                    sch_arr=phl_sched_arr.isoformat(),
                    sch_dep=phl_sched_dep.isoformat(),
                    arr_cmnt="45 Min Late",
                    dep_cmnt="45 Min Late",
                    status="Enroute",
                    platform="7",
                ),
                create_amtrak_station_data(
                    code="WAS",
                    name="Washington Union",
                    sch_arr=was_sched_arr.isoformat(),
                    arr_cmnt="30 Min Late",
                    status="Enroute",
                    platform="",
                ),
            ],
        )

        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client.get_all_trains.return_value = {"2150": [train_data]}
        journey_collector.client = mock_client

        await journey_collector.collect_journey_details(db_session, journey)
        await db_session.flush()

        stops = (
            (
                await db_session.execute(
                    sa_select(JourneyStop).where(JourneyStop.journey_id == journey.id)
                )
            )
            .scalars()
            .all()
        )
        by_code = {stop.station_code: stop for stop in stops}

        # Newly inserted stop with delay estimates and track
        phl_stop = by_code["PH"]
        assert phl_stop.updated_arrival == phl_sched_arr + timedelta(minutes=45)
        assert phl_stop.updated_departure == phl_sched_dep + timedelta(minutes=45)
        assert phl_stop.track == "7"
        assert phl_stop.track_assigned_at is not None

        # Newly inserted stop with delay estimate and no track
        was_stop = by_code["WS"]
        assert was_stop.updated_arrival == was_sched_arr + timedelta(minutes=30)
        assert was_stop.updated_departure is None
        assert was_stop.track is None
        assert was_stop.track_assigned_at is None
