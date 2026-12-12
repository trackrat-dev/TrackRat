"""
Unit tests for departure deduplication logic.

Tests the _make_dedup_keys and _merge_departures functions to ensure
GTFS scheduled data and real-time API data are properly deduplicated.

Key scenarios:
1. Matching by train_id (primary key)
2. Matching by line+time (fallback key)
3. NJT line code normalization (truncated "No" -> "NC", mixed-case legacy codes)
4. Amtrak train_id normalization (strip "A" prefix)
"""

from datetime import date, datetime

import pytest
from unittest.mock import MagicMock

from trackrat.models.api import (
    DataFreshness,
    LineInfo,
    StationInfo,
    TrainDeparture,
    TrainPosition,
)
from trackrat.services.departure import DepartureService, _destination_prefix
from trackrat.utils.time import ET


class TestDestinationPrefix:
    """Tests for the _destination_prefix helper."""

    def test_lowercases_and_strips(self):
        assert _destination_prefix("Suffern") == "suffern"

    def test_strips_via_suffix(self):
        assert _destination_prefix("Suffern via Hoboken") == "suffern"

    def test_handles_leading_whitespace(self):
        assert _destination_prefix("  Suffern ") == "suffern"

    def test_empty_string_for_none(self):
        assert _destination_prefix(None) == ""

    def test_empty_string_for_empty(self):
        assert _destination_prefix("") == ""

    def test_distinct_termini_compare_unequal(self):
        assert _destination_prefix("Suffern") != _destination_prefix("Port Jervis")

    def test_distinct_termini_with_shared_leading_word_compare_unequal(self):
        """First-word-only collapse would mis-merge 'Long Branch' with
        'Long Island' or 'Atlantic City' with 'Atlantic Highlands'. Full
        normalized text keeps them distinct."""
        assert _destination_prefix("Long Branch") != _destination_prefix("Long Island")
        assert _destination_prefix("Atlantic City") != _destination_prefix(
            "Atlantic Highlands"
        )
        assert _destination_prefix("Bay Head") != _destination_prefix("Bay Ridge")

    def test_multi_word_terminus_preserved(self):
        assert _destination_prefix("Long Branch") == "long branch"

    def test_via_suffix_with_multi_word_origin(self):
        assert _destination_prefix("Bay Head via Long Branch") == "bay head"

    def test_strips_transit_center_suffix(self):
        """NJT schedule API 'TRENTON TRANSIT CENTER' vs real-time 'Trenton'."""
        assert _destination_prefix("TRENTON TRANSIT CENTER") == "trenton"
        assert _destination_prefix("Trenton") == "trenton"
        assert _destination_prefix("TRENTON TRANSIT CENTER") == _destination_prefix(
            "Trenton"
        )

    def test_strips_sec_marker(self):
        """Real-time 'Long Branch -SEC &#9992' vs schedule 'LONG BRANCH' (#1839)."""
        assert _destination_prefix("Long Branch -SEC &#9992") == "long branch"
        assert _destination_prefix("Long Branch -SEC &#9992") == _destination_prefix(
            "LONG BRANCH"
        )


