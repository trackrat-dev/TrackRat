"""
Unit tests for PathCollector.

Tests unified PATH train discovery and journey update logic.
"""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from trackrat.collectors.path.collector import (
    PathCollector,
    _assign_arrivals_to_journeys,
    _build_train_candidate,
    _cluster_sightings,
    _expected_stop_time,
    _generate_path_train_id,
    _get_destination_station_from_headsign,
    _get_line_info_from_headsign,
    _headsign_matches_station,
    _infer_origin_station,
    _match_in_order,
    _normalize_headsign,
    _normalize_line_color,
    _projected_pass_time,
)
from trackrat.collectors.path.ridepath_client import PathArrival
from trackrat.config.stations.path import get_path_route_and_stops
from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.utils.time import normalize_to_et, now_et

# =============================================================================
# HELPER FUNCTION TESTS
# =============================================================================


class TestGeneratePathTrainId:
    """Tests for the train ID generation function."""

    def test_generates_correct_format(self):
        """Test train ID has correct format: PATH_<origin>_<dest>_<timestamp>."""
        dt = datetime(2026, 1, 19, 10, 30, 0)
        result = _generate_path_train_id("PHO", "33rd Street", dt)

        assert result.startswith("PATH_PHO_")
        assert "33rdstree" in result
        assert str(int(dt.timestamp())) in result

    def test_handles_none_departure_time(self):
        """Test handling of None departure time."""
        result = _generate_path_train_id("PHO", "Hoboken", None)
        assert result == "PATH_PHO_hoboken_0"

    def test_truncates_long_headsign(self):
        """Test long headsign is truncated."""
        dt = datetime(2026, 1, 19, 10, 30, 0)
        result = _generate_path_train_id("PWC", "World Trade Center via Newport", dt)
        assert "worldtrad" in result

    def test_different_origins_produce_different_ids(self):
        """Test same headsign from different origins produces different IDs."""
        dt = datetime(2026, 1, 19, 10, 30, 0)
        id1 = _generate_path_train_id("PHO", "33rd Street", dt)
        id2 = _generate_path_train_id("PJS", "33rd Street", dt)
        assert id1 != id2

    def test_sub_minute_differences_produce_same_id(self):
        """Departure times within the same minute should produce the same ID.

        The RidePATH API only provides integer-minute precision. Back-calculating
        origin departure from different stations can produce sub-minute differences
        due to the API's last_updated timestamp. Rounding prevents duplicate
        journey records for the same physical train.
        """
        dt1 = datetime(2026, 1, 19, 10, 30, 5)
        dt2 = datetime(2026, 1, 19, 10, 30, 25)
        id1 = _generate_path_train_id("PHO", "33rd Street", dt1)
        id2 = _generate_path_train_id("PHO", "33rd Street", dt2)
        assert (
            id1 == id2
        ), f"Sub-minute difference should produce same ID: {id1} vs {id2}"

    def test_rounding_crosses_minute_boundary(self):
        """Departure at :45 seconds should round up to the next minute."""
        dt1 = datetime(2026, 1, 19, 10, 30, 45)
        dt2 = datetime(2026, 1, 19, 10, 31, 10)
        id1 = _generate_path_train_id("PHO", "33rd Street", dt1)
        id2 = _generate_path_train_id("PHO", "33rd Street", dt2)
        assert (
            id1 == id2
        ), f"45s rounds up, 10s rounds down — both to :31: {id1} vs {id2}"

    def test_five_minute_difference_produces_different_ids(self):
        """Departure times 5+ minutes apart should still produce different IDs."""
        dt1 = datetime(2026, 1, 19, 10, 30, 0)
        dt2 = datetime(2026, 1, 19, 10, 35, 0)
        id1 = _generate_path_train_id("PHO", "33rd Street", dt1)
        id2 = _generate_path_train_id("PHO", "33rd Street", dt2)
        assert id1 != id2, "5-minute difference should produce different IDs"


class TestGetLineInfoFromHeadsign:
    """Tests for line info extraction from headsign."""

    def test_hoboken_headsign(self):
        """Test Hoboken destination returns HOB-33 line."""
        code, name, color = _get_line_info_from_headsign("Hoboken")
        assert code == "HOB-33"
        assert "Hoboken" in name

    def test_33rd_street_headsign(self):
        """Test 33rd Street destination returns HOB-33 line."""
        code, name, color = _get_line_info_from_headsign("33rd Street")
        assert code == "HOB-33"

    def test_wtc_headsign(self):
        """Test WTC destination returns NWK-WTC line."""
        code, name, color = _get_line_info_from_headsign("World Trade Center")
        assert code == "NWK-WTC"

    def test_newark_headsign(self):
        """Test Newark destination returns NWK-WTC line."""
        code, name, color = _get_line_info_from_headsign("Newark")
        assert code == "NWK-WTC"

    def test_journal_square_headsign(self):
        """Test Journal Square destination returns JSQ-33 line."""
        code, name, color = _get_line_info_from_headsign("Journal Square")
        assert code == "JSQ-33"

    def test_33rd_street_via_hoboken_headsign(self):
        """Test '33rd Street via Hoboken' returns JSQ-33H line, not HOB-33."""
        code, name, color = _get_line_info_from_headsign("33rd Street via Hoboken")
        assert code == "JSQ-33H", f"Expected JSQ-33H but got {code}"
        assert "via Hoboken" in name
        assert color == "#ff9900"

    def test_journal_square_via_hoboken_headsign(self):
        """Test 'Journal Square via Hoboken' returns JSQ-33H line, not HOB-33."""
        code, name, color = _get_line_info_from_headsign("Journal Square via Hoboken")
        assert code == "JSQ-33H", f"Expected JSQ-33H but got {code}"
        assert "via Hoboken" in name

    def test_plain_hoboken_still_hob33(self):
        """Test plain 'Hoboken' still returns HOB-33 (not affected by via hoboken entry)."""
        code, name, color = _get_line_info_from_headsign("Hoboken")
        assert code == "HOB-33", f"Expected HOB-33 but got {code}"

    def test_unknown_headsign_fallback(self):
        """Test unknown headsign returns generic PATH line."""
        code, name, color = _get_line_info_from_headsign("Unknown Destination")
        assert code == "PATH"
        assert "Unknown Destination" in name


class TestGetDestinationStationFromHeadsign:
    """Tests for destination station extraction using substring matching."""

    def test_journal_square_via_hoboken(self):
        """Test 'Journal Square via Hoboken' matches to PJS (not PHO)."""
        result = _get_destination_station_from_headsign("Journal Square via Hoboken")
        assert result == "PJS"

    def test_33rd_street_via_hoboken(self):
        """Test '33rd Street via Hoboken' matches to P33 (not PHO)."""
        result = _get_destination_station_from_headsign("33rd Street via Hoboken")
        assert result == "P33"

    def test_journal_square_simple(self):
        """Test simple 'Journal Square' matches to PJS."""
        result = _get_destination_station_from_headsign("Journal Square")
        assert result == "PJS"

    def test_hoboken(self):
        """Test 'Hoboken' matches to PHO."""
        result = _get_destination_station_from_headsign("Hoboken")
        assert result == "PHO"

    def test_world_trade_center(self):
        """Test 'World Trade Center' matches to PWC."""
        result = _get_destination_station_from_headsign("World Trade Center")
        assert result == "PWC"

    def test_33rd_street(self):
        """Test '33rd Street' matches to P33."""
        result = _get_destination_station_from_headsign("33rd Street")
        assert result == "P33"

    def test_newark(self):
        """Test 'Newark' matches to PNK."""
        result = _get_destination_station_from_headsign("Newark")
        assert result == "PNK"

    def test_case_insensitive(self):
        """Test matching is case insensitive."""
        assert _get_destination_station_from_headsign("JOURNAL SQUARE") == "PJS"
        assert _get_destination_station_from_headsign("hoboken") == "PHO"

    def test_unknown_headsign(self):
        """Test unknown headsign returns None."""
        assert _get_destination_station_from_headsign("Unknown Destination") is None

    def test_empty_headsign(self):
        """Test empty/None headsign returns None."""
        assert _get_destination_station_from_headsign("") is None
        assert _get_destination_station_from_headsign(None) is None


class TestHeadsignMatchesStation:
    """Tests for the headsign matching function."""

    def test_matches_33rd_street(self):
        """Test headsign matching for 33rd Street station."""
        assert _headsign_matches_station("33rd Street", "P33") is True
        assert _headsign_matches_station("33rd St", "P33") is True

    def test_matches_hoboken(self):
        """Test headsign matching for Hoboken station."""
        assert _headsign_matches_station("Hoboken", "PHO") is True
        assert _headsign_matches_station("HOBOKEN", "PHO") is True

    def test_matches_wtc(self):
        """Test headsign matching for World Trade Center station."""
        assert _headsign_matches_station("World Trade Center", "PWC") is True
        assert _headsign_matches_station("WTC", "PWC") is True

    def test_via_hoboken_does_not_match_hoboken_station(self):
        """Test 'via Hoboken' headsigns do NOT match Hoboken station."""
        # This is critical - trains "via Hoboken" are NOT arriving at Hoboken
        assert _headsign_matches_station("33rd Street via Hoboken", "PHO") is False
        assert _headsign_matches_station("Journal Square via Hoboken", "PHO") is False

    def test_no_match_different_destination(self):
        """Test headsign does not match wrong station."""
        assert _headsign_matches_station("Hoboken", "P33") is False
        assert _headsign_matches_station("33rd Street", "PHO") is False
        assert _headsign_matches_station("Newark", "PWC") is False

    def test_no_match_empty_headsign(self):
        """Test empty headsign returns False."""
        assert _headsign_matches_station("", "P33") is False
        assert _headsign_matches_station(None, "P33") is False


class TestNormalizeHeadsign:
    """Tests for headsign normalization."""

    def test_world_trade_center_variations(self):
        """Test WTC headsign normalization."""
        assert _normalize_headsign("World Trade Center") == "world_trade_center"
        assert _normalize_headsign("world trade center") == "world_trade_center"
        assert _normalize_headsign("WTC") == "world_trade_center"
        assert _normalize_headsign("wtc") == "world_trade_center"

    def test_33rd_street_variations(self):
        """Test 33rd Street headsign normalization."""
        assert _normalize_headsign("33rd Street") == "33rd_street"
        assert _normalize_headsign("33rd Street via Hoboken") == "33rd_street"
        assert _normalize_headsign("33 St") == "33rd_street"

    def test_journal_square_via_hoboken(self):
        """Test 'Journal Square via Hoboken' normalizes to journal_square, not hoboken."""
        result = _normalize_headsign("Journal Square via Hoboken")
        assert result == "journal_square", f"Expected journal_square but got {result}"

    def test_terminal_stations(self):
        """Test terminal station headsign normalization."""
        assert _normalize_headsign("Hoboken") == "hoboken"
        assert _normalize_headsign("Newark") == "newark"
        assert _normalize_headsign("Journal Square") == "journal_square"

    def test_empty_headsign(self):
        """Test empty headsign handling."""
        assert _normalize_headsign("") == ""
        assert _normalize_headsign(None) == ""

    def test_unknown_headsign(self):
        """Test unknown headsign passes through normalized."""
        assert (
            _normalize_headsign("Some Unknown Destination")
            == "some_unknown_destination"
        )


class TestInferOriginStation:
    """Tests for origin station inference for mid-route discovery."""

    def test_terminus_discovery_returns_current_station(self):
        """Test that discovery at terminus returns same station as origin."""
        # At Hoboken, train going to 33rd Street - origin IS Hoboken
        result = _infer_origin_station("PHO", "P33")
        assert result == "PHO"

    def test_mid_route_nwk_wtc_from_grove_street(self):
        """Test inferring Newark origin when train seen at Grove Street going to WTC."""
        # NWK-WTC route: PNK → PHR → PJS → PGR → PEX → PWC
        # Seen at Grove Street (PGR), going to WTC (PWC) → origin is Newark (PNK)
        result = _infer_origin_station("PGR", "PWC")
        assert result == "PNK"

    def test_mid_route_nwk_wtc_from_journal_square(self):
        """Test inferring Newark origin when train seen at Journal Square going to WTC."""
        # NWK-WTC route: PNK → PHR → PJS → PGR → PEX → PWC
        # Seen at Journal Square (PJS), going to WTC (PWC) → origin is Newark (PNK)
        result = _infer_origin_station("PJS", "PWC")
        assert result == "PNK"

    def test_mid_route_jsq_33_from_newport(self):
        """Test inferring Journal Square origin when train seen at Newport going to 33rd."""
        # JSQ-33 route: PJS → PGR → PNP → PCH → P9S → P14 → P23 → P33
        # Seen at Newport (PNP), going to 33rd (P33) → origin is Journal Square (PJS)
        result = _infer_origin_station("PNP", "P33")
        # Could be JSQ-33 (PJS) or HOB-33 (PHO) - both go through Newport to 33rd
        # Should pick the one where Newport is closest to start (more complete journey)
        # HOB-33: PHO(0) → PCH(1) → P9S(2) → P14(3) → P23(4) → P33(5) - Newport NOT in this route!
        # JSQ-33: PJS(0) → PGR(1) → PNP(2) → PCH(3) → ... - Newport at index 2
        # JSQ-33-HOB: PJS(0) → PGR(1) → PNP(2) → PHO(3) → ... - Newport at index 2
        # So origin should be PJS
        assert result == "PJS"

    def test_mid_route_hob_wtc_from_newport(self):
        """Test inferring Hoboken origin when train seen at Newport going to WTC."""
        # HOB-WTC route: PHO → PNP → PEX → PWC
        # Seen at Newport (PNP), going to WTC (PWC) → origin is Hoboken (PHO)
        result = _infer_origin_station("PNP", "PWC")
        # Could be HOB-WTC (PHO) or NWK-WTC (PNK)
        # HOB-WTC: PHO(0) → PNP(1) → PEX(2) → PWC(3) - Newport at index 1
        # NWK-WTC: PNK(0) → PHR(1) → PJS(2) → PGR(3) → PEX(4) → PWC(5) - Newport NOT in this route!
        # So origin should be PHO
        assert result == "PHO"

    def test_mid_route_christopher_to_33rd(self):
        """Test inferring origin when train seen at Christopher Street going to 33rd."""
        # Could be HOB-33: PHO(0) → PCH(1) → ... → P33(5)
        # Or JSQ-33: PJS(0) → PGR(1) → PNP(2) → PCH(3) → ... → P33(7)
        # Christopher St at index 1 in HOB-33, index 3 in JSQ-33
        # Should pick HOB-33 (PHO) since Christopher is closer to start
        result = _infer_origin_station("PCH", "P33")
        assert result == "PHO"

    def test_no_matching_route_returns_current_station(self):
        """Test that when no route matches, returns current station as fallback."""
        # No route goes from P33 to PNK (would be reverse direction)
        result = _infer_origin_station("P33", "PNK")
        # P33 to PNK doesn't exist as a forward route - return current station
        assert result == "P33"

    def test_same_station_returns_same(self):
        """Test edge case where current and destination are same."""
        result = _infer_origin_station("PHO", "PHO")
        assert result == "PHO"

    def test_harrison_to_newark_prefers_full_route_over_shuttle(self):
        """Test that NWK-WTC route is preferred over NWK-HAR shuttle for Harrison→Newark.

        NWK-WTC reversed: [PWC, PEX, PGR, PJS, PHR, PNK] - PHR at idx 4
        NWK-HAR reversed: [PHR, PNK] - PHR at idx 0

        The shuttle [PNK, PHR] is a strict subset of the NWK-WTC route
        [PNK, PHR, PJS, PGR, PEX, PWC]. The subset filter should eliminate the
        shuttle so the full NWK-WTC route is selected, giving origin=PWC (World
        Trade Center) and a complete 6-stop journey.
        """
        result = _infer_origin_station("PHR", "PNK")
        assert result == "PWC"

    def test_harrison_to_wtc_uses_nwk_wtc_route(self):
        """Test that Harrison going to WTC correctly infers Newark as origin."""
        # NWK-WTC route: PNK → PHR → PJS → PGR → PEX → PWC
        # Harrison (PHR) at index 1, forward direction → origin is PNK
        result = _infer_origin_station("PHR", "PWC")
        assert result == "PNK"

    def test_hoboken_to_33rd_with_orange_color_infers_jsq_origin(self):
        """Test that JSQ-33H train at Hoboken is correctly identified via orange color.

        Bug fix: Without color, _infer_origin_station("PHO", "P33") returns PHO
        (HOB-33 route) because PHO is at index 0 in HOB-33 but index 3 in JSQ-33H.
        With orange color (FF9900), JSQ-33H is correctly selected → origin = PJS.
        """
        # Orange = JSQ-33H (route 1024), not HOB-33 (route 859, blue #4d92fb)
        result = _infer_origin_station("PHO", "P33", line_color="FF9900")
        assert result == "PJS", (
            f"Expected PJS (JSQ-33H origin) but got {result}. "
            "Orange color should disambiguate JSQ-33H from HOB-33 at Hoboken."
        )

    def test_hoboken_to_33rd_with_blue_color_infers_hoboken_origin(self):
        """Test that HOB-33 train at Hoboken is correctly identified via blue color.

        Blue (#4d92fb) = HOB-33 (route 859). Origin should be PHO (Hoboken).
        """
        result = _infer_origin_station("PHO", "P33", line_color="4D92FB")
        assert result == "PHO", (
            f"Expected PHO (HOB-33 origin) but got {result}. "
            "Blue color should select HOB-33 route."
        )

    def test_hoboken_to_33rd_without_color_backward_compat(self):
        """Test that without color, existing behavior is preserved."""
        # Without color, HOB-33 wins (PHO at index 0 beats JSQ-33H at index 3)
        result = _infer_origin_station("PHO", "P33")
        assert result == "PHO"

    def test_color_disambiguation_with_hash_prefix(self):
        """Test color matching works with # prefix."""
        result = _infer_origin_station("PHO", "P33", line_color="#ff9900")
        assert result == "PJS"

    def test_color_disambiguation_with_comma_separated(self):
        """Test color matching works with comma-separated multi-color values."""
        # API sometimes returns "4D92FB,FF9900" — first color used
        result = _infer_origin_station("PHO", "P33", line_color="4D92FB,FF9900")
        assert result == "PHO", "First color (blue) should select HOB-33"

    def test_christopher_to_33rd_with_orange_color_infers_jsq(self):
        """Test JSQ-33H train at Christopher St with orange color → PJS origin.

        Christopher St (PCH) is in HOB-33 (idx 1), JSQ-33 (idx 3), and JSQ-33H (idx 4).
        Orange color filters to JSQ-33 and JSQ-33H; JSQ-33H has more stops → PJS.
        """
        result = _infer_origin_station("PCH", "P33", line_color="FF9900")
        assert result == "PJS"


