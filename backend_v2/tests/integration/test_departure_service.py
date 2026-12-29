"""
Integration tests for departure service with Amtrak data.

Tests how the departure service integrates Amtrak and NJT data
for multi-source departures.
"""

from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.services.departure import DepartureService
from trackrat.utils.time import now_et

from tests.factories.amtrak import create_amtrak_journey, create_amtrak_journey_stop


@pytest.mark.asyncio
class TestDepartureServiceIntegration:
    """Test suite for departure service integration with Amtrak data."""

    async def test_mixed_departures_amtrak_and_njt(self, db_session: AsyncSession):
        """Test departure service returns both Amtrak and NJT trains."""
        service = DepartureService()

        # Create Amtrak journey
        amtrak_journey = create_amtrak_journey(
            train_id="A2150",
            origin="NY",
            scheduled_departure=now_et() + timedelta(hours=1),
            line_code="AM",
            line_name="Amtrak",
            data_source="AMTRAK",
        )

        # Add stops to Amtrak journey
        ny_stop_amtrak = create_amtrak_journey_stop(
            station_code="NY",
            station_name="New York Penn Station",
            scheduled_departure=now_et() + timedelta(hours=1),
            stop_sequence=0,
            track="15",
        )
        tr_stop_amtrak = create_amtrak_journey_stop(
            station_code="TR",
            station_name="Trenton",
            scheduled_arrival=now_et() + timedelta(hours=1, minutes=45),
            stop_sequence=1,
        )
        amtrak_journey.stops = [ny_stop_amtrak, tr_stop_amtrak]

        # Create NJT journey
        njt_journey = TrainJourney(
            train_id="3840",
            journey_date=now_et().date(),
            data_source="NJT",
            line_code="NE",
            line_name="Northeast Corridor",
            line_color="#F7505E",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            scheduled_departure=now_et() + timedelta(hours=1, minutes=30),
            first_seen_at=now_et(),
            last_updated_at=now_et(),
            has_complete_journey=True,
            update_count=1,
        )

        # Add stops to NJT journey
        ny_stop_njt = JourneyStop(
            station_code="NY",
            station_name="New York Penn Station",
            scheduled_departure=now_et() + timedelta(hours=1, minutes=30),
            updated_departure=now_et() + timedelta(hours=1, minutes=30),
            stop_sequence=0,
            track="7",
            has_departed_station=False,
            raw_njt_departed_flag="NO",
        )
        tr_stop_njt = JourneyStop(
            station_code="TR",
            station_name="Trenton",
            scheduled_arrival=now_et() + timedelta(hours=2, minutes=15),
            updated_arrival=now_et() + timedelta(hours=2, minutes=15),
            stop_sequence=1,
            has_departed_station=False,
            raw_njt_departed_flag="NO",
        )
        njt_journey.stops = [ny_stop_njt, tr_stop_njt]

        # Add both journeys to database
        db_session.add(amtrak_journey)
        db_session.add(njt_journey)
        await db_session.commit()

        # Mock NJTransitClient to not make external API calls
        with patch("trackrat.services.departure.NJTransitClient") as mock_njt_client:
            mock_client = AsyncMock()
            mock_client.close = AsyncMock()
            # Mock the station refresh method that's called for NJT trains
            mock_client.get_train_schedule_with_stops = AsyncMock(
                return_value={"ITEMS": []}
            )
            mock_njt_client.return_value = mock_client

            # Get departures from NY to TR
            response = await service.get_departures(
                db=db_session,
                from_station="NY",
                to_station="TR",
                time_from=now_et(),
                time_to=now_et() + timedelta(hours=3),
            )

        # Verify response contains both trains
        assert len(response.departures) == 2

        # Sort by departure time to ensure consistent ordering
        departures = sorted(
            response.departures, key=lambda d: d.departure.scheduled_time
        )

        # First should be Amtrak (earlier departure)
        amtrak_dep = departures[0]
        assert amtrak_dep.train_id == "A2150"
        assert amtrak_dep.line.code == "AM"
        assert amtrak_dep.line.name == "Amtrak"
        assert amtrak_dep.departure.track == "15"
        assert amtrak_dep.data_source == "AMTRAK"

        # Second should be NJT
        njt_dep = departures[1]
        assert njt_dep.train_id == "3840"
        assert njt_dep.line.code == "NE"
        assert njt_dep.line.name == "Northeast Corridor"
        assert njt_dep.departure.track == "7"
        assert njt_dep.data_source == "NJT"

        # Verify metadata
        assert response.metadata["from_station"]["code"] == "NY"
        assert response.metadata["to_station"]["code"] == "TR"
        assert response.metadata["count"] == 2

    async def test_amtrak_only_departures(self, db_session: AsyncSession):
        """Test departure service with only Amtrak trains."""
        service = DepartureService()

        # Create multiple Amtrak journeys
        for i, train_num in enumerate(["2150", "2160"]):
            journey = create_amtrak_journey(
                train_id=f"A{train_num}",
                origin="NY",
                scheduled_departure=now_et() + timedelta(hours=1, minutes=i * 30),
                line_code="AM",
                data_source="AMTRAK",
            )

            ny_stop = create_amtrak_journey_stop(
                station_code="NY",
                scheduled_departure=now_et() + timedelta(hours=1, minutes=i * 30),
                stop_sequence=0,
            )
            journey.stops = [ny_stop]

            db_session.add(journey)

        await db_session.commit()

        # Mock to avoid NJT API calls
        with patch("trackrat.services.departure.NJTransitClient") as mock_njt_client:
            mock_client = AsyncMock()
            mock_client.close = AsyncMock()
            # Mock the station refresh method that's called for NJT trains
            mock_client.get_train_schedule_with_stops = AsyncMock(
                return_value={"ITEMS": []}
            )
            mock_njt_client.return_value = mock_client

            response = await service.get_departures(
                db=db_session,
                from_station="NY",
                time_from=now_et(),
                time_to=now_et() + timedelta(hours=3),
            )

        assert len(response.departures) == 2
        assert all(d.data_source == "AMTRAK" for d in response.departures)
        assert all(d.line.code == "AM" for d in response.departures)

    async def test_jit_updates_only_njt_trains(self, db_session: AsyncSession):
        """Test that JIT updates only affect NJT trains, not Amtrak."""
        service = DepartureService()

        # Create one Amtrak and one NJT journey
        amtrak_journey = create_amtrak_journey(
            train_id="A2150",
            data_source="AMTRAK",
            scheduled_departure=now_et() + timedelta(hours=1),
        )
        amtrak_stop = create_amtrak_journey_stop(
            station_code="NY",
            scheduled_departure=now_et() + timedelta(hours=1),
            stop_sequence=0,
        )
        amtrak_journey.stops = [amtrak_stop]

        njt_journey = TrainJourney(
            train_id="3840",
            journey_date=now_et().date(),
            data_source="NJT",
            line_code="NE",
            line_name="Northeast Corridor",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            scheduled_departure=now_et() + timedelta(hours=1, minutes=15),
            first_seen_at=now_et(),
            last_updated_at=now_et(),
            has_complete_journey=True,
            update_count=1,
        )
        njt_stop = JourneyStop(
            station_code="NY",
            station_name="New York Penn Station",
            scheduled_departure=now_et() + timedelta(hours=1, minutes=15),
            stop_sequence=0,
        )
        njt_journey.stops = [njt_stop]

        db_session.add(amtrak_journey)
        db_session.add(njt_journey)
        await db_session.commit()

        # Mock to avoid NJT API calls
        with patch("trackrat.services.departure.NJTransitClient") as mock_njt_client:
            mock_client = AsyncMock()
            mock_client.close = AsyncMock()
            # Mock the station refresh method that's called for NJT trains
            mock_client.get_train_schedule_with_stops = AsyncMock(
                return_value={"ITEMS": []}
            )
            mock_njt_client.return_value = mock_client

            await service.get_departures(
                db=db_session,
                from_station="NY",
                time_from=now_et(),
                time_to=now_et() + timedelta(hours=3),
            )

    async def test_departure_filtering_by_station(self, db_session: AsyncSession):
        """Test filtering departures by origin and destination stations."""
        service = DepartureService()

        # Create Amtrak journey: NY -> NP -> TR
        journey = create_amtrak_journey(
            train_id="A2150",
            data_source="AMTRAK",
            scheduled_departure=now_et() + timedelta(hours=1),
        )

        ny_stop = create_amtrak_journey_stop(
            station_code="NY",
            scheduled_departure=now_et() + timedelta(hours=1),
            stop_sequence=0,
        )
        np_stop = create_amtrak_journey_stop(
            station_code="NP",
            scheduled_arrival=now_et() + timedelta(hours=1, minutes=15),
            scheduled_departure=now_et() + timedelta(hours=1, minutes=17),
            stop_sequence=1,
        )
        tr_stop = create_amtrak_journey_stop(
            station_code="TR",
            scheduled_arrival=now_et() + timedelta(hours=1, minutes=45),
            stop_sequence=2,
        )
        journey.stops = [ny_stop, np_stop, tr_stop]

        db_session.add(journey)
        await db_session.commit()

        # Mock to avoid external calls
        with patch("trackrat.services.departure.NJTransitClient") as mock_njt_client:
            mock_client = AsyncMock()
            mock_client.close = AsyncMock()
            # Mock the station refresh method that's called for NJT trains
            mock_client.get_train_schedule_with_stops = AsyncMock(
                return_value={"ITEMS": []}
            )
            mock_njt_client.return_value = mock_client

            # Test NY to TR
            response_ny_tr = await service.get_departures(
                db=db_session,
                from_station="NY",
                to_station="TR",
                time_from=now_et(),
                time_to=now_et() + timedelta(hours=3),
            )

            assert len(response_ny_tr.departures) == 1
            departure = response_ny_tr.departures[0]
            assert departure.departure.code == "NY"
            assert departure.arrival.code == "TR"
            # Journey info no longer included in departure response (pure data approach)

            # Test NP to TR (should also find the same train)
            response_np_tr = await service.get_departures(
                db=db_session,
                from_station="NP",
                to_station="TR",
                time_from=now_et(),
                time_to=now_et() + timedelta(hours=3),
            )

            assert len(response_np_tr.departures) == 1
            departure = response_np_tr.departures[0]
            assert departure.departure.code == "NP"
            assert departure.arrival.code == "TR"
            # Train position provides objective data instead of journey calculations
            assert departure.train_position is not None

    async def test_cancelled_amtrak_trains_included(self, db_session: AsyncSession):
        """Test that cancelled Amtrak trains are included in departures."""
        service = DepartureService()

        # Create cancelled Amtrak journey
        cancelled_journey = create_amtrak_journey(
            train_id="A2150",
            data_source="AMTRAK",
            is_cancelled=True,
            scheduled_departure=now_et() + timedelta(hours=1),
        )
        cancelled_stop = create_amtrak_journey_stop(
            station_code="NY",
            scheduled_departure=now_et() + timedelta(hours=1),
            stop_sequence=0,
        )
        cancelled_journey.stops = [cancelled_stop]

        # Create active Amtrak journey
        active_journey = create_amtrak_journey(
            train_id="A2160",
            data_source="AMTRAK",
            is_cancelled=False,
            scheduled_departure=now_et() + timedelta(hours=1, minutes=30),
        )
        active_stop = create_amtrak_journey_stop(
            station_code="NY",
            scheduled_departure=now_et() + timedelta(hours=1, minutes=30),
            stop_sequence=0,
        )
        active_journey.stops = [active_stop]

        db_session.add(cancelled_journey)
        db_session.add(active_journey)
        await db_session.commit()

        with patch("trackrat.services.departure.NJTransitClient") as mock_njt_client:
            mock_client = AsyncMock()
            mock_client.close = AsyncMock()
            # Mock the station refresh method that's called for NJT trains
            mock_client.get_train_schedule_with_stops = AsyncMock(
                return_value={"ITEMS": []}
            )
            mock_njt_client.return_value = mock_client

            response = await service.get_departures(
                db=db_session,
                from_station="NY",
                time_from=now_et(),
                time_to=now_et() + timedelta(hours=3),
            )

        # Should return both trains (cancelled and active)
        assert len(response.departures) == 2

        # Find the cancelled and active trains
        cancelled_train = None
        active_train = None
        for departure in response.departures:
            if departure.train_id == "A2150":
                cancelled_train = departure
            elif departure.train_id == "A2160":
                active_train = departure

        # Verify both trains are present
        assert cancelled_train is not None
        assert active_train is not None

        # Verify cancellation status is properly set
        assert cancelled_train.is_cancelled is True
        assert active_train.is_cancelled is False

    async def test_cancelled_trains_visible_with_hide_departed(
        self, db_session: AsyncSession
    ):
        """Test that recently-cancelled trains are shown with hide_departed=True
        when their scheduled departure is within the 5-minute past_cutoff window.

        Cancelled trains whose departure is still upcoming (or within the
        5-minute grace window) should be visible so users see the cancellation
        notice. Cancelled trains with older departures are excluded to avoid
        duplication with recent-departures (see issue #1107).
        """
        service = DepartureService()

        # Create a cancelled NJT journey whose scheduled departure just passed
        # (within the 5-minute grace window, so it should still be visible)
        cancelled_journey = create_amtrak_journey(
            train_id="3873",
            data_source="NJT",
            is_cancelled=True,
            line_code="NE",
            line_name="Northeast Corridor",
            scheduled_departure=now_et() - timedelta(minutes=3),
        )
        # Stop has has_departed_station=True from Tier 3 time inference
        # even though the train never actually ran
        cancelled_stop = create_amtrak_journey_stop(
            station_code="NY",
            station_name="New York Penn Station",
            scheduled_departure=now_et() - timedelta(minutes=3),
            stop_sequence=0,
            has_departed_station=True,  # Set by Tier 3 inference
        )
        cancelled_journey.stops = [cancelled_stop]

        # Create an active train that has NOT departed
        active_journey = create_amtrak_journey(
            train_id="3875",
            data_source="NJT",
            is_cancelled=False,
            line_code="NE",
            line_name="Northeast Corridor",
            scheduled_departure=now_et() + timedelta(hours=1),
        )
        active_stop = create_amtrak_journey_stop(
            station_code="NY",
            station_name="New York Penn Station",
            scheduled_departure=now_et() + timedelta(hours=1),
            stop_sequence=0,
            has_departed_station=False,
        )
        active_journey.stops = [active_stop]

        # Create a non-cancelled train that HAS departed (should be hidden)
        departed_journey = create_amtrak_journey(
            train_id="3871",
            data_source="NJT",
            is_cancelled=False,
            line_code="NE",
            line_name="Northeast Corridor",
            scheduled_departure=now_et() - timedelta(minutes=30),
        )
        departed_stop = create_amtrak_journey_stop(
            station_code="NY",
            station_name="New York Penn Station",
            scheduled_departure=now_et() - timedelta(minutes=30),
            stop_sequence=0,
            has_departed_station=True,
        )
        departed_journey.stops = [departed_stop]

        db_session.add(cancelled_journey)
        db_session.add(active_journey)
        db_session.add(departed_journey)
        await db_session.commit()

        with patch("trackrat.services.departure.NJTransitClient") as mock_njt_client:
            mock_client = AsyncMock()
            mock_client.close = AsyncMock()
            mock_client.get_train_schedule_with_stops = AsyncMock(
                return_value={"ITEMS": []}
            )
            mock_njt_client.return_value = mock_client

            response = await service.get_departures(
                db=db_session,
                from_station="NY",
                time_from=now_et() - timedelta(hours=1),
                time_to=now_et() + timedelta(hours=3),
                hide_departed=True,
            )

        # Should return cancelled train + active train, but NOT the departed train
        train_ids = [d.train_id for d in response.departures]
        assert "3873" in train_ids, (
            f"Cancelled train 3873 should be visible with hide_departed=True, "
            f"got: {train_ids}"
        )
        assert (
            "3875" in train_ids
        ), f"Active train 3875 should be visible, got: {train_ids}"
        assert (
            "3871" not in train_ids
        ), f"Departed non-cancelled train 3871 should be hidden, got: {train_ids}"

        # Verify the cancelled train has proper cancellation info
        cancelled_dep = next(d for d in response.departures if d.train_id == "3873")
        assert cancelled_dep.is_cancelled is True

    async def test_departure_time_filtering(self, db_session: AsyncSession):
        """Test filtering departures by time range."""
        service = DepartureService()

        base_time = now_et()

        # Create trains at different times
        early_journey = create_amtrak_journey(
            train_id="A2150",
            data_source="AMTRAK",
            scheduled_departure=base_time + timedelta(minutes=30),  # 30 min from now
        )
        early_stop = create_amtrak_journey_stop(
            station_code="NY",
            scheduled_departure=base_time + timedelta(minutes=30),
            stop_sequence=0,
        )
        early_journey.stops = [early_stop]

        late_journey = create_amtrak_journey(
            train_id="A2160",
            data_source="AMTRAK",
            scheduled_departure=base_time + timedelta(hours=4),  # 4 hours from now
        )
        late_stop = create_amtrak_journey_stop(
            station_code="NY",
            scheduled_departure=base_time + timedelta(hours=4),
            stop_sequence=0,
        )
        late_journey.stops = [late_stop]

        db_session.add(early_journey)
        db_session.add(late_journey)
        await db_session.commit()

        with patch("trackrat.services.departure.NJTransitClient") as mock_njt_client:
            mock_client = AsyncMock()
            mock_client.close = AsyncMock()
            # Mock the station refresh method that's called for NJT trains
            mock_client.get_train_schedule_with_stops = AsyncMock(
                return_value={"ITEMS": []}
            )
            mock_njt_client.return_value = mock_client

            # Query with 2-hour window - should only get early train
            response = await service.get_departures(
                db=db_session,
                from_station="NY",
                time_from=base_time,
                time_to=base_time + timedelta(hours=2),
            )

        assert len(response.departures) == 1
        assert response.departures[0].train_id == "A2150"

    async def test_departure_service_metadata(self, db_session: AsyncSession):
        """Test departure service response metadata."""
        service = DepartureService()

        # Create one departure
        journey = create_amtrak_journey(
            train_id="A2150",
            data_source="AMTRAK",
            scheduled_departure=now_et() + timedelta(hours=1),
        )
        stop = create_amtrak_journey_stop(
            station_code="NY",
            scheduled_departure=now_et() + timedelta(hours=1),
            stop_sequence=0,
        )
        journey.stops = [stop]
        db_session.add(journey)
        await db_session.commit()

        with patch("trackrat.services.departure.NJTransitClient") as mock_njt_client:
            mock_client = AsyncMock()
            mock_client.close = AsyncMock()
            # Mock the station refresh method that's called for NJT trains
            mock_client.get_train_schedule_with_stops = AsyncMock(
                return_value={"ITEMS": []}
            )
            mock_njt_client.return_value = mock_client

            response = await service.get_departures(
                db=db_session, from_station="NY", to_station="TR"
            )

        # Verify metadata structure
        assert "from_station" in response.metadata
        assert "to_station" in response.metadata
        assert "count" in response.metadata
        assert "generated_at" in response.metadata

        assert response.metadata["from_station"]["code"] == "NY"
        assert response.metadata["from_station"]["name"] == "New York Penn Station"
        assert response.metadata["to_station"]["code"] == "TR"
        assert response.metadata["to_station"]["name"] == "Trenton"
        assert response.metadata["count"] == len(response.departures)

    async def test_bulk_station_refresh_performance(self, db_session: AsyncSession):
        """Test that station refresh efficiently updates multiple trains with single query."""
        service = DepartureService()

        # Create 20 NJT journeys that need refresh
        train_ids = []
        for i in range(20):
            train_id = f"38{40 + i}"
            train_ids.append(train_id)
            journey = TrainJourney(
                train_id=train_id,
                journey_date=now_et().date(),
                data_source="NJT",
                line_code="NE",
                line_name="Northeast Corridor",
                destination="Trenton",
                origin_station_code="NY",
                terminal_station_code="TR",
                scheduled_departure=now_et() + timedelta(hours=1, minutes=i * 2),
                last_updated_at=now_et() - timedelta(minutes=10),
                update_count=1,
            )
            stop = JourneyStop(
                station_code="NY",
                station_name="New York Penn Station",
                scheduled_departure=now_et() + timedelta(hours=1, minutes=i * 2),
                stop_sequence=0,
                has_departed_station=False,
                raw_njt_departed_flag="NO",
            )
            journey.stops = [stop]
            db_session.add(journey)

        await db_session.commit()

        # Mock NJT API to return all 20 trains
        mock_items = [
            {
                "TRAIN_ID": train_id,
                "DESTINATION": "Trenton Transit Center",
                "BACKCOLOR": "#F7505E ",
                "STOPS": [
                    {
                        "STATION_2CHAR": "NY",
                        "STATIONNAME": "New York Penn Station",
                        "TIME": "10:00",
                        "DEP_TIME": "10:00",
                        "DEPARTED": "NO",
                    },
                    {
                        "STATION_2CHAR": "TR",
                        "STATIONNAME": "Trenton",
                        "TIME": "11:00",
                        "DEPARTED": "NO",
                    },
                ],
            }
            for train_id in train_ids
        ]

        with patch("trackrat.services.departure.NJTransitClient") as mock_njt:
            mock_client = AsyncMock()
            mock_client.get_train_schedule_with_stops = AsyncMock(
                return_value={"ITEMS": mock_items}
            )
            mock_client.close = AsyncMock()
            mock_njt.return_value = mock_client

            # Refresh station data
            await service._ensure_fresh_station_data(db_session, "NY", now_et().date())

        # Verify all journeys were updated
        updated_journeys = await db_session.execute(
            select(TrainJourney)
            .options(selectinload(TrainJourney.stops))
            .execution_options(populate_existing=True)
            .where(
                and_(
                    TrainJourney.train_id.in_(train_ids),
                    TrainJourney.data_source == "NJT",
                )
            )
        )
        journeys = list(updated_journeys.scalars().all())

        assert len(journeys) == 20

        # Verify each journey was updated
        for journey in journeys:
            assert journey.update_count == 2
            assert journey.destination == "Trenton Transit Center"
            assert journey.line_color == "#F7505E"
            assert journey.has_complete_journey is True
            assert journey.stops_count == 2

            # Verify stops were updated
            assert len(journey.stops) == 2

    async def test_bulk_refresh_handles_missing_journeys(
        self, db_session: AsyncSession
    ):
        """Test that station refresh gracefully handles trains not in database."""
        service = DepartureService()

        # Create only 5 journeys
        existing_ids = [f"38{40 + i}" for i in range(5)]
        for train_id in existing_ids:
            journey = TrainJourney(
                train_id=train_id,
                journey_date=now_et().date(),
                data_source="NJT",
                line_code="NE",
                destination="Trenton",
                origin_station_code="NY",
                terminal_station_code="TR",
                scheduled_departure=now_et() + timedelta(hours=1),
                last_updated_at=now_et() - timedelta(minutes=10),
                update_count=1,
            )
            stop = JourneyStop(
                station_code="NY",
                station_name="New York Penn Station",
                scheduled_departure=now_et() + timedelta(hours=1),
                stop_sequence=0,
            )
            journey.stops = [stop]
            db_session.add(journey)

        await db_session.commit()

        # API returns 10 trains (5 exist, 5 don't)
        all_train_ids = [f"38{40 + i}" for i in range(10)]
        mock_items = [
            {
                "TRAIN_ID": train_id,
                "DESTINATION": "Trenton",
                "BACKCOLOR": "#F7505E",
                "STOPS": [
                    {
                        "STATION_2CHAR": "NY",
                        "STATIONNAME": "New York Penn Station",
                        "TIME": "10:00",
                        "DEPARTED": "NO",
                    }
                ],
            }
            for train_id in all_train_ids
        ]

        with patch("trackrat.services.departure.NJTransitClient") as mock_njt:
            mock_client = AsyncMock()
            mock_client.get_train_schedule_with_stops = AsyncMock(
                return_value={"ITEMS": mock_items}
            )
            mock_client.close = AsyncMock()
            mock_njt.return_value = mock_client

            # Should not crash
            await service._ensure_fresh_station_data(db_session, "NY", now_et().date())

        # Verify only existing 5 were updated
        updated = await db_session.execute(
            select(TrainJourney).where(
                and_(
                    TrainJourney.train_id.in_(all_train_ids),
                    TrainJourney.update_count > 1,
                )
            )
        )
        assert len(list(updated.scalars().all())) == 5

    async def test_bulk_refresh_handles_amtrak_trains(self, db_session: AsyncSession):
        """Test that station refresh ignores Amtrak trains in NJT station data."""
        service = DepartureService()

        # Create 2 NJT journeys
        njt_ids = ["3840", "3842"]
        for train_id in njt_ids:
            journey = TrainJourney(
                train_id=train_id,
                journey_date=now_et().date(),
                data_source="NJT",
                line_code="NE",
                destination="Trenton",
                origin_station_code="NY",
                terminal_station_code="TR",
                scheduled_departure=now_et() + timedelta(hours=1),
                last_updated_at=now_et() - timedelta(minutes=10),
                update_count=1,
            )
            stop = JourneyStop(
                station_code="NY",
                station_name="New York Penn Station",
                scheduled_departure=now_et() + timedelta(hours=1),
                stop_sequence=0,
            )
            journey.stops = [stop]
            db_session.add(journey)

        await db_session.commit()

        # API returns 2 NJT + 2 Amtrak trains
        mock_items = [
            {"TRAIN_ID": "3840", "DESTINATION": "Trenton", "STOPS": []},
            {"TRAIN_ID": "3842", "DESTINATION": "Trenton", "STOPS": []},
            {"TRAIN_ID": "A2150", "DESTINATION": "Boston", "STOPS": []},
            {"TRAIN_ID": "A2160", "DESTINATION": "Washington", "STOPS": []},
        ]

        with patch("trackrat.services.departure.NJTransitClient") as mock_njt:
            mock_client = AsyncMock()
            mock_client.get_train_schedule_with_stops = AsyncMock(
                return_value={"ITEMS": mock_items}
            )
            mock_client.close = AsyncMock()
            mock_njt.return_value = mock_client

            # Bulk pass only: the per-train getTrainStopList pass is not under
            # test here and would need its own upstream response.
            await service._ensure_fresh_station_data(
                db_session, "NY", now_et().date(), skip_individual_refresh=True
            )

        # Verify only NJT trains were updated
        updated = await db_session.execute(
            select(TrainJourney).where(
                and_(
                    TrainJourney.data_source == "NJT",
                    TrainJourney.update_count > 1,
                )
            )
        )
        updated_journeys = list(updated.scalars().all())
        assert len(updated_journeys) == 2
        assert all(j.train_id in njt_ids for j in updated_journeys)

    async def test_bulk_refresh_empty_api_response(self, db_session: AsyncSession):
        """Test that station refresh handles empty API response gracefully."""
        service = DepartureService()

        # Create journey that needs refresh
        journey = TrainJourney(
            train_id="3840",
            journey_date=now_et().date(),
            data_source="NJT",
            line_code="NE",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            scheduled_departure=now_et() + timedelta(hours=1),
            last_updated_at=now_et() - timedelta(minutes=10),
            update_count=1,
        )
        stop = JourneyStop(
            station_code="NY",
            station_name="New York Penn Station",
            scheduled_departure=now_et() + timedelta(hours=1),
            stop_sequence=0,
        )
        journey.stops = [stop]
        db_session.add(journey)
        await db_session.commit()
        journey_id = journey.id

        # API returns empty list
        with patch("trackrat.services.departure.NJTransitClient") as mock_njt:
            mock_client = AsyncMock()
            mock_client.get_train_schedule_with_stops = AsyncMock(
                return_value={"ITEMS": []}
            )
            mock_client.close = AsyncMock()
            mock_njt.return_value = mock_client

            # Should not crash. Bulk pass only: the per-train getTrainStopList
            # pass is not under test here and would need its own response.
            await service._ensure_fresh_station_data(
                db_session, "NY", now_et().date(), skip_individual_refresh=True
            )

        # Verify journey was not updated
        refreshed = await db_session.get(TrainJourney, journey_id)
        assert refreshed.update_count == 1

    async def test_skip_individual_refresh_skips_second_pass(
        self, db_session: AsyncSession
    ):
        """Test that skip_individual_refresh=True skips individual train refreshes.

        This test verifies the fix for excessive API calls during cache precomputation.
        When skip_individual_refresh=True, only the bulk refresh (getTrainSchedule)
        should run, NOT the individual train refreshes (getTrainStopList).
        """
        service = DepartureService()

        # Create a stale NJT journey that would trigger individual refresh
        # (past departure time, so getTrainSchedule won't return it)
        stale_journey = TrainJourney(
            train_id="3840",
            journey_date=now_et().date(),
            data_source="NJT",
            line_code="NE",
            line_name="Northeast Corridor",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            scheduled_departure=now_et() - timedelta(hours=1),  # Past departure
            first_seen_at=now_et() - timedelta(hours=2),
            last_updated_at=now_et() - timedelta(minutes=10),  # Stale
            has_complete_journey=True,
            update_count=1,
        )
        stop = JourneyStop(
            station_code="NY",
            station_name="New York Penn Station",
            scheduled_departure=now_et() - timedelta(hours=1),
            stop_sequence=0,
            has_departed_station=True,
        )
        stale_journey.stops = [stop]
        db_session.add(stale_journey)
        await db_session.commit()

        original_update_count = stale_journey.update_count
        original_last_updated = stale_journey.last_updated_at

        # Mock NJT client - bulk refresh returns empty (train is past departure)
        with patch("trackrat.services.departure.NJTransitClient") as mock_njt:
            mock_client = AsyncMock()
            mock_client.get_train_schedule_with_stops = AsyncMock(
                return_value={"ITEMS": []}  # Empty - train not in schedule
            )
            mock_client.close = AsyncMock()
            mock_njt.return_value = mock_client

            # Also mock the JourneyCollector to track if it's called
            with patch(
                "trackrat.services.departure.NJTJourneyCollector"
            ) as mock_collector_class:
                mock_collector = AsyncMock()
                mock_collector.collect_journey_details = AsyncMock()
                mock_collector_class.return_value = mock_collector

                # Call with skip_individual_refresh=True
                await service._ensure_fresh_station_data(
                    db_session, "NY", now_et().date(), skip_individual_refresh=True
                )

                # Verify JourneyCollector was NOT instantiated (second pass skipped)
                mock_collector_class.assert_not_called()

        # Verify journey was NOT updated by individual refresh
        await db_session.refresh(stale_journey)
        assert stale_journey.update_count == original_update_count
        assert stale_journey.last_updated_at == original_last_updated

    async def test_skip_individual_refresh_false_runs_second_pass(
        self, db_session: AsyncSession
    ):
        """Test that skip_individual_refresh=False (default) runs individual refreshes.

        This verifies that when the flag is False, stale trains past their
        departure time still get refreshed via individual API calls.
        """
        service = DepartureService()

        # Create a stale NJT journey past its departure time
        stale_journey = TrainJourney(
            train_id="3840",
            journey_date=now_et().date(),
            data_source="NJT",
            line_code="NE",
            line_name="Northeast Corridor",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            scheduled_departure=now_et() - timedelta(hours=1),  # Past departure
            first_seen_at=now_et() - timedelta(hours=2),
            # Past the sweep interval the second pass requires (#2192)
            last_updated_at=now_et() - timedelta(minutes=30),
            has_complete_journey=True,
            update_count=1,
        )
        stop = JourneyStop(
            station_code="NY",
            station_name="New York Penn Station",
            scheduled_departure=now_et() - timedelta(hours=1),
            stop_sequence=0,
            has_departed_station=True,
        )
        stale_journey.stops = [stop]
        db_session.add(stale_journey)
        await db_session.commit()

        # Mock NJT client - bulk refresh returns empty (train is past departure)
        with patch("trackrat.services.departure.NJTransitClient") as mock_njt:
            mock_client = AsyncMock()
            mock_client.get_train_schedule_with_stops = AsyncMock(
                return_value={"ITEMS": []}
            )
            mock_client.close = AsyncMock()
            mock_njt.return_value = mock_client

            # Mock JourneyCollector to verify it IS called
            with patch(
                "trackrat.services.departure.NJTJourneyCollector"
            ) as mock_collector_class:
                mock_collector = AsyncMock()
                mock_collector.collect_journey_details = AsyncMock()
                mock_collector_class.return_value = mock_collector

                # Call with skip_individual_refresh=False (default)
                await service._ensure_fresh_station_data(
                    db_session, "NY", now_et().date(), skip_individual_refresh=False
                )

                # Verify JourneyCollector WAS instantiated (second pass ran)
                mock_collector_class.assert_called_once()
                # Verify collect_journey_details was called for the stale journey
                mock_collector.collect_journey_details.assert_called()

    async def test_get_departures_passes_skip_individual_refresh(
        self, db_session: AsyncSession
    ):
        """Test that get_departures passes skip_individual_refresh to station refresh."""
        service = DepartureService()

        # Create a simple journey so the query doesn't fail
        journey = create_amtrak_journey(
            train_id="A2150",
            data_source="AMTRAK",
            scheduled_departure=now_et() + timedelta(hours=1),
        )
        stop = create_amtrak_journey_stop(
            station_code="NY",
            scheduled_departure=now_et() + timedelta(hours=1),
            stop_sequence=0,
        )
        journey.stops = [stop]
        db_session.add(journey)
        await db_session.commit()

        # Mock the background refresh method to verify parameters
        with patch.object(
            service, "_maybe_trigger_background_refresh", new_callable=AsyncMock
        ) as mock_refresh:
            await service.get_departures(
                db=db_session,
                from_station="NY",
                time_from=now_et(),
                time_to=now_et() + timedelta(hours=3),
                skip_individual_refresh=True,
            )

            # Verify _maybe_trigger_background_refresh was called with skip_individual_refresh=True
            mock_refresh.assert_called_once()
            call_args = mock_refresh.call_args
            # Args: db, from_station, target_date, skip_individual_refresh, hide_departed
            assert (
                call_args[0][3] is True
            )  # 4th positional arg is skip_individual_refresh

    async def test_get_departures_default_does_not_skip(self, db_session: AsyncSession):
        """Test that get_departures by default does not skip individual refresh."""
        service = DepartureService()

        # Create a simple journey
        journey = create_amtrak_journey(
            train_id="A2150",
            data_source="AMTRAK",
            scheduled_departure=now_et() + timedelta(hours=1),
        )
        stop = create_amtrak_journey_stop(
            station_code="NY",
            scheduled_departure=now_et() + timedelta(hours=1),
            stop_sequence=0,
        )
        journey.stops = [stop]
        db_session.add(journey)
        await db_session.commit()

        # Mock the background refresh method
        with patch.object(
            service, "_maybe_trigger_background_refresh", new_callable=AsyncMock
        ) as mock_refresh:
            await service.get_departures(
                db=db_session,
                from_station="NY",
                time_from=now_et(),
                time_to=now_et() + timedelta(hours=3),
                # Note: not passing skip_individual_refresh, should default to False
            )

            # Verify _maybe_trigger_background_refresh was called with skip_individual_refresh=False
            mock_refresh.assert_called_once()
            call_args = mock_refresh.call_args
            # Args: db, from_station, target_date, skip_individual_refresh, hide_departed
            assert (
                call_args[0][3] is False
            )  # 4th positional arg is skip_individual_refresh

    async def test_hide_departed_skips_second_pass(self, db_session: AsyncSession):
        """Test that hide_departed=True skips individual train refreshes.

        When hide_departed=True, past trains won't be shown in the response anyway,
        so there's no point refreshing them. This optimization reduces API calls
        and improves response time significantly.
        """
        service = DepartureService()

        # Create a stale NJT journey that's past its departure time
        stale_journey = TrainJourney(
            train_id="3840",
            journey_date=now_et().date(),
            data_source="NJT",
            line_code="NE",
            line_name="Northeast Corridor",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            scheduled_departure=now_et() - timedelta(hours=1),  # Past departure
            first_seen_at=now_et() - timedelta(hours=2),
            last_updated_at=now_et() - timedelta(minutes=10),  # Stale
            has_complete_journey=True,
            update_count=1,
        )
        stop = JourneyStop(
            station_code="NY",
            station_name="New York Penn Station",
            scheduled_departure=now_et() - timedelta(hours=1),
            stop_sequence=0,
            has_departed_station=True,
        )
        stale_journey.stops = [stop]
        db_session.add(stale_journey)
        await db_session.commit()

        original_update_count = stale_journey.update_count

        # Mock NJT client - bulk refresh returns empty (train is past departure)
        with patch("trackrat.services.departure.NJTransitClient") as mock_njt:
            mock_client = AsyncMock()
            mock_client.get_train_schedule_with_stops = AsyncMock(
                return_value={"ITEMS": []}
            )
            mock_client.close = AsyncMock()
            mock_njt.return_value = mock_client

            # Mock JourneyCollector to verify it's NOT called
            with patch(
                "trackrat.services.departure.NJTJourneyCollector"
            ) as mock_collector_class:
                mock_collector = AsyncMock()
                mock_collector.collect_journey_details = AsyncMock()
                mock_collector_class.return_value = mock_collector

                # Call with hide_departed=True
                await service._ensure_fresh_station_data(
                    db_session,
                    "NY",
                    now_et().date(),
                    skip_individual_refresh=False,
                    hide_departed=True,
                )

                # Verify JourneyCollector was NOT instantiated (second pass skipped)
                mock_collector_class.assert_not_called()

        # Verify journey was NOT updated
        await db_session.refresh(stale_journey)
        assert stale_journey.update_count == original_update_count

    async def test_hide_departed_false_runs_second_pass(self, db_session: AsyncSession):
        """Test that hide_departed=False (default) runs individual refreshes.

        When hide_departed=False, past trains will be shown, so they need to be
        refreshed to show accurate arrival times and completion status.
        """
        service = DepartureService()

        # Create a stale NJT journey past its departure time
        stale_journey = TrainJourney(
            train_id="3840",
            journey_date=now_et().date(),
            data_source="NJT",
            line_code="NE",
            line_name="Northeast Corridor",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            scheduled_departure=now_et() - timedelta(hours=1),  # Past departure
            first_seen_at=now_et() - timedelta(hours=2),
            # Past the sweep interval the second pass requires (#2192)
            last_updated_at=now_et() - timedelta(minutes=30),
            has_complete_journey=True,
            update_count=1,
        )
        stop = JourneyStop(
            station_code="NY",
            station_name="New York Penn Station",
            scheduled_departure=now_et() - timedelta(hours=1),
            stop_sequence=0,
            has_departed_station=True,
        )
        stale_journey.stops = [stop]
        db_session.add(stale_journey)
        await db_session.commit()

        # Mock NJT client - bulk refresh returns empty (train is past departure)
        with patch("trackrat.services.departure.NJTransitClient") as mock_njt:
            mock_client = AsyncMock()
            mock_client.get_train_schedule_with_stops = AsyncMock(
                return_value={"ITEMS": []}
            )
            mock_client.close = AsyncMock()
            mock_njt.return_value = mock_client

            # Mock JourneyCollector to verify it IS called
            with patch(
                "trackrat.services.departure.NJTJourneyCollector"
            ) as mock_collector_class:
                mock_collector = AsyncMock()
                mock_collector.collect_journey_details = AsyncMock()
                mock_collector_class.return_value = mock_collector

                # Call with hide_departed=False (default)
                await service._ensure_fresh_station_data(
                    db_session,
                    "NY",
                    now_et().date(),
                    skip_individual_refresh=False,
                    hide_departed=False,
                )

                # Verify JourneyCollector WAS instantiated (second pass ran)
                mock_collector_class.assert_called_once()
                mock_collector.collect_journey_details.assert_called()

    async def test_get_departures_passes_hide_departed_to_station_refresh(
        self, db_session: AsyncSession
    ):
        """Test that get_departures passes hide_departed to station refresh."""
        service = DepartureService()

        # Create a simple journey so the query doesn't fail
        journey = create_amtrak_journey(
            train_id="A2150",
            data_source="AMTRAK",
            scheduled_departure=now_et() + timedelta(hours=1),
        )
        stop = create_amtrak_journey_stop(
            station_code="NY",
            scheduled_departure=now_et() + timedelta(hours=1),
            stop_sequence=0,
        )
        journey.stops = [stop]
        db_session.add(journey)
        await db_session.commit()

        # Mock the background refresh method to verify parameters
        with patch.object(
            service, "_maybe_trigger_background_refresh", new_callable=AsyncMock
        ) as mock_refresh:
            await service.get_departures(
                db=db_session,
                from_station="NY",
                time_from=now_et(),
                time_to=now_et() + timedelta(hours=3),
                hide_departed=True,
            )

            # Verify _maybe_trigger_background_refresh was called with hide_departed=True
            mock_refresh.assert_called_once()
            call_args = mock_refresh.call_args
            # Args: db, from_station, target_date, skip_individual_refresh, hide_departed
            assert call_args[0][4] is True  # 5th positional arg is hide_departed

    async def test_get_departures_default_hide_departed_false(
        self, db_session: AsyncSession
    ):
        """Test that get_departures defaults hide_departed to False."""
        service = DepartureService()

        # Create a simple journey
        journey = create_amtrak_journey(
            train_id="A2150",
            data_source="AMTRAK",
            scheduled_departure=now_et() + timedelta(hours=1),
        )
        stop = create_amtrak_journey_stop(
            station_code="NY",
            scheduled_departure=now_et() + timedelta(hours=1),
            stop_sequence=0,
        )
        journey.stops = [stop]
        db_session.add(journey)
        await db_session.commit()

        # Mock the background refresh method
        with patch.object(
            service, "_maybe_trigger_background_refresh", new_callable=AsyncMock
        ) as mock_refresh:
            await service.get_departures(
                db=db_session,
                from_station="NY",
                time_from=now_et(),
                time_to=now_et() + timedelta(hours=3),
                # Note: not passing hide_departed, should default to False
            )

            # Verify _maybe_trigger_background_refresh was called with hide_departed=False
            mock_refresh.assert_called_once()
            call_args = mock_refresh.call_args
            assert call_args[0][4] is False  # 5th positional arg is hide_departed