class TestMakeDedupKeys:
    """Tests for _make_dedup_keys function."""

    def setup_method(self):
        # Create a minimal DepartureService without database
        self.service = DepartureService.__new__(DepartureService)

    def _create_departure(
        self,
        train_id: str,
        line_code: str,
        scheduled_time: datetime,
        data_source: str = "NJT",
        journey_date: date | None = None,
        is_cancelled: bool = False,
    ) -> TrainDeparture:
        """Create a TrainDeparture for testing."""
        return TrainDeparture(
            train_id=train_id,
            journey_date=journey_date or scheduled_time.date(),
            line=LineInfo(code=line_code, name="Test Line", color="#000000"),
            destination="Test Destination",
            departure=StationInfo(
                code="NY",
                name="New York Penn Station",
                scheduled_time=scheduled_time,
                updated_time=None,
                actual_time=None,
                track=None,
            ),
            arrival=None,
            train_position=TrainPosition(
                last_departed_station_code=None,
                at_station_code=None,
                next_station_code=None,
                between_stations=False,
            ),
            data_freshness=DataFreshness(
                last_updated=scheduled_time,
                age_seconds=0,
                update_count=None,
                collection_method=None,
            ),
            data_source=data_source,
            is_cancelled=is_cancelled,
        )

    def test_primary_key_format(self):
        """Test primary key includes train_id, date, and source."""
        departure = self._create_departure(
            train_id="3936",
            line_code="NE",
            scheduled_time=ET.localize(datetime(2026, 1, 20, 9, 15)),
            data_source="NJT",
        )

        primary, fallbacks = self.service._make_dedup_keys(departure)

        assert primary == "3936:2026-01-20:NJT"

    def test_fallback_keys_include_time_tolerance(self):
        """Test fallback keys include current time and ±1 minute for tolerance."""
        departure = self._create_departure(
            train_id="3936",
            line_code="NE",
            scheduled_time=ET.localize(datetime(2026, 1, 20, 9, 15)),
            data_source="NJT",
        )

        primary, fallbacks = self.service._make_dedup_keys(departure)

        # Should have 3 keys: 09:14, 09:15, 09:16
        assert len(fallbacks) == 3
        assert "NE:NJT:2026-01-20:09:14" in fallbacks
        assert "NE:NJT:2026-01-20:09:15" in fallbacks
        assert "NE:NJT:2026-01-20:09:16" in fallbacks

    def test_no_primary_key_when_train_id_missing(self):
        """Test no primary key when train_id is empty."""
        departure = self._create_departure(
            train_id="",
            line_code="NE",
            scheduled_time=ET.localize(datetime(2026, 1, 20, 9, 15)),
        )

        primary, fallbacks = self.service._make_dedup_keys(departure)

        assert primary is None
        assert "NE:NJT:2026-01-20:09:15" in fallbacks

    def test_no_primary_key_when_train_id_unknown(self):
        """Test no primary key when train_id is 'Unknown'."""
        departure = self._create_departure(
            train_id="Unknown",
            line_code="NE",
            scheduled_time=ET.localize(datetime(2026, 1, 20, 9, 15)),
        )

        primary, fallbacks = self.service._make_dedup_keys(departure)

        assert primary is None

    def test_amtrak_train_id_normalized(self):
        """Test Amtrak train_id has 'A' prefix stripped."""
        departure = self._create_departure(
            train_id="A2205",
            line_code="AM",
            scheduled_time=ET.localize(datetime(2026, 1, 20, 9, 15)),
            data_source="AMTRAK",
        )

        primary, fallbacks = self.service._make_dedup_keys(departure)

        # A2205 should become 2205 in the key
        assert primary == "2205:2026-01-20:AMTRAK"

    def test_fallback_key_normalizes_timezone_to_et(self):
        """Test fallback key uses ET time regardless of input timezone.

        This is critical for deduplication: GTFS times are stored in ET,
        while real-time API times may be in UTC. Both should produce the
        same fallback key for the same moment in time.
        """
        from zoneinfo import ZoneInfo

        # Same moment: 13:03 ET = 18:03 UTC
        time_in_et = ET.localize(datetime(2026, 1, 20, 13, 3))
        time_in_utc = datetime(2026, 1, 20, 18, 3, tzinfo=ZoneInfo("UTC"))

        departure_et = self._create_departure(
            train_id="2483",
            line_code="NE",
            scheduled_time=time_in_et,
            data_source="NJT",
        )
        departure_utc = self._create_departure(
            train_id="3846",
            line_code="NE",
            scheduled_time=time_in_utc,
            data_source="NJT",
        )

        _, fallbacks_et = self.service._make_dedup_keys(departure_et)
        _, fallbacks_utc = self.service._make_dedup_keys(departure_utc)

        # Both should produce the same fallback keys (13:02, 13:03, 13:04 in ET)
        assert "NE:NJT:2026-01-20:13:03" in fallbacks_et
        assert "NE:NJT:2026-01-20:13:03" in fallbacks_utc
        # The main key should be the same
        assert fallbacks_et == fallbacks_utc

    def test_njt_no_code_canonicalized_to_nc(self):
        """NJT line code 'No' is canonicalized to 'NC' (North Jersey Coast).

        'No' is what ``parse_njt_line_code`` produced for the real-time feed's
        "No Jersey Coast" before #1839. Rows stored that way must key with the
        schedule API's 'NC' rows for the same train, not with NEC — mapping it
        to 'NE' left NJCL trains on the board twice (once as "Train TBD").
        """
        departure = self._create_departure(
            train_id="3227",
            line_code="No",
            scheduled_time=ET.localize(datetime(2026, 10, 1, 8, 46)),
            data_source="NJT",
        )

        _, fallbacks = self.service._make_dedup_keys(departure)

        print(f"fallbacks for 'No': {fallbacks}")
        assert "NC:NJT:2026-10-01:08:46" in fallbacks
        assert "NE:NJT:2026-10-01:08:46" not in fallbacks
        assert "No:NJT:2026-10-01:08:46" not in fallbacks

    def test_njt_line_code_rv_stays_rv(self):
        """Test NJT line code 'RV' is already canonical (no normalization needed)."""
        departure = self._create_departure(
            train_id="5409",
            line_code="RV",  # From NJT API — now matches GTFS directly
            scheduled_time=ET.localize(datetime(2026, 1, 20, 9, 15)),
            data_source="NJT",
        )

        _, fallbacks = self.service._make_dedup_keys(departure)

        # "RV" is already canonical, should appear as-is
        assert "RV:NJT:2026-01-20:09:15" in fallbacks

    def test_non_njt_line_codes_not_normalized(self):
        """Test that non-NJT line codes are not affected by normalization."""
        departure = self._create_departure(
            train_id="A2205",
            line_code="NE",  # Same code but for Amtrak
            scheduled_time=ET.localize(datetime(2026, 1, 20, 9, 15)),
            data_source="AMTRAK",
        )

        _, fallbacks = self.service._make_dedup_keys(departure)

        # AMTRAK "NE" should NOT be normalized (it's a different system)
        assert "NE:AMTRAK:2026-01-20:09:15" in fallbacks

    def test_tolerance_minutes_widens_fallback_window(self):
        """Custom tolerance_minutes argument spans 2*tolerance + 1 buckets."""
        departure = self._create_departure(
            train_id="3936",
            line_code="NE",
            scheduled_time=ET.localize(datetime(2026, 1, 20, 9, 15)),
            data_source="NJT",
        )

        _, fallbacks = self.service._make_dedup_keys(departure, tolerance_minutes=3)

        # 7 keys: 09:12, 09:13, 09:14, 09:15, 09:16, 09:17, 09:18
        assert len(fallbacks) == 7
        for hh_mm in ("09:12", "09:13", "09:14", "09:15", "09:16", "09:17", "09:18"):
            assert f"NE:NJT:2026-01-20:{hh_mm}" in fallbacks

    def test_tolerance_minutes_default_is_one(self):
        """Omitting tolerance_minutes preserves the realtime/GTFS-merge window."""
        departure = self._create_departure(
            train_id="3936",
            line_code="NE",
            scheduled_time=ET.localize(datetime(2026, 1, 20, 9, 15)),
            data_source="NJT",
        )

        _, default_fallbacks = self.service._make_dedup_keys(departure)
        _, explicit_fallbacks = self.service._make_dedup_keys(
            departure, tolerance_minutes=1
        )

        assert default_fallbacks == explicit_fallbacks

    def test_fallback_keys_carry_calendar_date(self):
        """The same wall-clock minute on consecutive days keys differently.

        The board spans ~26 hours, so a date-less HH:MM key would let a
        00:24 train today collide with a distinct 00:24 train tomorrow.
        """
        today = self._create_departure(
            train_id="A",
            line_code="BB",
            scheduled_time=ET.localize(datetime(2026, 11, 25, 0, 24)),
            data_source="LIRR",
        )
        tomorrow = self._create_departure(
            train_id="B",
            line_code="BB",
            scheduled_time=ET.localize(datetime(2026, 11, 26, 0, 24)),
            data_source="LIRR",
        )

        _, today_fallbacks = self.service._make_dedup_keys(today)
        _, tomorrow_fallbacks = self.service._make_dedup_keys(tomorrow)
        print(f"today={today_fallbacks} tomorrow={tomorrow_fallbacks}")

        assert "BB:LIRR:2026-11-25:00:24" in today_fallbacks
        assert "BB:LIRR:2026-11-26:00:24" in tomorrow_fallbacks
        assert not set(today_fallbacks) & set(tomorrow_fallbacks)

    def test_tolerance_window_crosses_midnight_with_date(self):
        """A 23:59 departure's +1 min bucket is dated the next day."""
        departure = self._create_departure(
            train_id="A",
            line_code="BB",
            scheduled_time=ET.localize(datetime(2026, 11, 25, 23, 59)),
            data_source="LIRR",
        )

        _, fallbacks = self.service._make_dedup_keys(departure)
        print(f"fallbacks={fallbacks}")

        assert fallbacks == [
            "BB:LIRR:2026-11-25:23:58",
            "BB:LIRR:2026-11-25:23:59",
            "BB:LIRR:2026-11-26:00:00",
        ]