class TestNormalizeLineColor:
    """Tests for _normalize_line_color helper."""

    def test_bare_hex(self):
        assert _normalize_line_color("D93A30") == "#d93a30"

    def test_with_hash(self):
        assert _normalize_line_color("#FF9900") == "#ff9900"

    def test_comma_separated_takes_first(self):
        assert _normalize_line_color("4D92FB,FF9900") == "#4d92fb"

    def test_whitespace_stripped(self):
        assert _normalize_line_color(" D93A30 ") == "#d93a30"


class TestGetPathRouteAndStopsColorDisambiguation:
    """Tests for get_path_route_and_stops with line_color disambiguation."""

    def test_pjs_to_p33_without_color_returns_longest_route(self):
        """PJS→P33 matches JSQ-33 (861) and JSQ-33H (1024). Without color,
        should prefer longest route (JSQ-33H has 9 stops vs JSQ-33's 8)."""
        result = get_path_route_and_stops("PJS", "P33")
        assert result is not None
        route_id, stops = result
        # Should prefer JSQ-33H (1024) — longer route
        assert route_id == "1024", (
            f"Expected route 1024 (JSQ-33H, 9 stops) but got {route_id}. "
            "Longest route should be preferred when ambiguous."
        )
        assert "PHO" in stops, "JSQ-33H route should include Hoboken"

    def test_pjs_to_p33_with_orange_color(self):
        """PJS→P33 with orange color — both JSQ-33 and JSQ-33H are orange,
        so longest route (JSQ-33H) should be selected."""
        result = get_path_route_and_stops("PJS", "P33", line_color="FF9900")
        assert result is not None
        route_id, stops = result
        assert route_id == "1024", "Orange color + longest-route should select JSQ-33H"

    def test_pho_to_p33_with_blue_color(self):
        """PHO→P33 with blue color should select HOB-33 (859)."""
        result = get_path_route_and_stops("PHO", "P33", line_color="4D92FB")
        assert result is not None
        route_id, stops = result
        assert route_id == "859", "Blue color should select HOB-33"
        assert stops[0] == "PHO"
        assert stops[-1] == "P33"

    def test_pho_to_p33_with_orange_color(self):
        """PHO→P33 with orange color should select JSQ-33H (1024), not HOB-33."""
        result = get_path_route_and_stops("PHO", "P33", line_color="FF9900")
        assert result is not None
        route_id, stops = result
        assert route_id == "1024", (
            f"Expected route 1024 (JSQ-33H) but got {route_id}. "
            "Orange color should filter out HOB-33 (blue)."
        )
        # Stops should be from PHO to P33 (subset of JSQ-33H)
        assert stops[0] == "PHO"
        assert stops[-1] == "P33"

    def test_nwk_wtc_unaffected_by_color(self):
        """NWK-WTC route has no ambiguity — color should not change result."""
        result_no_color = get_path_route_and_stops("PNK", "PWC")
        result_with_color = get_path_route_and_stops("PNK", "PWC", line_color="D93A30")
        assert result_no_color is not None
        assert result_with_color is not None
        assert result_no_color[0] == result_with_color[0] == "862"

    def test_backward_compat_no_color(self):
        """All existing routes still resolve without color parameter."""
        # HOB-33
        result = get_path_route_and_stops("PHO", "P33")
        assert result is not None

        # NWK-WTC
        result = get_path_route_and_stops("PNK", "PWC")
        assert result is not None

        # HOB-WTC
        result = get_path_route_and_stops("PHO", "PWC")
        assert result is not None


# =============================================================================
# PATH COLLECTOR TESTS
# =============================================================================


class TestPathCollector:
    """Tests for PathCollector."""

    @pytest.fixture
    def mock_client(self):
        """Create a mock RidePathClient."""
        client = AsyncMock()
        client.close = AsyncMock()
        return client

    @pytest.fixture
    def collector(self, mock_client):
        """Create a PathCollector with mock client."""
        return PathCollector(client=mock_client)

    def test_initialization_with_client(self, mock_client):
        """Test collector initializes with provided client."""
        collector = PathCollector(client=mock_client)
        assert collector.client is mock_client
        assert collector._owns_client is False

    def test_initialization_without_client(self):
        """Test collector creates its own client when none provided."""
        with patch("trackrat.collectors.path.collector.RidePathClient") as MockClient:
            collector = PathCollector()
            MockClient.assert_called_once()
            assert collector._owns_client is True

    @pytest.mark.asyncio
    async def test_run_returns_summary(self, collector, mock_client):
        """Test run method returns proper summary structure."""
        mock_client.get_all_arrivals.return_value = []

        with patch(
            "trackrat.collectors.path.collector.get_session"
        ) as mock_get_session:
            mock_session = AsyncMock()
            mock_session.commit = AsyncMock()

            mock_scalars_result = MagicMock()
            mock_scalars_result.all.return_value = []
            mock_session.scalars = AsyncMock(return_value=mock_scalars_result)

            mock_get_session.return_value.__aenter__ = AsyncMock(
                return_value=mock_session
            )
            mock_get_session.return_value.__aexit__ = AsyncMock(return_value=None)

            result = await collector.run()

        assert isinstance(result, dict)
        assert result["data_source"] == "PATH"
        assert "arrivals_fetched" in result
        assert "new_journeys" in result
        assert "updated" in result
        assert "completed" in result

    @pytest.mark.asyncio
    async def test_run_closes_owned_client(self, mock_client):
        """Test run method closes client when collector owns it."""
        collector = PathCollector(client=mock_client)
        collector._owns_client = True
        mock_client.get_all_arrivals.return_value = []

        with patch(
            "trackrat.collectors.path.collector.get_session"
        ) as mock_get_session:
            mock_session = AsyncMock()
            mock_session.commit = AsyncMock()
            mock_scalars_result = MagicMock()
            mock_scalars_result.all.return_value = []
            mock_session.scalars = AsyncMock(return_value=mock_scalars_result)

            mock_get_session.return_value.__aenter__ = AsyncMock(
                return_value=mock_session
            )
            mock_get_session.return_value.__aexit__ = AsyncMock(return_value=None)

            await collector.run()

        mock_client.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_run_does_not_close_external_client(self, collector, mock_client):
        """Test run method does not close externally provided client."""
        mock_client.get_all_arrivals.return_value = []

        with patch(
            "trackrat.collectors.path.collector.get_session"
        ) as mock_get_session:
            mock_session = AsyncMock()
            mock_session.commit = AsyncMock()
            mock_scalars_result = MagicMock()
            mock_scalars_result.all.return_value = []
            mock_session.scalars = AsyncMock(return_value=mock_scalars_result)

            mock_get_session.return_value.__aenter__ = AsyncMock(
                return_value=mock_session
            )
            mock_get_session.return_value.__aexit__ = AsyncMock(return_value=None)

            await collector.run()

        mock_client.close.assert_not_called()


# =============================================================================
# DISCOVERY PHASE TESTS
# =============================================================================


class TestPathCollectorDiscovery:
    """Tests for PathCollector discovery phase."""

    @pytest.fixture
    def mock_client(self):
        """Create a mock RidePathClient."""
        client = AsyncMock()
        client.close = AsyncMock()
        return client

    @pytest.fixture
    def collector(self, mock_client):
        """Create a PathCollector with mock client."""
        return PathCollector(client=mock_client)

    @pytest.fixture
    def mock_session(self):
        """Create a mock database session."""
        session = AsyncMock()
        session.scalar = AsyncMock(return_value=None)
        # _find_matching_journey uses session.scalars() which returns
        # an object with .all() — mock it to return empty list (no match)
        mock_scalars_obj = MagicMock()
        mock_scalars_obj.all.return_value = []
        session.scalars = AsyncMock(return_value=mock_scalars_obj)
        session.add = MagicMock()
        session.flush = AsyncMock()
        return session

    @pytest.mark.asyncio
    async def test_discover_trains_processes_all_stations(
        self, collector, mock_client, mock_session
    ):
        """Test discover_trains processes arrivals at ALL stations (not just terminus)."""
        arrivals = [
            PathArrival(
                station_code="PHO",  # Terminus station
                headsign="33rd Street",
                direction="ToNY",
                minutes_away=5,
                arrival_time=datetime.now() + timedelta(minutes=5),
                line_color="4D92FB",
                last_updated=None,
            ),
            PathArrival(
                station_code="PGR",  # Mid-route station (Grove Street)
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=3,
                arrival_time=datetime.now() + timedelta(minutes=3),
                line_color="D93A30",
                last_updated=None,
            ),
        ]

        result = await collector._discover_trains(mock_session, arrivals, {})

        # Both arrivals should be processed (no longer filtering by station)
        assert result["discovery_arrivals"] == 2

    @pytest.mark.asyncio
    async def test_discover_trains_skips_arriving_trains(
        self, collector, mock_client, mock_session
    ):
        """Test discover_trains skips trains arriving at their destination."""
        arrivals = [
            PathArrival(
                station_code="PHO",  # At Hoboken
                headsign="Hoboken",  # Going TO Hoboken = arriving
                direction="ToNJ",
                minutes_away=2,
                arrival_time=datetime.now() + timedelta(minutes=2),
                line_color="4D92FB",
                last_updated=None,
            ),
            PathArrival(
                station_code="PHO",  # At Hoboken
                headsign="33rd Street",  # Going TO 33rd = departing
                direction="ToNY",
                minutes_away=5,
                arrival_time=datetime.now() + timedelta(minutes=5),
                line_color="4D92FB",
                last_updated=None,
            ),
        ]

        result = await collector._discover_trains(mock_session, arrivals, {})

        # Both are at discovery stations but only one is departing
        assert result["discovery_arrivals"] == 2
        # Only departing train should create journey
        assert result["new_journeys"] == 1

    @pytest.mark.asyncio
    async def test_discover_trains_handles_via_hoboken_correctly(
        self, collector, mock_client, mock_session
    ):
        """Test 'via Hoboken' trains are NOT skipped at Hoboken station."""
        arrivals = [
            PathArrival(
                station_code="PHO",  # At Hoboken
                headsign="33rd Street via Hoboken",  # Primary dest is P33, NOT PHO
                direction="ToNY",
                minutes_away=5,
                arrival_time=datetime.now() + timedelta(minutes=5),
                line_color="4D92FB",
                last_updated=None,
            ),
        ]

        result = await collector._discover_trains(mock_session, arrivals, {})

        # This train should NOT be skipped - it's departing Hoboken
        assert result["new_journeys"] == 1

    @pytest.mark.asyncio
    async def test_process_arrival_creates_journey(self, collector, mock_session):
        """Test _discover_trains creates new journey."""
        arrival = PathArrival(
            station_code="PHO",
            headsign="33rd Street",
            direction="ToNY",
            minutes_away=10,
            arrival_time=datetime.now() + timedelta(minutes=10),
            line_color="4D92FB",
            last_updated=None,
        )

        result = await collector._discover_trains(mock_session, [arrival], {})

        assert result["new_journeys"] == 1
        mock_session.add.assert_called()

    @pytest.mark.asyncio
    async def test_process_arrival_skips_existing_journey(
        self, collector, mock_session
    ):
        """Test _discover_trains does not create duplicate journeys."""
        existing_journey = MagicMock()
        existing_journey.last_updated_at = datetime.now()
        mock_session.scalar = AsyncMock(return_value=existing_journey)

        arrival = PathArrival(
            station_code="PHO",
            headsign="33rd Street",
            direction="ToNY",
            minutes_away=10,
            arrival_time=datetime.now() + timedelta(minutes=10),
            line_color="4D92FB",
            last_updated=None,
        )

        result = await collector._discover_trains(mock_session, [arrival], {})

        assert result["new_journeys"] == 0

    @pytest.mark.asyncio
    async def test_process_arrival_uses_line_color_from_api(
        self, collector, mock_session
    ):
        """Test _discover_trains uses line color from API."""
        arrival = PathArrival(
            station_code="PHO",
            headsign="33rd Street",
            direction="ToNY",
            minutes_away=10,
            arrival_time=datetime.now() + timedelta(minutes=10),
            line_color="FF0000",  # Custom color
            last_updated=None,
        )

        await collector._discover_trains(mock_session, [arrival], {})

        add_call = mock_session.add.call_args_list[0]
        journey = add_call[0][0]
        assert journey.line_color == "#FF0000"

    @pytest.mark.asyncio
    async def test_process_arrival_mid_route_infers_origin(
        self, collector, mock_session
    ):
        """Test mid-route discovery infers correct origin station."""
        # Train seen at Grove Street (PGR) heading to WTC
        # Should infer origin as Newark (PNK) since NWK-WTC route goes through Grove St
        arrival = PathArrival(
            station_code="PGR",  # Grove Street - mid-route
            headsign="World Trade Center",
            direction="ToNY",
            minutes_away=5,
            arrival_time=datetime.now() + timedelta(minutes=5),
            line_color="D93A30",
            last_updated=None,
        )

        await collector._discover_trains(mock_session, [arrival], {})

        # Get the journey that was added
        journey_add_call = mock_session.add.call_args_list[0]
        journey = journey_add_call[0][0]

        # Origin should be inferred as Newark, not Grove Street
        assert journey.origin_station_code == "PNK"
        # Train ID should use inferred origin
        assert "PNK" in journey.train_id

    @pytest.mark.asyncio
    async def test_process_arrival_mid_route_calculates_origin_departure(
        self, collector, mock_session
    ):
        """Test mid-route discovery calculates origin departure time correctly."""
        now = datetime.now()
        # Train arrives at Grove Street in 5 minutes
        # NWK-WTC: PNK → PHR → PJS → PGR (index 3) → PEX → PWC
        # At 3 min/segment, Grove St is 9 min from Newark
        # So origin departure should be arrival_time - 9 min = now - 4 min
        arrival = PathArrival(
            station_code="PGR",
            headsign="World Trade Center",
            direction="ToNY",
            minutes_away=5,
            arrival_time=now + timedelta(minutes=5),
            line_color="D93A30",
            last_updated=None,
        )

        await collector._discover_trains(mock_session, [arrival], {})

        journey_add_call = mock_session.add.call_args_list[0]
        journey = journey_add_call[0][0]

        # Scheduled departure should be ~9 min before arrival at Grove St
        # arrival_time (now+5) - 9 min = now - 4 min
        expected_departure = now + timedelta(minutes=5) - timedelta(minutes=9)
        actual_departure = journey.scheduled_departure

        # Allow 1 second tolerance for test timing
        diff = abs((actual_departure - expected_departure).total_seconds())
        assert diff < 1, f"Expected {expected_departure}, got {actual_departure}"

    @pytest.mark.asyncio
    async def test_process_arrival_mid_route_marks_earlier_stops_departed(
        self, collector, mock_session
    ):
        """Test mid-route discovery marks stops before discovery station as departed.

        The train is AT the discovery station (minutes_away=0), so the whole
        back-computed run-up lies in the past and every pre-discovery stop is a
        legitimate departed-stop inference.
        """
        arrival = PathArrival(
            station_code="PGR",  # Grove Street - index 3 in NWK-WTC route
            headsign="World Trade Center",
            direction="ToNY",
            minutes_away=0,
            arrival_time=now_et(),
            line_color="D93A30",
            last_updated=None,
        )

        await collector._discover_trains(mock_session, [arrival], {})

        # Collect all JourneyStop objects that were added
        stops = [
            call[0][0]
            for call in mock_session.add.call_args_list
            if isinstance(call[0][0], JourneyStop)
        ]

        # NWK-WTC route: PNK(1) → PHR(2) → PJS(3) → PGR(4) → PEX(5) → PWC(6)
        # Stops at PNK, PHR, PJS should be marked as departed (indices 0, 1, 2)
        # PGR and beyond should NOT be marked as departed

        departed_stations = [s.station_code for s in stops if s.has_departed_station]
        not_departed_stations = [
            s.station_code for s in stops if not s.has_departed_station
        ]

        assert "PNK" in departed_stations, "Newark should be marked as departed"
        assert "PHR" in departed_stations, "Harrison should be marked as departed"
        assert "PJS" in departed_stations, "Journal Square should be marked as departed"
        assert "PGR" in not_departed_stations, "Grove Street should NOT be departed"
        assert "PWC" in not_departed_stations, "WTC should NOT be departed"

        # Every departed stop must carry a strictly past stamp (issue #1701)
        now = now_et()
        for stop in stops:
            if stop.has_departed_station:
                assert normalize_to_et(stop.actual_departure) < normalize_to_et(now), (
                    f"{stop.station_code} was marked departed with a future "
                    f"actual_departure ({stop.actual_departure})"
                )

    @pytest.mark.asyncio
    async def test_process_arrival_mid_route_declines_future_pre_discovery_stops(
        self, collector, mock_session
    ):
        """Pre-discovery stops the train has NOT reached yet stay upcoming (#1701).

        RidePATH returns *predicted* arrivals, so a train discovered 5 minutes
        out from Grove Street has an origin departure back-computed to now-4
        (9 min of cumulative GTFS segment time from Newark). PNK and PHR land in
        the past and are genuinely passed, but PJS lands at now+2 — the train is
        still two minutes away from it. Marking PJS departed with that future
        stamp made ``hide_departed``'s upcoming branch (#1422) serve it as a
        boardable departure at a station the train had not reached.
        """
        arrival = PathArrival(
            station_code="PGR",  # Grove Street - index 3 in NWK-WTC route
            headsign="World Trade Center",
            direction="ToNY",
            minutes_away=5,
            arrival_time=now_et() + timedelta(minutes=5),
            line_color="D93A30",
            last_updated=None,
        )

        await collector._discover_trains(mock_session, [arrival], {})

        stops = {
            call[0][0].station_code: call[0][0]
            for call in mock_session.add.call_args_list
            if isinstance(call[0][0], JourneyStop)
        }

        # Origin departure = (now + 5) - 9 = now - 4
        assert stops["PNK"].has_departed_station, "PNK (now-4) is genuinely passed"
        assert stops["PHR"].has_departed_station, "PHR (now-1) is genuinely passed"

        # PJS is back-computed to now+2 — the train has not reached it
        assert not stops["PJS"].has_departed_station, (
            "PJS is 2 minutes in the future; marking it departed makes it a "
            "boardable departure at a station the train has not reached"
        )
        assert stops["PJS"].actual_departure is None
        assert stops["PJS"].actual_arrival is None
        assert stops["PJS"].departure_source is None

        # It remains an ordinary upcoming prediction, not a dropped stop
        assert stops["PJS"].scheduled_arrival is not None
        assert stops["PJS"].updated_arrival is not None

        now = now_et()
        for code, stop in stops.items():
            if stop.has_departed_station:
                assert normalize_to_et(stop.actual_departure) < normalize_to_et(
                    now
                ), f"{code} was marked departed with a future actual_departure"

    @pytest.mark.asyncio
    async def test_process_arrival_mid_route_sets_departure_source(
        self, collector, mock_session
    ):
        """Test mid-route discovery sets departure_source for inferred stops."""
        arrival = PathArrival(
            station_code="PJS",  # Journal Square - mid-route on NWK-WTC
            headsign="World Trade Center",
            direction="ToNY",
            minutes_away=0,
            arrival_time=now_et(),
            line_color="D93A30",
            last_updated=None,
        )

        await collector._discover_trains(mock_session, [arrival], {})

        stops = [
            call[0][0]
            for call in mock_session.add.call_args_list
            if isinstance(call[0][0], JourneyStop)
        ]

        # Earlier stops should have departure_source set
        earlier_stops = [s for s in stops if s.has_departed_station]
        assert earlier_stops, "mid-route discovery must backfill some departed stops"
        for stop in earlier_stops:
            assert stop.departure_source == "inferred_from_discovery"

    @pytest.mark.asyncio
    async def test_mid_route_and_terminus_produce_same_train_id(
        self, collector, mock_session
    ):
        """Test that same train discovered at terminus and mid-route gets same train_id."""
        base_time = datetime(2026, 1, 19, 10, 0, 0)

        # Train discovered at terminus (Newark) departing at 10:00
        terminus_arrival = PathArrival(
            station_code="PNK",
            headsign="World Trade Center",
            direction="ToNY",
            minutes_away=0,
            arrival_time=base_time,  # Departing now
            line_color="D93A30",
            last_updated=None,
        )

        # Same train discovered mid-route at Grove Street (9 min later)
        # NWK-WTC: PNK → PHR → PJS → PGR (index 3, 9 min from origin)
        midroute_arrival = PathArrival(
            station_code="PGR",
            headsign="World Trade Center",
            direction="ToNY",
            minutes_away=0,
            arrival_time=base_time + timedelta(minutes=9),
            line_color="D93A30",
            last_updated=None,
        )

        # Process terminus discovery
        await collector._discover_trains(mock_session, [terminus_arrival], {})
        terminus_journey = mock_session.add.call_args_list[0][0][0]
        terminus_train_id = terminus_journey.train_id

        # Reset mock for second call
        mock_session.reset_mock()

        # Process mid-route discovery
        await collector._discover_trains(mock_session, [midroute_arrival], {})
        midroute_journey = mock_session.add.call_args_list[0][0][0]
        midroute_train_id = midroute_journey.train_id

        # Both should generate the same train_id since they're the same train
        assert terminus_train_id == midroute_train_id, (
            f"Same train should have same ID. "
            f"Terminus: {terminus_train_id}, Mid-route: {midroute_train_id}"
        )


