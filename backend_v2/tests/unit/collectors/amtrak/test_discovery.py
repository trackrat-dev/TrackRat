"""
Unit tests for AmtrakDiscoveryCollector.

Tests train discovery logic, NYP filtering, and result formatting.
"""

import pytest
from datetime import datetime
from unittest.mock import AsyncMock, Mock

from structlog.testing import capture_logs

from trackrat.collectors.amtrak.client import AmtrakClient
from trackrat.collectors.amtrak.discovery import AmtrakDiscoveryCollector
from trackrat.models.api import AmtrakTrainData
from tests.fixtures.amtrak_api_responses import (
    AMTRAK_FULL_RESPONSE,
    EXPECTED_NYP_TRAIN_IDS,
    EXPECTED_MULTI_HUB_TRAIN_IDS,
)
from tests.factories.amtrak import (
    create_amtrak_station_data,
    create_amtrak_train_data,
    create_mock_amtrak_api_response,
)


class TestAmtrakDiscoveryCollector:
    """Test suite for AmtrakDiscoveryCollector."""

    @pytest.fixture
    def collector(self):
        """Create an AmtrakDiscoveryCollector instance for testing."""
        return AmtrakDiscoveryCollector()

    @pytest.fixture
    def mock_client(self):
        """Create a mock AmtrakClient."""
        mock_client = AsyncMock()
        return mock_client

    def _parse_response_to_objects(self, raw_response):
        """Helper to convert raw dict response to AmtrakTrainData objects."""
        parsed_response = {}
        for train_num, train_list in raw_response.items():
            parsed_response[train_num] = [
                AmtrakTrainData(**train_dict) for train_dict in train_list
            ]
        return parsed_response

    async def test_discover_trains_with_nyp_stops(self, collector, mock_client):
        """Test discovering trains that stop at discovery hubs (including NYP)."""
        parsed_response = self._parse_response_to_objects(AMTRAK_FULL_RESPONSE)
        mock_client.get_all_trains.return_value = parsed_response
        collector.client = mock_client

        result = await collector.discover_trains()

        # Should discover trains that serve any discovery hub (NYP, PHL, WAS, BOS, WIL)
        assert isinstance(result, list)
        assert len(result) == len(EXPECTED_MULTI_HUB_TRAIN_IDS)
        assert set(result) == set(EXPECTED_MULTI_HUB_TRAIN_IDS)

    async def test_discover_trains_filtering_non_hub(self, collector, mock_client):
        """Test that trains not serving discovery hubs are included if they serve hubs."""
        # Create response with mix of hub and non-hub trains
        raw_response = create_mock_amtrak_api_response(
            train_count=2,
            include_non_nyp_train=True,  # 2 hub trains + 1 train serving PHL
        )
        parsed_response = self._parse_response_to_objects(raw_response)
        mock_client.get_all_trains.return_value = parsed_response
        collector.client = mock_client

        result = await collector.discover_trains()

        # Should return all trains that serve discovery hubs (including 350-5 which serves PHL)
        assert len(result) == 3
        # Should include the PHL train (350-5) since PHL is now a discovery hub
        assert "350-5" in result

    async def test_discover_trains_empty_response(self, collector, mock_client):
        """Test handling of empty API response."""
        mock_client.get_all_trains.return_value = {}
        collector.client = mock_client

        result = await collector.discover_trains()

        assert result == []

    async def test_discover_trains_no_hub_trains(self, collector, mock_client):
        """Test when trains serve PHL (which is now a discovery hub)."""
        # Create response with only trains serving discovery hubs (like PHL)
        raw_response = create_mock_amtrak_api_response(
            train_count=0,
            include_non_nyp_train=True,  # This creates train 350-5 serving PHL
        )
        parsed_response = self._parse_response_to_objects(raw_response)
        mock_client.get_all_trains.return_value = parsed_response
        collector.client = mock_client

        result = await collector.discover_trains()

        # Should discover the train serving PHL (350-5) since PHL is now a discovery hub
        assert result == ["350-5"]

    async def test_discover_trains_api_error(self, collector, mock_client):
        """Upstream API errors must log and propagate (issue #1507 / #2129)."""
        mock_client.get_all_trains.side_effect = RuntimeError("API Error")
        collector.client = mock_client

        with capture_logs() as logs:
            with pytest.raises(RuntimeError, match="API Error"):
                await collector.discover_trains()

        error_entry = next(
            (
                entry
                for entry in logs
                if entry.get("event") == "amtrak_discovery_failed"
            ),
            None,
        )
        assert (
            error_entry is not None
        ), f"Expected 'amtrak_discovery_failed' event in {logs}"
        assert error_entry["error"] == "API Error"
        assert error_entry["error_type"] == "RuntimeError"

    async def test_run_propagates_api_error_and_closes_client(
        self, collector, mock_client
    ):
        """run() must propagate upstream errors while still closing the client."""
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client.get_all_trains.side_effect = RuntimeError("Amtraker 503")
        collector.client = mock_client

        with pytest.raises(RuntimeError, match="Amtraker 503"):
            await collector.run()

        mock_client.__aexit__.assert_awaited_once()

    async def test_discover_trains_skips_non_amtrak_providers(
        self, collector, mock_client
    ):
        """Non-Amtrak trains (VIA Rail / Brightline) are ignored even if stopping at a hub (#2127)."""
        amtrak_train = create_amtrak_train_data(
            train_id="2150-5", train_num="2150", stops_at_nyp=True
        )
        via_train = create_amtrak_train_data(
            train_id="v45-5", train_num="v45", stops_at_nyp=True
        ).model_copy(update={"provider": "Via", "providerShort": "VIA"})
        brightline_train = create_amtrak_train_data(
            train_id="701-5", train_num="701", stops_at_nyp=True
        ).model_copy(update={"provider": "Brightline", "providerShort": "BL"})

        mock_client.get_all_trains.return_value = {
            "2150": [amtrak_train],
            "v45": [via_train],
            "701": [brightline_train],
        }
        collector.client = mock_client

        result = await collector.discover_trains()

        assert result == ["2150-5"]

    async def test_discover_trains_propagates_empty_feed_error(
        self, collector, mock_client
    ):
        """AmtrakEmptyFeedError from the client propagates out of discover_trains (#2127/#2129)."""
        from trackrat.collectors.amtrak.client import AmtrakEmptyFeedError

        mock_client.get_all_trains.side_effect = AmtrakEmptyFeedError("empty")
        collector.client = mock_client

        with pytest.raises(AmtrakEmptyFeedError, match="empty"):
            await collector.discover_trains()

    def test_stops_at_any_hub_true(self, collector):
        """Test _stops_at_any_hub method returns True for trains serving hub stations."""
        train = create_amtrak_train_data(stops_at_nyp=True)
        result = collector._stops_at_any_hub(train)
        assert result is True

    def test_stops_at_any_hub_false(self, collector):
        """Test _stops_at_any_hub method returns False for trains not serving hub stations."""
        # Use non-existent station codes that are definitely not in DISCOVERY_HUBS
        non_hub_stations = [
            create_amtrak_station_data(code="XYZ", name="Fake Station 1"),
            create_amtrak_station_data(code="ABC", name="Fake Station 2"),
        ]
        train = create_amtrak_train_data(stations=non_hub_stations)
        result = collector._stops_at_any_hub(train)
        assert result is False

    def test_stops_at_any_hub_empty_stations(self, collector):
        """Test _stops_at_any_hub method with train having no stations."""
        train = create_amtrak_train_data(stations=[])
        result = collector._stops_at_any_hub(train)
        assert result is False

    def test_stops_at_any_hub_empire_train_past_nyp(self, collector):
        """An Empire Service train mid-journey (NYP already departed and
        trimmed from train.stations by the Amtraker /v3/trains feed) must
        still be discovered via its remaining upstate-NY stops. Regression
        test for #1230."""
        empire_remaining_stops = [
            create_amtrak_station_data(
                name="Albany-Rensselaer", code="ALB", status="Enroute"
            ),
            create_amtrak_station_data(
                name="Schenectady", code="SDY", status="Enroute"
            ),
            create_amtrak_station_data(
                name="Amsterdam", code="AMS", status="Enroute"
            ),
        ]
        train = create_amtrak_train_data(
            train_num="284", route="Empire Service", stations=empire_remaining_stops
        )
        assert collector._stops_at_any_hub(train) is True

    async def test_run_method_interface(self, collector, mock_client):
        """Test the run method interface."""
        parsed_response = self._parse_response_to_objects(AMTRAK_FULL_RESPONSE)
        mock_client.get_all_trains.return_value = parsed_response
        collector.client = mock_client

        result = await collector.run()

        # Should return expected result structure
        assert isinstance(result, dict)
        assert "discovered_trains" in result
        assert "train_ids" in result
        assert "data_source" in result
        assert result["data_source"] == "AMTRAK"
        assert result["discovered_trains"] == len(EXPECTED_MULTI_HUB_TRAIN_IDS)
        assert set(result["train_ids"]) == set(EXPECTED_MULTI_HUB_TRAIN_IDS)

    async def test_logging_discovery_results(self, collector, mock_client, caplog):
        """Test that discovery results are logged."""
        from structlog.testing import LogCapture
        import structlog

        # Use structlog's testing capability
        cap = LogCapture()
        structlog.configure(processors=[cap])

        parsed_response = self._parse_response_to_objects(AMTRAK_FULL_RESPONSE)
        mock_client.get_all_trains.return_value = parsed_response
        collector.client = mock_client

        await collector.discover_trains()

        # Should log discovery completion with count
        assert len(cap.entries) > 0, "Expected log entries"
        completion_entry = next(
            (
                entry
                for entry in cap.entries
                if entry.get("event") == "amtrak_discovery_complete"
            ),
            None,
        )
        assert (
            completion_entry is not None
        ), f"Expected 'amtrak_discovery_complete' event in {cap.entries}"
        assert completion_entry["discovered_count"] == len(EXPECTED_MULTI_HUB_TRAIN_IDS)

    async def test_logging_discovered_trains(self, collector, mock_client, caplog):
        """Test that individual discovered trains are logged."""
        from structlog.testing import LogCapture
        import structlog

        # Use structlog's testing capability
        cap = LogCapture()
        structlog.configure(processors=[cap])

        parsed_response = self._parse_response_to_objects(AMTRAK_FULL_RESPONSE)
        mock_client.get_all_trains.return_value = parsed_response
        collector.client = mock_client

        await collector.discover_trains()

        # Should log each discovered train (debug level)
        train_entries = [
            entry
            for entry in cap.entries
            if entry.get("event") == "discovered_amtrak_train"
        ]
        assert (
            len(train_entries) > 0
        ), f"Expected 'discovered_amtrak_train' events in {cap.entries}"
        # Should include train details - check for a specific train
        train_2150 = next(
            (entry for entry in train_entries if entry.get("train_id") == "2150-5"),
            None,
        )
        assert train_2150 is not None, f"Expected train 2150-5 in {train_entries}"
        assert train_2150["route"] == "Acela"

    async def test_unique_train_ids(self, collector, mock_client):
        """Test that duplicate train IDs are handled correctly."""
        # Create response with duplicate trains - already as objects
        duplicate_response = {
            "2150": [
                create_amtrak_train_data(train_num="2150", train_id="2150-5"),
                create_amtrak_train_data(
                    train_num="2150", train_id="2150-5"
                ),  # Duplicate
            ]
        }
        mock_client.get_all_trains.return_value = duplicate_response
        collector.client = mock_client

        result = await collector.discover_trains()

        # Should include duplicates if they're in the data (API responsibility)
        # This tests that our code doesn't modify the API response structure
        assert len(result) == 2
        assert result[0] == result[1] == "2150-5"

    async def test_mixed_train_types(self, collector, mock_client):
        """Test discovery with different train types (Acela, Regional, etc.)."""
        mixed_response = {
            "2150": [
                create_amtrak_train_data(
                    train_num="2150", route="Acela", stops_at_nyp=True
                )
            ],
            "141": [
                create_amtrak_train_data(
                    train_num="141", route="Northeast Regional", stops_at_nyp=True
                )
            ],
            "280": [
                create_amtrak_train_data(
                    train_num="280", route="Empire Service", stops_at_nyp=True
                )
            ],
        }
        mock_client.get_all_trains.return_value = mixed_response
        collector.client = mock_client

        result = await collector.discover_trains()

        # Should discover all train types that serve NYP
        assert len(result) == 3
        assert "2150-5" in result
        assert "141-5" in result
        assert "280-5" in result

    async def test_client_context_manager_usage(self, collector, mock_client):
        """Test that the run method uses client context manager."""
        parsed_response = self._parse_response_to_objects(AMTRAK_FULL_RESPONSE)
        mock_client.get_all_trains.return_value = parsed_response
        collector.client = mock_client

        # Mock the context manager
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=None)

        result = await collector.run()

        # Should have used the context manager
        mock_client.__aenter__.assert_called_once()
        mock_client.__aexit__.assert_called_once()

        # Should have correct result
        assert result["discovered_trains"] > 0

    def test_unmapped_stations_reports_stops_the_collector_would_drop(self, collector):
        """Stops missing from AMTRAK_TO_INTERNAL_STATION_MAP are silently dropped
        by the journey collector, so discovery must name them (issue #1866:
        Bridgeport was keyed under "BPT" while the feed sends "BRP", and
        disappeared from every NEC train with no log line anywhere)."""
        nec_train = create_amtrak_train_data(
            train_num="93",
            route="Northeast Regional",
            stations=[
                create_amtrak_station_data(name="Boston South Station", code="BOS"),
                create_amtrak_station_data(name="Bridgeport", code="BRP"),
                create_amtrak_station_data(name="Not A Station", code="ZZQ"),
                create_amtrak_station_data(name="New York Penn Station", code="NYP"),
            ],
        )
        empire_train = create_amtrak_train_data(
            train_num="284",
            route="Empire Service",
            stations=[
                create_amtrak_station_data(name="Albany-Rensselaer", code="ALB"),
                create_amtrak_station_data(name="Also Not A Station", code="AAQ"),
                create_amtrak_station_data(name="Not A Station", code="ZZQ"),
            ],
        )

        unmapped = collector._unmapped_stations([nec_train, empire_train])

        assert unmapped == {
            "AAQ": "Also Not A Station",
            "ZZQ": "Not A Station",
        }, f"Expected only the two fake codes, deduplicated across trains: {unmapped}"
        assert list(unmapped) == sorted(unmapped), f"Codes not sorted: {list(unmapped)}"

    def test_unmapped_stations_empty_for_fully_mapped_trains(self, collector):
        """A train whose every stop is mapped yields no warning payload."""
        train = create_amtrak_train_data(stops_at_nyp=True)
        assert collector._unmapped_stations([train]) == {}
        assert collector._unmapped_stations([]) == {}

    @staticmethod
    def _client_serving(trains_by_num):
        """A real AmtrakClient holding a just-fetched feed in its cache, so
        discover_trains runs end to end without a network call or a mock."""
        client = AmtrakClient()
        client._cache = trains_by_num
        client._cache_time = datetime.now()
        return client

    async def test_discovery_warns_about_unmapped_stations(self, collector):
        """discover_trains logs amtrak_unmapped_stations once per run, naming
        each unmapped stop on the trains it discovered."""
        hub_train = create_amtrak_train_data(
            train_num="93",
            stations=[
                create_amtrak_station_data(name="New York Penn Station", code="NYP"),
                create_amtrak_station_data(name="Not A Station", code="ZZQ"),
            ],
        )
        collector.client = self._client_serving({"93": [hub_train]})

        with capture_logs() as captured:
            result = await collector.discover_trains()

        assert result == ["93-5"]
        warnings = [e for e in captured if e["event"] == "amtrak_unmapped_stations"]
        assert len(warnings) == 1, f"Expected one warning, got: {captured}"
        assert warnings[0]["log_level"] == "warning"
        assert warnings[0]["stations"] == {"ZZQ": "Not A Station"}

    async def test_discovery_does_not_warn_when_all_stops_are_mapped(self, collector):
        """No warning when every stop on every discovered train is mapped, and
        none for undiscovered trains (e.g. VIA Rail trains, whose Canadian stops
        TrackRat does not track, never pass a discovery hub)."""
        via_train = create_amtrak_train_data(
            train_num="VIA65",
            stations=[
                create_amtrak_station_data(name="Ottawa", code="OTTW"),
                create_amtrak_station_data(name="Toronto Union", code="TRTO"),
            ],
        )
        collector.client = self._client_serving(
            {
                "2150": [create_amtrak_train_data(stops_at_nyp=True)],
                "VIA65": [via_train],
            }
        )

        with capture_logs() as captured:
            result = await collector.discover_trains()

        assert result == ["2150-5"]
        warnings = [e for e in captured if e["event"] == "amtrak_unmapped_stations"]
        assert warnings == [], f"Unexpected unmapped-station warning: {warnings}"
