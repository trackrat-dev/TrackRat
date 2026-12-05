"""
Unit tests for GTFS static schedule service.
"""

import io
from datetime import date, datetime, time, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.fixtures.gtfs_bundles import build_gtfs_zip
from trackrat.models.database import (
    GTFSFeedInfo,
    GTFSRoute,
    GTFSTrip,
)
from trackrat.services.gtfs import (
    GTFS_DOWNLOAD_INTERVAL_HOURS,
    GTFS_ERROR_MESSAGE_MAX_CHARS,
    GTFS_EXPIRY_EXEMPT_SOURCES,
    GTFS_STALE_FEED_HOURS,
    NJT_BERGEN_ONLY_STATIONS,
    NJT_LINE_CODE_MAPPING,
    GTFSFeedStatus,
    GTFSRefreshOutcome,
    GTFSService,
    _extract_lirr_train_number,
    _gtfs_csv_rows,
    _lirr_train_id_from_gtfs,
    _service_window_verdict,
    _strip_source_prefix,
    _subway_realtime_trip_id,
)
from trackrat.utils.sanitize import bounded_text
from trackrat.utils.time import ET, now_et


class TestGTFSTimeParsing:
    """Tests for GTFS time parsing helper."""

    def setup_method(self):
        self.service = GTFSService()

    def test_parse_normal_time(self):
        """Test parsing normal HH:MM:SS time."""
        target_date = date(2026, 1, 20)
        result = self.service._parse_gtfs_time("14:30:00", target_date)

        assert result is not None
        assert result.hour == 14
        assert result.minute == 30
        assert result.second == 0
        assert result.date() == target_date

    def test_parse_overnight_time(self):
        """Test parsing times >= 24:00 for overnight trips."""
        target_date = date(2026, 1, 20)
        result = self.service._parse_gtfs_time("25:30:00", target_date)

        assert result is not None
        assert result.hour == 1
        assert result.minute == 30
        # Should be next day
        assert result.date() == date(2026, 1, 21)

    def test_parse_late_overnight_time(self):
        """Test parsing times like 26:15 (2:15 AM next day)."""
        target_date = date(2026, 1, 20)
        result = self.service._parse_gtfs_time("26:15:00", target_date)

        assert result is not None
        assert result.hour == 2
        assert result.minute == 15
        assert result.date() == date(2026, 1, 21)

    def test_parse_empty_time(self):
        """Test parsing empty time string returns None."""
        result = self.service._parse_gtfs_time("", date(2026, 1, 20))
        assert result is None

    def test_parse_invalid_time(self):
        """Test parsing invalid time string returns None."""
        result = self.service._parse_gtfs_time("invalid", date(2026, 1, 20))
        assert result is None

    def test_parse_time_without_seconds(self):
        """Test parsing HH:MM format (no seconds)."""
        result = self.service._parse_gtfs_time("14:30", date(2026, 1, 20))

        assert result is not None
        assert result.hour == 14
        assert result.minute == 30
        assert result.second == 0


class TestGTFSDateParsing:
    """Tests for GTFS date parsing helper."""

    def setup_method(self):
        self.service = GTFSService()

    def test_parse_valid_date(self):
        """Test parsing YYYYMMDD format."""
        result = self.service._parse_gtfs_date("20260120")

        assert result == date(2026, 1, 20)

    def test_parse_empty_date(self):
        """Test parsing empty date returns today."""
        result = self.service._parse_gtfs_date("")

        assert result == date.today()

    def test_parse_invalid_date(self):
        """Test parsing invalid date returns today."""
        result = self.service._parse_gtfs_date("invalid")

        assert result == date.today()

    def test_parse_malformed_date_with_correct_length(self):
        """Test parsing date with correct length but invalid values (e.g., month=13)."""
        # This would have crashed before the ValueError handling was added
        result = self.service._parse_gtfs_date("20261340")

        # Should return today instead of crashing
        assert result == date.today()


class TestTrainIdExtraction:
    """Tests for train ID extraction from headsign."""

    def setup_method(self):
        self.service = GTFSService()

    def test_extract_train_id_with_number(self):
        """Test extracting train number from headsign."""
        result = self.service._extract_train_id("Train 3245 to Trenton")
        assert result == "3245"

    def test_extract_train_id_number_only(self):
        """Test extracting when headsign is just a number."""
        result = self.service._extract_train_id("3840")
        assert result == "3840"

    def test_extract_train_id_no_number(self):
        """Test returns None when no train number in headsign."""
        result = self.service._extract_train_id("To Trenton")
        assert result is None

    def test_extract_train_id_empty(self):
        """Test returns None for empty headsign."""
        result = self.service._extract_train_id("")
        assert result is None


class TestRateLimiting:
    """Tests for GTFS download rate limiting."""

    @pytest.mark.asyncio
    async def test_rate_limit_prevents_recent_download(self):
        """Test that download is skipped if recently downloaded."""
        service = GTFSService()

        # Create a mock feed info that was downloaded 1 hour ago
        mock_feed_info = MagicMock(spec=GTFSFeedInfo)
        mock_feed_info.last_downloaded_at = datetime.now(ET) - timedelta(hours=1)

        mock_db = AsyncMock()

        with patch.object(
            service, "_get_or_create_feed_info", return_value=mock_feed_info
        ):
            result = await service.refresh_feed(mock_db, "NJT", force=False)

        # Skip must be reported as a skip, not conflated with a failure
        assert result is GTFSRefreshOutcome.SKIPPED_RATE_LIMITED
        assert result.refreshed is False
        assert result.is_failure is False

    @pytest.mark.asyncio
    async def test_rate_limit_allows_old_download(self):
        """Test that download is allowed if last download was long ago."""
        service = GTFSService()

        # Create a mock feed info that was downloaded 25 hours ago
        mock_feed_info = MagicMock(spec=GTFSFeedInfo)
        mock_feed_info.last_downloaded_at = datetime.now(ET) - timedelta(hours=25)

        mock_db = AsyncMock()

        # We need to mock the actual HTTP download and parsing
        with (
            patch.object(
                service, "_get_or_create_feed_info", return_value=mock_feed_info
            ),
            patch("httpx.AsyncClient") as mock_client_class,
            patch.object(service, "_parse_and_store_gtfs", return_value={}),
        ):
            mock_client = AsyncMock()
            mock_response = MagicMock()
            mock_response.content = build_gtfs_zip()
            mock_response.raise_for_status = MagicMock()
            mock_client.get = AsyncMock(return_value=mock_response)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_client_class.return_value = mock_client

            mock_db.flush = AsyncMock()
            mock_db.commit = AsyncMock()

            result = await service.refresh_feed(mock_db, "NJT", force=False)

        # Should report a real refresh (download was performed)
        assert result is GTFSRefreshOutcome.REFRESHED
        assert result.refreshed is True

    @pytest.mark.asyncio
    async def test_force_bypasses_rate_limit(self):
        """Test that force=True bypasses rate limiting."""
        service = GTFSService()

        # Create a mock feed info that was downloaded 1 minute ago
        mock_feed_info = MagicMock(spec=GTFSFeedInfo)
        mock_feed_info.last_downloaded_at = datetime.now(ET) - timedelta(minutes=1)

        mock_db = AsyncMock()

        with (
            patch.object(
                service, "_get_or_create_feed_info", return_value=mock_feed_info
            ),
            patch("httpx.AsyncClient") as mock_client_class,
            patch.object(service, "_parse_and_store_gtfs", return_value={}),
        ):
            mock_client = AsyncMock()
            mock_response = MagicMock()
            mock_response.content = build_gtfs_zip()
            mock_response.raise_for_status = MagicMock()
            mock_client.get = AsyncMock(return_value=mock_response)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_client_class.return_value = mock_client

            mock_db.flush = AsyncMock()
            mock_db.commit = AsyncMock()

            result = await service.refresh_feed(mock_db, "NJT", force=True)

        # Should refresh despite recent download because force=True
        assert result is GTFSRefreshOutcome.REFRESHED
        assert result.refreshed is True

    @pytest.mark.asyncio
    async def test_subway_refresh_invalidates_realtime_trip_index(self):
        service = GTFSService()
        service._subway_rt_trip_id_cache[(date(2026, 8, 2), frozenset({"SVC"}))] = {
            "077500_1..N03X053": 42
        }
        mock_feed_info = MagicMock(spec=GTFSFeedInfo)
        mock_feed_info.last_downloaded_at = None
        mock_db = AsyncMock()

        with (
            patch.object(
                service, "_get_or_create_feed_info", return_value=mock_feed_info
            ),
            patch("httpx.AsyncClient") as mock_client_class,
            patch.object(service, "_parse_and_store_gtfs", return_value={}),
        ):
            mock_client = AsyncMock()
            mock_response = MagicMock()
            mock_response.content = build_gtfs_zip()
            mock_response.raise_for_status = MagicMock()
            mock_client.get = AsyncMock(return_value=mock_response)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_client_class.return_value = mock_client
            mock_db.flush = AsyncMock()
            mock_db.commit = AsyncMock()

            result = await service.refresh_feed(mock_db, "SUBWAY", force=True)

        assert result is GTFSRefreshOutcome.REFRESHED
        assert service._subway_rt_trip_id_cache == {}


class TestActiveServiceIds:
    """Tests for determining active service IDs on a given date."""

    def setup_method(self):
        """Clear the service ID cache before each test to prevent cross-test pollution."""
        GTFSService._service_id_cache.clear()
        GTFSService._empty_service_warned.clear()

    @pytest.mark.asyncio
    async def test_weekday_service(self):
        """Test getting active services for a weekday."""
        service = GTFSService()

        # Monday = 0
        target_date = date(2026, 1, 19)  # This is a Monday

        mock_db = AsyncMock()

        # Mock calendar query result
        mock_result = MagicMock()
        mock_result.all.return_value = [("SERVICE_WEEKDAY",)]
        mock_db.execute = AsyncMock(return_value=mock_result)

        # Second call for calendar_dates should return empty
        async def mock_execute(query):
            result = MagicMock()
            # First call is calendar, second is calendar_dates
            if "gtfs_calendar_dates" in str(query):
                result.all.return_value = []
            else:
                result.all.return_value = [("SERVICE_WEEKDAY",)]
            return result

        mock_db.execute = mock_execute

        result = await service.get_active_service_ids(mock_db, "NJT", target_date)

        assert "SERVICE_WEEKDAY" in result

    @pytest.mark.asyncio
    async def test_service_exception_added(self):
        """Test that calendar_dates additions are included."""
        service = GTFSService()
        target_date = date(2026, 1, 20)

        mock_db = AsyncMock()

        call_count = [0]

        async def mock_execute(query):
            result = MagicMock()
            call_count[0] += 1
            if call_count[0] == 1:
                # Calendar query - no regular service
                result.all.return_value = []
            else:
                # Calendar dates query - service added for this date
                result.all.return_value = [
                    ("SPECIAL_SERVICE", 1)
                ]  # exception_type=1 means added
            return result

        mock_db.execute = mock_execute

        result = await service.get_active_service_ids(mock_db, "NJT", target_date)

        assert "SPECIAL_SERVICE" in result

    @pytest.mark.asyncio
    async def test_service_exception_removed(self):
        """Test that calendar_dates removals are excluded."""
        service = GTFSService()
        target_date = date(2026, 1, 20)

        mock_db = AsyncMock()

        call_count = [0]

        async def mock_execute(query):
            result = MagicMock()
            call_count[0] += 1
            if call_count[0] == 1:
                # Calendar query - regular service
                result.all.return_value = [("REGULAR_SERVICE",)]
            else:
                # Calendar dates query - service removed for this date
                result.all.return_value = [
                    ("REGULAR_SERVICE", 2)
                ]  # exception_type=2 means removed
            return result

        mock_db.execute = mock_execute

        result = await service.get_active_service_ids(mock_db, "NJT", target_date)

        # Service should be removed
        assert "REGULAR_SERVICE" not in result

    @pytest.mark.asyncio
    async def test_empty_result_not_cached(self):
        """An empty active-service set (broken/partial GTFS import) must not be
        cached, so the next call re-queries instead of serving the poisoned
        empty result for the rest of the day (issue #1370)."""
        service = GTFSService()
        target_date = date(2026, 1, 21)

        mock_db = AsyncMock()
        call_count = [0]

        async def mock_execute(query):
            result = MagicMock()
            call_count[0] += 1
            result.all.return_value = []  # no calendar or calendar_dates rows
            return result

        mock_db.execute = mock_execute

        first = await service.get_active_service_ids(mock_db, "LIRR", target_date)
        assert first == set()
        assert ("LIRR", target_date) not in GTFSService._service_id_cache
        assert call_count[0] == 2  # calendar + calendar_dates queries ran

        second = await service.get_active_service_ids(mock_db, "LIRR", target_date)
        assert second == set()
        assert call_count[0] == 4  # re-queried instead of hitting a cached empty set

    @pytest.mark.asyncio
    async def test_expiry_exempt_source_skips_end_date_bound(self):
        """PATH's upstream Trillium feed ships a calendar that already expired
        (end_date 2026-06-01). The expiry exemption must drop the end_date bound
        from the calendar query so the frozen weekly schedule keeps applying via
        the day-of-week match, instead of contributing zero scheduled departures
        and leaving trip search to rely on the sparse real-time feed (#1419)."""
        assert "PATH" in GTFS_EXPIRY_EXEMPT_SOURCES

        service = GTFSService()
        # A Sunday well past the PATH feed's 2026-06-01 end_date.
        target_date = date(2026, 7, 5)
        captured: dict[str, str] = {}

        async def mock_execute(query):
            sql = str(query)
            result = MagicMock()
            if "gtfs_calendar_dates" in sql:
                result.all.return_value = []
            else:
                captured["calendar_sql"] = sql
                result.all.return_value = [("PATH_SUNDAY",)]
            return result

        mock_db = AsyncMock()
        mock_db.execute = mock_execute

        result = await service.get_active_service_ids(mock_db, "PATH", target_date)

        # The frozen service is still returned despite the target date being
        # past the feed's expiration.
        assert "PATH_SUNDAY" in result
        # The calendar query must NOT constrain on end_date for exempt sources...
        assert "end_date" not in captured["calendar_sql"]
        # ...while the start_date lower bound (and day-of-week match) remain.
        assert "start_date" in captured["calendar_sql"]

    @pytest.mark.asyncio
    async def test_non_exempt_source_keeps_end_date_bound(self):
        """A non-exempt source (NJT) must still enforce the calendar end_date so
        a genuinely expired service is not served — the exemption is scoped to
        the allowlist, not applied globally (#1419)."""
        assert "NJT" not in GTFS_EXPIRY_EXEMPT_SOURCES

        service = GTFSService()
        target_date = date(2026, 7, 5)
        captured: dict[str, str] = {}

        async def mock_execute(query):
            sql = str(query)
            result = MagicMock()
            if "gtfs_calendar_dates" not in sql:
                captured["calendar_sql"] = sql
            result.all.return_value = []
            return result

        mock_db = AsyncMock()
        mock_db.execute = mock_execute

        await service.get_active_service_ids(mock_db, "NJT", target_date)

        # Non-exempt sources keep both the start_date and end_date bounds.
        assert "end_date" in captured["calendar_sql"]
        assert "start_date" in captured["calendar_sql"]