# =============================================================================
# NWK-WTC HEADSIGN OVERRIDE TESTS
# =============================================================================


class TestNwkWtcHeadsignOverride:
    """Tests for NWK-WTC color-based destination override.

    The RidePATH API shows intermediate stops as headsigns at NWK-WTC terminus
    stations (e.g., "Harrison" at NWK instead of "World Trade Center"). The
    collector uses the exclusive NWK-WTC line color (D93A30) to detect and
    correct these misleading headsigns.
    """

    @pytest.fixture
    def mock_client(self):
        client = AsyncMock()
        client.close = AsyncMock()
        return client

    @pytest.fixture
    def collector(self, mock_client):
        return PathCollector(client=mock_client)

    @pytest.fixture
    def mock_session(self):
        session = AsyncMock()
        session.scalar = AsyncMock(return_value=None)
        mock_scalars_obj = MagicMock()
        mock_scalars_obj.all.return_value = []
        session.scalars = AsyncMock(return_value=mock_scalars_obj)
        session.add = MagicMock()
        session.flush = AsyncMock()
        return session

    @pytest.mark.asyncio
    async def test_nwk_harrison_headsign_overridden_to_wtc(
        self, collector, mock_session
    ):
        """At NWK, headsign 'Harrison' with NWK-WTC color should create full
        PNK->PWC journey, not truncated PNK->PHR."""
        arrival = PathArrival(
            station_code="PNK",
            headsign="Harrison",
            direction="ToNY",
            minutes_away=0,
            arrival_time=datetime(2026, 3, 22, 10, 0, 0),
            line_color="D93A30",
            last_updated=None,
        )

        await collector._discover_trains(mock_session, [arrival], {})

        assert mock_session.add.called, "Journey should have been created"
        journey = mock_session.add.call_args_list[0][0][0]
        assert (
            journey.origin_station_code == "PNK"
        ), f"Origin should be PNK (Newark), got {journey.origin_station_code}"
        assert (
            journey.terminal_station_code == "PWC"
        ), f"Terminal should be PWC (World Trade Center), got {journey.terminal_station_code}"
        assert (
            journey.destination == "World Trade Center"
        ), f"Destination should be 'World Trade Center', got '{journey.destination}'"
        assert (
            journey.line_code == "NWK-WTC"
        ), f"Line code should be NWK-WTC, got {journey.line_code}"
        assert (
            journey.stops_count == 6
        ), f"Full NWK-WTC route has 6 stops, got {journey.stops_count}"

    @pytest.mark.asyncio
    async def test_wtc_journal_square_headsign_overridden_to_newark(
        self, collector, mock_session
    ):
        """At WTC, headsign 'Journal Square' with NWK-WTC color should create
        full PWC->PNK journey, not truncated PWC->PJS."""
        arrival = PathArrival(
            station_code="PWC",
            headsign="Journal Square",
            direction="ToNJ",
            minutes_away=0,
            arrival_time=datetime(2026, 3, 22, 10, 0, 0),
            line_color="D93A30",
            last_updated=None,
        )

        await collector._discover_trains(mock_session, [arrival], {})

        assert mock_session.add.called, "Journey should have been created"
        journey = mock_session.add.call_args_list[0][0][0]
        assert (
            journey.origin_station_code == "PWC"
        ), f"Origin should be PWC (WTC), got {journey.origin_station_code}"
        assert (
            journey.terminal_station_code == "PNK"
        ), f"Terminal should be PNK (Newark), got {journey.terminal_station_code}"
        assert (
            journey.destination == "Newark"
        ), f"Destination should be 'Newark', got '{journey.destination}'"
        assert (
            journey.stops_count == 6
        ), f"Full NWK-WTC route has 6 stops, got {journey.stops_count}"

    @pytest.mark.asyncio
    async def test_correct_headsign_not_overridden(self, collector, mock_session):
        """At JSQ, headsign 'World Trade Center' with NWK-WTC color should NOT
        be overridden — it's already correct."""
        arrival = PathArrival(
            station_code="PJS",
            headsign="World Trade Center",
            direction="ToNY",
            minutes_away=5,
            arrival_time=datetime(2026, 3, 22, 10, 5, 0),
            line_color="D93A30",
            last_updated=None,
        )

        await collector._discover_trains(mock_session, [arrival], {})

        assert mock_session.add.called, "Journey should have been created"
        journey = mock_session.add.call_args_list[0][0][0]
        assert (
            journey.terminal_station_code == "PWC"
        ), f"Terminal should be PWC, got {journey.terminal_station_code}"
        assert (
            journey.destination == "World Trade Center"
        ), f"Destination should remain 'World Trade Center', got '{journey.destination}'"

    @pytest.mark.asyncio
    async def test_non_nwk_wtc_color_not_overridden(self, collector, mock_session):
        """JSQ-33 trains (orange #FF9900) showing 'Journal Square' headsign at
        P33 should NOT be overridden — only NWK-WTC color triggers override."""
        arrival = PathArrival(
            station_code="P33",
            headsign="Journal Square",
            direction="ToNJ",
            minutes_away=3,
            arrival_time=datetime(2026, 3, 22, 10, 3, 0),
            line_color="FF9900",
            last_updated=None,
        )

        await collector._discover_trains(mock_session, [arrival], {})

        assert mock_session.add.called, "Journey should have been created"
        journey = mock_session.add.call_args_list[0][0][0]
        # Should resolve to PJS (Journal Square), not be overridden to PNK
        assert journey.terminal_station_code == "PJS", (
            f"Non-NWK-WTC train should NOT be overridden. "
            f"Terminal should be PJS, got {journey.terminal_station_code}"
        )

    @pytest.mark.asyncio
    async def test_nwk_and_jsq_discover_same_train_with_same_id(
        self, collector, mock_session
    ):
        """A train discovered at NWK with 'Harrison' headsign and the same train
        discovered at JSQ with 'World Trade Center' headsign should produce the
        same train_id (both resolve to origin=PNK, dest='World Trade Center')."""
        base_time = datetime(2026, 3, 22, 10, 0, 0)

        # Train at NWK (origin) with misleading headsign
        nwk_arrival = PathArrival(
            station_code="PNK",
            headsign="Harrison",
            direction="ToNY",
            minutes_away=0,
            arrival_time=base_time,
            line_color="D93A30",
            last_updated=None,
        )

        await collector._discover_trains(mock_session, [nwk_arrival], {})
        assert mock_session.add.called
        nwk_journey = mock_session.add.call_args_list[0][0][0]
        nwk_train_id = nwk_journey.train_id

        mock_session.reset_mock()

        # Same train at JSQ (3 stops later) with correct headsign
        # arrival_time is later since the train has traveled from NWK to JSQ
        jsq_arrival = PathArrival(
            station_code="PJS",
            headsign="World Trade Center",
            direction="ToNY",
            minutes_away=5,
            arrival_time=base_time + timedelta(minutes=10),
            line_color="D93A30",
            last_updated=None,
        )

        await collector._discover_trains(mock_session, [jsq_arrival], {})
        assert mock_session.add.called
        jsq_journey = mock_session.add.call_args_list[0][0][0]
        jsq_train_id = jsq_journey.train_id

        # Both should use "World Trade Center" as destination in their train IDs
        # (headsign is truncated to 10 chars in train ID: "WorldTrad" -> "worldtrad")
        assert (
            "worldtrad" in nwk_train_id.lower()
        ), f"NWK train ID should use 'worldtrad' (overridden), got: {nwk_train_id}"
        assert (
            "worldtrad" in jsq_train_id.lower()
        ), f"JSQ train ID should use 'worldtrad', got: {jsq_train_id}"
        # Both should have same origin
        assert (
            nwk_journey.origin_station_code == jsq_journey.origin_station_code == "PNK"
        )


# =============================================================================
# UPDATE PHASE TESTS
# =============================================================================