@pytest.mark.asyncio
class TestPathCutoffTime:
    """Test suite for dynamic PATH train cutoff time calculation."""

    async def test_no_observed_trains_serves_full_timetable(
        self, db_session: AsyncSession
    ):
        """With no observed PATH trains, nothing suppresses the timetable.

        Regression for #1724: this used to return now + 20 min, which hid
        every GTFS row for the next 20 minutes in exactly the situation where
        the timetable is the only data left — a total collector outage.
        """
        service = DepartureService()
        current_time = now_et()
        today = current_time.date()

        # No PATH trains in database
        cutoff = await service._get_path_cutoff_time(
            db_session, "PWC", current_time, today
        )

        # Cutoff collapses to "now", so the GTFS filter becomes a no-op and
        # the board degrades to schedule-only rather than to an empty list.
        # Allow 1 second tolerance for test execution time
        assert abs((cutoff - current_time).total_seconds()) < 1

    async def test_cross_midnight_train_still_counts_as_coverage(
        self, db_session: AsyncSession
    ):
        """A trip that departed before midnight is dated yesterday (#1752).

        PATH journeys are dated by their origin departure, so in the minutes
        after the rollover the trains actually running are filed under
        yesterday while ``target_date`` is today. Matching the date exactly
        would report "no forward real-time coverage" for a train real-time is
        tracking right now, collapse the cutoff to ``current_time``, and stop
        suppressing the timetable rows for that same train.

        Before #1752 this could not arise — a post-midnight sighting dated the
        journey to today — so widening the collector's window without widening
        this one would trade an orphaned row for a double-listed board.
        """
        service = DepartureService()
        current_time = now_et()
        today = current_time.date()
        yesterday = today - timedelta(days=1)

        path_journey = TrainJourney(
            train_id="PATH_PWC_hoboken_xmid",
            journey_date=yesterday,
            data_source="PATH",
            observation_type="OBSERVED",
            line_code="HOB-33",
            line_name="Hoboken - 33rd Street",
            line_color="#65C100",
            destination="Hoboken",
            origin_station_code="PWC",
            terminal_station_code="PHO",
            scheduled_departure=current_time - timedelta(minutes=4),
            first_seen_at=current_time - timedelta(minutes=5),
            last_updated_at=current_time,
            has_complete_journey=True,
            update_count=1,
        )
        stop = JourneyStop(
            station_code="PWC",
            station_name="World Trade Center",
            scheduled_departure=current_time + timedelta(minutes=8),
            stop_sequence=3,
            has_departed_station=False,
        )
        path_journey.stops = [stop]
        db_session.add(path_journey)
        await db_session.commit()

        cutoff = await service._get_path_cutoff_time(
            db_session, "PWC", current_time, today
        )

        expected = current_time + timedelta(minutes=10)  # +8 stop, +2 buffer
        assert abs((cutoff - expected).total_seconds()) < 1, (
            f"cutoff is {cutoff}, expected ~{expected}: the yesterday-dated "
            "journey was not counted as forward coverage, so the timetable "
            "would be served alongside the train it duplicates"
        )

    async def test_tomorrow_dated_train_counts_as_coverage(
        self, db_session: AsyncSession
    ):
        """A trip departing just after midnight is dated tomorrow (#1918).

        RidePATH lists trains ~40 minutes ahead, so before midnight such a
        train is stored under tomorrow while today's explicit-date board
        already lists it. If the cutoff ignored it, the GTFS merge would see
        no forward real-time coverage and serve the timetable row for the same
        train beside it.
        """
        service = DepartureService()
        current_time = now_et()
        today = current_time.date()
        tomorrow = today + timedelta(days=1)

        path_journey = TrainJourney(
            train_id="PATH_PWC_hoboken_tomorrow",
            journey_date=tomorrow,
            data_source="PATH",
            observation_type="OBSERVED",
            line_code="HOB-33",
            line_name="Hoboken - 33rd Street",
            line_color="#65C100",
            destination="Hoboken",
            origin_station_code="PWC",
            terminal_station_code="PHO",
            scheduled_departure=current_time + timedelta(minutes=8),
            first_seen_at=current_time - timedelta(minutes=5),
            last_updated_at=current_time,
            has_complete_journey=True,
            update_count=1,
        )
        path_journey.stops = [
            JourneyStop(
                station_code="PWC",
                station_name="World Trade Center",
                scheduled_departure=current_time + timedelta(minutes=8),
                stop_sequence=0,
                has_departed_station=False,
            )
        ]
        db_session.add(path_journey)
        await db_session.commit()

        cutoff = await service._get_path_cutoff_time(
            db_session, "PWC", current_time, today
        )

        expected = current_time + timedelta(minutes=10)  # +8 stop, +2 buffer
        assert abs((cutoff - expected).total_seconds()) < 1, (
            f"cutoff is {cutoff}, expected ~{expected}: the tomorrow-dated "
            "journey was not counted as forward coverage, so the timetable "
            "would be served alongside the train it duplicates"
        )

    async def test_coverage_window_stops_before_the_day_before_yesterday(
        self, db_session: AsyncSession
    ):
        """Only yesterday is in scope, not an unbounded history.

        The window exists for trips that crossed midnight, and no PATH route
        runs for even an hour. A row dated two days back with a future stop is
        a stale artefact rather than a running train, and letting it set the
        horizon would suppress the timetable behind nothing at all.
        """
        service = DepartureService()
        current_time = now_et()
        today = current_time.date()

        path_journey = TrainJourney(
            train_id="PATH_PWC_hoboken_old",
            journey_date=today - timedelta(days=2),
            data_source="PATH",
            observation_type="OBSERVED",
            line_code="HOB-33",
            line_name="Hoboken - 33rd Street",
            line_color="#65C100",
            destination="Hoboken",
            origin_station_code="PWC",
            terminal_station_code="PHO",
            scheduled_departure=current_time - timedelta(minutes=4),
            first_seen_at=current_time - timedelta(minutes=5),
            last_updated_at=current_time,
            has_complete_journey=True,
            update_count=1,
        )
        stop = JourneyStop(
            station_code="PWC",
            station_name="World Trade Center",
            scheduled_departure=current_time + timedelta(minutes=8),
            stop_sequence=3,
            has_departed_station=False,
        )
        path_journey.stops = [stop]
        db_session.add(path_journey)
        await db_session.commit()

        cutoff = await service._get_path_cutoff_time(
            db_session, "PWC", current_time, today
        )

        assert abs((cutoff - current_time).total_seconds()) < 1, (
            f"cutoff is {cutoff}, expected ~{current_time}: a two-day-old row "
            "set the real-time horizon and would suppress the timetable behind "
            "a train that is long gone"
        )

    async def test_observed_train_within_twenty_minutes_fills_from_coverage_end(
        self, db_session: AsyncSession
    ):
        """Real-time ending inside 20 min hands off to GTFS where it ends.

        Regression for #1724, and the exact production shape reported in
        #1672: PWC → PNK had its newest OBSERVED row ~5 min out, the fixed
        now+20 floor suppressed every GTFS row below that horizon, and the
        board showed nothing between the two.
        """
        service = DepartureService()
        current_time = now_et()
        today = current_time.date()

        # Create observed PATH train departing in 10 minutes
        path_journey = TrainJourney(
            train_id="PATH_PWC_hoboken_12345",
            journey_date=today,
            data_source="PATH",
            observation_type="OBSERVED",
            line_code="HOB-33",
            line_name="Hoboken - 33rd Street",
            line_color="#65C100",
            destination="Hoboken",
            origin_station_code="PWC",
            terminal_station_code="PHO",
            scheduled_departure=current_time + timedelta(minutes=10),
            first_seen_at=current_time - timedelta(minutes=5),
            last_updated_at=current_time,
            has_complete_journey=True,
            update_count=1,
        )
        stop = JourneyStop(
            station_code="PWC",
            station_name="World Trade Center",
            scheduled_departure=current_time + timedelta(minutes=10),
            stop_sequence=0,
            has_departed_station=False,
        )
        path_journey.stops = [stop]
        db_session.add(path_journey)
        await db_session.commit()

        cutoff = await service._get_path_cutoff_time(
            db_session, "PWC", current_time, today
        )

        # Last observed at +10 min → +12 min cutoff. The old +20 min floor no
        # longer overrides it, so GTFS rows from +12 on are free to fill in.
        expected = current_time + timedelta(minutes=12)
        assert abs((cutoff - expected).total_seconds()) < 1

        # The window the blackout used to swallow is now served: a timetable
        # departure at +15 sits above the cutoff instead of being suppressed.
        assert current_time + timedelta(minutes=15) > cutoff

    async def test_observed_train_beyond_twenty_minutes_uses_observed_plus_buffer(
        self, db_session: AsyncSession
    ):
        """Healthy deep coverage still suppresses GTFS up to where it ends."""
        service = DepartureService()
        current_time = now_et()
        today = current_time.date()

        # Create observed PATH train departing in 25 minutes
        path_journey = TrainJourney(
            train_id="PATH_PWC_hoboken_12345",
            journey_date=today,
            data_source="PATH",
            observation_type="OBSERVED",
            line_code="HOB-33",
            line_name="Hoboken - 33rd Street",
            line_color="#65C100",
            destination="Hoboken",
            origin_station_code="PWC",
            terminal_station_code="PHO",
            scheduled_departure=current_time + timedelta(minutes=25),
            first_seen_at=current_time - timedelta(minutes=5),
            last_updated_at=current_time,
            has_complete_journey=True,
            update_count=1,
        )
        stop = JourneyStop(
            station_code="PWC",
            station_name="World Trade Center",
            scheduled_departure=current_time + timedelta(minutes=25),
            stop_sequence=0,
            has_departed_station=False,
        )
        path_journey.stops = [stop]
        db_session.add(path_journey)
        await db_session.commit()

        cutoff = await service._get_path_cutoff_time(
            db_session, "PWC", current_time, today
        )

        # Last observed at +25 min → +27 min cutoff. Unchanged by #1724: the
        # old max() picked this same value whenever coverage ran past +18.
        expected = current_time + timedelta(minutes=27)
        assert abs((cutoff - expected).total_seconds()) < 1

    async def test_only_considers_future_departures(self, db_session: AsyncSession):
        """Past observed trains should not affect the cutoff calculation."""
        service = DepartureService()
        current_time = now_et()
        today = current_time.date()

        # Create observed PATH train that already departed (past)
        past_journey = TrainJourney(
            train_id="PATH_PWC_hoboken_past",
            journey_date=today,
            data_source="PATH",
            observation_type="OBSERVED",
            line_code="HOB-33",
            destination="Hoboken",
            origin_station_code="PWC",
            terminal_station_code="PHO",
            scheduled_departure=current_time - timedelta(minutes=5),
            first_seen_at=current_time - timedelta(minutes=30),
            last_updated_at=current_time - timedelta(minutes=5),
            update_count=1,
        )
        past_stop = JourneyStop(
            station_code="PWC",
            station_name="World Trade Center",
            scheduled_departure=current_time - timedelta(minutes=5),
            stop_sequence=0,
            has_departed_station=True,
        )
        past_journey.stops = [past_stop]
        db_session.add(past_journey)
        await db_session.commit()

        cutoff = await service._get_path_cutoff_time(
            db_session, "PWC", current_time, today
        )

        # Past train should be ignored, leaving no forward coverage at all —
        # so nothing suppresses the timetable.
        assert abs((cutoff - current_time).total_seconds()) < 1

    async def test_only_considers_observed_trains(self, db_session: AsyncSession):
        """SCHEDULED trains (not yet seen in realtime) should not affect cutoff."""
        service = DepartureService()
        current_time = now_et()
        today = current_time.date()

        # Create SCHEDULED PATH train (not yet observed in realtime)
        scheduled_journey = TrainJourney(
            train_id="PATH_PWC_hoboken_sched",
            journey_date=today,
            data_source="PATH",
            observation_type="SCHEDULED",  # Not observed yet
            line_code="HOB-33",
            destination="Hoboken",
            origin_station_code="PWC",
            terminal_station_code="PHO",
            scheduled_departure=current_time + timedelta(minutes=30),
            first_seen_at=current_time,
            last_updated_at=current_time,
            update_count=1,
        )
        stop = JourneyStop(
            station_code="PWC",
            station_name="World Trade Center",
            scheduled_departure=current_time + timedelta(minutes=30),
            stop_sequence=0,
            has_departed_station=False,
        )
        scheduled_journey.stops = [stop]
        db_session.add(scheduled_journey)
        await db_session.commit()

        cutoff = await service._get_path_cutoff_time(
            db_session, "PWC", current_time, today
        )

        # SCHEDULED train should be ignored — it is not real-time coverage, so
        # it cannot suppress its own timetable row.
        assert abs((cutoff - current_time).total_seconds()) < 1

    async def test_station_specific_cutoff(self, db_session: AsyncSession):
        """Cutoff is calculated per-station, not globally."""
        service = DepartureService()
        current_time = now_et()
        today = current_time.date()

        # Create observed PATH train at PWC (World Trade Center)
        wtc_journey = TrainJourney(
            train_id="PATH_PWC_hoboken_12345",
            journey_date=today,
            data_source="PATH",
            observation_type="OBSERVED",
            line_code="HOB-33",
            destination="Hoboken",
            origin_station_code="PWC",
            terminal_station_code="PHO",
            scheduled_departure=current_time + timedelta(minutes=30),
            first_seen_at=current_time - timedelta(minutes=5),
            last_updated_at=current_time,
            update_count=1,
        )
        wtc_stop = JourneyStop(
            station_code="PWC",
            station_name="World Trade Center",
            scheduled_departure=current_time + timedelta(minutes=30),
            stop_sequence=0,
            has_departed_station=False,
        )
        wtc_journey.stops = [wtc_stop]
        db_session.add(wtc_journey)
        await db_session.commit()

        # Check cutoff for PWC (should use observed train)
        pwc_cutoff = await service._get_path_cutoff_time(
            db_session, "PWC", current_time, today
        )
        expected_pwc = current_time + timedelta(minutes=32)  # 30 + 2 min buffer
        assert abs((pwc_cutoff - expected_pwc).total_seconds()) < 1

        # Check cutoff for PHO (Hoboken) - no observed trains there, so its
        # timetable is served in full while PWC's stays suppressed to +32.
        pho_cutoff = await service._get_path_cutoff_time(
            db_session, "PHO", current_time, today
        )
        assert abs((pho_cutoff - current_time).total_seconds()) < 1

    async def test_multiple_observed_trains_uses_latest(self, db_session: AsyncSession):
        """When multiple observed trains exist, use the one with latest departure."""
        service = DepartureService()
        current_time = now_et()
        today = current_time.date()

        # Create first observed PATH train departing in 25 min
        first_journey = TrainJourney(
            train_id="PATH_PWC_hoboken_first",
            journey_date=today,
            data_source="PATH",
            observation_type="OBSERVED",
            line_code="HOB-33",
            destination="Hoboken",
            origin_station_code="PWC",
            terminal_station_code="PHO",
            scheduled_departure=current_time + timedelta(minutes=25),
            first_seen_at=current_time - timedelta(minutes=10),
            last_updated_at=current_time,
            update_count=1,
        )
        first_stop = JourneyStop(
            station_code="PWC",
            station_name="World Trade Center",
            scheduled_departure=current_time + timedelta(minutes=25),
            stop_sequence=0,
            has_departed_station=False,
        )
        first_journey.stops = [first_stop]

        # Create second observed PATH train departing in 35 min (later)
        second_journey = TrainJourney(
            train_id="PATH_PWC_hoboken_second",
            journey_date=today,
            data_source="PATH",
            observation_type="OBSERVED",
            line_code="HOB-33",
            destination="Hoboken",
            origin_station_code="PWC",
            terminal_station_code="PHO",
            scheduled_departure=current_time + timedelta(minutes=35),
            first_seen_at=current_time - timedelta(minutes=5),
            last_updated_at=current_time,
            update_count=1,
        )
        second_stop = JourneyStop(
            station_code="PWC",
            station_name="World Trade Center",
            scheduled_departure=current_time + timedelta(minutes=35),
            stop_sequence=0,
            has_departed_station=False,
        )
        second_journey.stops = [second_stop]

        db_session.add(first_journey)
        db_session.add(second_journey)
        await db_session.commit()

        cutoff = await service._get_path_cutoff_time(
            db_session, "PWC", current_time, today
        )

        # Should use the later train: 35 min + 2 min buffer = 37 min
        expected = current_time + timedelta(minutes=37)
        assert abs((cutoff - expected).total_seconds()) < 1

    async def test_stalled_collector_serves_full_timetable(
        self, db_session: AsyncSession
    ):
        """A stalled collector degrades to schedule-only, not to an empty board.

        Acceptance criterion for #1724. The journey still has a future
        scheduled departure, so the horizon check alone would happily keep
        suppressing GTFS behind it — only the freshness check catches that the
        rows are stale and stops them gating the timetable.
        """
        service = DepartureService()
        current_time = now_et()
        today = current_time.date()

        # Observed train still departing in 30 min, but last collected well
        # beyond PATH_REALTIME_STALE_AFTER (10 min) — the PATH collector runs
        # every 4 minutes, so this is several missed cycles.
        stale_journey = TrainJourney(
            train_id="PATH_PWC_hoboken_stalled",
            journey_date=today,
            data_source="PATH",
            observation_type="OBSERVED",
            line_code="HOB-33",
            destination="Hoboken",
            origin_station_code="PWC",
            terminal_station_code="PHO",
            scheduled_departure=current_time + timedelta(minutes=30),
            first_seen_at=current_time - timedelta(minutes=60),
            last_updated_at=current_time - timedelta(minutes=25),
            update_count=1,
        )
        stale_stop = JourneyStop(
            station_code="PWC",
            station_name="World Trade Center",
            scheduled_departure=current_time + timedelta(minutes=30),
            stop_sequence=0,
            has_departed_station=False,
        )
        stale_journey.stops = [stale_stop]
        db_session.add(stale_journey)
        await db_session.commit()

        cutoff = await service._get_path_cutoff_time(
            db_session, "PWC", current_time, today
        )

        # Stale rows must not suppress anything.
        assert abs((cutoff - current_time).total_seconds()) < 1

    async def test_recently_collected_feed_still_suppresses_duplicates(
        self, db_session: AsyncSession
    ):
        """Freshness check must not weaken duplicate suppression on a live feed.

        Guards the other half of #1724's acceptance criteria: a feed collected
        within PATH_REALTIME_STALE_AFTER keeps its full suppression window, so
        removing the fixed floor doesn't start double-listing trains.
        """
        service = DepartureService()
        current_time = now_et()
        today = current_time.date()

        # Collected 6 minutes ago — one missed cycle, still inside the window.
        fresh_journey = TrainJourney(
            train_id="PATH_PWC_hoboken_fresh",
            journey_date=today,
            data_source="PATH",
            observation_type="OBSERVED",
            line_code="HOB-33",
            destination="Hoboken",
            origin_station_code="PWC",
            terminal_station_code="PHO",
            scheduled_departure=current_time + timedelta(minutes=30),
            first_seen_at=current_time - timedelta(minutes=20),
            last_updated_at=current_time - timedelta(minutes=6),
            update_count=1,
        )
        fresh_stop = JourneyStop(
            station_code="PWC",
            station_name="World Trade Center",
            scheduled_departure=current_time + timedelta(minutes=30),
            stop_sequence=0,
            has_departed_station=False,
        )
        fresh_journey.stops = [fresh_stop]
        db_session.add(fresh_journey)
        await db_session.commit()

        cutoff = await service._get_path_cutoff_time(
            db_session, "PWC", current_time, today
        )

        # +30 min coverage + 2 min buffer, unaffected by the staleness check.
        expected = current_time + timedelta(minutes=32)
        assert abs((cutoff - expected).total_seconds()) < 1

    async def test_far_future_observed_row_does_not_suppress_timetable(
        self, db_session: AsyncSession
    ):
        """A fresh OBSERVED row hours ahead must not set the cutoff (#2174).

        Production had PATH_PWC_newark_1797051300 scheduled for 23:55 while
        the board was read at ~20:10. The collector refreshes every active
        journey's ``last_updated_at`` each cycle, so the row passed the
        freshness check and hid every timetable train up to 23:57. A row
        beyond PATH_REALTIME_HORIZON is ignored, so with nothing else observed
        the board falls back to the full timetable.
        """
        service = DepartureService()
        current_time = now_et()
        today = current_time.date()

        ghost = TrainJourney(
            train_id="PATH_PWC_newark_far_future",
            journey_date=today,
            data_source="PATH",
            observation_type="OBSERVED",
            line_code="NWK-WTC",
            destination="Newark",
            origin_station_code="PWC",
            terminal_station_code="PNK",
            scheduled_departure=current_time + timedelta(hours=3, minutes=45),
            first_seen_at=current_time - timedelta(minutes=60),
            last_updated_at=current_time - timedelta(minutes=1),
            update_count=116,
        )
        ghost.stops = [
            JourneyStop(
                station_code="PWC",
                station_name="World Trade Center",
                scheduled_departure=current_time + timedelta(hours=3, minutes=45),
                stop_sequence=0,
                has_departed_station=False,
            )
        ]
        db_session.add(ghost)
        await db_session.commit()

        cutoff = await service._get_path_cutoff_time(
            db_session, "PWC", current_time, today
        )

        print(f"current_time={current_time} cutoff={cutoff}")
        assert abs((cutoff - current_time).total_seconds()) < 1, (
            f"Far-future row set cutoff to {cutoff}; expected {current_time} "
            "so the timetable is served"
        )

    async def test_far_future_row_does_not_extend_cutoff_past_live_coverage(
        self, db_session: AsyncSession
    ):
        """A far-future row alongside real coverage leaves the cutoff at the real one.

        Live trains 10 and 55 minutes out (within PATH_REALTIME_HORIZON) still
        suppress their duplicate timetable rows; a third row 2h out is ignored
        rather than pushing the cutoff to 2h and hiding everything between.
        """
        service = DepartureService()
        current_time = now_et()
        today = current_time.date()

        for suffix, offset in (
            ("live_10", timedelta(minutes=10)),
            ("live_55", timedelta(minutes=55)),
            ("ghost_120", timedelta(minutes=120)),
        ):
            journey = TrainJourney(
                train_id=f"PATH_PWC_hoboken_{suffix}",
                journey_date=today,
                data_source="PATH",
                observation_type="OBSERVED",
                line_code="HOB-WTC",
                destination="Hoboken",
                origin_station_code="PWC",
                terminal_station_code="PHO",
                scheduled_departure=current_time + offset,
                first_seen_at=current_time - timedelta(minutes=20),
                last_updated_at=current_time - timedelta(minutes=1),
                update_count=5,
            )
            journey.stops = [
                JourneyStop(
                    station_code="PWC",
                    station_name="World Trade Center",
                    scheduled_departure=current_time + offset,
                    stop_sequence=0,
                    has_departed_station=False,
                )
            ]
            db_session.add(journey)
        await db_session.commit()

        cutoff = await service._get_path_cutoff_time(
            db_session, "PWC", current_time, today
        )

        expected = current_time + timedelta(minutes=57)
        print(f"current_time={current_time} cutoff={cutoff} expected={expected}")
        assert abs((cutoff - expected).total_seconds()) < 1, (
            f"Cutoff {cutoff} should be the +55 live train + 2 min buffer "
            f"({expected}); the +120 row must be ignored"
        )

    async def test_stale_row_does_not_set_horizon_for_fresh_station(
        self, db_session: AsyncSession
    ):
        """Freshness is per row, not per station.

        A stale ghost row (last collected 25 min ago, departing +40) sitting
        alongside a fresh row (collected now, departing +5) must not set the
        cutoff to +42. Checking only whether *some* row at the station is
        fresh would let it, re-creating #1724's blackout off a single
        abandoned journey — here it would suppress ~37 minutes of timetable.
        """
        service = DepartureService()
        current_time = now_et()
        today = current_time.date()

        stale_ghost = TrainJourney(
            train_id="PATH_PWC_hoboken_ghost",
            journey_date=today,
            data_source="PATH",
            observation_type="OBSERVED",
            line_code="HOB-33",
            destination="Hoboken",
            origin_station_code="PWC",
            terminal_station_code="PHO",
            scheduled_departure=current_time + timedelta(minutes=40),
            first_seen_at=current_time - timedelta(minutes=60),
            last_updated_at=current_time - timedelta(minutes=25),
            update_count=1,
        )
        stale_ghost.stops = [
            JourneyStop(
                station_code="PWC",
                station_name="World Trade Center",
                scheduled_departure=current_time + timedelta(minutes=40),
                stop_sequence=0,
                has_departed_station=False,
            )
        ]

        fresh = TrainJourney(
            train_id="PATH_PWC_hoboken_live",
            journey_date=today,
            data_source="PATH",
            observation_type="OBSERVED",
            line_code="HOB-33",
            destination="Hoboken",
            origin_station_code="PWC",
            terminal_station_code="PHO",
            scheduled_departure=current_time + timedelta(minutes=5),
            first_seen_at=current_time - timedelta(minutes=10),
            last_updated_at=current_time,
            update_count=1,
        )
        fresh.stops = [
            JourneyStop(
                station_code="PWC",
                station_name="World Trade Center",
                scheduled_departure=current_time + timedelta(minutes=5),
                stop_sequence=0,
                has_departed_station=False,
            )
        ]

        db_session.add(stale_ghost)
        db_session.add(fresh)
        await db_session.commit()

        cutoff = await service._get_path_cutoff_time(
            db_session, "PWC", current_time, today
        )

        # Horizon comes from the fresh row only: +5 + 2 min buffer.
        expected = current_time + timedelta(minutes=7)
        assert abs((cutoff - expected).total_seconds()) < 1
        # And emphatically not from the stale ghost.
        assert cutoff < current_time + timedelta(minutes=40)

    async def test_production_blackout_scenario_is_covered(
        self, db_session: AsyncSession
    ):
        """Reproduces the #1672 PWC → PNK board that reported this bug.

        At 09:23 ET the newest OBSERVED row was 09:28 and the next SCHEDULED
        rows were 09:49 / 10:00 — RidePATH's 09:33 train appeared as neither.
        The cutoff must now sit below that 09:33 timetable row so it is served.
        """
        service = DepartureService()
        current_time = now_et()
        today = current_time.date()

        # Newest observed departure ~5 min out, matching the reported board.
        observed = TrainJourney(
            train_id="PATH_PWC_newark_1785245340",
            journey_date=today,
            data_source="PATH",
            observation_type="OBSERVED",
            line_code="NWK-WTC",
            destination="Newark",
            origin_station_code="PWC",
            terminal_station_code="PNK",
            scheduled_departure=current_time + timedelta(minutes=5),
            first_seen_at=current_time - timedelta(minutes=10),
            last_updated_at=current_time - timedelta(minutes=1),
            update_count=1,
        )
        observed_stop = JourneyStop(
            station_code="PWC",
            station_name="World Trade Center",
            scheduled_departure=current_time + timedelta(minutes=5),
            stop_sequence=0,
            has_departed_station=False,
        )
        observed.stops = [observed_stop]
        db_session.add(observed)
        await db_session.commit()

        cutoff = await service._get_path_cutoff_time(
            db_session, "PWC", current_time, today
        )

        # The 09:33-equivalent timetable row (+10 min) must clear the cutoff.
        # Under the old floor the cutoff was +20, so it was suppressed and the
        # board jumped straight from +5 to the +26 scheduled row.
        assert current_time + timedelta(minutes=10) > cutoff
        # The already-observed +5 train is still suppressed, so it is not
        # listed twice.
        assert current_time + timedelta(minutes=5) < cutoff

    async def test_hide_departed_excludes_past_cancelled_trains(
        self, db_session: AsyncSession
    ):
        """Test that hide_departed=True excludes cancelled trains with past departures.

        Bug fix for issue #1107: Cancelled trains were appearing in both the
        upcoming departures (below the Now divider) and recent departures (above
        the Now divider). The fix ensures that the hide_departed carve-out for
        cancelled trains only applies to future-scheduled cancelled trains.
        """
        service = DepartureService()
        now = now_et()

        # 1. Cancelled train with PAST departure (30 min ago) — should NOT
        #    appear in upcoming departures when hide_departed=True
        past_cancelled = TrainJourney(
            train_id="9901",
            journey_date=now.date(),
            data_source="NJT",
            line_code="NE",
            line_name="Northeast Corridor",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            scheduled_departure=now - timedelta(minutes=30),
            first_seen_at=now - timedelta(hours=1),
            last_updated_at=now - timedelta(minutes=25),
            has_complete_journey=True,
            update_count=3,
            is_cancelled=True,
            cancellation_reason="Equipment issue",
        )
        past_cancelled_stop = JourneyStop(
            station_code="NY",
            station_name="New York Penn Station",
            scheduled_departure=now - timedelta(minutes=30),
            stop_sequence=0,
            has_departed_station=False,
        )
        past_cancelled_dest = JourneyStop(
            station_code="TR",
            station_name="Trenton",
            scheduled_arrival=now,
            stop_sequence=1,
        )
        past_cancelled.stops = [past_cancelled_stop, past_cancelled_dest]

        # 2. Cancelled train with FUTURE departure (1h from now) — should
        #    appear in upcoming departures even with hide_departed=True
        future_cancelled = TrainJourney(
            train_id="9902",
            journey_date=now.date(),
            data_source="NJT",
            line_code="NE",
            line_name="Northeast Corridor",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            scheduled_departure=now + timedelta(hours=1),
            first_seen_at=now - timedelta(minutes=10),
            last_updated_at=now - timedelta(minutes=5),
            has_complete_journey=True,
            update_count=2,
            is_cancelled=True,
            cancellation_reason="Crew shortage",
        )
        future_cancelled_stop = JourneyStop(
            station_code="NY",
            station_name="New York Penn Station",
            scheduled_departure=now + timedelta(hours=1),
            stop_sequence=0,
            has_departed_station=False,
        )
        future_cancelled_dest = JourneyStop(
            station_code="TR",
            station_name="Trenton",
            scheduled_arrival=now + timedelta(hours=2),
            stop_sequence=1,
        )
        future_cancelled.stops = [future_cancelled_stop, future_cancelled_dest]

        # 3. Normal upcoming train (1h 30m from now) — should always appear
        normal_train = TrainJourney(
            train_id="9903",
            journey_date=now.date(),
            data_source="NJT",
            line_code="NE",
            line_name="Northeast Corridor",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            scheduled_departure=now + timedelta(hours=1, minutes=30),
            first_seen_at=now - timedelta(minutes=5),
            last_updated_at=now,
            has_complete_journey=True,
            update_count=1,
        )
        normal_stop = JourneyStop(
            station_code="NY",
            station_name="New York Penn Station",
            scheduled_departure=now + timedelta(hours=1, minutes=30),
            stop_sequence=0,
            has_departed_station=False,
        )
        normal_dest = JourneyStop(
            station_code="TR",
            station_name="Trenton",
            scheduled_arrival=now + timedelta(hours=2, minutes=30),
            stop_sequence=1,
        )
        normal_train.stops = [normal_stop, normal_dest]

        db_session.add(past_cancelled)
        db_session.add(future_cancelled)
        db_session.add(normal_train)
        await db_session.commit()

        with patch("trackrat.services.departure.NJTransitClient") as mock_njt_client:
            mock_client = AsyncMock()
            mock_client.close = AsyncMock()
            mock_client.get_train_schedule_with_stops = AsyncMock(
                return_value={"ITEMS": []}
            )
            mock_njt_client.return_value = mock_client

            response = await service.get_departures(
                db=db_session,
                from_station="NY",
                to_station="TR",
                hide_departed=True,
            )

        train_ids = {d.train_id for d in response.departures}

        # Past-cancelled train should NOT appear (it belongs in recent-departures)
        assert "9901" not in train_ids, (
            "Cancelled train with past departure should not appear in upcoming "
            "departures when hide_departed=True — it causes duplication with "
            "the recent-departures list (issue #1107)"
        )

        # Future-cancelled train SHOULD appear (users need to see upcoming cancellations)
        assert "9902" in train_ids, (
            "Cancelled train with future departure should still appear in "
            "upcoming departures so users are informed of the cancellation"
        )

        # Normal train should appear
        assert "9903" in train_ids, "Normal upcoming train should appear"

        # Verify the future-cancelled train has is_cancelled flag
        future_cancelled_dep = next(
            d for d in response.departures if d.train_id == "9902"
        )
        assert future_cancelled_dep.is_cancelled is True