class TestStationMapping:
    """Tests for GTFS station mapping functions."""

    def test_amtrak_station_mapping(self):
        """Test mapping Amtrak GTFS stop_id to internal code."""
        from trackrat.config.stations import map_gtfs_stop_to_station_code

        # Amtrak uses their standard codes as stop_id
        result = map_gtfs_stop_to_station_code("NYP", "New York Penn Station", "AMTRAK")
        assert result == "NY"

        result = map_gtfs_stop_to_station_code("TRE", "Trenton", "AMTRAK")
        assert result == "TR"

    def test_njt_station_mapping_by_name(self):
        """Test mapping NJT GTFS stop by name."""
        from trackrat.config.stations import map_gtfs_stop_to_station_code

        # NJT uses numeric IDs, so we match by name
        result = map_gtfs_stop_to_station_code("12345", "New York Penn Station", "NJT")
        assert result == "NY"

        result = map_gtfs_stop_to_station_code("67890", "Trenton", "NJT")
        assert result == "TR"

    def test_unmapped_station_returns_none(self):
        """Test that unmapped stations return None."""
        from trackrat.config.stations import map_gtfs_stop_to_station_code

        result = map_gtfs_stop_to_station_code("99999", "Unknown Station XYZ", "NJT")
        assert result is None


class TestDownloadIntervalConstant:
    """Test the download interval constant is reasonable."""

    def test_download_interval_leaves_headroom_under_the_daily_cron(self):
        """The rate limit must not be able to skip the job that enforces it.

        The refresh cron fires once a day at 03:00 ET. At a 24-hour limit a
        source stamped at 03:00:0N one night measures 23.99h the next and skips
        itself, refreshing only every other night — the alternating pattern
        production ran for the whole of issue #1646's window, which is also the
        noise that hid the real SUBWAY/MNR failures. Any value >= 24 reopens it.
        """
        assert GTFS_DOWNLOAD_INTERVAL_HOURS < 24

        # Still has to bound a same-day repeat (startup force-check + cron).
        assert GTFS_DOWNLOAD_INTERVAL_HOURS > 12

    def test_stale_threshold_tolerates_one_missed_night(self):
        """48h leaves room for a single failed night before alarming.

        Below ~24h every ordinary daily cadence would alarm; the threshold has
        to sit above one full cycle to mean "stuck" rather than "late".
        """
        assert GTFS_STALE_FEED_HOURS > 24


class TestGTFSRefreshOutcome:
    """The outcome enum is the fix for issue #1646's core defect: a bare bool
    made a nightly parse failure indistinguishable from a nightly skip."""

    def test_only_a_real_refresh_reports_refreshed(self):
        refreshed = [o for o in GTFSRefreshOutcome if o.refreshed]
        assert refreshed == [GTFSRefreshOutcome.REFRESHED]

    def test_skips_are_not_failures(self):
        """Being rate limited or having no WMATA key is normal operation.

        If either counted as a failure the nightly ERROR would fire constantly
        and be tuned out — the same way the old always-false payload was.
        """
        assert GTFSRefreshOutcome.SKIPPED_RATE_LIMITED.is_failure is False
        assert GTFSRefreshOutcome.SKIPPED_NO_API_KEY.is_failure is False

    def test_every_failure_path_reports_a_failure(self):
        assert GTFSRefreshOutcome.FAILED_UNKNOWN_SOURCE.is_failure is True
        assert GTFSRefreshOutcome.FAILED_DOWNLOAD.is_failure is True
        assert GTFSRefreshOutcome.FAILED_PROCESS.is_failure is True

    def test_no_outcome_is_both_refreshed_and_failed(self):
        for outcome in GTFSRefreshOutcome:
            assert not (outcome.refreshed and outcome.is_failure)

    def test_every_member_is_truthy_so_callers_must_use_refreshed(self):
        """Documents the trap the `.refreshed` property exists to prevent.

        Enum members are always truthy, so `if await refresh_feed(...)` reads as
        success even on FAILED_PROCESS. This pins that hazard so nobody
        "simplifies" a call site back to a bare truthiness check.
        """
        assert all(bool(outcome) for outcome in GTFSRefreshOutcome)
        assert bool(GTFSRefreshOutcome.FAILED_PROCESS) is True
        assert GTFSRefreshOutcome.FAILED_PROCESS.refreshed is False


class TestGTFSFeedStatusStaleness:
    """`is_stale` is the durable signal — it cannot be satisfied by a
    well-behaved failure the way a per-run outcome can."""

    @staticmethod
    def _status(age_hours: float | None) -> GTFSFeedStatus:
        return GTFSFeedStatus(
            data_source="SUBWAY",
            last_successful_parse_at=(
                datetime.now(ET) - timedelta(hours=age_hours) if age_hours else None
            ),
            age_hours=age_hours,
            trip_count=83821,
            error_message=None,
        )

    def test_never_parsed_is_stale(self):
        """No feed at all is strictly worse than an old feed, not unknown."""
        assert self._status(None).is_stale is True

    def test_fresh_feed_is_not_stale(self):
        assert self._status(1.0).is_stale is False

    def test_every_other_night_cadence_is_not_stale(self):
        """A source refreshed 47h ago is late, not stuck — must not alarm."""
        assert self._status(47.0).is_stale is False

    def test_boundary_is_inclusive_of_the_threshold(self):
        assert self._status(float(GTFS_STALE_FEED_HOURS)).is_stale is False
        assert self._status(GTFS_STALE_FEED_HOURS + 0.1).is_stale is True

    def test_thirteen_day_freeze_is_stale(self):
        """The exact issue #1646 shape: SUBWAY frozen for 13 nights."""
        assert self._status(13 * 24).is_stale is True


class TestGTFSFeedStatusLapse:
    """`is_lapsed` catches the failure `is_stale` structurally cannot see: a
    bundle that downloads perfectly every night but whose calendar has expired.

    For a schedule-first source (PATCO, SEPTA Metro) the static bundle is not a
    backstop behind real-time data, it is the entire product — so an expired
    timetable is served as if it were fact, and every other signal stays green.
    Departures keep appearing, so line-coverage sweeps pass; the download keeps
    succeeding, so `is_stale` stays False (issue #1634).
    """

    @staticmethod
    def _status(
        days_until_feed_end: int | None,
        age_hours: float | None = 6.0,
        data_source: str = "SEPTA_METRO",
    ) -> GTFSFeedStatus:
        """Build a status with an explicit lapse offset and, by default, a
        thoroughly fresh download — the combination that isolates lapse from
        staleness.

        ``data_source`` defaults to a source with no expiry exemption, so the
        cases below measure the lapse rule itself rather than an exemption.
        """
        return GTFSFeedStatus(
            data_source=data_source,
            last_successful_parse_at=(
                datetime.now(ET) - timedelta(hours=age_hours) if age_hours else None
            ),
            age_hours=age_hours,
            trip_count=14203,
            error_message=None,
            feed_end_date=(
                date.today() + timedelta(days=days_until_feed_end)
                if days_until_feed_end is not None
                else None
            ),
            days_until_feed_end=days_until_feed_end,
        )

    def test_a_perfectly_fresh_feed_can_still_be_lapsed(self):
        """The whole reason this property exists.

        Downloaded six hours ago, no error, tens of thousands of trips parsed —
        `is_stale` is False and always will be. The calendar inside ended a week
        ago, so every departure served from it is fabricated. If this assertion
        ever flips, the lapse check has stopped covering the gap it was added
        for and the staleness check will not cover it either.
        """
        status = self._status(-7, age_hours=6.0)
        assert status.is_stale is False, "precondition: the download is healthy"
        assert status.is_lapsed is True

    def test_bundle_ending_today_is_still_valid(self):
        """GTFS defines calendar.end_date as inclusive — service runs through
        that date. Treating it as lapsed would alarm on the last legitimate day
        of every bundle, i.e. routinely, which is how a real signal gets tuned
        out."""
        assert self._status(0).is_lapsed is False

    def test_bundle_that_ended_yesterday_is_lapsed(self):
        """One day past inclusive end is the earliest true positive."""
        assert self._status(-1).is_lapsed is True

    def test_future_bundle_is_not_lapsed(self):
        assert self._status(30).is_lapsed is False

    def test_absent_end_date_is_unknown_not_lapsed(self):
        """A NULL end date — a row written before the bounds derivation
        existed, or a bundle with no calendar data for its retained trips.
        Unknown must not be reported as expired — that would put a permanently
        un-clearable warning on any such source and train operators to ignore
        the field."""
        status = self._status(None)
        assert status.feed_end_date is None
        assert status.is_lapsed is False

    def test_lapse_and_staleness_are_independent_in_both_directions(self):
        """Neither property implies the other, so `/health` has to report both.

        A source can be stale with a valid future timetable (download broke,
        the bundle we hold is still good), or fresh with an expired one.
        """
        stale_but_valid = self._status(30, age_hours=13 * 24)
        assert stale_but_valid.is_stale is True
        assert stale_but_valid.is_lapsed is False

        fresh_but_expired = self._status(-3, age_hours=2.0)
        assert fresh_but_expired.is_stale is False
        assert fresh_but_expired.is_lapsed is True

    def test_never_parsed_source_reports_stale_without_claiming_lapse(self):
        """No row at all means no end date either. It is already covered by
        `is_stale`; asserting lapse on top would double-count one failure."""
        status = self._status(None, age_hours=None)
        assert status.is_stale is True
        assert status.is_lapsed is False