class TestPathCollectorUpdate:
    """Tests for PathCollector update phase."""

    @pytest.fixture
    def mock_client(self):
        """Create a mock RidePathClient."""
        client = AsyncMock()
        client.close = AsyncMock()
        return client

    @pytest.fixture
    def collector(self, mock_client):
        """Create a PathCollector with mock client."""
        return PathCollector(client=mock_client)

    @pytest.fixture
    def sample_journey(self):
        """Create a sample TrainJourney."""
        journey = MagicMock(spec=TrainJourney)
        journey.id = 1
        journey.train_id = "PATH_862_abc123"
        journey.destination = "World Trade Center"
        journey.data_source = "PATH"
        journey.journey_date = datetime.now().date()
        journey.is_completed = False
        journey.is_cancelled = False
        journey.is_expired = False
        journey.api_error_count = 0
        journey.update_count = 0
        journey.last_updated_at = None
        journey.stops_count = 5
        return journey

    @pytest.fixture
    def sample_stops(self):
        """Create sample JourneyStops for a NWK-WTC journey."""
        stops = []
        stations = [
            ("PNK", "Newark", 1),
            ("PHR", "Harrison", 2),
            ("PJS", "Journal Square", 3),
            ("PGR", "Grove Street", 4),
            ("PEX", "Exchange Place", 5),
            ("PWC", "World Trade Center", 6),
        ]

        base_time = datetime.now()
        for code, name, seq in stations:
            stop = MagicMock(spec=JourneyStop)
            stop.station_code = code
            stop.station_name = name
            stop.stop_sequence = seq
            stop.scheduled_arrival = base_time + timedelta(minutes=seq * 3)
            stop.scheduled_departure = base_time + timedelta(minutes=seq * 3 + 1)
            stop.actual_arrival = None
            stop.actual_departure = None
            stop.updated_arrival = None
            stop.updated_departure = None
            stop.has_departed_station = False
            stop.departure_source = None
            stop.updated_at = None
            stops.append(stop)

        return stops

    @pytest.fixture
    def sample_arrivals(self):
        """Create sample PathArrivals for a WTC-bound train."""
        now = datetime.now()
        return [
            PathArrival(
                station_code="PJS",
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=4,
                arrival_time=now + timedelta(minutes=4),
                line_color="D93A30",
                last_updated=now,
            ),
            PathArrival(
                station_code="PGR",
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=7,
                arrival_time=now + timedelta(minutes=7),
                line_color="D93A30",
                last_updated=now,
            ),
            PathArrival(
                station_code="PEX",
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=9,
                arrival_time=now + timedelta(minutes=9),
                line_color="D93A30",
                last_updated=now,
            ),
        ]

    @pytest.mark.asyncio
    async def test_collect_journey_details_updates_stops(
        self, collector, mock_client, sample_journey, sample_stops, sample_arrivals
    ):
        """Test that collect_journey_details updates stop arrival times."""
        mock_client.get_all_arrivals.return_value = sample_arrivals
        # The rival-journey lookup is covered against a real database in
        # tests/integration/test_path_jit_refresh.py.
        collector._find_updatable_journeys = AsyncMock(return_value=[])

        mock_scalars_result = MagicMock()
        mock_scalars_result.all.return_value = sample_stops

        mock_session = AsyncMock()
        mock_session.scalars = AsyncMock(return_value=mock_scalars_result)
        mock_session.flush = AsyncMock()
        mock_session.execute = AsyncMock()
        mock_session.add = MagicMock()

        mock_analyzer_instance = MagicMock()
        mock_analyzer_instance.analyze_new_segments = AsyncMock(return_value=0)
        mock_analyzer_instance.analyze_journey = AsyncMock()

        with patch("trackrat.collectors.path.collector.now_et") as mock_now:
            mock_now.return_value = datetime.now()
            with patch(
                "trackrat.collectors.path.collector.TransitAnalyzer",
                return_value=mock_analyzer_instance,
            ):
                await collector.collect_journey_details(mock_session, sample_journey)

        mock_client.get_all_arrivals.assert_called_once()
        assert sample_journey.update_count == 1
        assert sample_journey.api_error_count == 0

    @pytest.mark.asyncio
    async def test_collect_journey_details_skips_completed(
        self, collector, mock_client, sample_journey
    ):
        """Test that completed journeys are skipped."""
        sample_journey.is_completed = True
        mock_session = AsyncMock()

        await collector.collect_journey_details(mock_session, sample_journey)

        mock_client.get_all_arrivals.assert_not_called()

    @pytest.mark.asyncio
    async def test_collect_journey_details_skips_cancelled(
        self, collector, mock_client, sample_journey
    ):
        """Test that cancelled journeys are skipped."""
        sample_journey.is_cancelled = True
        mock_session = AsyncMock()

        await collector.collect_journey_details(mock_session, sample_journey)

        mock_client.get_all_arrivals.assert_not_called()

    @pytest.mark.asyncio
    async def test_collect_journey_details_skips_expired(
        self, collector, mock_client, sample_journey
    ):
        """Test that expired journeys are skipped."""
        sample_journey.is_expired = True
        mock_session = AsyncMock()

        await collector.collect_journey_details(mock_session, sample_journey)

        mock_client.get_all_arrivals.assert_not_called()

    @pytest.mark.asyncio
    async def test_collect_journey_details_handles_api_error(
        self, collector, mock_client, sample_journey
    ):
        """Test API error handling increments error count."""
        mock_client.get_all_arrivals.side_effect = Exception("API Error")

        mock_session = AsyncMock()
        mock_session.flush = AsyncMock()

        await collector.collect_journey_details(mock_session, sample_journey)

        assert sample_journey.api_error_count == 1
        assert not sample_journey.is_expired

    @pytest.mark.asyncio
    async def test_collect_journey_details_marks_expired_after_errors(
        self, collector, mock_client, sample_journey
    ):
        """Test journey is marked expired after 3 API errors."""
        sample_journey.api_error_count = 2  # Already had two errors
        mock_client.get_all_arrivals.side_effect = Exception("API Error")

        mock_session = AsyncMock()
        mock_session.flush = AsyncMock()

        await collector.collect_journey_details(mock_session, sample_journey)

        assert sample_journey.api_error_count == 3
        assert sample_journey.is_expired


# =============================================================================
# STOP UPDATE LOGIC TESTS
# =============================================================================


class TestStopUpdateLogic:
    """Tests for stop update logic and arrival matching."""

    @pytest.fixture
    def collector(self):
        """Create collector with mock client."""
        mock_client = AsyncMock()
        return PathCollector(client=mock_client)

    def test_find_best_matching_arrival_with_scheduled_time(self, collector):
        """Test that arrival closest to scheduled time is selected."""
        now = datetime.now()
        scheduled_arrival = now + timedelta(minutes=8)

        arrivals = [
            PathArrival(
                station_code="PJS",
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=5,  # Sooner but further from scheduled
                arrival_time=now + timedelta(minutes=5),
                line_color="D93A30",
                last_updated=now,
            ),
            PathArrival(
                station_code="PJS",
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=9,  # Closer to scheduled (8 min)
                arrival_time=now + timedelta(minutes=9),
                line_color="D93A30",
                last_updated=now,
            ),
        ]

        stop = MagicMock(spec=JourneyStop)
        stop.scheduled_arrival = scheduled_arrival
        stop.scheduled_departure = None
        stop.updated_arrival = None
        stop.updated_departure = None
        stop.station_code = "PJS"

        result = collector._find_best_matching_arrival(stop, arrivals)
        assert result is not None
        assert result.minutes_away == 9

    def test_find_best_matching_arrival_no_scheduled_time_returns_none(self, collector):
        """Test returns None when no expected time (can't reliably match)."""
        now = datetime.now()

        arrivals = [
            PathArrival(
                station_code="PJS",
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=10,
                arrival_time=now + timedelta(minutes=10),
                line_color="D93A30",
                last_updated=now,
            ),
            PathArrival(
                station_code="PJS",
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=5,
                arrival_time=now + timedelta(minutes=5),
                line_color="D93A30",
                last_updated=now,
            ),
        ]

        stop = MagicMock(spec=JourneyStop)
        stop.scheduled_arrival = None
        stop.scheduled_departure = None
        stop.updated_arrival = None
        stop.updated_departure = None
        stop.station_code = "PJS"

        # Without any expected time, we can't reliably match to a specific train
        result = collector._find_best_matching_arrival(stop, arrivals)
        assert result is None

    def test_find_best_matching_arrival_outside_tolerance_returns_none(self, collector):
        """Test returns None when no arrival matches within tolerance."""
        now = datetime.now()
        scheduled_arrival = now + timedelta(minutes=30)  # Far from any arrival

        arrivals = [
            PathArrival(
                station_code="PJS",
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=5,
                arrival_time=now + timedelta(minutes=5),
                line_color="D93A30",
                last_updated=now,
            ),
            PathArrival(
                station_code="PJS",
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=10,
                arrival_time=now + timedelta(minutes=10),
                line_color="D93A30",
                last_updated=now,
            ),
        ]

        stop = MagicMock(spec=JourneyStop)
        stop.scheduled_arrival = scheduled_arrival
        stop.scheduled_departure = None
        stop.updated_arrival = None
        stop.updated_departure = None
        stop.station_code = "PJS"

        # Both arrivals are >10 min from scheduled - don't match to wrong train
        result = collector._find_best_matching_arrival(stop, arrivals)
        assert result is None

    def test_find_best_matching_arrival_no_arrivals(self, collector):
        """Test returns None when no arrivals at station."""
        stop = MagicMock(spec=JourneyStop)
        stop.scheduled_arrival = datetime.now()
        stop.scheduled_departure = None
        stop.updated_arrival = None
        stop.updated_departure = None
        stop.station_code = "PJS"

        result = collector._find_best_matching_arrival(stop, [])
        assert result is None

    def test_multiple_trains_same_destination_matched_correctly(self, collector):
        """Test that two trains to same destination get different arrivals."""
        now = datetime.now()

        arrivals = [
            PathArrival(
                station_code="PJS",
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=7,  # Close to Train A's schedule
                arrival_time=now + timedelta(minutes=7),
                line_color="D93A30",
                last_updated=now,
            ),
            PathArrival(
                station_code="PJS",
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=14,  # Close to Train B's schedule
                arrival_time=now + timedelta(minutes=14),
                line_color="D93A30",
                last_updated=now,
            ),
        ]

        # Train A stop - scheduled at 8 min
        stop_a = MagicMock(spec=JourneyStop)
        stop_a.scheduled_arrival = now + timedelta(minutes=8)
        stop_a.scheduled_departure = None
        stop_a.updated_arrival = None
        stop_a.updated_departure = None
        stop_a.station_code = "PJS"

        # Train B stop - scheduled at 15 min
        stop_b = MagicMock(spec=JourneyStop)
        stop_b.scheduled_arrival = now + timedelta(minutes=15)
        stop_b.scheduled_departure = None
        stop_b.updated_arrival = None
        stop_b.updated_departure = None
        stop_b.station_code = "PJS"

        # Train A should match to 7-min arrival (closest to 8)
        result_a = collector._find_best_matching_arrival(stop_a, arrivals)
        assert result_a is not None
        assert result_a.minutes_away == 7

        # Train B should match to 14-min arrival (closest to 15)
        result_b = collector._find_best_matching_arrival(stop_b, arrivals)
        assert result_b is not None
        assert result_b.minutes_away == 14


# =============================================================================
# BATCH UPDATE TESTS
# =============================================================================


class TestBatchUpdate:
    """Tests for batch journey updates."""

    @pytest.fixture
    def mock_client(self):
        """Create a mock RidePathClient."""
        client = AsyncMock()
        client.close = AsyncMock()
        return client

    @pytest.fixture
    def collector(self, mock_client):
        """Create a PathCollector with mock client."""
        return PathCollector(client=mock_client)

    @pytest.mark.asyncio
    async def test_update_journeys_no_active_journeys(self, collector):
        """Test update phase with no active journeys."""
        mock_scalars_result = MagicMock()
        mock_scalars_result.all.return_value = []

        mock_session = AsyncMock()
        mock_session.scalars = AsyncMock(return_value=mock_scalars_result)

        mock_datetime = MagicMock()
        mock_datetime.date.return_value = datetime.now().date()

        with patch("trackrat.collectors.path.collector.now_et") as mock_now:
            mock_now.return_value = mock_datetime
            result = await collector._update_journeys(mock_session, [], {})

        assert result["updated"] == 0
        assert result["completed"] == 0
        assert result["errors"] == 0

    @pytest.mark.asyncio
    async def test_close(self, collector, mock_client):
        """Test that close calls client close."""
        collector._owns_client = True
        await collector.close()
        mock_client.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_close_not_owned(self, collector, mock_client):
        """Test that close doesn't close externally provided client."""
        collector._owns_client = False
        await collector.close()
        mock_client.close.assert_not_called()


# =============================================================================
# DEPARTURE STATUS INFERENCE TESTS
# =============================================================================