class TestMergeDepartures:
    """Tests for _merge_departures function."""

    def setup_method(self):
        # Create a minimal DepartureService without database
        self.service = DepartureService.__new__(DepartureService)

    def _create_departure(
        self,
        train_id: str,
        line_code: str,
        scheduled_time: datetime,
        data_source: str = "NJT",
        is_cancelled: bool = False,
    ) -> TrainDeparture:
        """Create a TrainDeparture for testing."""
        return TrainDeparture(
            train_id=train_id,
            journey_date=scheduled_time.date(),
            line=LineInfo(code=line_code, name="Test Line", color="#000000"),
            destination="Test Destination",
            departure=StationInfo(
                code="NY",
                name="New York Penn Station",
                scheduled_time=scheduled_time,
                updated_time=None,
                actual_time=None,
                track=None,
            ),
            arrival=None,
            train_position=TrainPosition(
                last_departed_station_code=None,
                at_station_code=None,
                next_station_code=None,
                between_stations=False,
            ),
            data_freshness=DataFreshness(
                last_updated=scheduled_time,
                age_seconds=0,
                update_count=None,
                collection_method=None,
            ),
            data_source=data_source,
            is_cancelled=is_cancelled,
        )

    def test_realtime_preferred_over_gtfs_by_train_id(self):
        """Test real-time train with same train_id blocks GTFS duplicate."""
        time = ET.localize(datetime(2026, 1, 20, 9, 15))

        realtime = [
            self._create_departure(train_id="3936", line_code="NE", scheduled_time=time)
        ]
        gtfs = [
            self._create_departure(train_id="3936", line_code="NE", scheduled_time=time)
        ]

        merged = self.service._merge_departures(realtime, gtfs)

        # Should only have 1 train (real-time)
        assert len(merged) == 1
        assert merged[0].train_id == "3936"

    def test_realtime_preferred_over_gtfs_by_line_time(self):
        """Test real-time train blocks GTFS with same line+time (fallback key)."""
        time = ET.localize(datetime(2026, 1, 20, 9, 15))

        # Real-time has different train_id but same line+time
        realtime = [
            self._create_departure(train_id="3936", line_code="NE", scheduled_time=time)
        ]
        # GTFS uses gtfs_trip_id as train_id
        gtfs = [
            self._create_departure(train_id="2508", line_code="NE", scheduled_time=time)
        ]

        merged = self.service._merge_departures(realtime, gtfs)

        # Should only have 1 train (real-time) because fallback key matches
        assert len(merged) == 1
        assert merged[0].train_id == "3936"

    def test_line_code_normalization_enables_dedup(self):
        """Test that line code normalization enables correct deduplication.

        NJT API sometimes returns 'RV' for Raritan Valley while GTFS maps to 'Ra'.
        With normalization, 'RV' -> 'Ra' and they correctly deduplicate.
        """
        time = ET.localize(datetime(2026, 1, 20, 9, 15))

        # GTFS uses canonical line code "Ra"
        realtime = [
            self._create_departure(train_id="5409", line_code="Ra", scheduled_time=time)
        ]
        # API returns "RV" which normalizes to "Ra"
        gtfs = [
            self._create_departure(train_id="5410", line_code="RV", scheduled_time=time)
        ]

        merged = self.service._merge_departures(realtime, gtfs)

        # With line code normalization: 1 train (correctly deduplicated)
        assert len(merged) == 1
        assert merged[0].train_id == "5409"  # Real-time preferred

    def test_normalized_line_codes_dedup_correctly(self):
        """Test that matching line codes enable correct deduplication."""
        time = ET.localize(datetime(2026, 1, 20, 9, 15))

        # Both use line code "NE" (API and GTFS now both produce "NE" for NEC)
        realtime = [
            self._create_departure(train_id="3936", line_code="NE", scheduled_time=time)
        ]
        gtfs = [
            self._create_departure(
                train_id="2508", line_code="NE", scheduled_time=time
            )  # After NJT_LINE_CODE_MAPPING: NEC -> NE
        ]

        merged = self.service._merge_departures(realtime, gtfs)

        # With same line codes, fallback key matches - no duplicates
        assert len(merged) == 1

    def test_time_tolerance_deduplicates_within_one_minute(self):
        """Test that trains within 1 minute of each other deduplicate.

        Schedule differences between GTFS and real-time API can cause
        the same train to have slightly different scheduled times.
        With ±1 minute tolerance, these should still deduplicate.
        """
        realtime_time = ET.localize(datetime(2026, 1, 20, 9, 15))
        gtfs_time = ET.localize(datetime(2026, 1, 20, 9, 16))  # 1 minute later

        realtime = [
            self._create_departure(
                train_id="3936", line_code="NE", scheduled_time=realtime_time
            )
        ]
        gtfs = [
            self._create_departure(
                train_id="2508", line_code="NE", scheduled_time=gtfs_time
            )
        ]

        merged = self.service._merge_departures(realtime, gtfs)

        # Should deduplicate despite 1 minute difference
        assert len(merged) == 1
        assert merged[0].train_id == "3936"

    def test_time_tolerance_does_not_dedup_beyond_one_minute(self):
        """Test that trains more than 1 minute apart don't deduplicate."""
        realtime_time = ET.localize(datetime(2026, 1, 20, 9, 15))
        gtfs_time = ET.localize(datetime(2026, 1, 20, 9, 18))  # 3 minutes later

        realtime = [
            self._create_departure(
                train_id="3936", line_code="NE", scheduled_time=realtime_time
            )
        ]
        gtfs = [
            self._create_departure(
                train_id="2508", line_code="NE", scheduled_time=gtfs_time
            )
        ]

        merged = self.service._merge_departures(realtime, gtfs)

        # Should NOT deduplicate - 3 minutes is beyond tolerance
        assert len(merged) == 2

    def test_same_minute_next_day_gtfs_train_is_kept(self):
        """Codex review on #2013: at 00:20 a realtime train departing 00:24
        today must not suppress tomorrow's distinct 00:24 GTFS train, which
        the next-service-day merge (issue #1997) now puts in the same
        26-hour board."""
        realtime = [
            self._create_departure(
                train_id="1234",
                line_code="BB",
                scheduled_time=ET.localize(datetime(2026, 11, 25, 0, 24)),
                data_source="LIRR",
            )
        ]
        gtfs = [
            self._create_departure(
                train_id="GTFS_TRIP_99",
                line_code="BB",
                scheduled_time=ET.localize(datetime(2026, 11, 26, 0, 24)),
                data_source="LIRR",
            )
        ]

        merged = self.service._merge_departures(realtime, gtfs)
        print(f"merged={[(d.train_id, d.departure.scheduled_time) for d in merged]}")

        assert [d.train_id for d in merged] == ["1234", "GTFS_TRIP_99"]

    def test_gtfs_added_when_no_realtime_match(self):
        """Test GTFS trains are added when no real-time match exists."""
        time1 = ET.localize(datetime(2026, 1, 20, 9, 15))
        time2 = ET.localize(datetime(2026, 1, 20, 10, 15))

        realtime = [
            self._create_departure(
                train_id="3936", line_code="NE", scheduled_time=time1
            )
        ]
        gtfs = [
            self._create_departure(
                train_id="2508", line_code="NE", scheduled_time=time2
            )  # Different time
        ]

        merged = self.service._merge_departures(realtime, gtfs)

        # Both trains should be present (different times)
        assert len(merged) == 2

    def test_cancelled_train_suppresses_gtfs(self):
        """Test cancelled real-time trains suppress GTFS counterparts."""
        time = ET.localize(datetime(2026, 1, 20, 9, 15))

        realtime = [
            self._create_departure(
                train_id="3936", line_code="NE", scheduled_time=time, is_cancelled=True
            )
        ]
        gtfs = [
            self._create_departure(train_id="3936", line_code="NE", scheduled_time=time)
        ]

        merged = self.service._merge_departures(realtime, gtfs)

        # GTFS train should not appear (suppressed by cancelled real-time)
        assert len(merged) == 1
        assert merged[0].is_cancelled is True

    def test_dedup_works_across_timezones(self):
        """Test that trains at same time but different timezones deduplicate.

        Real-world scenario: GTFS times are in ET, real-time API times are in UTC.
        Train 2483 (GTFS) at 13:03 ET should deduplicate with
        Train 3846 (real-time) at 18:03 UTC (same moment).
        """
        from zoneinfo import ZoneInfo

        # Same moment: 13:03 ET = 18:03 UTC
        time_et = ET.localize(datetime(2026, 1, 20, 13, 3))
        time_utc = datetime(2026, 1, 20, 18, 3, tzinfo=ZoneInfo("UTC"))

        # Real-time train with UTC time
        realtime = [
            self._create_departure(
                train_id="3846", line_code="NE", scheduled_time=time_utc
            )
        ]
        # GTFS train with ET time (same moment)
        gtfs = [
            self._create_departure(
                train_id="2483", line_code="NE", scheduled_time=time_et
            )
        ]

        merged = self.service._merge_departures(realtime, gtfs)

        # Should deduplicate to 1 train (real-time preferred)
        assert len(merged) == 1
        assert merged[0].train_id == "3846"  # Real-time train wins

    def test_no_code_deduplicates_with_gtfs_nc(self):
        """A DB train stored with 'No' (truncated real-time "No Jersey Coast")
        deduplicates with the GTFS NJCL train ('NC') at the same time (#1839)."""
        time = ET.localize(datetime(2026, 10, 1, 8, 46))

        realtime = [
            self._create_departure(train_id="3227", line_code="No", scheduled_time=time)
        ]
        gtfs = [
            self._create_departure(train_id="4070", line_code="NC", scheduled_time=time)
        ]

        merged = self.service._merge_departures(realtime, gtfs)

        print(f"merged: {[(d.train_id, d.line.code) for d in merged]}")
        assert len(merged) == 1
        assert merged[0].train_id == "3227"  # DB train preferred

    def test_issue_1839_gtfs_main_bergen_matches_either_line(self):
        """Production HB -> Suffern, 2026-10-03 (#1839). NJT GTFS publishes Main
        and Bergen County as one route (MNBN -> 'MA') under different train
        numbers, so each real-time train sat beside a "Train TBD" GTFS twin:
        Main 1731 (stored 'ML') / GTFS 2069, Bergen 1785 (stored 'BC') / GTFS
        2165. Both GTFS rows must drop; both real trains must stay."""
        main_time = ET.localize(datetime(2026, 10, 3, 19, 24))
        bergen_time = ET.localize(datetime(2026, 10, 3, 21, 28))

        realtime = [
            self._create_departure("1731", "ML", main_time),
            self._create_departure("1785", "BC", bergen_time),
        ]
        gtfs = [
            self._create_departure("2069", "MA", main_time),
            self._create_departure("2165", "MA", bergen_time),
        ]

        merged = self.service._merge_departures(realtime, gtfs)

        kept = [(d.train_id, d.line.code) for d in merged]
        print(f"merged: {kept}")
        assert sorted(d.train_id for d in merged) == ["1731", "1785"]

    def test_gtfs_main_bergen_without_realtime_twin_is_kept(self):
        """A GTFS Main/Bergen departure with no real-time Main or Bergen train
        at that minute is the only record of that train and must stay."""
        gtfs = [
            self._create_departure(
                "2165", "MA", ET.localize(datetime(2026, 10, 3, 21, 28))
            )
        ]
        realtime = [
            self._create_departure(
                "1731", "ML", ET.localize(datetime(2026, 10, 3, 19, 24))
            )
        ]

        merged = self.service._merge_departures(realtime, gtfs)

        print(f"merged: {[(d.train_id, d.line.code) for d in merged]}")
        assert sorted(d.train_id for d in merged) == ["1731", "2165"]

    def test_gtfs_alternate_line_codes_are_scoped(self):
        """Only GTFS 'MA' gets the Bergen alternate. A GTFS Northeast Corridor
        departure must not be swallowed by a real-time Bergen train at the same
        minute, and the alternate must not apply outside NJT."""
        time = ET.localize(datetime(2026, 10, 3, 19, 24))
        realtime = [
            self._create_departure("1785", "BC", time),
            self._create_departure("X1", "BE", time, data_source="PATH"),
        ]
        gtfs = [
            self._create_departure("3801", "NE", time),
            self._create_departure("X2", "MA", time, data_source="PATH"),
        ]

        merged = self.service._merge_departures(realtime, gtfs)

        print(f"merged: {[(d.train_id, d.line.code, d.data_source) for d in merged]}")
        assert sorted(d.train_id for d in merged) == ["1785", "3801", "X1", "X2"]

    def test_same_train_id_far_apart_in_scheduled_time_is_not_suppressed(self):
        """SEPTA 5309P (08:51) and 5309 (09:38) colliding on train_id 'MED5309'
        are 47 minutes apart; the earlier realtime row must suppress only its
        own 08:51 GTFS twin and leave the 09:38 GTFS departure intact (#2087)."""
        t_early = ET.localize(datetime(2026, 11, 29, 8, 51))
        t_late = ET.localize(datetime(2026, 11, 29, 9, 38))

        realtime = [
            self._create_departure(
                "MED5309", "MED", t_early, data_source="SEPTA_RR"
            )
        ]
        gtfs = [
            self._create_departure(
                "MED5309", "MED", t_early, data_source="SEPTA_RR"
            ),
            self._create_departure(
                "MED5309", "MED", t_late, data_source="SEPTA_RR"
            ),
        ]

        merged = self.service._merge_departures(realtime, gtfs)

        times = [d.departure.scheduled_time for d in merged]
        print(f"merged times: {times}")
        assert times == [t_early, t_late]

    def test_cancelled_realtime_does_not_suppress_later_colliding_gtfs_run(self):
        """A cancelled earlier run under a colliding train_id suppresses its
        own GTFS twin but not a distinct later run sharing the same id (#2087)."""
        t_early = ET.localize(datetime(2026, 11, 29, 8, 51))
        t_late = ET.localize(datetime(2026, 11, 29, 9, 38))

        realtime = [
            self._create_departure(
                "MED5309",
                "MED",
                t_early,
                data_source="SEPTA_RR",
                is_cancelled=True,
            )
        ]
        gtfs = [
            self._create_departure(
                "MED5309", "MED", t_early, data_source="SEPTA_RR"
            ),
            self._create_departure(
                "MED5309", "MED", t_late, data_source="SEPTA_RR"
            ),
        ]

        merged = self.service._merge_departures(realtime, gtfs)

        assert len(merged) == 2
        assert merged[0].departure.scheduled_time == t_early
        assert merged[0].is_cancelled is True
        assert merged[1].departure.scheduled_time == t_late
        assert merged[1].is_cancelled is False

    @pytest.mark.parametrize(
        ("gtfs_minute", "should_dedup"),
        [
            (18, False),  # -2 min: distinct train must not be suppressed (#2132)
            (19, True),  # -1 min: within ±1 min tolerance
            (20, True),  # 0 min: exact match
            (21, True),  # +1 min: within ±1 min tolerance
            (22, False),  # +2 min: distinct train must not be suppressed (#2132)
        ],
    )
    def test_issue_2132_merge_tolerance_is_exact_one_minute(
        self, gtfs_minute: int, should_dedup: bool
    ):
        """A realtime train at 08:20 deduplicates GTFS at 08:19/08:20/08:21 (±1 min)
        but must not suppress a distinct GTFS train at 08:18 or 08:22 (±2 min)."""
        realtime = [
            self._create_departure(
                train_id="E_RT_0820",
                line_code="E",
                scheduled_time=ET.localize(datetime(2026, 12, 4, 8, 20)),
                data_source="SUBWAY",
            )
        ]
        gtfs = [
            self._create_departure(
                train_id=f"E_GTFS_08{gtfs_minute:02d}",
                line_code="E",
                scheduled_time=ET.localize(datetime(2026, 12, 4, 8, gtfs_minute)),
                data_source="SUBWAY",
            )
        ]

        merged = self.service._merge_departures(realtime, gtfs)
        kept_ids = [d.train_id for d in merged]
        print(
            f"gtfs_minute=08:{gtfs_minute:02d}, should_dedup={should_dedup}, "
            f"kept_ids={kept_ids}"
        )

        if should_dedup:
            assert kept_ids == ["E_RT_0820"]
        else:
            assert sorted(kept_ids) == sorted(
                ["E_RT_0820", f"E_GTFS_08{gtfs_minute:02d}"]
            )

    @pytest.mark.parametrize(
        ("gtfs_minute", "should_dedup"),
        [
            (18, False),  # -2 min on NJT alternate line code must not be suppressed
            (19, True),  # -1 min on NJT alternate line code deduplicates
            (21, True),  # +1 min on NJT alternate line code deduplicates
            (22, False),  # +2 min on NJT alternate line code must not be suppressed
        ],
    )
    def test_issue_2132_njt_alternate_line_code_tolerance_is_exact_one_minute(
        self, gtfs_minute: int, should_dedup: bool
    ):
        """NJT alternate line-code lookups (MA -> BE) also use exact HH:MM keys
        so the effective collision window stays ±1 min rather than ±2 min."""
        realtime = [
            self._create_departure(
                train_id="1785",
                line_code="BC",
                scheduled_time=ET.localize(datetime(2026, 12, 4, 8, 20)),
                data_source="NJT",
            )
        ]
        gtfs = [
            self._create_departure(
                train_id=f"GTFS_MA_08{gtfs_minute:02d}",
                line_code="MA",
                scheduled_time=ET.localize(datetime(2026, 12, 4, 8, gtfs_minute)),
                data_source="NJT",
            )
        ]

        merged = self.service._merge_departures(realtime, gtfs)
        kept_ids = [d.train_id for d in merged]
        print(
            f"njt_alt gtfs_minute=08:{gtfs_minute:02d}, "
            f"should_dedup={should_dedup}, kept_ids={kept_ids}"
        )

        if should_dedup:
            assert kept_ids == ["1785"]
        else:
            assert sorted(kept_ids) == sorted(["1785", f"GTFS_MA_08{gtfs_minute:02d}"])