class TestGTFSFeedStatusLapseExemptions:
    """`GTFS_EXPIRY_EXEMPT_SOURCES` are excluded from the lapse verdict.

    PATH's upstream Trillium bundle expired 2026-06-01 and is *deliberately*
    still served: `get_active_service_ids` drops the `end_date` bound for these
    sources so the frozen weekly pattern keeps applying, because without it
    PATH contributes zero scheduled departures (issue #1419). Reporting that as
    lapsed would put a permanent warning on `/health` and fail
    `verify-deployment.sh` on every single deploy, staging and production —
    which is how a check that only ever cries wolf gets ignored, taking the
    real SEPTA/PATCO signal down with it (issue #1634).
    """

    @staticmethod
    def _status(data_source: str, days_until_feed_end: int) -> GTFSFeedStatus:
        """A healthy download whose calendar ended `days_until_feed_end` ago."""
        return GTFSFeedStatus(
            data_source=data_source,
            last_successful_parse_at=datetime.now(ET) - timedelta(hours=6),
            age_hours=6.0,
            trip_count=22369,
            error_message=None,
            feed_end_date=date.today() + timedelta(days=days_until_feed_end),
            days_until_feed_end=days_until_feed_end,
        )

    def test_path_is_exempt(self):
        """The real production state as of this change: PATH's bundle ended 62
        days ago and every other signal is green."""
        assert "PATH" in GTFS_EXPIRY_EXEMPT_SOURCES, "precondition"
        status = self._status("PATH", -62)
        assert status.is_stale is False
        assert status.is_lapsed is False

    def test_exempt_source_still_reports_its_expiry(self):
        """Exempt from the verdict, not from the facts.

        The raw dates stay in `/health` so an operator can see PATH's bundle is
        two months past its calendar; what is withheld is the finding that
        would gate a deploy.
        """
        status = self._status("PATH", -62)
        assert status.days_until_feed_end == -62
        assert status.feed_end_date == date.today() - timedelta(days=62)

    def test_exemption_is_scoped_to_the_listed_sources(self):
        """The same expiry on a non-exempt source must still be a finding.

        Guards against the exemption being widened into "expired calendars are
        fine", which would silently retire the check.
        """
        for source in ("SEPTA_METRO", "SEPTA_RR", "PATCO"):
            assert source not in GTFS_EXPIRY_EXEMPT_SOURCES, "precondition"
            assert self._status(source, -62).is_lapsed is True, (
                f"{source} has no expiry exemption and must report a "
                "62-day-expired bundle as lapsed"
            )

    def test_exempt_source_with_a_valid_calendar_is_also_not_lapsed(self):
        """No inversion: the exemption suppresses the verdict, it does not flip
        it. A PATH feed republished with a live calendar stays quiet too."""
        assert self._status("PATH", 30).is_lapsed is False


class TestGTFSFeedStatusNotYetActive:
    """`is_not_yet_active` is the mirror image of `is_lapsed`: a bundle whose
    service period has not *started*, adopted after an agency published it
    early. Freshly downloaded, internally valid, weeks from expiry — and no
    schedule for today, so the source serves nothing while every other signal
    reads green. SEPTA Regional Rail spent a day and a half in exactly that
    state behind a `healthy` /health (issue #1770).
    """

    @staticmethod
    def _status(
        days_until_feed_start: int | None,
        age_hours: float | None = 1.0,
        data_source: str = "SEPTA_RR",
    ) -> GTFSFeedStatus:
        """Build a status with an explicit start offset and, by default, a
        thoroughly fresh download — the combination that isolates pending
        from staleness, mirroring the lapse suite's builder."""
        return GTFSFeedStatus(
            data_source=data_source,
            last_successful_parse_at=(
                datetime.now(ET) - timedelta(hours=age_hours) if age_hours else None
            ),
            age_hours=age_hours,
            trip_count=1340,
            error_message=None,
            feed_start_date=(
                date.today() + timedelta(days=days_until_feed_start)
                if days_until_feed_start is not None
                else None
            ),
            days_until_feed_start=days_until_feed_start,
        )

    def test_a_perfectly_fresh_feed_can_still_be_pending(self):
        """The production state of SEPTA_RR on 2026-08-08: parsed an hour ago,
        no error, trips loaded — and the calendar starts tomorrow. `is_stale`
        is structurally unable to see this, which is why the property exists.
        """
        status = self._status(1, age_hours=1.0)
        assert status.is_stale is False, "precondition: the download is healthy"
        assert status.is_not_yet_active is True

    def test_bundle_starting_today_is_active(self):
        """GTFS defines calendar.start_date as inclusive — service runs from
        that date. Treating today as pending would alarm on every agency's
        changeover morning, including the day SEPTA's bundle finally took
        effect."""
        assert self._status(0).is_not_yet_active is False

    def test_bundle_that_started_in_the_past_is_active(self):
        """Ordinary operation: a bundle in force for a fortnight. Negative
        `days_until_feed_start` must not read as pending."""
        assert self._status(-14).is_not_yet_active is False

    def test_absent_start_date_is_unknown_not_pending(self):
        """A NULL start date — a row written before the bounds derivation
        existed, or a bundle with no calendar data for its retained trips —
        must read as unknown, exactly as `is_lapsed` treats a missing end
        date."""
        status = self._status(None)
        assert status.feed_start_date is None
        assert status.is_not_yet_active is False


class TestGTFSTripIdentifiers:
    """Tests verifying GTFS trip identifier behavior.

    These tests ensure that:
    1. block_id is NOT used as train_id (it's an equipment identifier)
    2. gtfs_trip_id is used as the unique identifier for lookups
    3. Train details can be correctly retrieved using gtfs_trip_id

    Background:
    - GTFS block_id represents equipment/vehicle, not train number
    - Same block_id can appear on multiple trips throughout the day
    - Using block_id as train_id caused wrong trains to be displayed
    - gtfs_trip_id is guaranteed unique per trip within a data source
    """

    def setup_method(self):
        self.service = GTFSService()

    def test_extract_train_id_from_headsign_handles_numbers(self):
        """Test headsign extraction still works for train numbers in headsign.

        Some GTFS feeds include train numbers in headsign (e.g., "Train 3245 to Trenton").
        This is the valid way to extract train IDs from GTFS data.
        """
        # Number in headsign text
        result = self.service._extract_train_id("Train 3245 to Trenton")
        assert result == "3245"

        # Just the number
        result = self.service._extract_train_id("3840")
        assert result == "3840"

        # No number in headsign
        result = self.service._extract_train_id("To New York Penn Station")
        assert result is None


class TestTrainSearchConsistency:
    """Tests verifying train search and details are consistent.

    These tests document the expected behavior:
    1. Departure listing shows gtfs_trip_id as the train identifier
    2. Clicking a train uses the same gtfs_trip_id for lookup
    3. Train details page shows the same identifier

    This prevents the bug where clicking "Train 174" showed details
    for "Train 6222" (a completely different route).
    """

    def test_gtfs_trip_id_is_unique_identifier_concept(self):
        """Document that gtfs_trip_id should be used as the unique identifier.

        GTFS trip_id is:
        - Unique per trip within a data source
        - Stable across GTFS feed updates (usually)
        - The correct key for looking up trip details

        block_id (previously used incorrectly) is:
        - An equipment/vehicle identifier
        - Reused across multiple trips per day
        - NOT unique and NOT suitable for lookups
        """
        # This test documents the design decision
        # The actual implementation ensures gtfs_trip_id is used
        service = GTFSService()

        # Headsign extraction is still valid for sources that include train numbers
        assert service._extract_train_id("3245") == "3245"


class TestNJTLineCodeMapping:
    """Tests for NJT GTFS route_short_name to API line code mapping.

    NJT GTFS uses route_short_name values like "NEC", "NJCL", "BNTN", etc.
    NJT real-time API returns 2-char LINE codes like "NE", "NC", "Mo", etc.

    This mapping is critical for deduplication between GTFS scheduled data
    and real-time API data - if line codes don't match, the fallback
    deduplication key (line:source:time) won't match and duplicates appear.
    """

    def test_mapping_contains_actual_gtfs_routes(self):
        """Test that actual NJT GTFS route_short_name values are mapped."""

        # Actual NJT GTFS route_short_name values (from GTFS feed)
        expected_routes = {
            "NEC",  # Northeast Corridor
            "NJCL",  # North Jersey Coast Line
            "NJCLL",  # North Jersey Coast Line (variation)
            "MNE",  # Morris & Essex Line
            "MNEG",  # Gladstone Branch
            "BNTN",  # Montclair-Boonton Line
            "BNTNM",  # Montclair-Boonton Line (variation)
            "MNBN",  # Main/Bergen County Line
            "MNBNP",  # Port Jervis Line
            "PASC",  # Pascack Valley Line
            "RARV",  # Raritan Valley Line
            "ATLC",  # Atlantic City Rail Line
            "PRIN",  # Princeton Shuttle
        }

        for route in expected_routes:
            assert route in NJT_LINE_CODE_MAPPING, f"Missing mapping for {route}"

    def test_nec_maps_to_ne(self):
        """Northeast Corridor maps to 'NE' (matching NJT API LINE field)."""

        assert NJT_LINE_CODE_MAPPING["NEC"] == "NE"

    def test_njcl_maps_to_nc(self):
        """North Jersey Coast Line maps to 'NC' (distinct from NEC 'NE')."""

        assert NJT_LINE_CODE_MAPPING["NJCL"] == "NC"

    def test_morris_essex_maps_to_me(self):
        """Morris & Essex Line maps to 'ME' (matching route_topology line_codes)."""

        assert NJT_LINE_CODE_MAPPING["MNE"] == "ME"

    def test_gladstone_maps_to_gl(self):
        """Gladstone Branch maps to 'GL' (matching route_topology line_codes)."""

        assert NJT_LINE_CODE_MAPPING["MNEG"] == "GL"

    def test_montclair_boonton_maps_to_mo(self):
        """Montclair-Boonton Line maps to 'MO' (matching route_topology line_codes)."""

        assert NJT_LINE_CODE_MAPPING["BNTN"] == "MO"

    def test_raritan_valley_maps_to_rv(self):
        """Raritan Valley Line maps to 'RV' (matching route_topology line_codes)."""

        assert NJT_LINE_CODE_MAPPING["RARV"] == "RV"

    def test_pascack_valley_maps_to_pv(self):
        """Pascack Valley Line maps to 'PV' (matching route_topology line_codes)."""

        assert NJT_LINE_CODE_MAPPING["PASC"] == "PV"

    def test_line_codes_are_two_chars(self):
        """Verify all mapped line codes are 2 characters for consistency with API."""

        for gtfs_code, api_code in NJT_LINE_CODE_MAPPING.items():
            assert len(api_code) == 2, f"{gtfs_code} -> {api_code} should be 2 chars"


class TestGtfsRouteInfoResolution:
    """Tests for shared scheduled-departure and train-detail line metadata."""

    def test_unmapped_route_code_respects_api_length(self):
        line_code, line_name, line_color = GTFSService._route_info_for_gtfs_route(
            data_source="AMTRAK",
            gtfs_route_id="unknown",
            route_short="X" * 25,
            route_long="Unmapped route",
            route_color="004B87",
        )

        assert line_code == "X" * 20
        assert line_name == "Unmapped route"
        assert line_color == "#004B87"

    def test_metra_uses_canonical_code_without_legacy_truncation(self):
        line_code, _, _ = GTFSService._route_info_for_gtfs_route(
            data_source="METRA",
            gtfs_route_id="UP-NW",
            route_short="UP-NW",
            route_long="Union Pacific Northwest",
            route_color="00558A",
        )

        assert line_code == "METRA-UP-NW"

    def test_njt_bergen_only_stations_matches_route_topology(self):
        expected = {"RF", "WM", "GD", "PL", "BF", "FZ", "GK"}
        print(f"NJT_BERGEN_ONLY_STATIONS: {sorted(NJT_BERGEN_ONLY_STATIONS)}")
        assert NJT_BERGEN_ONLY_STATIONS == expected

    def test_njt_mnbn_resolves_to_bergen_when_flagged(self):
        main_info = GTFSService._route_info_for_gtfs_route(
            data_source="NJT",
            gtfs_route_id="5",
            route_short="MNBN",
            route_long="Main/Bergen County Line",
            route_color="FFD411",
            is_njt_bergen=False,
        )
        bergen_info = GTFSService._route_info_for_gtfs_route(
            data_source="NJT",
            gtfs_route_id="5",
            route_short="MNBN",
            route_long="Main/Bergen County Line",
            route_color="FFD411",
            is_njt_bergen=True,
        )
        print(f"MNBN main={main_info}, bergen={bergen_info}")
        assert main_info == ("MA", "Main/Bergen County Line", "#FFD411")
        assert bergen_info == ("BE", "Bergen County Line", "#FFD411")

    def test_njt_mnbnp_preserves_port_jervis_name_when_bergen_flagged(self):
        bergen_pj = GTFSService._route_info_for_gtfs_route(
            data_source="NJT",
            gtfs_route_id="6",
            route_short="MNBNP",
            route_long="Port Jervis Line",
            route_color="F7F7F7",
            is_njt_bergen=True,
        )
        print(f"MNBNP bergen={bergen_pj}")
        assert bergen_pj == ("BE", "Port Jervis Line", "#F7F7F7")

    def test_njt_non_combined_route_ignores_is_njt_bergen(self):
        pasc = GTFSService._route_info_for_gtfs_route(
            data_source="NJT",
            gtfs_route_id="13",
            route_short="PASC",
            route_long="Pascack Valley Line",
            route_color="90278E",
            is_njt_bergen=True,
        )
        print(f"PASC with is_njt_bergen=True: {pasc}")
        assert pasc == ("PV", "Pascack Valley Line", "#90278E")