class TestDepartureStatusInference:
    """Tests for the three-tier departure status inference in _update_stops_from_arrivals.

    PATH relies on inference because the RidePath API only shows UPCOMING arrivals.
    Once a train passes a station, that station disappears from the API response.

    Three tiers of inference:
    1. Time inference with matched arrival: If arrival_time <= now, mark as departed
    2. Sequential inference: If a later stop is departed, earlier stops must be too
    3. Time inference without matched arrival: If scheduled_arrival + grace < now, mark departed
    """

    @pytest.fixture
    def mock_client(self):
        """Create a mock RidePathClient."""
        client = AsyncMock()
        client.close = AsyncMock()
        return client

    @pytest.fixture
    def collector(self, mock_client):
        """Create a PathCollector with mock client."""
        return PathCollector(client=mock_client)

    @pytest.fixture
    def mock_session(self):
        """Create a mock database session with proper async support."""
        session = AsyncMock()
        session.execute = AsyncMock()
        session.add = MagicMock()
        session.flush = AsyncMock()

        # Mock scalars result for TransitAnalyzer queries
        mock_scalars_result = MagicMock()
        mock_scalars_result.all.return_value = []
        session.scalars = AsyncMock(return_value=mock_scalars_result)

        return session

    @pytest.fixture
    def mock_transit_analyzer(self):
        """Create a mock TransitAnalyzer."""
        analyzer = MagicMock()
        analyzer.analyze_new_segments = AsyncMock(return_value=0)
        analyzer.analyze_journey = AsyncMock()
        return analyzer

    @pytest.fixture
    def sample_journey(self):
        """Create a sample TrainJourney."""
        journey = MagicMock(spec=TrainJourney)
        journey.id = 1
        journey.train_id = "PATH_PNK_wtc_12345"
        journey.destination = "World Trade Center"
        journey.is_completed = False
        journey.stops_count = 6
        return journey

    def _create_stops(self, base_time: datetime) -> list[MagicMock]:
        """Create sample stops for a NWK-WTC journey.

        Route: PNK(1) -> PHR(2) -> PJS(3) -> PGR(4) -> PEX(5) -> PWC(6)
        Each stop is 3 minutes apart from scheduled perspective.
        """
        stations = [
            ("PNK", "Newark", 1),
            ("PHR", "Harrison", 2),
            ("PJS", "Journal Square", 3),
            ("PGR", "Grove Street", 4),
            ("PEX", "Exchange Place", 5),
            ("PWC", "World Trade Center", 6),
        ]

        stops = []
        for code, name, seq in stations:
            stop = MagicMock(spec=JourneyStop)
            stop.station_code = code
            stop.station_name = name
            stop.stop_sequence = seq
            stop.scheduled_arrival = base_time + timedelta(minutes=(seq - 1) * 3)
            stop.scheduled_departure = base_time + timedelta(minutes=(seq - 1) * 3 + 1)
            stop.actual_arrival = None
            stop.actual_departure = None
            stop.updated_arrival = None
            stop.updated_departure = None
            stop.has_departed_station = False
            stop.departure_source = None
            stop.updated_at = None
            stops.append(stop)

        return stops

    @pytest.mark.asyncio
    async def test_time_inference_without_matched_arrival(
        self, collector, mock_session, sample_journey, mock_transit_analyzer
    ):
        """Test Tier 3: Stops without API arrivals are marked departed via scheduled time.

        This was the bug: stations that the train has passed no longer appear in the
        RidePath API response. The time-based fallback inference should mark these
        as departed based on scheduled_arrival + grace_period < now.
        """
        # Train departed Newark 10 minutes ago
        # API only shows arrivals for upcoming stops (PGR onwards)
        now = datetime.now()
        base_time = now - timedelta(minutes=10)  # Train started 10 min ago

        stops = self._create_stops(base_time)
        # PNK: scheduled at base_time (10 min ago) - should be departed
        # PHR: scheduled at base_time + 3min (7 min ago) - should be departed
        # PJS: scheduled at base_time + 6min (4 min ago) - should be departed (>2 min grace)
        # PGR: scheduled at base_time + 9min (1 min ago) - might have API arrival
        # PEX: scheduled at base_time + 12min (2 min in future) - not departed
        # PWC: scheduled at base_time + 15min (5 min in future) - not departed

        # Simulate API only returning arrivals for upcoming stops (PGR onwards)
        arrivals = [
            PathArrival(
                station_code="PGR",
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=1,
                arrival_time=now + timedelta(minutes=1),  # Slightly in future
                line_color="D93A30",
                last_updated=now,
            ),
            PathArrival(
                station_code="PEX",
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=4,
                arrival_time=now + timedelta(minutes=4),
                line_color="D93A30",
                last_updated=now,
            ),
            PathArrival(
                station_code="PWC",
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=7,
                arrival_time=now + timedelta(minutes=7),
                line_color="D93A30",
                last_updated=now,
            ),
        ]

        with patch("trackrat.collectors.path.collector.now_et", return_value=now):
            with patch(
                "trackrat.collectors.path.collector.TransitAnalyzer",
                return_value=mock_transit_analyzer,
            ):
                await collector._update_stops_from_arrivals(
                    mock_session, sample_journey, stops, arrivals
                )

        # Verify earlier stops (no API arrivals) marked as departed via time inference
        pnk_stop = stops[0]  # Newark - 10 min ago, no API arrival
        assert pnk_stop.has_departed_station is True, "Newark should be departed"
        assert pnk_stop.departure_source == "time_inference"

        phr_stop = stops[1]  # Harrison - 7 min ago, no API arrival
        assert phr_stop.has_departed_station is True, "Harrison should be departed"
        assert phr_stop.departure_source == "time_inference"

        pjs_stop = stops[2]  # Journal Square - 4 min ago, no API arrival
        assert (
            pjs_stop.has_departed_station is True
        ), "Journal Square should be departed"
        assert pjs_stop.departure_source == "time_inference"

        # PGR has API arrival in future - should NOT be departed
        pgr_stop = stops[3]  # Grove Street - API shows 1 min away
        assert (
            pgr_stop.has_departed_station is False
        ), "Grove Street should NOT be departed"

        # Future stops should NOT be departed
        pex_stop = stops[4]
        assert (
            pex_stop.has_departed_station is False
        ), "Exchange Place should NOT be departed"

        pwc_stop = stops[5]
        assert pwc_stop.has_departed_station is False, "WTC should NOT be departed"

    @pytest.mark.asyncio
    async def test_departure_status_preserved_when_already_departed(
        self, collector, mock_session, sample_journey, mock_transit_analyzer
    ):
        """Test defensive check: Existing departure status is not reset.

        Once a stop is marked as departed, it should stay departed even if
        a subsequent API update shows an arrival time in the future for that stop.
        """
        now = datetime.now()
        base_time = now - timedelta(minutes=5)

        stops = self._create_stops(base_time)

        # Simulate: Newark was already marked as departed in a previous update
        stops[0].has_departed_station = True
        stops[0].departure_source = "time_inference"
        stops[0].actual_departure = base_time

        # API now (incorrectly?) shows an arrival for Newark in the future
        # This could happen with API glitches or clock skew
        arrivals = [
            PathArrival(
                station_code="PNK",  # Newark - already departed
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=2,  # API says 2 min away (impossible if departed!)
                arrival_time=now + timedelta(minutes=2),
                line_color="D93A30",
                last_updated=now,
            ),
        ]

        with patch("trackrat.collectors.path.collector.now_et", return_value=now):
            with patch(
                "trackrat.collectors.path.collector.TransitAnalyzer",
                return_value=mock_transit_analyzer,
            ):
                await collector._update_stops_from_arrivals(
                    mock_session, sample_journey, stops, arrivals
                )

        # Newark should STILL be marked as departed (not reset)
        pnk_stop = stops[0]
        assert (
            pnk_stop.has_departed_station is True
        ), "Newark should STILL be departed - status should not be reset"

    @pytest.mark.asyncio
    async def test_sequential_inference_marks_earlier_stops(
        self, collector, mock_session, sample_journey, mock_transit_analyzer
    ):
        """Test Tier 2: If a later stop is departed, earlier stops must be too.

        When we process stops in order and find that stop N has departed,
        we set max_departed_sequence = N. Earlier stops with sequence < N
        should be marked as departed via sequential inference.

        Note: Since stops are processed in order, earlier stops get marked via
        time inference (if their scheduled time + 2min grace < now) before we
        process later stops. Sequential inference helps when earlier stops
        don't have matched arrivals AND their scheduled time is very recent.
        """
        now = datetime.now()
        # Set base_time far enough back that ALL earlier stops (PNK, PHR, PJS)
        # have scheduled_arrival + 2min_grace < now
        # PJS scheduled at base_time + 6min, so base_time needs to be > 8min ago
        # for scheduled_arrival + 2min grace to be < now
        base_time = now - timedelta(minutes=12)

        stops = self._create_stops(base_time)
        # PNK: scheduled at base_time (12 min ago) - will be departed via time inference
        # PHR: scheduled at base_time + 3min (9 min ago) - will be departed via time inference
        # PJS: scheduled at base_time + 6min (6 min ago) - will be departed via time inference
        # PGR: scheduled at base_time + 9min (3 min ago) - will be departed via matched arrival

        # API shows Grove Street (seq 4) has arrival in the past
        # Earlier stops (PNK, PHR, PJS) have no API arrivals
        arrivals = [
            PathArrival(
                station_code="PGR",  # Grove Street - seq 4
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=0,
                arrival_time=now - timedelta(minutes=1),  # Just passed
                line_color="D93A30",
                last_updated=now,
            ),
            PathArrival(
                station_code="PEX",
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=2,
                arrival_time=now + timedelta(minutes=2),
                line_color="D93A30",
                last_updated=now,
            ),
        ]

        with patch("trackrat.collectors.path.collector.now_et", return_value=now):
            with patch(
                "trackrat.collectors.path.collector.TransitAnalyzer",
                return_value=mock_transit_analyzer,
            ):
                await collector._update_stops_from_arrivals(
                    mock_session, sample_journey, stops, arrivals
                )

        # Grove Street should be departed via time inference (arrival_time <= now)
        pgr_stop = stops[3]
        assert pgr_stop.has_departed_station is True

        # Earlier stops should be departed via time inference
        # (since base_time is 12 min ago, all scheduled times are well past grace period)
        for i, stop in enumerate(stops[:3]):
            assert (
                stop.has_departed_station is True
            ), f"Stop {stop.station_code} (seq {stop.stop_sequence}) should be departed"

    @pytest.mark.asyncio
    async def test_all_stops_departed_marks_journey_complete(
        self, collector, mock_session, sample_journey, mock_transit_analyzer
    ):
        """Test that journey is marked complete when terminal stop is departed."""
        now = datetime.now()
        base_time = now - timedelta(minutes=20)  # Train started 20 min ago

        stops = self._create_stops(base_time)
        # All stops scheduled in the past

        # API shows no arrivals (train has passed all stations)
        arrivals = []

        with patch("trackrat.collectors.path.collector.now_et", return_value=now):
            with patch(
                "trackrat.collectors.path.collector.TransitAnalyzer",
                return_value=mock_transit_analyzer,
            ):
                await collector._update_stops_from_arrivals(
                    mock_session, sample_journey, stops, arrivals
                )

        # All stops should be departed via time inference
        for stop in stops:
            assert (
                stop.has_departed_station is True
            ), f"Stop {stop.station_code} should be departed"
            assert stop.departure_source == "time_inference"

        # Journey should be marked complete
        assert sample_journey.is_completed is True

    @pytest.mark.asyncio
    async def test_future_stops_not_marked_departed(
        self, collector, mock_session, sample_journey, mock_transit_analyzer
    ):
        """Test that stops with future scheduled times are not marked as departed."""
        now = datetime.now()
        base_time = now + timedelta(minutes=5)  # Train hasn't started yet

        stops = self._create_stops(base_time)

        # API shows arrivals for all stops in the future
        arrivals = [
            PathArrival(
                station_code="PNK",
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=5,
                arrival_time=now + timedelta(minutes=5),
                line_color="D93A30",
                last_updated=now,
            ),
        ]

        with patch("trackrat.collectors.path.collector.now_et", return_value=now):
            with patch(
                "trackrat.collectors.path.collector.TransitAnalyzer",
                return_value=mock_transit_analyzer,
            ):
                await collector._update_stops_from_arrivals(
                    mock_session, sample_journey, stops, arrivals
                )

        # No stops should be departed
        for stop in stops:
            assert (
                stop.has_departed_station is False
            ), f"Stop {stop.station_code} should NOT be departed (train hasn't started)"

        # Journey should not be complete
        assert sample_journey.is_completed is False

    @pytest.mark.asyncio
    async def test_grace_period_respected(
        self, collector, mock_session, sample_journey, mock_transit_analyzer
    ):
        """Test that the 2-minute grace period is respected for time inference."""
        now = datetime.now()

        stops = self._create_stops(now)  # All stops scheduled starting now

        # Stop 0 (PNK) scheduled exactly at 'now'
        # Stop 1 (PHR) scheduled at now + 3min

        # No API arrivals - rely purely on time inference
        arrivals = []

        with patch("trackrat.collectors.path.collector.now_et", return_value=now):
            with patch(
                "trackrat.collectors.path.collector.TransitAnalyzer",
                return_value=mock_transit_analyzer,
            ):
                await collector._update_stops_from_arrivals(
                    mock_session, sample_journey, stops, arrivals
                )

        # PNK scheduled at 'now', grace period is 2 min
        # scheduled_arrival + grace_period (now + 2min) is NOT < now
        # So PNK should NOT be departed yet
        pnk_stop = stops[0]
        assert (
            pnk_stop.has_departed_station is False
        ), "Newark should NOT be departed yet (within grace period)"

        # Now simulate time passing - 3 minutes later
        later = now + timedelta(minutes=3)
        with patch("trackrat.collectors.path.collector.now_et", return_value=later):
            with patch(
                "trackrat.collectors.path.collector.TransitAnalyzer",
                return_value=mock_transit_analyzer,
            ):
                await collector._update_stops_from_arrivals(
                    mock_session, sample_journey, stops, arrivals
                )

        # Now PNK should be departed (scheduled_arrival + 2min < now + 3min)
        assert (
            pnk_stop.has_departed_station is True
        ), "Newark should be departed (grace period exceeded)"
        assert pnk_stop.departure_source == "time_inference"

    @pytest.mark.asyncio
    async def test_matched_arrival_in_past_marks_departed(
        self, collector, mock_session, sample_journey, mock_transit_analyzer
    ):
        """Test Tier 1: Matched arrival with arrival_time <= now marks as departed."""
        now = datetime.now()
        base_time = now - timedelta(minutes=5)

        stops = self._create_stops(base_time)

        # API shows arrival for PJS that's already in the past
        arrivals = [
            PathArrival(
                station_code="PJS",  # Journal Square - seq 3
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=0,
                arrival_time=now - timedelta(seconds=30),  # Just passed
                line_color="D93A30",
                last_updated=now,
            ),
        ]

        with patch("trackrat.collectors.path.collector.now_et", return_value=now):
            with patch(
                "trackrat.collectors.path.collector.TransitAnalyzer",
                return_value=mock_transit_analyzer,
            ):
                await collector._update_stops_from_arrivals(
                    mock_session, sample_journey, stops, arrivals
                )

        # PJS should be departed via time inference (matched arrival in past)
        pjs_stop = stops[2]
        assert pjs_stop.has_departed_station is True
        assert pjs_stop.departure_source == "time_inference"
        assert pjs_stop.actual_departure == arrivals[0].arrival_time

    @pytest.mark.asyncio
    async def test_sequential_consistency_fixes_inconsistent_api_data(
        self, collector, mock_session, sample_journey, mock_transit_analyzer
    ):
        """Test the specific bug: later stop departed but earlier stop shows future arrival.

        This is the Christopher Street bug: The API returns arrival data for both
        Christopher Street (seq 4) and 9th Street (seq 5), but with inconsistent
        timestamps - Christopher Street shows future arrival while 9th Street shows
        past arrival. This is logically impossible (train can't skip stations).

        The sequential consistency post-processing should fix this by marking
        Christopher Street as departed since 9th Street is departed.
        """
        now = datetime.now()
        base_time = now - timedelta(minutes=10)

        # Create stops for a HOB-33 style journey
        # PHO(1) -> PCH(2) -> P9S(3) -> P14(4) -> P23(5) -> P33(6)
        stations = [
            ("PHO", "Hoboken", 1),
            ("PCH", "Christopher Street", 2),
            ("P9S", "9th Street", 3),
            ("P14", "14th Street", 4),
            ("P23", "23rd Street", 5),
            ("P33", "33rd Street", 6),
        ]

        stops = []
        for code, name, seq in stations:
            stop = MagicMock(spec=JourneyStop)
            stop.station_code = code
            stop.station_name = name
            stop.stop_sequence = seq
            stop.scheduled_arrival = base_time + timedelta(minutes=(seq - 1) * 3)
            stop.scheduled_departure = base_time + timedelta(minutes=(seq - 1) * 3 + 1)
            stop.actual_arrival = None
            stop.actual_departure = None
            stop.updated_arrival = None
            stop.updated_departure = None
            stop.has_departed_station = False
            stop.departure_source = None
            stop.updated_at = None
            stops.append(stop)

        # THE BUG SCENARIO:
        # API returns arrivals for both Christopher St and 9th St
        # Christopher St shows FUTURE arrival (API glitch/timing issue)
        # 9th St shows PAST arrival (train already passed)
        # This is impossible - if 9th St is passed, Christopher St must be too
        arrivals = [
            PathArrival(
                station_code="PCH",  # Christopher Street - seq 2
                headsign="33rd Street",
                direction="ToNY",
                minutes_away=2,
                arrival_time=now
                + timedelta(minutes=2),  # FUTURE - API says not passed yet
                line_color="4D92FB",
                last_updated=now,
            ),
            PathArrival(
                station_code="P9S",  # 9th Street - seq 3
                headsign="33rd Street",
                direction="ToNY",
                minutes_away=0,
                arrival_time=now - timedelta(minutes=1),  # PAST - train already passed
                line_color="4D92FB",
                last_updated=now,
            ),
            PathArrival(
                station_code="P14",  # 14th Street - seq 4
                headsign="33rd Street",
                direction="ToNY",
                minutes_away=3,
                arrival_time=now + timedelta(minutes=3),
                line_color="4D92FB",
                last_updated=now,
            ),
        ]

        with patch("trackrat.collectors.path.collector.now_et", return_value=now):
            with patch(
                "trackrat.collectors.path.collector.TransitAnalyzer",
                return_value=mock_transit_analyzer,
            ):
                await collector._update_stops_from_arrivals(
                    mock_session, sample_journey, stops, arrivals
                )

        # Verify the bug is fixed:
        # 9th Street (seq 3) should be departed (arrival_time <= now)
        p9s_stop = stops[2]
        assert (
            p9s_stop.has_departed_station is True
        ), "9th Street should be departed (arrival_time in past)"
        assert p9s_stop.departure_source == "time_inference"

        # Christopher Street (seq 2) MUST also be departed
        # Even though its API arrival_time is in the future
        # With tighter tolerance (5 min), PCH arrival doesn't match (9 min diff)
        # So PCH gets marked departed via grace period time_inference (scheduled + 2min < now)
        pch_stop = stops[1]
        assert pch_stop.has_departed_station is True, (
            "Christopher Street MUST be departed - train can't skip stations! "
            "If 9th Street is departed, Christopher Street must be too."
        )
        # May be time_inference (grace period) or sequential_consistency depending on timing
        assert pch_stop.departure_source in (
            "sequential_consistency",
            "time_inference",
            "sequential_inference",
        ), (
            f"Christopher Street should be marked departed via some inference method, "
            f"got {pch_stop.departure_source}"
        )

        # Hoboken (seq 1) should also be departed (earlier than Christopher St)
        pho_stop = stops[0]
        assert (
            pho_stop.has_departed_station is True
        ), "Hoboken should be departed (via time inference or sequential consistency)"

        # 14th Street (seq 4) should NOT be departed (future arrival, after 9th St)
        p14_stop = stops[3]
        assert (
            p14_stop.has_departed_station is False
        ), "14th Street should NOT be departed (arrival in future)"

    @pytest.mark.asyncio
    async def test_sequential_consistency_with_empty_stops(
        self, collector, mock_session, sample_journey, mock_transit_analyzer
    ):
        """Test sequential consistency handles empty stops list gracefully."""
        now = datetime.now()
        stops = []
        arrivals = []

        with patch("trackrat.collectors.path.collector.now_et", return_value=now):
            with patch(
                "trackrat.collectors.path.collector.TransitAnalyzer",
                return_value=mock_transit_analyzer,
            ):
                # Should not raise any errors
                await collector._update_stops_from_arrivals(
                    mock_session, sample_journey, stops, arrivals
                )

        # Journey should not be marked complete with no stops
        assert sample_journey.is_completed is False

    @pytest.mark.asyncio
    async def test_sequential_consistency_single_stop(
        self, collector, mock_session, sample_journey, mock_transit_analyzer
    ):
        """Test sequential consistency with single stop (edge case)."""
        now = datetime.now()

        stop = MagicMock(spec=JourneyStop)
        stop.station_code = "PWC"
        stop.station_name = "World Trade Center"
        stop.stop_sequence = 1
        stop.scheduled_arrival = now - timedelta(minutes=5)
        stop.scheduled_departure = None
        stop.actual_arrival = None
        stop.actual_departure = None
        stop.updated_arrival = None
        stop.updated_departure = None
        stop.has_departed_station = False
        stop.departure_source = None
        stop.updated_at = None

        stops = [stop]
        arrivals = []

        with patch("trackrat.collectors.path.collector.now_et", return_value=now):
            with patch(
                "trackrat.collectors.path.collector.TransitAnalyzer",
                return_value=mock_transit_analyzer,
            ):
                await collector._update_stops_from_arrivals(
                    mock_session, sample_journey, stops, arrivals
                )

        # Single stop should be departed via time inference
        assert stop.has_departed_station is True
        assert stop.departure_source == "time_inference"

    @pytest.mark.asyncio
    async def test_sequential_consistency_multiple_gaps(
        self, collector, mock_session, sample_journey, mock_transit_analyzer
    ):
        """Test sequential consistency fixes multiple inconsistent stops.

        Scenario: API returns arrivals showing stops 2 and 4 still in the future,
        but stop 5 has already passed. Sequential consistency should fix 2 and 4.

        This simulates API timing inconsistencies where later stops show as passed
        but earlier stops still show future arrival times.

        Note: Arrivals must be within 5min of scheduled time to match (tightened tolerance).
        """
        now = datetime.now()
        # Set base_time so that stop times are close to 'now'
        # _create_stops uses: scheduled_arrival = base_time + (seq-1)*3
        # We want PEX (seq 5) scheduled around now, so base_time = now - 12min
        base_time = now - timedelta(minutes=12)

        stops = self._create_stops(base_time)
        # Scheduled times with base_time = now - 12min:
        # PNK (seq 1): now - 12 + 0 = now - 12min
        # PHR (seq 2): now - 12 + 3 = now - 9min
        # PJS (seq 3): now - 12 + 6 = now - 6min
        # PGR (seq 4): now - 12 + 9 = now - 3min
        # PEX (seq 5): now - 12 + 12 = now
        # PWC (seq 6): now - 12 + 15 = now + 3min

        # API shows inconsistent data - arrivals MUST be within 5min of scheduled
        # (tightened from 10min to prevent cross-train matching):
        # - PHR shows arrival_time slightly in future even though train passed
        # - PGR shows arrival_time slightly in future even though train passed
        # - PEX shows arrival_time in past (train definitely passed)

        arrivals = [
            PathArrival(
                station_code="PNK",  # sched: now-12min
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=0,
                arrival_time=now - timedelta(minutes=10),  # PAST, within 5min tolerance
                line_color="D93A30",
                last_updated=now,
            ),
            PathArrival(
                station_code="PHR",  # sched: now-9min
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=1,
                arrival_time=now
                - timedelta(minutes=6),  # PAST but won't match (>5min diff)
                # This arrival won't match because diff is 3 min but still in past
                line_color="D93A30",
                last_updated=now,
            ),
            PathArrival(
                station_code="PJS",  # sched: now-6min
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=0,
                arrival_time=now - timedelta(minutes=5),  # PAST, within 5min tolerance
                line_color="D93A30",
                last_updated=now,
            ),
            PathArrival(
                station_code="PGR",  # sched: now-3min
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=2,
                arrival_time=now + timedelta(minutes=1),  # FUTURE! (API glitch)
                # diff from scheduled (-3) is 4min - within tolerance
                line_color="D93A30",
                last_updated=now,
            ),
            PathArrival(
                station_code="PEX",  # sched: now
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=0,
                arrival_time=now - timedelta(minutes=1),  # PAST, within 5min tolerance
                line_color="D93A30",
                last_updated=now,
            ),
            PathArrival(
                station_code="PWC",  # sched: now+3min
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=5,
                arrival_time=now
                + timedelta(minutes=5),  # FUTURE (terminal, not passed)
                line_color="D93A30",
                last_updated=now,
            ),
        ]

        with patch("trackrat.collectors.path.collector.now_et", return_value=now):
            with patch(
                "trackrat.collectors.path.collector.TransitAnalyzer",
                return_value=mock_transit_analyzer,
            ):
                await collector._update_stops_from_arrivals(
                    mock_session, sample_journey, stops, arrivals
                )

        # All stops up to seq 5 should now be departed
        for i, stop in enumerate(stops[:5]):
            assert (
                stop.has_departed_station is True
            ), f"Stop {stop.station_code} (seq {stop.stop_sequence}) should be departed"

        # Stops 2 (PHR) and 4 (PGR) should have been marked departed
        # PHR: scheduled at now-9, arrival at now-6 (3 min diff) - matches within 5 min tolerance
        #      arrival_time (now-6) < now, so marked departed via time_inference
        # PGR: scheduled at now-3, arrival at now+1 (4 min diff) - matches within 5 min tolerance
        #      arrival_time (now+1) > now, so NOT departed via time_inference
        #      BUT later stop (PEX) is departed, so PGR gets fixed via sequential_consistency
        assert stops[1].departure_source in (
            "time_inference",
            "sequential_consistency",
            "sequential_inference",
        ), (
            f"Harrison (seq 2) should be marked departed, "
            f"got {stops[1].departure_source}"
        )
        assert stops[3].departure_source in (
            "sequential_consistency",
            "time_inference",
            "sequential_inference",
        ), (
            f"Grove Street (seq 4) should be marked departed, "
            f"got {stops[3].departure_source}"
        )

        # Terminal (seq 6) should still NOT be departed
        assert (
            stops[5].has_departed_station is False
        ), "WTC (terminal) should NOT be departed"