class TestDedupeScheduledObservedCollisions:
    """Tests for _dedupe_scheduled_observed_collisions.

    Covers the issue where NJT publishes different train numbers in the
    schedule API vs the real-time feed, leaving two TrainJourney rows
    for the same physical train (one SCHEDULED, one OBSERVED) that the
    train_id-only dedup above can't collapse.
    """

    def setup_method(self):
        self.service = DepartureService.__new__(DepartureService)

    def _create_departure(
        self,
        train_id: str,
        line_code: str,
        scheduled_time: datetime,
        observation_type: str = "OBSERVED",
        destination: str = "Suffern",
        data_source: str = "NJT",
    ) -> TrainDeparture:
        return TrainDeparture(
            train_id=train_id,
            journey_date=scheduled_time.date(),
            line=LineInfo(code=line_code, name="Bergen", color="#000000"),
            destination=destination,
            departure=StationInfo(
                code="HB",
                name="Hoboken",
                scheduled_time=scheduled_time,
                updated_time=None,
                actual_time=None,
                track=None,
            ),
            arrival=None,
            train_position=TrainPosition(
                last_departed_station_code=None,
                at_station_code=None,
                next_station_code=None,
                between_stations=False,
            ),
            data_freshness=DataFreshness(
                last_updated=scheduled_time,
                age_seconds=0,
                update_count=None,
                collection_method=None,
            ),
            data_source=data_source,
            observation_type=observation_type,
        )

    def test_drops_scheduled_when_observed_at_same_line_and_time(self):
        """The reported HB→GK case: 1-min drift, same line, drop SCHEDULED."""
        observed_time = ET.localize(datetime(2026, 5, 17, 12, 30))
        scheduled_time = ET.localize(datetime(2026, 5, 17, 12, 31))

        deps = [
            self._create_departure(
                train_id="1234",
                line_code="BE",
                scheduled_time=observed_time,
                observation_type="OBSERVED",
            ),
            self._create_departure(
                train_id="5678",
                line_code="BE",
                scheduled_time=scheduled_time,
                observation_type="SCHEDULED",
            ),
        ]

        result = self.service._dedupe_scheduled_observed_collisions(deps)

        assert len(result) == 1
        assert result[0].train_id == "1234"
        assert result[0].observation_type == "OBSERVED"

    def test_keeps_scheduled_when_destination_does_not_match(self):
        """Same line + time but different terminus: legitimately different trains."""
        time = ET.localize(datetime(2026, 5, 17, 12, 30))

        deps = [
            self._create_departure(
                train_id="1234",
                line_code="BE",
                scheduled_time=time,
                observation_type="OBSERVED",
                destination="Suffern",
            ),
            self._create_departure(
                train_id="5678",
                line_code="BE",
                scheduled_time=time,
                observation_type="SCHEDULED",
                destination="Port Jervis",
            ),
        ]

        result = self.service._dedupe_scheduled_observed_collisions(deps)

        # Different destinations — both should survive.
        assert len(result) == 2

    def test_matches_destination_with_via_suffix(self):
        """NJT 'Suffern' vs 'Suffern via Hoboken' should still match."""
        observed_time = ET.localize(datetime(2026, 5, 17, 12, 30))
        scheduled_time = ET.localize(datetime(2026, 5, 17, 12, 31))

        deps = [
            self._create_departure(
                train_id="1234",
                line_code="BE",
                scheduled_time=observed_time,
                observation_type="OBSERVED",
                destination="Suffern via Hoboken",
            ),
            self._create_departure(
                train_id="5678",
                line_code="BE",
                scheduled_time=scheduled_time,
                observation_type="SCHEDULED",
                destination="Suffern",
            ),
        ]

        result = self.service._dedupe_scheduled_observed_collisions(deps)

        assert len(result) == 1
        assert result[0].train_id == "1234"

    def test_matches_destination_with_transit_center_suffix(self):
        """NJT schedule API 'TRENTON TRANSIT CENTER' vs real-time 'Trenton' (issue #1329)."""
        observed_time = ET.localize(datetime(2026, 6, 24, 19, 10))
        scheduled_time = ET.localize(datetime(2026, 6, 24, 19, 11))

        deps = [
            self._create_departure(
                train_id="3865",
                line_code="NE",
                scheduled_time=observed_time,
                observation_type="OBSERVED",
                destination="Trenton",
            ),
            self._create_departure(
                train_id="UNKNOWN",
                line_code="NE",
                scheduled_time=scheduled_time,
                observation_type="SCHEDULED",
                destination="TRENTON TRANSIT CENTER",
            ),
        ]

        result = self.service._dedupe_scheduled_observed_collisions(deps)

        assert len(result) == 1
        assert result[0].train_id == "3865"

    def test_issue_1839_njcl_sec_marker_and_no_line_code(self):
        """Production case from #1839: NY Penn -> Long Branch 08:46.

        The OBSERVED row came from the real-time feed (train 3227, line 'No'
        from "No Jersey Coast", destination "Long Branch -SEC &#9992"); the
        SCHEDULED row came from the schedule API (train 4070, line 'NC',
        destination "LONG BRANCH"). Same physical train — the SCHEDULED row
        must be dropped, otherwise it renders as "Train TBD" beside it.
        """
        time = ET.localize(datetime(2026, 10, 1, 8, 46))

        deps = [
            self._create_departure(
                train_id="3227",
                line_code="No",
                scheduled_time=time,
                observation_type="OBSERVED",
                destination="Long Branch -SEC &#9992",
            ),
            self._create_departure(
                train_id="4070",
                line_code="NC",
                scheduled_time=time,
                observation_type="SCHEDULED",
                destination="LONG BRANCH",
            ),
        ]

        result = self.service._dedupe_scheduled_observed_collisions(deps)

        print(f"kept: {[(d.train_id, d.observation_type) for d in result]}")
        assert len(result) == 1
        assert result[0].train_id == "3227"

    def test_njcl_no_code_does_not_suppress_nec_scheduled(self):
        """An NJCL OBSERVED row stored as 'No' must not swallow a distinct NEC
        SCHEDULED train at the same minute — the old 'No'->'NE' mapping could."""
        time = ET.localize(datetime(2026, 10, 1, 8, 46))

        deps = [
            self._create_departure(
                train_id="3227",
                line_code="No",
                scheduled_time=time,
                observation_type="OBSERVED",
                destination="Trenton",
            ),
            self._create_departure(
                train_id="3800",
                line_code="NE",
                scheduled_time=time,
                observation_type="SCHEDULED",
                destination="Trenton",
            ),
        ]

        result = self.service._dedupe_scheduled_observed_collisions(deps)

        print(f"kept: {[(d.train_id, d.line.code) for d in result]}")
        assert len(result) == 2

    def test_issue_1839_main_and_bergen_linecodes(self):
        """HB -> Suffern 12:39 (#1839): Main Line 9147 stored as NJT's 'ML' and
        Bergen 1155 as 'BC' (raw LINECODE), each beside a SCHEDULED twin under
        TrackRat's code. Both twins must drop; neither real train may."""
        time = ET.localize(datetime(2026, 10, 1, 12, 39))

        deps = [
            self._create_departure(
                train_id="9147",
                line_code="ML",
                scheduled_time=time,
                destination="Suffern",
            ),
            self._create_departure(
                train_id="1155",
                line_code="BC",
                scheduled_time=time,
                destination="Suffern -SEC",
            ),
            self._create_departure(
                train_id="2125",
                line_code="BE",
                scheduled_time=time,
                observation_type="SCHEDULED",
                destination="SUFFERN",
            ),
            self._create_departure(
                train_id="2126",
                line_code="MA",
                scheduled_time=time,
                observation_type="SCHEDULED",
                destination="SUFFERN",
            ),
        ]

        result = self.service._dedupe_scheduled_observed_collisions(deps)

        kept = sorted(d.train_id for d in result)
        print(f"kept: {kept}")
        assert kept == ["1155", "9147"]

    def test_bergen_observed_does_not_suppress_main_scheduled(self):
        """Line scoping still holds after canonicalization: an OBSERVED Bergen
        train ('BC' -> BE) must not swallow a SCHEDULED Main train at the
        same minute to the same terminus — they are different trains."""
        time = ET.localize(datetime(2026, 10, 1, 12, 39))

        deps = [
            self._create_departure(
                train_id="1155",
                line_code="BC",
                scheduled_time=time,
                destination="Suffern",
            ),
            self._create_departure(
                train_id="2126",
                line_code="MA",
                scheduled_time=time,
                observation_type="SCHEDULED",
                destination="SUFFERN",
            ),
        ]

        result = self.service._dedupe_scheduled_observed_collisions(deps)

        print(f"kept: {[(d.train_id, d.line.code) for d in result]}")
        assert len(result) == 2

    def test_does_not_collapse_two_observed_rows(self):
        """Two OBSERVED rows at same line/time are presumed real distinct trains."""
        time = ET.localize(datetime(2026, 5, 17, 12, 30))

        deps = [
            self._create_departure(
                train_id="1234",
                line_code="BE",
                scheduled_time=time,
                observation_type="OBSERVED",
            ),
            self._create_departure(
                train_id="5678",
                line_code="BE",
                scheduled_time=time,
                observation_type="OBSERVED",
            ),
        ]

        result = self.service._dedupe_scheduled_observed_collisions(deps)

        assert len(result) == 2

    def test_does_not_collapse_two_scheduled_rows(self):
        """Two SCHEDULED rows at same line/time are preserved (no OBSERVED anchor)."""
        time = ET.localize(datetime(2026, 5, 17, 12, 30))

        deps = [
            self._create_departure(
                train_id="1234",
                line_code="BE",
                scheduled_time=time,
                observation_type="SCHEDULED",
            ),
            self._create_departure(
                train_id="5678",
                line_code="BE",
                scheduled_time=time,
                observation_type="SCHEDULED",
            ),
        ]

        result = self.service._dedupe_scheduled_observed_collisions(deps)

        assert len(result) == 2

    def test_does_not_collapse_across_different_lines(self):
        """Different lines at the same time are clearly different trains."""
        time = ET.localize(datetime(2026, 5, 17, 12, 30))

        deps = [
            self._create_departure(
                train_id="1234",
                line_code="BE",
                scheduled_time=time,
                observation_type="OBSERVED",
            ),
            self._create_departure(
                train_id="5678",
                line_code="NE",
                scheduled_time=time,
                observation_type="SCHEDULED",
            ),
        ]

        result = self.service._dedupe_scheduled_observed_collisions(deps)

        assert len(result) == 2

    def test_does_not_collapse_across_data_sources(self):
        """Different data sources are independent — never cross-merge."""
        time = ET.localize(datetime(2026, 5, 17, 12, 30))

        deps = [
            self._create_departure(
                train_id="1234",
                line_code="NE",
                scheduled_time=time,
                observation_type="OBSERVED",
                data_source="NJT",
            ),
            self._create_departure(
                train_id="A2205",
                line_code="NE",
                scheduled_time=time,
                observation_type="SCHEDULED",
                data_source="AMTRAK",
            ),
        ]

        result = self.service._dedupe_scheduled_observed_collisions(deps)

        assert len(result) == 2

    def test_returns_input_unchanged_when_no_observed_rows(self):
        """All-SCHEDULED input bypasses the function early — no work done."""
        time = ET.localize(datetime(2026, 5, 17, 12, 30))

        deps = [
            self._create_departure(
                train_id="1234",
                line_code="BE",
                scheduled_time=time,
                observation_type="SCHEDULED",
            ),
        ]

        result = self.service._dedupe_scheduled_observed_collisions(deps)

        assert result is deps  # short-circuited

    def test_drift_within_three_minutes_collapses(self):
        """The reported NJT case (issue #1329): NJT republishes the SCHEDULED
        row's time a few minutes off the live OBSERVED row, so the safety
        net needs a wider window than realtime/GTFS merge (±1 min). At a
        3-min drift, the OBSERVED ±3 min keys cover the SCHEDULED row's
        exact minute and the SCHEDULED row drops."""
        observed_time = ET.localize(datetime(2026, 5, 17, 12, 30))
        scheduled_time = ET.localize(datetime(2026, 5, 17, 12, 33))

        deps = [
            self._create_departure(
                train_id="1234",
                line_code="BE",
                scheduled_time=observed_time,
                observation_type="OBSERVED",
            ),
            self._create_departure(
                train_id="5678",
                line_code="BE",
                scheduled_time=scheduled_time,
                observation_type="SCHEDULED",
            ),
        ]

        result = self.service._dedupe_scheduled_observed_collisions(deps)

        assert len(result) == 1
        assert result[0].train_id == "1234"
        assert result[0].observation_type == "OBSERVED"

    def test_drift_beyond_three_minutes_does_not_collapse(self):
        """A SCHEDULED row 4 minutes off the OBSERVED stays — just beyond the
        ±3 min safety-net tolerance. The window is asymmetric (OBSERVED
        side is widened ±3 min; SCHEDULED side keys on its exact minute),
        so the effective window is exactly ±3 min — not the ±6 min that
        symmetric widening would produce."""
        observed_time = ET.localize(datetime(2026, 5, 17, 12, 30))
        scheduled_time = ET.localize(datetime(2026, 5, 17, 12, 34))

        deps = [
            self._create_departure(
                train_id="1234",
                line_code="BE",
                scheduled_time=observed_time,
                observation_type="OBSERVED",
            ),
            self._create_departure(
                train_id="5678",
                line_code="BE",
                scheduled_time=scheduled_time,
                observation_type="SCHEDULED",
            ),
        ]

        result = self.service._dedupe_scheduled_observed_collisions(deps)

        # OBSERVED keys span 12:27..12:33; SCHEDULED keys exactly on 12:34.
        # No overlap → both rows survive.
        assert len(result) == 2

    def test_drift_at_six_minutes_does_not_collapse(self):
        """Regression guard for the asymmetric widening: symmetric ±3-min
        widening on both sides would intersect at the boundary (OBSERVED
        12:27..12:33 ∩ SCHEDULED 12:33..12:39 = {12:33}) and incorrectly
        drop a SCHEDULED train 6 min away. With one-sided widening,
        distinct trains 6 min apart survive."""
        observed_time = ET.localize(datetime(2026, 5, 17, 12, 30))
        scheduled_time = ET.localize(datetime(2026, 5, 17, 12, 36))

        deps = [
            self._create_departure(
                train_id="1234",
                line_code="BE",
                scheduled_time=observed_time,
                observation_type="OBSERVED",
            ),
            self._create_departure(
                train_id="5678",
                line_code="BE",
                scheduled_time=scheduled_time,
                observation_type="SCHEDULED",
            ),
        ]

        result = self.service._dedupe_scheduled_observed_collisions(deps)

        assert len(result) == 2

    def test_one_observed_collapses_multiple_matching_scheduled(self):
        """An OBSERVED row drops all colliding SCHEDULED rows in its bucket."""
        observed_time = ET.localize(datetime(2026, 5, 17, 12, 30))

        deps = [
            self._create_departure(
                train_id="1234",
                line_code="BE",
                scheduled_time=observed_time,
                observation_type="OBSERVED",
            ),
            self._create_departure(
                train_id="5678",
                line_code="BE",
                scheduled_time=ET.localize(datetime(2026, 5, 17, 12, 29)),
                observation_type="SCHEDULED",
            ),
            self._create_departure(
                train_id="9012",
                line_code="BE",
                scheduled_time=ET.localize(datetime(2026, 5, 17, 12, 31)),
                observation_type="SCHEDULED",
            ),
        ]

        result = self.service._dedupe_scheduled_observed_collisions(deps)

        # Both SCHEDULED rows share a ±1 min key with the OBSERVED row AND
        # the same destination — they collapse.
        assert len(result) == 1
        assert result[0].train_id == "1234"

    def test_preserves_order_of_surviving_departures(self):
        """Function should not reorder surviving departures."""
        deps = [
            self._create_departure(
                train_id="A",
                line_code="BE",
                scheduled_time=ET.localize(datetime(2026, 5, 17, 12, 0)),
                observation_type="OBSERVED",
            ),
            self._create_departure(
                train_id="B",
                line_code="BE",
                scheduled_time=ET.localize(datetime(2026, 5, 17, 13, 0)),
                observation_type="OBSERVED",
            ),
            self._create_departure(
                train_id="C",
                line_code="BE",
                scheduled_time=ET.localize(datetime(2026, 5, 17, 14, 0)),
                observation_type="SCHEDULED",
            ),
        ]

        result = self.service._dedupe_scheduled_observed_collisions(deps)

        assert [d.train_id for d in result] == ["A", "B", "C"]

    def test_does_not_collapse_across_different_journey_dates(self):
        """The realtime window can span ~26 hours, so an OBSERVED train at
        00:30 today must NOT suppress a distinct SCHEDULED train at the
        same wall-clock minute on the next service day."""
        observed_today = self._create_departure(
            train_id="9999",
            line_code="BE",
            scheduled_time=ET.localize(datetime(2026, 5, 17, 0, 30)),
            observation_type="OBSERVED",
            destination="Suffern",
        )
        scheduled_tomorrow = self._create_departure(
            train_id="1234",
            line_code="BE",
            scheduled_time=ET.localize(datetime(2026, 5, 18, 0, 30)),
            observation_type="SCHEDULED",
            destination="Suffern",
        )

        result = self.service._dedupe_scheduled_observed_collisions(
            [observed_today, scheduled_tomorrow]
        )

        # Both rows should survive — they're different service days.
        assert len(result) == 2
        assert {d.train_id for d in result} == {"9999", "1234"}