class TestEffectiveTrainId:
    """Tests for effective_train_id logic in GTFS departures.

    The effective_train_id determines what train ID is displayed to users:
    - For Amtrak: Use train_id from trip_short_name (e.g., "112")
    - For NJT: Use gtfs_trip_id (NJT GTFS has no trip_short_name)

    This ensures:
    1. Amtrak trains show real train numbers (112, 188, etc.)
    2. NJT trains use consistent GTFS trip_id for lookup
    3. Train details lookup works correctly for both
    """

    def test_concept_use_train_id_when_available(self):
        """Document the effective_train_id selection logic.

        When a trip has a train_id (from trip_short_name, e.g., Amtrak "112"),
        that should be used as effective_train_id because it's the real
        train number passengers see on boards and schedules.
        """
        # This documents the expected behavior
        # The actual logic: effective_train_id = train_id if train_id else gtfs_trip_id

        # Simulating Amtrak with trip_short_name
        train_id = "112"  # From trip_short_name
        gtfs_trip_id = "123456789"  # GTFS internal ID
        effective_train_id = train_id if train_id else gtfs_trip_id
        assert effective_train_id == "112"

    def test_concept_fallback_to_trip_id_when_no_train_id(self):
        """Document fallback to gtfs_trip_id when train_id is not available.

        NJT GTFS does not have trip_short_name, so train_id is None.
        In this case, gtfs_trip_id is used as the identifier.
        """
        # Simulating NJT without trip_short_name
        train_id = None  # NJT has no trip_short_name
        gtfs_trip_id = "2508"  # GTFS trip_id
        effective_train_id = train_id if train_id else gtfs_trip_id
        assert effective_train_id == "2508"

    def test_empty_train_id_uses_trip_id(self):
        """Empty string train_id should use gtfs_trip_id."""
        train_id = ""  # Empty but not None
        gtfs_trip_id = "2508"
        effective_train_id = train_id if train_id else gtfs_trip_id
        assert effective_train_id == "2508"


class TestSubwayTrainIdPrefixing:
    """Tests for subway GTFS train ID prefix/strip logic.

    Subway GTFS departures use the full trip_id (not truncated) with an
    S{route}- prefix so the detail endpoint can reverse-lookup the trip.
    This differs from LIRR/MNR where train numbers are shared between
    real-time and GTFS data.

    The prefix format is: S{route_short_name}-{full_gtfs_trip_id}
    Example: S1-AFA25GEN-1079-Sunday-00_000600_1..N03R
    """

    def test_subway_prefix_uses_full_trip_id(self):
        """Subway prefix must use full GTFS trip_id, not truncated.

        Truncating to 6 chars (the old behavior) made IDs like S1-AFA25G
        that couldn't be resolved back to the original trip for detail lookup.
        """
        gtfs_trip_id = "AFA25GEN-1079-Sunday-00_000600_1..N03R"
        train_id = None  # Subway GTFS has no trip_short_name
        effective_train_id = train_id if train_id else gtfs_trip_id

        # Simulate the prefix logic from gtfs.py get_departures_for_date
        route_short = "1"
        if not effective_train_id.startswith("S"):
            effective_train_id = f"S{route_short}-{effective_train_id}"

        assert effective_train_id == "S1-AFA25GEN-1079-Sunday-00_000600_1..N03R"
        # Verify it's NOT truncated
        assert "AFA25GEN-1079-Sunday-00_000600_1..N03R" in effective_train_id

    def test_subway_prefix_strip_recovers_trip_id(self):
        """Stripping S{route}- prefix recovers the original GTFS trip_id.

        The detail endpoint strips the prefix to search GTFSTrip.trip_id.
        """
        prefixed_id = "S1-AFA25GEN-1079-Sunday-00_000600_1..N03R"
        original_trip_id = "AFA25GEN-1079-Sunday-00_000600_1..N03R"

        assert _strip_source_prefix(prefixed_id, "SUBWAY") == original_trip_id

    def test_subway_prefix_strip_with_multi_char_route(self):
        """Route names can be multi-character (e.g., 'SIR' for Staten Island)."""
        prefixed_id = "SSIR-trip_abc_123"
        assert _strip_source_prefix(prefixed_id, "SUBWAY") == "trip_abc_123"

    def test_subway_prefix_not_applied_twice(self):
        """If effective_train_id already starts with S, skip prefixing."""
        effective_train_id = "S6-010123"  # Already prefixed (from real-time)
        route_short = "6"

        if not effective_train_id.startswith("S"):
            effective_train_id = f"S{route_short}-{effective_train_id}"

        # Should remain unchanged
        assert effective_train_id == "S6-010123"

    def test_subway_prefix_roundtrip(self):
        """Full roundtrip: prefix in departures, strip in detail lookup."""
        original_trip_id = "BFA30GEN-1079-Weekday-00_043200_A..N04R"
        route_short = "A"

        # Step 1: Prefix (departure listing)
        effective_train_id = original_trip_id
        if not effective_train_id.startswith("S"):
            effective_train_id = f"S{route_short}-{effective_train_id}"
        assert effective_train_id == "SA-BFA30GEN-1079-Weekday-00_043200_A..N04R"

        # Step 2: Strip (detail endpoint) using actual helper
        search_id = _strip_source_prefix(effective_train_id, "SUBWAY")

        # Recovered trip_id matches original
        assert search_id == original_trip_id


class TestStripSourcePrefix:
    """Tests for _strip_source_prefix helper function.

    This function strips transit-system display prefixes from train IDs
    so they can be looked up in the GTFS database. Used both in
    single-source mode (data_source provided) and the two-phase search
    (data_source=None, iterating all sources).

    Bug fix: Previously, prefix stripping was gated on data_source matching,
    so the two-phase search (data_source=None) would pass still-prefixed IDs
    to the GTFS lookup, causing lookups to fail silently.
    """

    # --- AMTRAK ---

    def test_amtrak_strips_a_prefix(self):
        """Amtrak train A112 -> 112 for GTFS lookup."""
        assert _strip_source_prefix("A112", "AMTRAK") == "112"

    def test_amtrak_preserves_non_digit_suffix(self):
        """Only strip A prefix when rest is all digits."""
        assert _strip_source_prefix("ABCD", "AMTRAK") == "ABCD"

    def test_amtrak_no_prefix_passthrough(self):
        """Bare number passes through unchanged."""
        assert _strip_source_prefix("112", "AMTRAK") == "112"

    # --- LIRR ---

    def test_lirr_strips_l_prefix(self):
        """LIRR train L181 -> 181 for GTFS lookup."""
        assert _strip_source_prefix("L181", "LIRR") == "181"

    def test_lirr_preserves_non_digit_suffix(self):
        """Only strip L prefix when rest is all digits."""
        assert _strip_source_prefix("LABC", "LIRR") == "LABC"

    def test_lirr_no_prefix_passthrough(self):
        """Bare number passes through unchanged."""
        assert _strip_source_prefix("181", "LIRR") == "181"

    # --- MNR ---

    def test_mnr_strips_m_prefix(self):
        """MNR train M671 -> 671 for GTFS trip_short_name lookup."""
        assert _strip_source_prefix("M671", "MNR") == "671"

    def test_mnr_strips_m_prefix_from_lettered_number(self):
        """MNR lettered train numbers keep their letters: MB1456 -> B1456."""
        assert _strip_source_prefix("MB1456", "MNR") == "B1456"

    # --- SUBWAY ---

    def test_subway_strips_route_prefix(self):
        """Subway S1-trip_id -> trip_id for GTFS lookup."""
        assert (
            _strip_source_prefix("S1-AFA25GEN-1079-Sunday-00_000600_1..N03R", "SUBWAY")
            == "AFA25GEN-1079-Sunday-00_000600_1..N03R"
        )

    def test_subway_strips_multi_char_route(self):
        """SIR route produces SSIR- prefix."""
        assert _strip_source_prefix("SSIR-trip_123", "SUBWAY") == "trip_123"

    def test_subway_no_dash_passthrough(self):
        """If no dash found, ID passes through unchanged (safety guard)."""
        assert _strip_source_prefix("S6010123", "SUBWAY") == "S6010123"

    def test_subway_bare_trip_id_passthrough(self):
        """Bare trip_id (no S prefix) passes through unchanged."""
        assert (
            _strip_source_prefix("AFA25GEN-1079-Sunday-00_000600_1..N03R", "SUBWAY")
            == "AFA25GEN-1079-Sunday-00_000600_1..N03R"
        )

    # --- Cross-source safety ---

    def test_njt_no_stripping(self):
        """NJT IDs are never prefixed, so nothing is stripped."""
        assert _strip_source_prefix("2508", "NJT") == "2508"

    def test_path_no_stripping(self):
        """PATH IDs are never prefixed, so nothing is stripped."""
        assert _strip_source_prefix("PATH-123", "PATH") == "PATH-123"

    def test_wrong_source_no_stripping(self):
        """A prefixed ID only gets stripped for its matching source.

        An Amtrak-prefixed ID passed with source=NJT should NOT be stripped,
        since the prefix logic is source-specific.
        """
        assert _strip_source_prefix("A112", "NJT") == "A112"

    def test_subway_prefix_not_stripped_for_amtrak(self):
        """Subway-style prefix shouldn't be stripped for non-SUBWAY source."""
        assert _strip_source_prefix("S1-trip_123", "AMTRAK") == "S1-trip_123"