class TestTimeValidation:
    """Tests for the _validate_and_fix_stop_times method.

    These tests verify that out-of-order arrival times are detected and corrected.
    This is critical for preventing bugs where later stops show times BEFORE
    earlier stops (which is physically impossible).
    """

    @pytest.fixture
    def collector(self):
        """Create a PathCollector instance."""
        return PathCollector()

    def _create_departed_stop(
        self,
        station_code: str,
        stop_sequence: int,
        scheduled_arrival: datetime,
        actual_arrival: datetime | None = None,
    ) -> MagicMock:
        """Create a mock departed stop."""
        stop = MagicMock(spec=JourneyStop)
        stop.station_code = station_code
        stop.stop_sequence = stop_sequence
        stop.scheduled_arrival = scheduled_arrival
        stop.actual_arrival = actual_arrival or scheduled_arrival
        stop.actual_departure = actual_arrival or scheduled_arrival
        stop.has_departed_station = True
        stop.departure_source = "time_inference"
        return stop

    def test_validates_sequential_times_no_correction_needed(self, collector):
        """Test that correctly ordered times pass validation without changes."""
        base_time = now_et() - timedelta(minutes=20)

        stops = [
            self._create_departed_stop("PNK", 1, base_time, base_time),
            self._create_departed_stop(
                "PHR",
                2,
                base_time + timedelta(minutes=3),
                base_time + timedelta(minutes=3),
            ),
            self._create_departed_stop(
                "PJS",
                3,
                base_time + timedelta(minutes=6),
                base_time + timedelta(minutes=5),
            ),
        ]

        # Store original times
        original_times = [s.actual_arrival for s in stops]

        collector._validate_and_fix_stop_times(stops, "test_train")

        # Times should be unchanged
        for i, stop in enumerate(stops):
            assert stop.actual_arrival == original_times[i]

    def test_fixes_out_of_order_times(self, collector):
        """Test that out-of-order times are corrected using scheduled times."""
        base_time = now_et() - timedelta(minutes=20)

        # Stop 2 has a LATER time than stop 3 (impossible!)
        stops = [
            self._create_departed_stop("PNK", 1, base_time, base_time),
            self._create_departed_stop(
                "PHR",
                2,
                base_time + timedelta(minutes=3),
                base_time + timedelta(minutes=10),  # BAD: later than stop 3!
            ),
            self._create_departed_stop(
                "PJS",
                3,
                base_time + timedelta(minutes=6),
                base_time + timedelta(minutes=5),  # Earlier than stop 2
            ),
        ]

        collector._validate_and_fix_stop_times(stops, "test_train")

        # Stop 2's time should be corrected to scheduled
        assert stops[1].actual_arrival == base_time + timedelta(minutes=3)
        assert stops[1].actual_departure == base_time + timedelta(minutes=3)
        assert stops[1].departure_source == "time_corrected"

    def test_fixes_multiple_out_of_order_times(self, collector):
        """Test that multiple out-of-order times are all corrected."""
        base_time = now_et() - timedelta(minutes=20)

        # Multiple stops have times out of order
        stops = [
            self._create_departed_stop(
                "PNK", 1, base_time, base_time + timedelta(minutes=8)
            ),  # BAD
            self._create_departed_stop(
                "PHR",
                2,
                base_time + timedelta(minutes=3),
                base_time + timedelta(minutes=6),
            ),  # BAD
            self._create_departed_stop(
                "PJS",
                3,
                base_time + timedelta(minutes=6),
                base_time + timedelta(minutes=5),
            ),
            self._create_departed_stop(
                "PGR",
                4,
                base_time + timedelta(minutes=9),
                base_time + timedelta(minutes=9),
            ),
        ]

        collector._validate_and_fix_stop_times(stops, "test_train")

        # Stops 1 and 2 should be corrected to scheduled times
        assert stops[0].actual_arrival == base_time  # Corrected
        assert stops[1].actual_arrival == base_time + timedelta(minutes=3)  # Corrected
        # Stop 3 was fine
        assert stops[2].actual_arrival == base_time + timedelta(minutes=5)

    def test_handles_empty_stops(self, collector):
        """Test that empty stops list doesn't cause errors."""
        # Should not raise
        collector._validate_and_fix_stop_times([], "test_train")

    def test_handles_single_stop(self, collector):
        """Test that single stop doesn't cause errors."""
        base_time = now_et() - timedelta(minutes=20)
        stops = [self._create_departed_stop("PNK", 1, base_time, base_time)]

        # Should not raise
        collector._validate_and_fix_stop_times(stops, "test_train")

    def test_handles_non_departed_stops(self, collector):
        """Test that non-departed stops are excluded from validation."""
        base_time = now_et() - timedelta(minutes=20)

        departed_stop = self._create_departed_stop("PNK", 1, base_time, base_time)

        non_departed = MagicMock(spec=JourneyStop)
        non_departed.station_code = "PHR"
        non_departed.stop_sequence = 2
        non_departed.has_departed_station = False
        non_departed.actual_arrival = None

        stops = [departed_stop, non_departed]

        # Should not raise
        collector._validate_and_fix_stop_times(stops, "test_train")

    def test_preserves_sequential_consistency_source(self, collector):
        """Test that stops fixed via sequential_consistency keep that source."""
        base_time = now_et() - timedelta(minutes=20)

        stop1 = self._create_departed_stop(
            "PNK", 1, base_time, base_time + timedelta(minutes=10)
        )
        stop1.departure_source = "sequential_consistency"

        stop2 = self._create_departed_stop(
            "PHR", 2, base_time + timedelta(minutes=3), base_time + timedelta(minutes=5)
        )

        stops = [stop1, stop2]

        collector._validate_and_fix_stop_times(stops, "test_train")

        # Stop 1 is out of order but should keep sequential_consistency source
        assert stops[0].departure_source == "sequential_consistency"


class TestLineColorFiltering:
    """Tests for line color based filtering of arrivals.

    These tests verify that arrivals are filtered by line color to prevent
    cross-train matching when multiple lines serve the same destination.
    """

    @pytest.fixture
    def collector(self):
        """Create a PathCollector instance."""
        return PathCollector()

    @pytest.fixture
    def mock_session(self):
        """Create a mock database session."""
        session = MagicMock(spec=AsyncSession)
        session.scalars = AsyncMock(
            return_value=MagicMock(all=MagicMock(return_value=[]))
        )
        session.scalar = AsyncMock(return_value=None)
        session.execute = AsyncMock()
        session.flush = AsyncMock()
        session.add = MagicMock()
        return session

    @pytest.mark.asyncio
    async def test_filters_by_line_color(self, collector, mock_session):
        """Test that arrivals are filtered by line color when available."""
        now = datetime.now()

        # Create a journey with blue line color (HOB-33)
        journey = MagicMock(spec=TrainJourney)
        journey.id = 1
        journey.train_id = "test_train"
        journey.destination = "33rd Street"
        journey.line_color = "#4d92fb"  # Blue - HOB-33
        journey.is_completed = False

        # Set up the mock to return this journey
        mock_result = MagicMock()
        mock_result.all = MagicMock(return_value=[journey])
        mock_session.scalars = AsyncMock(return_value=mock_result)

        # Create arrivals from different lines to same destination
        arrivals = [
            PathArrival(
                station_code="PGR",
                headsign="33rd Street",
                direction="ToNY",
                minutes_away=5,
                arrival_time=now + timedelta(minutes=5),
                line_color="4D92FB",  # Blue - same line
                last_updated=now,
            ),
            PathArrival(
                station_code="PGR",
                headsign="33rd Street",
                direction="ToNY",
                minutes_away=8,
                arrival_time=now + timedelta(minutes=8),
                line_color="FF9900",  # Orange - different line!
                last_updated=now,
            ),
        ]

        # The journey stops at PGR; both arrivals land inside the match window,
        # so only the line color separates them.
        stop = MagicMock(spec=JourneyStop)
        stop.station_code = "PGR"
        stop.stop_sequence = 2
        stop.scheduled_arrival = now + timedelta(minutes=5)
        stop.scheduled_departure = None
        stop.updated_arrival = None
        stop.updated_departure = None
        stop.has_departed_station = False

        # Call _update_journeys
        with patch.object(
            collector, "_get_journey_stops", new_callable=AsyncMock
        ) as mock_get_stops:
            mock_get_stops.return_value = [stop]
            with patch.object(
                collector, "_update_stops_from_arrivals", new_callable=AsyncMock
            ) as mock_update:
                with patch(
                    "trackrat.collectors.path.collector.now_et", return_value=now
                ):
                    await collector._update_journeys(mock_session, arrivals, {})

        mock_update.assert_called_once()
        matching_arrivals = mock_update.call_args[0][3]  # 4th argument is arrivals

        # The blue-line journey claims the blue arrival, and the orange arrival
        # of a different line is left for its own journey.
        assert [a.line_color for a in matching_arrivals] == ["4D92FB"]


class TestTighterTolerance:
    """Tests for the tighter matching tolerance (5 minutes).

    PATH runs every 5-10 minutes, so 5-minute tolerance is more appropriate
    than 10 minutes to prevent cross-train matching.
    """

    @pytest.fixture
    def collector(self):
        """Create a PathCollector instance."""
        return PathCollector()

    def _create_stop(self, station_code: str, scheduled: datetime) -> MagicMock:
        """Create a mock stop."""
        stop = MagicMock(spec=JourneyStop)
        stop.station_code = station_code
        stop.scheduled_arrival = scheduled
        stop.scheduled_departure = None
        stop.updated_arrival = None
        stop.updated_departure = None
        return stop

    def test_matches_within_5_minutes(self, collector):
        """Test that arrivals within 5 minutes match."""
        base_time = datetime.now()

        stop = self._create_stop("PGR", base_time)

        arrivals = [
            PathArrival(
                station_code="PGR",
                headsign="WTC",
                direction="ToNY",
                minutes_away=5,
                arrival_time=base_time + timedelta(minutes=4),  # 4 min diff - matches
                line_color="D93A30",
                last_updated=base_time,
            ),
        ]

        result = collector._find_best_matching_arrival(stop, arrivals)

        assert result is not None
        assert result.arrival_time == base_time + timedelta(minutes=4)

    def test_rejects_beyond_5_minutes(self, collector):
        """Test that arrivals beyond 5 minutes don't match."""
        base_time = datetime.now()

        stop = self._create_stop("PGR", base_time)

        arrivals = [
            PathArrival(
                station_code="PGR",
                headsign="WTC",
                direction="ToNY",
                minutes_away=6,
                arrival_time=base_time + timedelta(minutes=6),  # 6 min diff - too far
                line_color="D93A30",
                last_updated=base_time,
            ),
        ]

        result = collector._find_best_matching_arrival(stop, arrivals)

        assert result is None

    def test_picks_closest_within_tolerance(self, collector):
        """Test that the closest matching arrival is selected."""
        base_time = datetime.now()

        stop = self._create_stop("PGR", base_time)

        arrivals = [
            PathArrival(
                station_code="PGR",
                headsign="WTC",
                direction="ToNY",
                minutes_away=4,
                arrival_time=base_time + timedelta(minutes=4),  # 4 min diff
                line_color="D93A30",
                last_updated=base_time,
            ),
            PathArrival(
                station_code="PGR",
                headsign="WTC",
                direction="ToNY",
                minutes_away=2,
                arrival_time=base_time + timedelta(minutes=2),  # 2 min diff - closer!
                line_color="D93A30",
                last_updated=base_time,
            ),
        ]

        result = collector._find_best_matching_arrival(stop, arrivals)

        assert result is not None
        # Should pick the closer one (2 min diff)
        assert result.arrival_time == base_time + timedelta(minutes=2)


# =============================================================================
# SESSION FLUSH ERROR HANDLING TESTS
# =============================================================================