class TestDataSourceFiltering:
    """Tests for data_source filtering in train details lookup.

    The data_source parameter allows iOS to specify exactly which transit system
    a train belongs to, avoiding ambiguity when train IDs collide between systems.

    Key scenarios:
    1. With data_source: Only search that source (train_id first, then trip_id)
    2. Without data_source: Two-phase search across all sources
       - Phase 1: Search all sources for train_id match
       - Phase 2: Fall back to trip_id match
    """

    def test_concept_data_source_limits_search_scope(self):
        """When data_source is provided, only that source is searched.

        Example: iOS shows Amtrak train 174. When user clicks it, iOS passes
        data_source='AMTRAK'. Backend searches only AMTRAK data, avoiding
        collision with NJT trip_id=174.
        """
        # Simulating the search scope decision
        data_source = "AMTRAK"
        all_sources = ["NJT", "AMTRAK", "PATH", "PATCO"]

        sources_to_search = [data_source] if data_source else all_sources

        assert sources_to_search == ["AMTRAK"]
        assert "NJT" not in sources_to_search

    def test_concept_no_data_source_searches_all(self):
        """Without data_source, all sources are searched.

        This is the fallback for backward compatibility and cases where
        the data_source is not known.
        """
        data_source = None
        all_sources = ["NJT", "AMTRAK", "PATH", "PATCO"]

        sources_to_search = [data_source] if data_source else all_sources

        assert sources_to_search == all_sources

    def test_concept_two_phase_search_priority(self):
        """Two-phase search prioritizes train_id over trip_id.

        Problem scenario:
        - User searches for train "174"
        - NJT has trip_id=174 (GTFS internal ID)
        - Amtrak has train_id=174 (actual train number)

        Solution: Phase 1 checks train_id across all sources first.
        If Amtrak has train_id=174, it wins over NJT's trip_id=174.
        """
        # Simulating the two-phase search decision
        # Mock data representing what might be found
        njt_train_id_match = None  # NJT has no train 174
        njt_trip_id_match = {"trip_id": "174", "source": "NJT"}
        amtrak_train_id_match = {"train_id": "174", "source": "AMTRAK"}

        # Phase 1: Check train_id matches first
        phase1_matches = [m for m in [njt_train_id_match, amtrak_train_id_match] if m]
        if phase1_matches:
            result = phase1_matches[0]
        else:
            # Phase 2: Fall back to trip_id
            phase2_matches = [m for m in [njt_trip_id_match] if m]
            result = phase2_matches[0] if phase2_matches else None

        assert result is not None
        assert result["source"] == "AMTRAK"  # Real train number wins

    def test_concept_train_id_collision_resolution(self):
        """Documents the train ID collision scenario this feature solves.

        Real-world bug: User sees Amtrak train 174 (Northeast Regional).
        Backend returns NJT trip with trip_id=174 instead because NJT
        is checked first in the iteration order.

        Fix: Two-phase search ensures train_id (real numbers) are checked
        before trip_id (GTFS internal IDs), and data_source parameter
        allows explicit filtering when the source is known.
        """
        # Before fix: NJT trip_id=174 wins because NJT checked first
        # After fix: Amtrak train_id=174 wins because train_id checked first

        # The key insight: GTFS trip_id is an internal identifier,
        # while train_id (from trip_short_name) is the real train number.
        # Real train numbers should always take priority.
        pass


class TestGetStaticStopTimes:
    """Tests for GTFSService.get_static_stop_times().

    Used by MTA collectors to backfill origin stops missing from GTFS-RT."""

    def setup_method(self):
        self.service = GTFSService()
        GTFSService._empty_service_warned.clear()
        self.service.clear_subway_realtime_trip_cache()

    @pytest.mark.asyncio
    async def test_subway_realtime_trip_uses_normalized_static_id(self):
        mock_db = AsyncMock()
        target_date = date(2026, 8, 2)
        mock_stop = MagicMock()
        mock_stop.station_code = "S132"
        mock_stop.stop_sequence = 1
        mock_stop.arrival_time = "12:55:00"
        mock_stop.departure_time = "12:55:00"
        mock_result = MagicMock()
        mock_result.all.return_value = [mock_stop]
        mock_db.execute = AsyncMock(return_value=mock_result)

        with (
            patch.object(
                self.service, "get_active_service_ids", return_value={"SUNDAY"}
            ),
            patch.object(
                self.service,
                "_resolve_subway_static_trip_id",
                return_value=42,
            ) as resolve,
        ):
            result = await self.service.get_static_stop_times(
                mock_db,
                "SUBWAY",
                "077500_1..N03X053",
                target_date,
            )

        assert result is not None
        assert result[0]["station_code"] == "S132"
        resolve.assert_awaited_once_with(
            mock_db,
            "077500_1..N03X053",
            target_date,
            {"SUNDAY"},
        )

    @pytest.mark.asyncio
    async def test_mnr_looks_up_static_trip_by_train_number(self):
        """MNR's GTFS-RT trip_ids (e.g. '3161572') never appear in GTFS static
        (e.g. '246137524613751+2516051+0'), so the collector passes the train
        number and the lookup must match trip_short_name, not trip_id."""
        mock_db = AsyncMock()
        target_date = date(2026, 12, 1)
        mock_stop = MagicMock()
        mock_stop.station_code = "GCT"
        mock_stop.stop_sequence = 1
        mock_stop.arrival_time = "18:58:00"
        mock_stop.departure_time = "18:58:00"
        mock_result = MagicMock()
        mock_result.all.return_value = [mock_stop]
        mock_db.execute = AsyncMock(return_value=mock_result)
        trip_row = MagicMock()
        trip_row.id = 7

        with (
            patch.object(
                self.service, "get_active_service_ids", return_value={"WEEKDAY"}
            ),
            patch.object(
                self.service, "_find_trip_in_source", return_value=trip_row
            ) as find_trip,
        ):
            result = await self.service.get_static_stop_times(
                mock_db, "MNR", "671", target_date
            )

        print(f"lookup calls={find_trip.await_args_list} result={result}")
        find_trip.assert_awaited_once_with(
            mock_db, "671", "MNR", {"WEEKDAY"}, "train_id"
        )
        assert result is not None
        assert result[0]["station_code"] == "GCT"

    @pytest.mark.asyncio
    async def test_includes_gtfs_trip_train_id_when_present(self):
        """Static stops carry GTFSTrip.train_id so SEPTA RR can preserve
        suffixed trip_short_name values like '5309P' (#2087)."""
        mock_db = AsyncMock()
        target_date = date(2026, 11, 29)
        mock_stop = MagicMock()
        mock_stop.station_code = "SEPR90005"
        mock_stop.stop_sequence = 1
        mock_stop.arrival_time = "08:43:00"
        mock_stop.departure_time = "08:43:00"
        mock_result = MagicMock()
        mock_result.all.return_value = [mock_stop]
        mock_db.execute = AsyncMock(return_value=mock_result)

        trip_row = MagicMock()
        trip_row.id = 99
        trip_row.train_id = "5309P"

        with (
            patch.object(
                self.service, "get_active_service_ids", return_value={"SID1"}
            ),
            patch.object(
                self.service, "_find_trip_in_source", return_value=trip_row
            ),
        ):
            result = await self.service.get_static_stop_times(
                mock_db, "SEPTA_RR", "MED5309_20261129_SID1", target_date
            )

        assert result is not None
        assert result[0]["station_code"] == "SEPR90005"
        assert result[0]["train_id"] == "5309P"

    @pytest.mark.parametrize(
        ("trip_id", "expected"),
        [
            ("077500_1..N03X053", "077500_1..N03X053"),
            (
                "L0S2-1-3038-S91_077500_1..N03X053",
                "077500_1..N03X053",
            ),
            (
                "ASP26GEN-1038-Sunday-00_091100_1..N03R",
                "091100_1..N03R",
            ),
            ("PREFIX_-00300_1..N03R", "-00300_1..N03R"),
            ("not-a-subway-trip", None),
            ("PREFIX_091100_bad_extra", None),
        ],
    )
    def test_normalizes_static_and_realtime_ids(self, trip_id, expected):
        assert _subway_realtime_trip_id(trip_id) == expected

    @pytest.mark.asyncio
    async def test_active_index_is_built_once_and_marks_duplicates_ambiguous(self):
        mock_db = AsyncMock()
        result = MagicMock()
        result.all.return_value = [
            (11, "SVC_A_077500_1..N03X053"),
            (12, "SVC_A_091100_1..N03R"),
            (13, "SVC_B_091100_1..N03R"),
        ]
        mock_db.execute = AsyncMock(return_value=result)
        # Must be a date the index actually retains. _resolve_subway_static_trip_id
        # sweeps out keys older than yesterday on every build, so a hardcoded past
        # date evicts the entry the instant it is written and every lookup
        # re-queries — the assertions below would then fail for a reason that has
        # nothing to do with the caching they exist to protect.
        target_date = now_et().date()
        services = {"SUNDAY"}

        resolved = await self.service._resolve_subway_static_trip_id(
            mock_db,
            "077500_1..N03X053",
            target_date,
            services,
        )
        ambiguous = await self.service._resolve_subway_static_trip_id(
            mock_db,
            "091100_1..N03R",
            target_date,
            services,
        )
        missing = await self.service._resolve_subway_static_trip_id(
            mock_db,
            "099999_1..N03R",
            target_date,
            services,
        )

        assert resolved == 11
        assert ambiguous is None
        assert missing is None
        assert mock_db.execute.await_count == 1

        self.service.clear_subway_realtime_trip_cache()
        await self.service._resolve_subway_static_trip_id(
            mock_db,
            "077500_1..N03X053",
            target_date,
            services,
        )
        assert mock_db.execute.await_count == 2

    @pytest.mark.asyncio
    async def test_index_build_evicts_only_pre_yesterday_entries(self):
        """Building the index sweeps stale dates but keeps yesterday and today.

        Subway collection resolves trips for today and for yesterday (overnight
        runs that cross midnight), so both must survive the sweep. Anything
        older is dead weight and must be dropped, otherwise the cache grows
        without bound across a long-lived process.

        This is the sweep that silently broke the caching assertions in
        ``test_active_index_is_built_once_and_marks_duplicates_ambiguous`` when
        that test pinned a fixed calendar date, so it is asserted directly here
        rather than left as an implicit side effect.
        """
        result = MagicMock()
        result.all.return_value = [(11, "SVC_A_077500_1..N03X053")]
        mock_db = AsyncMock()
        mock_db.execute = AsyncMock(return_value=result)

        today = now_et().date()
        yesterday = today - timedelta(days=1)
        stale = today - timedelta(days=5)
        services = frozenset({"SUNDAY"})

        # Seed entries the sweep has to judge. Values are irrelevant; only the
        # date component of the key drives retention.
        self.service._subway_rt_trip_id_cache[(stale, services)] = {"stale": 1}
        self.service._subway_rt_trip_id_cache[(yesterday, services)] = {"kept": 2}

        await self.service._resolve_subway_static_trip_id(
            mock_db,
            "077500_1..N03X053",
            today,
            set(services),
        )

        cache = self.service._subway_rt_trip_id_cache
        assert (stale, services) not in cache, (
            f"An entry from {stale} is older than yesterday and must be swept, "
            f"but the cache still holds keys {sorted(k[0] for k in cache)}"
        )
        assert (yesterday, services) in cache, (
            "Yesterday's index serves overnight runs and must survive the "
            f"sweep, but the cache holds keys {sorted(k[0] for k in cache)}"
        )
        assert cache[(yesterday, services)] == {"kept": 2}, (
            "The surviving yesterday entry must keep its contents, got "
            f"{cache[(yesterday, services)]}"
        )
        assert (today, services) in cache, (
            "The index just built for today must be retained, but the cache "
            f"holds keys {sorted(k[0] for k in cache)}"
        )

    @pytest.mark.asyncio
    async def test_subway_index_filters_inactive_duplicates(self, db_session):
        route = GTFSRoute(
            data_source="SUBWAY",
            route_id="1",
            route_short_name="1",
            route_long_name="Broadway-7 Avenue",
            route_color="EE352E",
        )
        db_session.add(route)
        await db_session.flush()
        active_trip = GTFSTrip(
            data_source="SUBWAY",
            trip_id="ACTIVE_PREFIX_077500_1..N03X053",
            route_id=route.id,
            service_id="ACTIVE",
            trip_headsign="Van Cortlandt Park-242 St",
            direction_id=0,
        )
        inactive_trip = GTFSTrip(
            data_source="SUBWAY",
            trip_id="INACTIVE_PREFIX_077500_1..N03X053",
            route_id=route.id,
            service_id="INACTIVE",
            trip_headsign="Van Cortlandt Park-242 St",
            direction_id=0,
        )
        db_session.add_all([active_trip, inactive_trip])
        await db_session.flush()
        target_date = date(2026, 8, 2)

        resolved = await self.service._resolve_subway_static_trip_id(
            db_session,
            "077500_1..N03X053",
            target_date,
            {"ACTIVE"},
        )
        assert resolved == active_trip.id

        self.service.clear_subway_realtime_trip_cache()
        ambiguous = await self.service._resolve_subway_static_trip_id(
            db_session,
            "077500_1..N03X053",
            target_date,
            {"ACTIVE", "INACTIVE"},
        )
        assert ambiguous is None

    @pytest.mark.asyncio
    async def test_prefixed_subway_static_id_keeps_exact_lookup_path(self):
        mock_db = AsyncMock()
        target_date = date(2026, 8, 2)
        trip_row = MagicMock()
        trip_row.id = 42
        stop_result = MagicMock()
        stop_result.all.return_value = []
        mock_db.execute = AsyncMock(return_value=stop_result)
        static_trip_id = "SVC_A_077500_1..N03X053"

        with (
            patch.object(
                self.service, "get_active_service_ids", return_value={"SUNDAY"}
            ),
            patch.object(
                self.service, "_find_trip_in_source", return_value=trip_row
            ) as find_trip,
            patch.object(self.service, "_resolve_subway_static_trip_id") as resolve,
        ):
            await self.service.get_static_stop_times(
                mock_db, "SUBWAY", static_trip_id, target_date
            )

        find_trip.assert_awaited_once_with(
            mock_db, static_trip_id, "SUBWAY", {"SUNDAY"}, "trip_id"
        )
        resolve.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_returns_stops_for_valid_trip(self):
        """Should return all stops ordered by stop_sequence with parsed times."""
        mock_db = AsyncMock()
        target_date = date(2026, 2, 6)

        # Mock get_active_service_ids
        with patch.object(
            self.service, "get_active_service_ids", return_value={"WD_26"}
        ):
            # Mock _find_trip_in_source to return a trip row
            mock_trip_row = MagicMock()
            mock_trip_row.id = 42
            with patch.object(
                self.service, "_find_trip_in_source", return_value=mock_trip_row
            ):
                # Mock the stop_times query
                mock_stop1 = MagicMock()
                mock_stop1.station_code = "GCT"
                mock_stop1.stop_sequence = 1
                mock_stop1.arrival_time = "08:00:00"
                mock_stop1.departure_time = "08:01:00"

                mock_stop2 = MagicMock()
                mock_stop2.station_code = "WDD"
                mock_stop2.stop_sequence = 2
                mock_stop2.arrival_time = "08:10:00"
                mock_stop2.departure_time = "08:11:00"

                mock_stop3 = MagicMock()
                mock_stop3.station_code = "JAM"
                mock_stop3.stop_sequence = 3
                mock_stop3.arrival_time = "08:20:00"
                mock_stop3.departure_time = None

                mock_result = MagicMock()
                mock_result.all.return_value = [mock_stop1, mock_stop2, mock_stop3]
                mock_db.execute = AsyncMock(return_value=mock_result)

                result = await self.service.get_static_stop_times(
                    mock_db, "LIRR", "GO103_25_181", target_date
                )

        assert result is not None
        assert len(result) == 3

        assert result[0]["station_code"] == "GCT"
        assert result[0]["stop_sequence"] == 1
        assert result[0]["arrival_time"].hour == 8
        assert result[0]["arrival_time"].minute == 0
        assert result[0]["departure_time"].hour == 8
        assert result[0]["departure_time"].minute == 1

        assert result[1]["station_code"] == "WDD"
        assert result[2]["station_code"] == "JAM"
        # JAM has no departure_time, should fallback to arrival_time
        assert result[2]["departure_time"] == result[2]["arrival_time"]

    @pytest.mark.asyncio
    async def test_returns_none_when_no_active_services(self):
        """Should return None when no service IDs are active for the date."""
        mock_db = AsyncMock()

        with patch.object(self.service, "get_active_service_ids", return_value=set()):
            result = await self.service.get_static_stop_times(
                mock_db, "LIRR", "GO103_25_181", date(2026, 2, 6)
            )

        assert result is None

    @pytest.mark.asyncio
    async def test_warns_once_per_source_and_date(self):
        """The no-active-services warning should log once per (data_source,
        target_date), not on every call, since a broken feed is polled every
        collector cycle (issue #1370)."""
        mock_db = AsyncMock()
        target_date = date(2026, 2, 6)

        with (
            patch.object(self.service, "get_active_service_ids", return_value=set()),
            patch("trackrat.services.gtfs.logger") as mock_logger,
        ):
            await self.service.get_static_stop_times(
                mock_db, "LIRR", "GO103_25_181", target_date
            )
            await self.service.get_static_stop_times(
                mock_db, "LIRR", "GO103_25_181", target_date
            )

        assert mock_logger.error.call_count == 1
        assert mock_logger.error.call_args.args[0] == "gtfs_static_no_active_services"

    @pytest.mark.asyncio
    async def test_warns_once_for_yesterdays_overnight_date(self):
        """Overnight trips can carry journey_date == yesterday (e.g.
        lirr/collector.py's `journey_date >= today - 1` stale window). The
        real get_active_service_ids must not evict yesterday's warned-key on
        every call, or the dedupe added for issue #1370 is defeated for
        exactly this still-broken-overnight-feed case (Codex review on
        PR #1385)."""
        today = date(2026, 2, 7)
        yesterday = date(2026, 2, 6)
        mock_db = AsyncMock()

        async def mock_execute(query):
            result = MagicMock()
            result.all.return_value = []  # no calendar or calendar_dates rows
            return result

        mock_db.execute = mock_execute

        with (
            patch(
                "trackrat.utils.time.now_et",
                return_value=datetime.combine(today, time(1, 0), tzinfo=ET),
            ),
            patch("trackrat.services.gtfs.logger") as mock_logger,
        ):
            await self.service.get_static_stop_times(
                mock_db, "LIRR", "GO103_25_181", yesterday
            )
            await self.service.get_static_stop_times(
                mock_db, "LIRR", "GO103_25_181", yesterday
            )

        assert mock_logger.error.call_count == 1

    @pytest.mark.asyncio
    async def test_returns_none_when_trip_not_found(self):
        """Should return None when the GTFS trip_id doesn't match any trip."""
        mock_db = AsyncMock()

        with patch.object(
            self.service, "get_active_service_ids", return_value={"WD_26"}
        ):
            with patch.object(self.service, "_find_trip_in_source", return_value=None):
                result = await self.service.get_static_stop_times(
                    mock_db, "LIRR", "NONEXISTENT_TRIP", date(2026, 2, 6)
                )

        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_when_no_stop_times(self):
        """Should return None when trip exists but has no stop_times."""
        mock_db = AsyncMock()

        with patch.object(
            self.service, "get_active_service_ids", return_value={"WD_26"}
        ):
            mock_trip_row = MagicMock()
            mock_trip_row.id = 42
            with patch.object(
                self.service, "_find_trip_in_source", return_value=mock_trip_row
            ):
                mock_result = MagicMock()
                mock_result.all.return_value = []
                mock_db.execute = AsyncMock(return_value=mock_result)

                result = await self.service.get_static_stop_times(
                    mock_db, "LIRR", "GO103_25_181", date(2026, 2, 6)
                )

        assert result is None

    @pytest.mark.asyncio
    async def test_skips_stops_with_unparseable_arrival_time(self):
        """Should skip stops where arrival_time cannot be parsed."""
        mock_db = AsyncMock()

        with patch.object(
            self.service, "get_active_service_ids", return_value={"WD_26"}
        ):
            mock_trip_row = MagicMock()
            mock_trip_row.id = 42
            with patch.object(
                self.service, "_find_trip_in_source", return_value=mock_trip_row
            ):
                mock_good_stop = MagicMock()
                mock_good_stop.station_code = "GCT"
                mock_good_stop.stop_sequence = 1
                mock_good_stop.arrival_time = "08:00:00"
                mock_good_stop.departure_time = "08:01:00"

                mock_bad_stop = MagicMock()
                mock_bad_stop.station_code = "WDD"
                mock_bad_stop.stop_sequence = 2
                mock_bad_stop.arrival_time = ""  # Unparseable
                mock_bad_stop.departure_time = "08:10:00"

                mock_result = MagicMock()
                mock_result.all.return_value = [mock_good_stop, mock_bad_stop]
                mock_db.execute = AsyncMock(return_value=mock_result)

                result = await self.service.get_static_stop_times(
                    mock_db, "LIRR", "GO103_25_181", date(2026, 2, 6)
                )

        assert result is not None
        assert len(result) == 1
        assert result[0]["station_code"] == "GCT"


class TestLirrTrainIdFromGtfs:
    """Tests for _lirr_train_id_from_gtfs helper.

    LIRR real-time collector generates train IDs as "L{number}" (e.g., "L181").
    GTFS stores the bare number in trip_short_name (e.g., "181") or uses
    trip_id format like "GO103_25_181". This helper must normalize both to "L181".
    """

    def test_bare_number_gets_l_prefix(self):
        """trip_short_name is a bare number like '181'."""
        assert _lirr_train_id_from_gtfs("181") == "L181"

    def test_already_prefixed_unchanged(self):
        """Real-time format 'L181' should pass through unchanged."""
        assert _lirr_train_id_from_gtfs("L181") == "L181"

    def test_gtfs_trip_id_extracts_third_segment(self):
        """GTFS trip_id 'GO103_25_181' -> extract '181' -> 'L181'."""
        assert _lirr_train_id_from_gtfs("GO103_25_181") == "L181"

    def test_gtfs_trip_id_different_prefix(self):
        """Different GTFS trip_id prefixes should still extract train number."""
        assert _lirr_train_id_from_gtfs("GI501_25_6503") == "L6503"

    def test_multi_digit_train_number(self):
        """4+ digit train numbers are common on LIRR."""
        assert _lirr_train_id_from_gtfs("8042") == "L8042"

    def test_short_trip_id_fallback(self):
        """Trip IDs with fewer than 3 segments fall back to L-prefix."""
        assert _lirr_train_id_from_gtfs("GO103_181") == "LGO103_181"

    def test_date_suffix_extracts_first_segment(self):
        """Date-suffix trip_id '7597_2026-02-22' -> extract '7597' -> 'L7597'."""
        assert _lirr_train_id_from_gtfs("7597_2026-02-22") == "L7597"

    def test_date_suffix_different_train_number(self):
        """Another date-suffix trip_id to verify consistency with collector."""
        assert _lirr_train_id_from_gtfs("123_2026-01-15") == "L123"

    def test_single_segment_non_numeric(self):
        """Non-numeric single values get L-prefix as fallback."""
        assert _lirr_train_id_from_gtfs("UNKNOWN") == "LUNKNOWN"


class TestExtractLirrTrainNumber:
    """Tests for _extract_lirr_train_number helper.

    LIRR GTFS-RT uses date-suffix trip_ids (e.g., '6817_2026-02-24') for
    trains that don't match the current GTFS static trip_ids.  The helper
    extracts the bare train number so we can fall back to a train_id lookup
    in the static schedule.
    """

    def test_date_suffix_format_returns_train_number(self):
        """Standard date-suffix format: '6817_2026-02-24' -> '6817'."""
        assert _extract_lirr_train_number("6817_2026-02-24") == "6817"

    def test_four_digit_train_number(self):
        """Four-digit train number with date suffix."""
        assert _extract_lirr_train_number("6853_2026-02-24") == "6853"

    def test_five_digit_train_number(self):
        """Five-digit train number with date suffix."""
        assert _extract_lirr_train_number("12345_2025-12-31") == "12345"

    def test_go_prefix_format_returns_none(self):
        """GO-prefix trip_ids are NOT date-suffix format."""
        assert _extract_lirr_train_number("GO103_25_6127") is None

    def test_go_event_format_returns_none(self):
        """GO-event trip_ids (with METS suffix) are NOT date-suffix format."""
        assert _extract_lirr_train_number("GO103_25_367_2891_METS") is None

    def test_plain_number_returns_none(self):
        """Plain numeric trip_id (MNR style) returns None."""
        assert _extract_lirr_train_number("3009440") is None

    def test_non_numeric_first_segment_returns_none(self):
        """Non-numeric first segment before date separator returns None."""
        assert _extract_lirr_train_number("ABC_2026-01-01") is None

    def test_no_hyphen_in_second_segment_returns_none(self):
        """Two segments but second doesn't contain a hyphen returns None."""
        assert _extract_lirr_train_number("6817_20260224") is None

    def test_empty_string_returns_none(self):
        """Empty string returns None."""
        assert _extract_lirr_train_number("") is None

    def test_single_segment_returns_none(self):
        """Single segment with no underscore returns None."""
        assert _extract_lirr_train_number("6817") is None