class TestCollectJourneyDetailsFlushHandling:
    """Tests that session.flush() is not called unconditionally after exceptions.

    Bug: When _update_stops_from_arrivals raised a DB exception, the session
    entered a failed transaction state, but flush() at line 1471 executed
    unconditionally outside the try/except, producing "Can't reconnect until
    invalid transaction is rolled back" errors.

    Fix: flush() moved inside try block (happy path). Except block does
    rollback before persisting error-tracking fields.

    See: https://github.com/trackrat-dev/trackrat/issues/900
    """

    def _make_collector(self):
        """Create a PathCollector with a mocked client."""
        client = AsyncMock()
        # Non-empty: an empty response is a no-data cycle the refresh skips.
        client.get_all_arrivals = AsyncMock(
            return_value=[
                PathArrival(
                    station_code="P33",
                    headsign="33rd Street",
                    direction="ToNY",
                    minutes_away=3,
                    arrival_time=now_et() + timedelta(minutes=3),
                    line_color="4D92FB",
                    last_updated=None,
                )
            ]
        )
        collector = PathCollector(client=client)
        collector._find_updatable_journeys = AsyncMock(return_value=[])
        return collector

    def _make_journey(self, api_error_count=0):
        """Create a mock TrainJourney."""
        journey = MagicMock(spec=TrainJourney)
        journey.train_id = "PATH_PHO_33rdstree_1234567890"
        journey.destination = "33rd Street"
        journey.api_error_count = api_error_count
        journey.update_count = 0
        journey.is_expired = False
        journey.last_updated_at = None
        return journey

    @pytest.mark.asyncio
    async def test_flush_called_on_success(self):
        """On successful update, flush is called exactly once."""
        collector = self._make_collector()
        session = AsyncMock(spec=AsyncSession)
        journey = self._make_journey()

        collector._get_journey_stops = AsyncMock(return_value=[])
        collector._update_stops_from_arrivals = AsyncMock()

        await collector._collect_journey_details_impl(session, journey)

        session.flush.assert_called_once()
        # Error count should be reset to 0
        assert journey.api_error_count == 0

    @pytest.mark.asyncio
    async def test_no_flush_on_poisoned_session(self):
        """When _update_stops_from_arrivals raises, don't flush the broken session directly.

        Instead, rollback first, then flush error-tracking fields separately.
        """
        collector = self._make_collector()
        session = AsyncMock(spec=AsyncSession)
        journey = self._make_journey()

        collector._get_journey_stops = AsyncMock(return_value=[])
        collector._update_stops_from_arrivals = AsyncMock(
            side_effect=Exception("DB constraint violation")
        )

        await collector._collect_journey_details_impl(session, journey)

        # rollback should be called before the error-tracking flush
        session.rollback.assert_called_once()
        # flush should be called (for error tracking fields after rollback)
        session.flush.assert_called_once()

    @pytest.mark.asyncio
    async def test_error_count_incremented_after_rollback(self):
        """After exception and rollback, error count is incremented."""
        collector = self._make_collector()
        session = AsyncMock(spec=AsyncSession)
        journey = self._make_journey(api_error_count=1)

        collector._get_journey_stops = AsyncMock(return_value=[])
        collector._update_stops_from_arrivals = AsyncMock(
            side_effect=Exception("some API failure")
        )

        await collector._collect_journey_details_impl(session, journey)

        assert journey.api_error_count == 2
        assert journey.is_expired is False

    @pytest.mark.asyncio
    async def test_journey_expired_after_three_errors(self):
        """Journey is marked expired after 3 consecutive non-DB errors."""
        collector = self._make_collector()
        session = AsyncMock(spec=AsyncSession)
        journey = self._make_journey(api_error_count=2)

        collector._get_journey_stops = AsyncMock(return_value=[])
        collector._update_stops_from_arrivals = AsyncMock(
            side_effect=Exception("API returned invalid response")
        )

        await collector._collect_journey_details_impl(session, journey)

        assert journey.api_error_count == 3
        assert journey.is_expired is True

    @pytest.mark.asyncio
    async def test_deadlock_error_propagates_for_retry(self):
        """DB deadlock errors re-raise so retry_on_deadlock in JIT can retry them.

        Codex Review feedback: the broad except must not swallow retriable DB
        concurrency errors (deadlocks, serialization failures), because the JIT
        flow wraps this in retry_on_deadlock which needs to see the exception.
        """
        collector = self._make_collector()
        session = AsyncMock(spec=AsyncSession)
        journey = self._make_journey()

        collector._get_journey_stops = AsyncMock(return_value=[])
        collector._update_stops_from_arrivals = AsyncMock(
            side_effect=Exception("deadlock detected")
        )

        with pytest.raises(Exception, match="deadlock detected"):
            await collector._collect_journey_details_impl(session, journey)

        # Error count should NOT be incremented — this is a DB issue, not an API error
        assert journey.api_error_count == 0

    @pytest.mark.asyncio
    async def test_serialization_error_propagates_for_retry(self):
        """DB serialization failures also re-raise for retry_on_deadlock."""
        collector = self._make_collector()
        session = AsyncMock(spec=AsyncSession)
        journey = self._make_journey()

        collector._get_journey_stops = AsyncMock(return_value=[])
        # Simulate flush raising a serialization error
        session.flush = AsyncMock(
            side_effect=Exception("could not serialize access due to concurrent update")
        )
        collector._update_stops_from_arrivals = AsyncMock()

        with pytest.raises(Exception, match="could not serialize access"):
            await collector._collect_journey_details_impl(session, journey)

    @pytest.mark.asyncio
    async def test_error_tracking_flush_failure_handled(self):
        """If rollback+flush for error tracking also fails, it's caught gracefully."""
        collector = self._make_collector()
        session = AsyncMock(spec=AsyncSession)
        journey = self._make_journey()

        collector._get_journey_stops = AsyncMock(return_value=[])
        collector._update_stops_from_arrivals = AsyncMock(
            side_effect=Exception("original error")
        )
        # The rollback succeeds but the subsequent flush fails
        session.rollback = AsyncMock()
        session.flush = AsyncMock(side_effect=Exception("session completely broken"))

        # Should NOT raise — error is caught and logged
        await collector._collect_journey_details_impl(session, journey)


# =============================================================================
# FUTURE-TIMESTAMP GUARD ON DEPARTED STOPS (issue #1701)
# =============================================================================


class TestDepartedStopsNeverCarryFutureTimes:
    """Every site that latches ``has_departed_station`` must stamp a past time.

    ``hide_departed`` keeps a row whose
    ``coalesce(actual_departure, scheduled_departure)`` is still upcoming, even
    when the departed flag is set (issue #1422). So a stop written as departed
    with a *future* stamp is served as a boardable departure at a station the
    train has not reached — issue #1701.

    On PATH the schedule itself is unreliable for this purpose: mid-route
    discoveries back-compute every stop time from a RidePATH *prediction*, so
    ``scheduled_arrival`` can be in the future on a journey whose later stops
    are genuinely departed. Each site below therefore has to check, not assume.
    """

    @pytest.fixture
    def collector(self):
        client = AsyncMock()
        client.close = AsyncMock()
        return PathCollector(client=client)

    @pytest.fixture
    def mock_session(self):
        session = AsyncMock()
        session.execute = AsyncMock()
        session.add = MagicMock()
        session.flush = AsyncMock()
        scalars_result = MagicMock()
        scalars_result.all.return_value = []
        session.scalars = AsyncMock(return_value=scalars_result)
        return session

    @pytest.fixture
    def mock_transit_analyzer(self):
        analyzer = MagicMock()
        analyzer.analyze_new_segments = AsyncMock(return_value=0)
        analyzer.analyze_journey = AsyncMock()
        return analyzer

    @pytest.fixture
    def journey(self):
        journey = MagicMock(spec=TrainJourney)
        journey.id = 1
        journey.train_id = "PATH_PNK_wtc_1701"
        journey.destination = "World Trade Center"
        journey.origin_station_code = "PNK"
        journey.terminal_station_code = "PWC"
        journey.line_color = "D93A30"
        journey.is_completed = False
        journey.stops_count = 6
        return journey

    @staticmethod
    def _stop(code: str, sequence: int, scheduled_arrival: datetime) -> MagicMock:
        stop = MagicMock(spec=JourneyStop)
        stop.station_code = code
        stop.station_name = code
        stop.stop_sequence = sequence
        stop.scheduled_arrival = scheduled_arrival
        stop.scheduled_departure = scheduled_arrival
        stop.actual_arrival = None
        stop.actual_departure = None
        stop.updated_arrival = None
        stop.updated_departure = None
        stop.has_departed_station = False
        stop.departure_source = None
        stop.arrival_source = None
        stop.updated_at = None
        return stop

    async def _run_update(
        self, collector, mock_session, journey, stops, arrivals, now, analyzer
    ):
        with patch("trackrat.collectors.path.collector.now_et", return_value=now):
            with patch(
                "trackrat.collectors.path.collector.TransitAnalyzer",
                return_value=analyzer,
            ):
                await collector._update_stops_from_arrivals(
                    mock_session, journey, stops, arrivals
                )

    # -- Site: post-loop sequential consistency -------------------------------

    @pytest.mark.asyncio
    async def test_sequential_consistency_does_not_stamp_future_schedule(
        self, collector, mock_session, journey, mock_transit_analyzer
    ):
        """A later stop is confirmed departed while earlier schedules are future.

        This is the exact shape a mid-route discovery leaves behind: PNK/PHR
        were laid out from a prediction and sit in the future, then a real
        RidePATH observation confirms PGR was passed a minute ago. Sequential
        consistency must latch PNK/PHR departed — the train cannot have skipped
        them — without copying their future schedule into ``actual_departure``.
        """
        now = datetime.now()
        phr_scheduled = now - timedelta(minutes=1)
        stops = [
            self._stop("PNK", 1, now - timedelta(minutes=4)),
            self._stop("PHR", 2, phr_scheduled),
            self._stop("PJS", 3, now + timedelta(minutes=2)),
            self._stop("PGR", 4, now + timedelta(minutes=4, seconds=50)),
        ]
        # The train is running ~5 minutes ahead of its back-computed schedule:
        # RidePATH puts it at PGR now, while PJS is still scheduled at now+2.
        arrivals = [
            PathArrival(
                station_code="PGR",
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=0,
                arrival_time=now,
                line_color="D93A30",
                last_updated=now,
            )
        ]

        await self._run_update(
            collector,
            mock_session,
            journey,
            stops,
            arrivals,
            now,
            mock_transit_analyzer,
        )

        pnk, phr, pjs, pgr = stops
        assert pgr.has_departed_station is True, "PGR was observed as passed"
        assert pnk.has_departed_station is True, "PNK is 4 minutes past its schedule"

        # PJS is latched by the post-loop pass and its schedule is in the future,
        # so the stamp must come from wall clock instead.
        assert (
            pjs.has_departed_station is True
        ), "PJS must stay sequentially consistent with PGR"
        assert pjs.departure_source == "sequential_consistency"
        assert pjs.actual_departure == now, (
            f"PJS was stamped {pjs.actual_departure}; a future stamp would be "
            f"served as a boardable departure at a station already passed"
        )
        assert pjs.actual_arrival == now

        # PHR is latched by the same pass but its schedule is admissible, so it
        # must be preserved rather than clamped.
        assert phr.has_departed_station is True
        assert phr.departure_source == "sequential_consistency"
        assert phr.actual_departure == phr_scheduled

        for stop in stops:
            assert stop.actual_departure <= now, (
                f"{stop.station_code} carries a future actual_departure "
                f"({stop.actual_departure}) while flagged departed"
            )

    @pytest.mark.asyncio
    async def test_sequential_consistency_preserves_admissible_schedule(
        self, collector, mock_session, journey, mock_transit_analyzer
    ):
        """The legitimate case must keep using the schedule, not clamp to now.

        PHR is scheduled one minute ago — inside the 2-minute grace period that
        makes the tier-3 time inference decline it — so the post-loop pass is
        what latches it. Its schedule is in the past, so it is admissible and
        must be preserved rather than replaced with wall clock.
        """
        now = datetime.now()
        phr_scheduled = now - timedelta(minutes=1)
        stops = [
            self._stop("PHR", 1, phr_scheduled),
            self._stop("PGR", 2, now + timedelta(seconds=30)),
        ]
        arrivals = [
            PathArrival(
                station_code="PGR",
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=0,
                arrival_time=now - timedelta(seconds=30),
                line_color="D93A30",
                last_updated=now,
            )
        ]

        await self._run_update(
            collector,
            mock_session,
            journey,
            stops,
            arrivals,
            now,
            mock_transit_analyzer,
        )

        assert stops[0].has_departed_station is True
        assert stops[0].departure_source == "sequential_consistency"
        assert (
            stops[0].actual_departure == phr_scheduled
        ), "an admissible past schedule must be preserved, not clamped to now"

    # -- Site: in-loop sequential inference -----------------------------------

    @pytest.mark.asyncio
    async def test_sequential_inference_does_not_stamp_future_schedule(
        self, collector, mock_session, journey, mock_transit_analyzer
    ):
        """Out-of-order stop lists carry the same future-schedule guard.

        Previously handled by a separate in-loop branch; now unified into the
        sequential-consistency pass so out-of-order stop lists still clamp
        future schedules to ``now``.
        """
        now = datetime.now()
        passed = self._stop("PGR", 3, now + timedelta(minutes=4, seconds=50))
        earlier = self._stop("PHR", 2, now + timedelta(minutes=6))
        stops = [passed, earlier]  # deliberately out of sequence order

        arrivals = [
            PathArrival(
                station_code="PGR",
                headsign="World Trade Center",
                direction="ToNY",
                minutes_away=0,
                arrival_time=now,
                line_color="D93A30",
                last_updated=now,
            )
        ]

        await self._run_update(
            collector,
            mock_session,
            journey,
            stops,
            arrivals,
            now,
            mock_transit_analyzer,
        )

        assert passed.has_departed_station is True, "PGR was observed as passed"
        assert earlier.has_departed_station is True
        assert earlier.departure_source == "sequential_consistency"
        assert (
            earlier.actual_departure <= now
        ), f"PHR was stamped {earlier.actual_departure}, in the future"

    # -- Site: out-of-order time correction -----------------------------------

    def test_out_of_order_fix_does_not_fall_back_to_a_future_schedule(self, collector):
        """The ordering repair must not swap a bad time for a future one.

        ``_validate_and_fix_stop_times`` normally rewrites an out-of-order stop
        to its scheduled time. On a back-computed PATH journey that schedule can
        itself be in the future, which would trade an ordering bug for a
        rider-visible one. The following stop's time is both in the past and the
        bound the repair exists to restore.
        """
        now = datetime.now()

        current = self._stop("PHR", 1, now + timedelta(minutes=6))  # future schedule
        current.has_departed_station = True
        current.actual_arrival = now + timedelta(minutes=10)  # out of order
        current.actual_departure = now + timedelta(minutes=10)

        following = self._stop("PJS", 2, now - timedelta(minutes=2))
        following.has_departed_station = True
        following.actual_arrival = now - timedelta(minutes=2)
        following.actual_departure = now - timedelta(minutes=2)

        with patch("trackrat.collectors.path.collector.now_et", return_value=now):
            collector._validate_and_fix_stop_times([current, following], "PATH_test")

        assert (
            current.actual_arrival == following.actual_arrival
        ), "the repair should fall back to the following stop's time"
        assert (
            current.actual_departure <= now
        ), f"PHR was corrected to {current.actual_departure}, still in the future"
        assert (
            current.actual_arrival <= following.actual_arrival
        ), "ordering must be restored, which is the point of the repair"


# =============================================================================
# ONE-TO-ONE MATCHING (issue #1723)
# =============================================================================


def _jsq_arrival(
    station_code: str,
    minutes_away: int,
    base: datetime,
    headsign: str = "33rd Street",
    line_color: str = "FF9900",
) -> PathArrival:
    """A RidePATH prediction on the JSQ-33 line (orange, 2-4 min headways)."""
    return PathArrival(
        station_code=station_code,
        headsign=headsign,
        direction="ToNY",
        minutes_away=minutes_away,
        arrival_time=base + timedelta(minutes=minutes_away),
        line_color=line_color,
        last_updated=None,
    )


class TestMatchInOrder:
    """Tests for _match_in_order, the shared assignment primitive."""

    def _times(self, base, *minutes):
        return [base + timedelta(minutes=m) for m in minutes]

    def test_closest_pair_never_strands_its_neighbours(self):
        """Maximum cardinality beats minimum distance.

        Existing trains at 10:00 and 10:04, sightings at 10:03 and 10:08. The
        single closest pair is 10:03 -> 10:04, but taking it leaves 10:00 with
        nothing and makes 10:08 look like a train we have never seen. Pairing
        10:03 -> 10:00 and 10:08 -> 10:04 costs more in total and is right.
        """
        base = now_et()

        assignment = _match_in_order(
            self._times(base, 3, 8), self._times(base, 0, 4), 5
        )

        assert assignment == {0: 0, 1: 1}

    def test_pairings_do_not_cross(self):
        """PATH trains on a line do not overtake, so neither do their pairings."""
        base = now_et()

        assignment = _match_in_order(
            self._times(base, 0, 1), self._times(base, 1, 2), 5
        )

        assert assignment == {0: 0, 1: 1}

    def test_unmatchable_entries_are_skipped_not_forced(self):
        """A train with no counterpart inside tolerance is left unpaired."""
        base = now_et()

        assignment = _match_in_order(
            self._times(base, 0, 30, 60), self._times(base, 1, 61), 5
        )

        assert assignment == {0: 0, 2: 1}

    def test_closest_of_several_candidates_wins_at_equal_cardinality(self):
        base = now_et()

        assignment = _match_in_order(self._times(base, 4), self._times(base, 0, 3), 5)

        assert assignment == {0: 1}

    def test_everything_outside_tolerance_pairs_nothing(self):
        base = now_et()

        assert _match_in_order(self._times(base, 0), self._times(base, 20), 5) == {}

    def test_per_entry_tolerance_narrows_only_that_entry(self):
        """A precisely known time cannot borrow the wide window.

        Sightings at 4 and 8 against journeys at 0 and 4: under one 5-minute
        window both pair, sliding 4 onto 0 and 8 onto 4. With 2 minutes for
        the second sighting (a countdown at the origin), 8 has nothing within
        reach, and 4 takes its own journey at zero separation.
        """
        base = now_et()
        sightings = self._times(base, 4, 8)
        journeys = self._times(base, 0, 4)

        assert _match_in_order(sightings, journeys, 5) == {0: 0, 1: 1}
        assert _match_in_order(sightings, journeys, [5, 2]) == {0: 1}

    def test_empty_inputs_pair_nothing(self):
        base = now_et()

        assert _match_in_order([], self._times(base, 0), 5) == {}
        assert _match_in_order(self._times(base, 0), [], 5) == {}


class TestClusterSightings:
    """Tests for _cluster_sightings, which collapses repeat sightings."""

    def _candidates(self, arrivals):
        candidates = [_build_train_candidate(arrival, {}) for arrival in arrivals]
        assert all(candidates), "every arrival in these tests resolves to a route"
        return candidates

    def test_two_stations_seeing_one_train_collapse(self):
        """PJS -> PGR is 3 minutes and PJS -> PNP is 6, so both imply the same origin."""
        base = now_et()
        clusters = _cluster_sightings(
            self._candidates(
                [_jsq_arrival("PGR", 3, base), _jsq_arrival("PNP", 6, base)]
            )
        )

        assert len(clusters) == 1
        assert clusters[0].origin_station == "PJS"
        # The sighting nearest the origin carries the least back-calculation.
        assert clusters[0].arrival.station_code == "PGR"

    def test_two_arrivals_at_one_station_are_never_one_train(self):
        """RidePATH never lists the same train twice at a station.

        Two trains 1 minute apart at PJS are inside SAME_TRAIN_TOLERANCE_MINUTES
        of each other; only the same-station rule keeps them separate.
        """
        base = now_et()
        clusters = _cluster_sightings(
            self._candidates(
                [_jsq_arrival("PJS", 1, base), _jsq_arrival("PJS", 2, base)]
            )
        )

        assert len(clusters) == 2

    def test_a_full_headway_apart_is_two_trains_even_across_stations(self):
        """The merge tolerance is exclusive, so it never eats a whole headway.

        PGR at +3 implies origin base; PNP at +8 implies origin base+2 — exactly
        PATH's tightest per-line headway apart, at different stations, so
        nothing but the threshold separates them.
        """
        base = now_et()
        clusters = _cluster_sightings(
            self._candidates(
                [_jsq_arrival("PGR", 3, base), _jsq_arrival("PNP", 8, base)]
            )
        )

        assert len(clusters) == 2

    def test_sightings_further_apart_than_the_tolerance_are_separate_trains(self):
        """PGR at +3 implies origin base; PNP at +12 implies origin base+6."""
        base = now_et()
        clusters = _cluster_sightings(
            self._candidates(
                [_jsq_arrival("PGR", 3, base), _jsq_arrival("PNP", 12, base)]
            )
        )

        assert len(clusters) == 2

    def test_clusters_come_back_in_departure_order(self):
        base = now_et()
        clusters = _cluster_sightings(
            self._candidates(
                [
                    _jsq_arrival("PJS", 6, base),
                    _jsq_arrival("PJS", 1, base),
                    _jsq_arrival("PJS", 4, base),
                ]
            )
        )

        assert [c.arrival.minutes_away for c in clusters] == [1, 4, 6]


class TestBuildTrainCandidate:
    """Tests for _build_train_candidate, which resolves a sighting onto a route."""

    def test_mid_route_sighting_back_calculates_the_origin_departure(self):
        base = now_et()
        candidate = _build_train_candidate(_jsq_arrival("PGR", 3, base), {})

        assert candidate is not None
        assert candidate.origin_station == "PJS"
        assert candidate.minutes_from_origin == 3.0
        assert normalize_to_et(candidate.origin_departure) == normalize_to_et(base)

    def test_unknown_destination_is_dropped(self):
        base = now_et()
        candidate = _build_train_candidate(
            _jsq_arrival("PJS", 3, base, headsign="Somewhere Else"), {}
        )

        assert candidate is None

    def test_sighting_off_the_resolved_route_is_dropped(self):
        """Nothing to work backwards from means no candidate at all.

        The route resolver and the origin inference agree today, so this branch
        is defensive — but if they ever disagree the fallback must not be a
        fabricated origin time, which would flow into both the train_id and
        every stop time.
        """
        base = now_et()
        with patch(
            "trackrat.collectors.path.collector.get_path_route_and_stops",
            return_value=("861", ["PJS", "PNP", "PCH", "P9S", "P14", "P23", "P33"]),
        ):
            candidate = _build_train_candidate(_jsq_arrival("PGR", 3, base), {})

        assert candidate is None


class TestAssignArrivalsToJourneys:
    """Tests for _assign_arrivals_to_journeys, the update-phase claim."""

    def _journey(self, destination="33rd Street", line_color="#ff9900"):
        journey = MagicMock(spec=TrainJourney)
        journey.destination = destination
        journey.line_color = line_color
        return journey

    def _stop(self, station_code, scheduled_arrival, *, has_departed=False):
        stop = MagicMock(spec=JourneyStop)
        stop.station_code = station_code
        stop.scheduled_arrival = scheduled_arrival
        stop.scheduled_departure = None
        stop.updated_arrival = None
        stop.updated_departure = None
        stop.has_departed_station = has_departed
        return stop

    def test_one_arrival_cannot_land_on_two_journeys(self):
        """The nearer journey claims it; the other is left with nothing.

        Both stops are inside the +/-5 min window of the single PGR arrival,
        which is exactly the overlap a 4-minute headway produces.
        """
        base = now_et()
        near = self._journey()
        far = self._journey()
        arrivals = [_jsq_arrival("PGR", 7, base)]

        assigned = _assign_arrivals_to_journeys(
            [
                (far, [self._stop("PGR", base + timedelta(minutes=3))]),
                (near, [self._stop("PGR", base + timedelta(minutes=7))]),
            ],
            arrivals,
        )

        assert assigned == {1: arrivals}

    def test_consecutive_trains_each_claim_their_own_arrival(self):
        base = now_et()
        first = self._journey()
        second = self._journey()
        arrivals = [_jsq_arrival("PGR", 3, base), _jsq_arrival("PGR", 7, base)]

        assigned = _assign_arrivals_to_journeys(
            [
                (first, [self._stop("PGR", base + timedelta(minutes=3))]),
                (second, [self._stop("PGR", base + timedelta(minutes=7))]),
            ],
            arrivals,
        )

        assert assigned == {0: [arrivals[0]], 1: [arrivals[1]]}

    def test_a_shared_delay_does_not_strand_both_journeys(self):
        """Every train running late shifts the arrivals off the stop schedule.

        Stops due at +3 and +7, trains actually turning up at +6 and +11. The
        single closest pair (+7 stop to the +6 arrival) would leave the +3 stop
        with no arrival and the +11 arrival with no journey — one train wearing
        another's time and the other collecting a no-arrival strike.
        """
        base = now_et()
        first = self._journey()
        second = self._journey()
        arrivals = [_jsq_arrival("PGR", 6, base), _jsq_arrival("PGR", 11, base)]

        assigned = _assign_arrivals_to_journeys(
            [
                (first, [self._stop("PGR", base + timedelta(minutes=3))]),
                (second, [self._stop("PGR", base + timedelta(minutes=7))]),
            ],
            arrivals,
        )

        assert assigned == {0: [arrivals[0]], 1: [arrivals[1]]}

    def test_a_journey_claims_one_arrival_per_station(self):
        """A journey tracks its own progress across stations, not a queue at one."""
        base = now_et()
        journey = self._journey()
        arrivals = [_jsq_arrival("PGR", 3, base), _jsq_arrival("PNP", 6, base)]

        assigned = _assign_arrivals_to_journeys(
            [
                (
                    journey,
                    [
                        self._stop("PGR", base + timedelta(minutes=3)),
                        self._stop("PNP", base + timedelta(minutes=6)),
                    ],
                )
            ],
            arrivals,
        )

        assert sorted(a.station_code for a in assigned[0]) == ["PGR", "PNP"]

    def test_line_color_beats_proximity(self):
        """Two lines share a destination; the colour says which train is whose."""
        base = now_et()
        orange = self._journey(line_color="#ff9900")
        blue_arrival = _jsq_arrival("PCH", 4, base, line_color="4D92FB")
        orange_arrival = _jsq_arrival("PCH", 6, base, line_color="FF9900")

        assigned = _assign_arrivals_to_journeys(
            [(orange, [self._stop("PCH", base + timedelta(minutes=4))])],
            [blue_arrival, orange_arrival],
        )

        assert assigned == {0: [orange_arrival]}

    def test_arrival_outside_the_window_is_not_claimed(self):
        base = now_et()
        journey = self._journey()

        assigned = _assign_arrivals_to_journeys(
            [(journey, [self._stop("PGR", base + timedelta(minutes=3))])],
            [_jsq_arrival("PGR", 20, base)],
        )

        assert assigned == {}

    def test_different_destination_is_not_claimed(self):
        base = now_et()
        journey = self._journey(destination="World Trade Center")

        assigned = _assign_arrivals_to_journeys(
            [(journey, [self._stop("PGR", base + timedelta(minutes=3))])],
            [_jsq_arrival("PGR", 3, base)],
        )

        assert assigned == {}

    def test_departed_stop_does_not_claim_following_trains_arrival(self):
        """An already-departed stop must never claim the next train's arrival (#2091)."""
        base = now_et()
        journey = self._journey()
        departed_origin = JourneyStop(
            station_code="PJS",
            stop_sequence=1,
            scheduled_arrival=None,
            scheduled_departure=base,
            updated_arrival=None,
            updated_departure=base,
            has_departed_station=True,
        )
        next_train_at_origin = _jsq_arrival("PJS", 4, base)

        assigned = _assign_arrivals_to_journeys(
            [(journey, [departed_origin])],
            [next_train_at_origin],
        )

        assert assigned == {}


class TestProjectedPassTime:
    """The time a passed stop is inferred at, origin included (#2043)."""

    def test_intermediate_stop_uses_its_scheduled_arrival(self):
        """A stop with an arrival side is projected by its scheduled arrival."""
        arrival = now_et() - timedelta(minutes=3)
        stop = JourneyStop(
            station_code="PHR",
            stop_sequence=2,
            scheduled_arrival=arrival,
            scheduled_departure=arrival,
            updated_departure=arrival + timedelta(minutes=1),
        )
        assert _projected_pass_time(stop) == arrival

    def test_origin_uses_its_departure_estimate(self):
        """The origin has no scheduled_arrival; its live departure estimate wins.

        Returning None here is what made every departed-stop fallback stamp
        the origin with ``now``, which the ordering repair then moved onto the
        next stop's time.
        """
        anchor = now_et() - timedelta(minutes=6)
        estimate = anchor + timedelta(minutes=1)
        origin = JourneyStop(
            station_code="PNK",
            stop_sequence=1,
            scheduled_arrival=None,
            scheduled_departure=anchor,
            updated_departure=estimate,
        )
        result = _projected_pass_time(origin)
        print(f"origin anchor={anchor} estimate={estimate} projected={result}")
        assert result == estimate

    def test_origin_without_estimate_falls_back_to_anchor(self):
        """With no averaged estimate the discovery anchor is the projection."""
        anchor = now_et() - timedelta(minutes=6)
        origin = JourneyStop(
            station_code="PNK",
            stop_sequence=1,
            scheduled_departure=anchor,
        )
        assert _projected_pass_time(origin) == anchor

    def test_stop_with_no_times_projects_nothing(self):
        """No time at all leaves callers to choose their own fallback."""
        assert _projected_pass_time(JourneyStop(station_code="PNK")) is None


class TestPathCollectorErrorPropagation:
    """Issue #2099: upstream RidePATH fetch failures must propagate after rollback."""

    @pytest.mark.asyncio
    async def test_collect_propagates_upstream_api_error(self):
        """Upstream HTTP/network failure must propagate instead of returning error dict."""
        import httpx

        client = AsyncMock()
        client.get_all_arrivals = AsyncMock(
            side_effect=httpx.ConnectError("RidePATH unreachable")
        )
        client.close = AsyncMock()
        session = AsyncMock(spec=AsyncSession)
        collector = PathCollector(client=client)

        with pytest.raises(httpx.ConnectError, match="RidePATH unreachable"):
            await collector.collect(session)

        session.commit.assert_not_called()
        session.rollback.assert_awaited()


class TestExpectedStopTime:
    """Tests for _expected_stop_time and live-estimate Phase 2 matching (#2091)."""

    def test_prefers_updated_arrival_over_scheduled(self):
        scheduled = now_et()
        updated = scheduled + timedelta(minutes=7)
        stop = JourneyStop(
            station_code="PGR",
            stop_sequence=2,
            scheduled_arrival=scheduled,
            updated_arrival=updated,
        )
        assert _expected_stop_time(stop) == updated

    def test_origin_stop_falls_back_to_departure_side(self):
        scheduled = now_et()
        updated = scheduled + timedelta(minutes=2)
        origin = JourneyStop(
            station_code="PJS",
            stop_sequence=1,
            scheduled_arrival=None,
            updated_arrival=None,
            scheduled_departure=scheduled,
            updated_departure=updated,
        )
        assert _expected_stop_time(origin) == updated

        origin.updated_departure = None
        assert _expected_stop_time(origin) == scheduled

    def test_no_times_returns_none(self):
        assert _expected_stop_time(JourneyStop(station_code="PJS")) is None

    def test_assign_and_match_origin_stop_with_none_scheduled_arrival(self):
        """Origin stops (scheduled_arrival=None) must claim and match RidePATH countdowns."""
        base = now_et()
        journey = MagicMock(spec=TrainJourney)
        journey.destination = "33rd Street"
        journey.line_color = "#ff9900"
        origin = JourneyStop(
            station_code="PJS",
            stop_sequence=1,
            scheduled_arrival=None,
            scheduled_departure=base + timedelta(minutes=2),
            updated_arrival=None,
            updated_departure=base + timedelta(minutes=2),
        )
        arrival = _jsq_arrival("PJS", 3, base)

        assigned = _assign_arrivals_to_journeys([(journey, [origin])], [arrival])
        assert assigned == {0: [arrival]}

        matched = PathCollector()._find_best_matching_arrival(origin, assigned[0])
        assert matched == arrival

    def test_assign_and_match_delayed_stop_beyond_5m_from_scheduled(self):
        """A stop delayed +7 min matches against updated_arrival, not frozen scheduled_arrival."""
        base = now_et()
        journey = MagicMock(spec=TrainJourney)
        journey.destination = "33rd Street"
        journey.line_color = "#ff9900"
        stop = JourneyStop(
            station_code="P14",
            stop_sequence=6,
            scheduled_arrival=base,
            updated_arrival=base + timedelta(minutes=6),
        )
        arrival = _jsq_arrival("P14", 7, base)

        assigned = _assign_arrivals_to_journeys([(journey, [stop])], [arrival])
        assert assigned == {0: [arrival]}

        matched = PathCollector()._find_best_matching_arrival(stop, assigned[0])
        assert matched == arrival