class TestGetStaticStopTimesLirrFallback:
    """Tests for get_static_stop_times fallback to train_id for LIRR date-suffix trips.

    When the GTFS-RT trip_id (e.g., '6817_2026-02-24') doesn't match any
    static trip_id, the service should extract the train number ('6817')
    and retry with a train_id lookup.
    """

    def setup_method(self):
        self.service = GTFSService()

    @pytest.mark.asyncio
    async def test_fallback_to_train_id_on_date_suffix_trip(self):
        """Date-suffix trip_id triggers train_id fallback when trip_id lookup fails."""
        mock_db = AsyncMock()
        target_date = date(2026, 2, 24)

        mock_trip_row = MagicMock()
        mock_trip_row.id = 42

        find_calls = []

        async def mock_find(db, search_id, source, sids, match_field):
            find_calls.append((search_id, match_field))
            if match_field == "trip_id":
                return None  # trip_id "6817_2026-02-24" not found
            elif match_field == "train_id" and search_id == "6817":
                return mock_trip_row  # train_id "6817" found
            return None

        # Mock stop_times query result
        mock_stops_result = MagicMock()
        mock_stops_result.all.return_value = [
            MagicMock(
                station_code="NY",
                stop_sequence=1,
                arrival_time="11:54:00",
                departure_time="11:54:00",
            ),
            MagicMock(
                station_code="JAM",
                stop_sequence=2,
                arrival_time="12:15:00",
                departure_time="12:15:00",
            ),
            MagicMock(
                station_code="LBH",
                stop_sequence=3,
                arrival_time="12:45:00",
                departure_time="12:45:00",
            ),
        ]
        mock_db.execute = AsyncMock(return_value=mock_stops_result)

        with (
            patch.object(
                self.service,
                "get_active_service_ids",
                return_value={"SVC_WEEKDAY"},
            ),
            patch.object(
                self.service,
                "_find_trip_in_source",
                side_effect=mock_find,
            ),
        ):
            stops = await self.service.get_static_stop_times(
                mock_db, "LIRR", "6817_2026-02-24", target_date
            )

        # Should have found stops via train_id fallback
        assert stops is not None, "Expected stops from train_id fallback"
        assert len(stops) == 3
        assert stops[0]["station_code"] == "NY"
        assert stops[2]["station_code"] == "LBH"
        # Verify trip_id lookup failed, then train_id lookup succeeded
        assert len(find_calls) == 2
        assert find_calls[0] == ("6817_2026-02-24", "trip_id")
        assert find_calls[1] == ("6817", "train_id")

    @pytest.mark.asyncio
    async def test_go_prefix_uses_direct_trip_id_lookup(self):
        """GO-prefix trip_ids succeed on first lookup without fallback."""
        mock_db = AsyncMock()
        target_date = date(2026, 2, 24)

        mock_trip_row = MagicMock()
        mock_trip_row.id = 42

        find_calls = []

        async def mock_find(db, search_id, source, sids, match_field):
            find_calls.append((search_id, match_field))
            if match_field == "trip_id" and search_id == "GO103_25_6127":
                return mock_trip_row
            return None

        mock_stops_result = MagicMock()
        mock_stops_result.all.return_value = [
            MagicMock(
                station_code="NY",
                stop_sequence=1,
                arrival_time="11:00:00",
                departure_time="11:00:00",
            ),
            MagicMock(
                station_code="BTA",
                stop_sequence=2,
                arrival_time="12:00:00",
                departure_time="12:00:00",
            ),
        ]
        mock_db.execute = AsyncMock(return_value=mock_stops_result)

        with (
            patch.object(
                self.service,
                "get_active_service_ids",
                return_value={"SVC_WEEKDAY"},
            ),
            patch.object(
                self.service,
                "_find_trip_in_source",
                side_effect=mock_find,
            ),
        ):
            stops = await self.service.get_static_stop_times(
                mock_db, "LIRR", "GO103_25_6127", target_date
            )

        assert stops is not None
        # Only 1 find call: trip_id succeeded, no train_id fallback
        assert len(find_calls) == 1
        assert find_calls[0] == ("GO103_25_6127", "trip_id")

    @pytest.mark.asyncio
    async def test_date_suffix_both_lookups_fail_returns_none(self):
        """When both trip_id and train_id lookups fail, returns None."""
        mock_db = AsyncMock()
        target_date = date(2026, 2, 24)

        find_calls = []

        async def mock_find(db, search_id, source, sids, match_field):
            find_calls.append((search_id, match_field))
            return None  # All lookups fail

        with (
            patch.object(
                self.service,
                "get_active_service_ids",
                return_value={"SVC_WEEKDAY"},
            ),
            patch.object(
                self.service,
                "_find_trip_in_source",
                side_effect=mock_find,
            ),
        ):
            stops = await self.service.get_static_stop_times(
                mock_db, "LIRR", "9999_2026-02-24", target_date
            )

        assert stops is None
        # 2 find calls: trip_id (fail) + train_id (fail)
        assert len(find_calls) == 2
        assert find_calls[0] == ("9999_2026-02-24", "trip_id")
        assert find_calls[1] == ("9999", "train_id")


class TestGetScheduledDeparturesFilters:
    """Tests for SQL-bound filtering in get_scheduled_departures().

    High-frequency providers like SUBWAY would otherwise return only the
    overnight sliver of the day because the per-source SQL caps at 250 rows
    sorted by departure clock time. The fix pushes the cutoff into SQL via
    `_query_departures_for_source(..., time_from=...)`.
    """

    def setup_method(self):
        self.service = GTFSService()

    @pytest.mark.asyncio
    async def test_time_from_passed_to_query(self):
        """Scheduled-departure filters must reach the per-source SQL query."""
        target_date = date(2026, 4, 23)
        cutoff = ET.localize(datetime.combine(target_date, time(8, 0)))
        mock_db = AsyncMock()
        query_mock = AsyncMock(return_value=[])

        with (
            patch.object(
                self.service, "get_active_service_ids", return_value={"WD_SUBWAY"}
            ),
            patch.object(self.service, "_query_departures_for_source", query_mock),
        ):
            await self.service.get_scheduled_departures(
                db=mock_db,
                from_station="S127",
                to_station=None,
                target_date=target_date,
                limit=5,
                data_sources=["SUBWAY"],
                time_from=cutoff,
                label_matched_stop=True,
            )

        assert query_mock.await_count == 1
        assert query_mock.await_args.kwargs["time_from"] == cutoff
        assert query_mock.await_args.kwargs["label_matched_stop"] is True

    @pytest.mark.asyncio
    async def test_line_codes_passed_to_query(self):
        """Canonical line codes must reach the query that owns the SQL limit."""
        target_date = date(2026, 4, 23)
        mock_db = AsyncMock()
        query_mock = AsyncMock(return_value=[])

        with (
            patch.object(
                self.service, "get_active_service_ids", return_value={"WD_SUBWAY"}
            ),
            patch.object(self.service, "_query_departures_for_source", query_mock),
        ):
            await self.service.get_scheduled_departures(
                db=mock_db,
                from_station="S127",
                to_station=None,
                target_date=target_date,
                limit=5,
                data_sources=["SUBWAY"],
                line_codes=["4", "5"],
            )

        assert query_mock.await_count == 1
        assert query_mock.await_args.kwargs["line_codes"] == ["4", "5"]

    def test_gtfs_time_cutoff_returns_none_before_target_midnight(self):
        """Cutoff at or before target_date midnight means no SQL filter is needed."""
        target_date = date(2026, 4, 23)
        # Cutoff one second before midnight ET — entire target_date is >= cutoff.
        cutoff = ET.localize(datetime.combine(target_date, time(0, 0))) - timedelta(
            seconds=1
        )
        assert GTFSService._gtfs_time_cutoff(cutoff, target_date, "SUBWAY") is None

    def test_gtfs_time_cutoff_formats_local_time_of_day(self):
        """Cutoff during target_date returns zero-padded HH:MM:SS in agency tz."""
        target_date = date(2026, 4, 23)
        cutoff = ET.localize(datetime.combine(target_date, time(8, 5, 30)))
        assert (
            GTFSService._gtfs_time_cutoff(cutoff, target_date, "SUBWAY") == "08:05:30"
        )

    def test_gtfs_time_cutoff_overnight_uses_24_plus_hours(self):
        """Cutoff after midnight on the next day yields a >24:00:00 GTFS time.

        GTFS represents 1:30 AM the day after a service date as 25:30:00, and
        the cutoff string must use the same convention so lexicographic
        comparison against stored departure_time values works.
        """
        target_date = date(2026, 4, 23)
        # 1:30 AM ET on the day after target_date.
        cutoff = ET.localize(
            datetime.combine(target_date + timedelta(days=1), time(1, 30))
        )
        assert (
            GTFSService._gtfs_time_cutoff(cutoff, target_date, "SUBWAY") == "25:30:00"
        )

    def test_gtfs_time_cutoff_uses_provider_timezone(self):
        """A BART cutoff at 08:00 PT must produce 08:00:00, not the ET equivalent."""
        from trackrat.utils.time import PT

        target_date = date(2026, 4, 23)
        cutoff = PT.localize(datetime.combine(target_date, time(8, 0)))
        assert GTFSService._gtfs_time_cutoff(cutoff, target_date, "BART") == "08:00:00"

    def test_gtfs_time_cutoff_spring_forward_uses_wall_clock(self):
        """On spring-forward day, 08:00 EDT must produce 08:00:00, not 07:00:00.

        Spring forward 2026: March 8. Midnight is EST (-05:00), but 08:00 is
        EDT (-04:00). Physical elapsed time is 7 hours, but the GTFS wall-clock
        time is 08:00:00.
        """
        target_date = date(2026, 3, 8)
        cutoff = ET.localize(datetime.combine(target_date, time(8, 0)))
        assert (
            GTFSService._gtfs_time_cutoff(cutoff, target_date, "SUBWAY") == "08:00:00"
        )

    def test_gtfs_time_cutoff_fall_back_uses_wall_clock(self):
        """On fall-back day, 08:00 EST must produce 08:00:00, not 09:00:00.

        Fall back 2026: November 1. Midnight is EDT (-04:00), but 08:00 is
        EST (-05:00). Physical elapsed time is 9 hours, but the GTFS wall-clock
        time is 08:00:00.
        """
        target_date = date(2026, 11, 1)
        cutoff = ET.localize(datetime.combine(target_date, time(8, 0)))
        assert (
            GTFSService._gtfs_time_cutoff(cutoff, target_date, "SUBWAY") == "08:00:00"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "from_station,to_station,expected_sources",
        [
            ("NY", None, ["NJT", "AMTRAK", "LIRR"]),
            ("NY", "TR", ["NJT", "AMTRAK"]),
            ("GCT", None, ["LIRR", "MNR"]),
            ("JAM", None, ["LIRR"]),
            ("S101", None, ["SUBWAY"]),
            # Station equivalence expansion: NP <-> PNK connects NJT/AMTRAK/PATH
            ("NP", "PWC", ["PATH"]),
            ("PHO", None, ["NJT", "PATH"]),
            ("NRO", "GCT", ["MNR"]),
        ],
    )
    async def test_unscoped_query_prunes_non_serving_sources(
        self, from_station, to_station, expected_sources
    ):
        """Issue #2084: get_scheduled_departures must only query sources that
        serve from_station (and to_station when provided)."""
        target_date = date(2026, 4, 23)
        mock_db = AsyncMock()
        queried_sources: list[str] = []

        async def record_source(_db, source, _date):
            queried_sources.append(source)
            return {"SVC"}

        query_mock = AsyncMock(return_value=[])
        with (
            patch.object(
                self.service, "get_active_service_ids", side_effect=record_source
            ),
            patch.object(self.service, "_query_departures_for_source", query_mock),
        ):
            await self.service.get_scheduled_departures(
                db=mock_db,
                from_station=from_station,
                to_station=to_station,
                target_date=target_date,
                limit=50,
                data_sources=None,
            )

        assert queried_sources == expected_sources
        assert [
            call.kwargs["data_source"] for call in query_mock.await_args_list
        ] == expected_sources


class TestGtfsCsvRows:
    """Tests for _gtfs_csv_rows().

    Regression coverage for issue #1356: Metra's static GTFS feed uses ", "
    (comma + space) as its field separator instead of ",". csv.DictReader
    splits only on the literal comma, so every header/value after the first
    column keeps a leading space (e.g. fieldname " trip_id" instead of
    "trip_id"), which makes every row.get("trip_id") lookup silently miss —
    _parse_trips/_parse_stop_times/_parse_calendar all use that lookup
    pattern, so this went undetected as 0 trips/stop_times parsed with no
    error or warning.
    """

    def _rows(self, csv_text: str) -> list[dict[str, str]]:
        return list(_gtfs_csv_rows(io.BytesIO(csv_text.encode("utf-8"))))

    def test_standard_comma_csv_unaffected(self):
        """A well-formed feed (no stray whitespace) parses exactly as before."""
        csv_text = (
            "route_id,service_id,trip_id,trip_headsign,direction_id\n"
            "BNSF,A1,BNSF_BN1200_V4_A,Chicago Union Station,1\n"
        )
        rows = self._rows(csv_text)
        assert rows == [
            {
                "route_id": "BNSF",
                "service_id": "A1",
                "trip_id": "BNSF_BN1200_V4_A",
                "trip_headsign": "Chicago Union Station",
                "direction_id": "1",
            }
        ]

    def test_comma_space_delimiter_strips_keys_and_values(self):
        """Reproduces Metra's real feed format byte-for-byte.

        Before the fix, row.get("trip_id") returned "" for every row here
        (the real dict key was " trip_id"), which is exactly why Metra's
        static import silently produced trip_count=0 in production.
        """
        csv_text = (
            "route_id, service_id, trip_id, trip_headsign, direction_id\n"
            "BNSF, A1, BNSF_BN1200_V4_A, Chicago Union Station,  1\n"
        )
        rows = self._rows(csv_text)
        assert len(rows) == 1
        row = rows[0]

        # Keys must be stripped, or these lookups (as used throughout
        # gtfs.py's _parse_* methods) silently return the default.
        assert row.get("trip_id") == "BNSF_BN1200_V4_A"
        assert row.get("service_id") == "A1"
        assert row.get("direction_id") == "1"

        # No leaky " trip_id"-style keys should remain.
        assert set(row.keys()) == {
            "route_id",
            "service_id",
            "trip_id",
            "trip_headsign",
            "direction_id",
        }

    def test_preserves_internal_spaces_in_values(self):
        """Only leading/trailing whitespace is stripped, not internal spaces."""
        csv_text = "route_id, trip_headsign\nBNSF, Chicago Union Station\n"
        rows = self._rows(csv_text)
        assert rows[0]["trip_headsign"] == "Chicago Union Station"

    def test_empty_file_yields_no_rows(self):
        """A header-only file yields an empty iterator, not an error."""
        csv_text = "route_id, service_id, trip_id\n"
        assert self._rows(csv_text) == []


class TestBoundedErrorText:
    """GTFS's use of bounded_text, the truncation guard on refresh-failure text.

    A SQLAlchemy statement error embeds the full SQL in str(exc) (~650 KB for
    the issue #1588 failure), and an oversized log entry is dropped by the
    logging pipeline instead of ingested — so everything logged or persisted
    on a refresh failure must pass through this bound.

    The helper moved to utils.sanitize in issue #1725 so the NJT and Amtrak
    collectors could bound upstream error bodies with it rather than growing a
    second copy. Its generic behaviour is covered at
    tests/unit/utils/test_sanitize_bounded_text.py; what remains here is the
    GTFS-specific pairing with GTFS_ERROR_MESSAGE_MAX_CHARS.
    """

    def test_giant_statement_error_text_is_bounded(self):
        """The real failure shape: a ~650 KB message stays ingestible."""
        giant = "DELETE FROM gtfs_stop_times WHERE trip_id IN " + "$1, " * 170_000
        result = bounded_text(giant, GTFS_ERROR_MESSAGE_MAX_CHARS)
        assert len(result) < GTFS_ERROR_MESSAGE_MAX_CHARS + 100
        assert "truncated" in result


class TestBundleServiceStatus:
    """`_bundle_service_status`: the pre-adoption in-force verdict (#1769).

    Pure zip-in, verdict-out — no DB — so the boundary semantics that decide
    whether a live timetable gets destroyed run under `pytest tests/unit/`.
    The refresh-path behavior these verdicts drive is covered end to end in
    tests/integration/test_gtfs_feed_observability.py.
    """

    TODAY = date(2026, 8, 10)

    def setup_method(self):
        self.service = GTFSService()

    def _status(self, zip_data, data_source="SEPTA_RR"):
        return self.service._bundle_service_status(zip_data, data_source, self.TODAY)

    def test_a_window_covering_today_is_in_force(self):
        status = self._status(
            build_gtfs_zip(start_date="20260801", end_date="20260830")
        )
        assert status.in_force is True

    def test_window_boundaries_are_inclusive(self):
        # GTFS defines both dates inclusive: a bundle starting or ending today
        # is serving today, and declining it would drop a live timetable.
        starts_today = self._status(
            build_gtfs_zip(start_date="20260810", end_date="20260830")
        )
        ends_today = self._status(
            build_gtfs_zip(start_date="20260701", end_date="20260810")
        )
        assert starts_today.in_force is True
        assert ends_today.in_force is True

    def test_an_all_future_window_is_not_in_force_and_names_its_start(self):
        status = self._status(
            build_gtfs_zip(start_date="20260812", end_date="20260830")
        )
        assert status.in_force is False
        assert status.service_begins_on == date(2026, 8, 12)

    def test_an_expired_row_does_not_vouch_for_a_future_timetable(self):
        # The min(start_date) bypass: one ancient historical row must not make
        # an otherwise all-future bundle read as in force.
        status = self._status(
            build_gtfs_zip(
                start_date="20260812",
                end_date="20260830",
                extra_calendar_rows=["HIST,1,1,1,1,1,0,0,20250101,20250301"],
            )
        )
        assert status.in_force is False
        assert status.service_begins_on == date(2026, 8, 12)

    def test_an_all_expired_bundle_names_no_future_start(self):
        # in_force False with service_begins_on None: refresh_feed adopts this
        # shape (a lapse problem, not an early publication) — declining it
        # would pin PATH's permanently-expired exempt feed forever.
        status = self._status(
            build_gtfs_zip(start_date="20250101", end_date="20250601")
        )
        assert status.in_force is False
        assert status.service_begins_on is None

    def test_a_calendar_dates_addition_today_or_earlier_is_in_force(self):
        bridged = self._status(
            build_gtfs_zip(
                start_date="20260812",
                end_date="20260830",
                calendar_dates_rows=["WKDY,20260810,1"],
            )
        )
        already_ran = self._status(
            build_gtfs_zip(
                start_date="20260812",
                end_date="20260830",
                calendar_dates_rows=["WKDY,20260808,1"],
            )
        )
        assert bridged.in_force is True
        assert already_ran.in_force is True

    def test_a_removal_exception_does_not_count_as_service(self):
        status = self._status(
            build_gtfs_zip(
                start_date="20260812",
                end_date="20260830",
                calendar_dates_rows=["WKDY,20260810,2"],
            )
        )
        assert status.in_force is False

    def test_a_future_addition_is_named_as_the_start(self):
        status = self._status(
            build_gtfs_zip(
                include_calendar=False,
                calendar_dates_rows=["WKDY,20260815,1"],
            )
        )
        assert status.in_force is False
        assert status.service_begins_on == date(2026, 8, 15)

    def test_no_calendar_files_is_unknown(self):
        # NJT publishes neither file; unknown must fail open (None, not False)
        # or the guard would pin such a source to its first bundle forever.
        status = self._status(build_gtfs_zip(include_calendar=False), "NJT")
        assert status.in_force is None
        assert status.service_begins_on is None

    def test_an_unreadable_archive_is_unknown(self):
        status = self._status(b"not a zip file")
        assert status.in_force is None

    def test_route_type_filter_scopes_the_verdict_to_retained_services(self):
        # SEPTA_METRO ingests route types 0/1; a bus service (type 3) running
        # today must not vouch for all-future rail services — and the same zip
        # read for an unfiltered source counts every service.
        zip_data = build_gtfs_zip(
            route_type="1",
            start_date="20260812",
            end_date="20260830",
            extra_route_rows=["RBUS,44,A Bus Route,3,00ff00"],
            extra_calendar_rows=["BUSNOW,1,1,1,1,1,1,1,20260701,20260830"],
            extra_trip_rows=["TB1,BUSNOW,RBUS,Bus Terminal,0"],
        )
        assert self._status(zip_data, "SEPTA_METRO").in_force is False
        assert self._status(zip_data, "SEPTA_RR").in_force is True


class TestServiceWindowVerdict:
    """`_service_window_verdict`: the one definition of "has service begun?".

    Two callers have to answer this identically from different inputs —
    `_bundle_service_status` from a downloaded zip, `_parse_and_store_gtfs`
    from the rows it just stored. A disagreement is either a source declined
    without `/health` reporting it, or one adopted dark without `/health`
    noticing (issue #1799), so the predicate is pinned directly here rather
    than only through its two callers.
    """

    TODAY = date(2026, 8, 10)

    def _verdict(self, windows=(), additions=()):
        return _service_window_verdict(list(windows), list(additions), self.TODAY)

    def test_a_window_covering_today_has_begun(self):
        begun, begins_on = self._verdict([(date(2026, 8, 1), date(2026, 8, 30))])
        assert begun is True
        assert begins_on is None

    def test_window_boundaries_are_inclusive_both_ends(self):
        # GTFS defines start_date and end_date inclusive. A bundle whose only
        # window opens today has begun; treating it as pending would report a
        # live timetable as not-yet-active on its first morning.
        starts_today, _ = self._verdict([(self.TODAY, date(2026, 8, 30))])
        ends_today, _ = self._verdict([(date(2026, 8, 1), self.TODAY)])
        assert starts_today is True
        assert ends_today is True

    def test_an_expired_row_does_not_vouch_for_an_all_future_timetable(self):
        # The bug this helper exists to prevent, in its purest form: a bare
        # min() over the start dates would answer 2025-01-01 and read as long
        # since started, when in fact nothing runs until 2026-08-12.
        begun, begins_on = self._verdict(
            [
                (date(2025, 1, 1), date(2025, 3, 1)),  # retained historical row
                (date(2026, 8, 12), date(2026, 12, 31)),  # the real timetable
            ]
        )
        assert begun is False
        assert begins_on == date(2026, 8, 12)

    def test_begun_and_future_are_independent_not_exclusive(self):
        # A bundle can be serving today *and* name a later start (next
        # season's service id shipped early alongside the running one). Both
        # halves of the tuple must be populated: `begun` decides whether the
        # start date reads as past, `begins_on` is only consulted when it
        # doesn't. Reporting the future start here would make a live source
        # look pending and fail every deploy.
        begun, begins_on = self._verdict(
            [
                (date(2026, 8, 1), date(2026, 8, 30)),
                (date(2026, 9, 1), date(2026, 12, 31)),
            ]
        )
        assert begun is True
        assert begins_on == date(2026, 9, 1)

    def test_an_all_expired_bundle_is_neither_begun_nor_future(self):
        # (False, None) is the lapse shape. `is_lapsed` owns it off
        # end_candidates; the start derivation must not turn it into a
        # pending bundle, and refresh_feed must not decline it.
        begun, begins_on = self._verdict([(date(2025, 1, 1), date(2025, 6, 1))])
        assert begun is False
        assert begins_on is None

    def test_a_row_that_started_but_has_ended_does_not_count_as_begun(self):
        # start <= today but end < today. The row is squarely in the past, so
        # it neither proves service today nor names a future start.
        begun, begins_on = self._verdict([(date(2026, 1, 1), date(2026, 8, 9))])
        assert begun is False
        assert begins_on is None

    def test_an_addition_today_or_earlier_has_begun(self):
        # calendar_dates additions activate a service with no start-date
        # constraint, so one dated today or earlier means the bundle is
        # already serving — even with every calendar.txt window still future.
        assert self._verdict(additions=[self.TODAY])[0] is True
        assert self._verdict(additions=[date(2026, 7, 1)])[0] is True

    def test_an_addition_bridges_a_future_calendar_window(self):
        # The calendar_dates-bridged bundle (#1769): the window opens on the
        # 12th but additions already serve today, so it has begun.
        begun, begins_on = self._verdict(
            [(date(2026, 8, 12), date(2026, 12, 31))],
            [date(2026, 8, 9)],
        )
        assert begun is True
        assert begins_on == date(2026, 8, 12)

    def test_the_earliest_future_date_wins_across_both_sources(self):
        # begins_on is a single minimum over window starts *and* additions,
        # not two separately-tracked values.
        _, begins_on = self._verdict(
            [(date(2026, 9, 1), date(2026, 12, 31))],
            [date(2026, 8, 15), date(2026, 10, 1)],
        )
        assert begins_on == date(2026, 8, 15)

    def test_nothing_at_all_is_not_begun_and_names_no_start(self):
        # Callers distinguish "no dated rows" from this verdict before asking
        # (it reads as unknown, not as False), but the helper must not invent
        # a start date from an empty input.
        assert self._verdict() == (False, None)
