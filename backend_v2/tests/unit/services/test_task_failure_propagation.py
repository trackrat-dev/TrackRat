"""
Unit tests for scheduler task failure propagation (issue #1507).

retention_cleanup was fixed (c2a1406) to re-raise failures so
run_with_freshness_check records a failed run; five other freshness-wrapped
tasks kept the catch-log-continue anti-pattern. A swallowed failure made the
wrapper stamp last_successful_run: the task was skipped as "still fresh"
until its next window, and staleness-based monitoring stayed green. For the
two nightly schedule tasks that meant a full day of empty future departure
boards while scheduler_task_runs read healthy.

These tests replace run_with_freshness_check with a passthrough that invokes
the task function directly and assert the forced inner failure PROPAGATES
out — which is exactly what the wrapper needs to see to record a failure.
"""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import pytest

from trackrat.services.scheduler import SchedulerService
from trackrat.settings import Settings


@pytest.fixture
def scheduler_service():
    settings = Settings(
        njt_api_token="test_token",
        environment="testing",
    )
    with patch("trackrat.services.scheduler.NJTransitClient"):
        return SchedulerService(settings=settings, apns_service=AsyncMock())


@asynccontextmanager
async def _fake_session():
    from unittest.mock import MagicMock

    session = AsyncMock()
    session.begin_nested = MagicMock(
        return_value=AsyncMock(
            __aenter__=AsyncMock(), __aexit__=AsyncMock(return_value=False)
        )
    )
    yield session


async def _passthrough_freshness(**kwargs):
    """Stand-in for run_with_freshness_check: run the task, propagate errors.

    The real wrapper catches the exception, rolls back, and skips the
    last_successful_run update — so 'the exception reaches the wrapper' is
    the exact contract these tests pin.
    """
    await kwargs["task_func"]()
    return True


def _patched(scheduler_module_attr="run_with_freshness_check"):
    return patch(
        f"trackrat.services.scheduler.{scheduler_module_attr}",
        side_effect=_passthrough_freshness,
    )


class TestTaskFailurePropagation:
    @pytest.mark.asyncio
    async def test_njt_schedule_collection_failure_propagates(self, scheduler_service):
        """A failed nightly NJT schedule run must surface as a failed run —
        not stamp last_successful_run and leave empty boards all day."""
        scheduler_service.njt_client = None  # forces RuntimeError in the task

        with (
            _patched(),
            patch("trackrat.services.scheduler.get_session", _fake_session),
            pytest.raises(RuntimeError),
        ):
            await scheduler_service.collect_njt_schedules()

    @pytest.mark.asyncio
    async def test_amtrak_schedule_generation_failure_propagates(
        self, scheduler_service
    ):
        with (
            _patched(),
            patch("trackrat.services.scheduler.get_session", _fake_session),
            patch(
                "trackrat.services.scheduler.AmtrakPatternScheduler",
                side_effect=RuntimeError("pattern scheduler down"),
            ),
            pytest.raises(RuntimeError),
        ):
            await scheduler_service.generate_amtrak_schedules()

    @pytest.mark.asyncio
    async def test_gtfs_refresh_failure_propagates(self, scheduler_service):
        with (
            _patched(),
            patch("trackrat.services.scheduler.get_session", _fake_session),
            patch(
                "trackrat.services.gtfs.GTFSService",
                side_effect=RuntimeError("gtfs download hung"),
            ),
            pytest.raises(RuntimeError),
        ):
            await scheduler_service.refresh_gtfs_feeds()

    @pytest.mark.asyncio
    async def test_validation_failure_propagates(self, scheduler_service):
        with (
            _patched(),
            patch("trackrat.services.scheduler.get_session", _fake_session),
            patch(
                "trackrat.services.validation.TrainValidationService",
                side_effect=RuntimeError("validation exploded"),
            ),
            pytest.raises(RuntimeError),
        ):
            await scheduler_service.run_train_validation()

    @pytest.mark.asyncio
    async def test_live_activity_cleanup_failure_propagates(self, scheduler_service):
        with (
            _patched(),
            patch("trackrat.services.scheduler.get_session", _fake_session),
            patch.object(
                scheduler_service,
                "_get_sync_engine",
                side_effect=RuntimeError("sync engine unavailable"),
            ),
            pytest.raises(RuntimeError),
        ):
            await scheduler_service.cleanup_expired_live_activity_tokens()

    @pytest.mark.asyncio
    async def test_njt_journey_maintenance_failure_propagates(self, scheduler_service):
        """A failed NJT maintenance sweep (issue #1497) must surface as a
        failed run — not stamp last_successful_run while the reconcile /
        expiry sweeps silently stop running."""
        scheduler_service.njt_client = AsyncMock()  # get past the no-client guard
        with (
            _patched(),
            patch("trackrat.services.scheduler.get_session", _fake_session),
            patch(
                "trackrat.collectors.njt.journey.JourneyCollector",
                side_effect=RuntimeError("maintenance sweep exploded"),
            ),
            pytest.raises(RuntimeError),
        ):
            await scheduler_service.run_njt_journey_maintenance()

    @pytest.mark.asyncio
    async def test_lirr_collection_failure_propagates(self, scheduler_service):
        """LIRR feed failure must reach run_with_freshness_check (#2099)."""
        import httpx

        from trackrat.collectors.base import FeedFetchError

        with (
            _patched(),
            patch("trackrat.services.scheduler.get_session", _fake_session),
            patch("trackrat.collectors.lirr.collector.get_session", _fake_session),
            patch(
                "trackrat.collectors.lirr.client.LIRRClient.get_all_arrivals",
                side_effect=FeedFetchError("LIRR HTTP 503"),
            ),
            pytest.raises(FeedFetchError),
        ):
            await scheduler_service.run_lirr_collection()

        # Verify raw HTTP errors inside the real client also propagate as FeedFetchError
        with (
            _patched(),
            patch("trackrat.services.scheduler.get_session", _fake_session),
            patch("trackrat.collectors.lirr.collector.get_session", _fake_session),
            patch(
                "httpx.AsyncClient.get",
                side_effect=httpx.ConnectError("MTA unreachable"),
            ),
            pytest.raises(FeedFetchError),
        ):
            await scheduler_service.run_lirr_collection()

    @pytest.mark.asyncio
    async def test_mnr_collection_failure_propagates(self, scheduler_service):
        """MNR feed failure must reach run_with_freshness_check (#2099)."""
        import httpx

        from trackrat.collectors.base import FeedFetchError

        with (
            _patched(),
            patch("trackrat.services.scheduler.get_session", _fake_session),
            patch("trackrat.collectors.mnr.collector.get_session", _fake_session),
            patch(
                "httpx.AsyncClient.get",
                side_effect=httpx.ConnectError("MTA unreachable"),
            ),
            pytest.raises(FeedFetchError),
        ):
            await scheduler_service.run_mnr_collection()

    @pytest.mark.asyncio
    async def test_subway_total_feed_outage_propagates(self, scheduler_service):
        """Subway 0/8 feed outage must reach run_with_freshness_check (#2099)."""
        import httpx

        from trackrat.collectors.base import FeedFetchError

        with (
            _patched(),
            patch("trackrat.services.scheduler.get_session", _fake_session),
            patch("trackrat.collectors.subway.collector.get_session", _fake_session),
            patch("trackrat.collectors.subway.collector.GTFSService"),
            patch(
                "httpx.AsyncClient.get",
                side_effect=httpx.ConnectError("MTA subway unreachable"),
            ),
            pytest.raises(FeedFetchError, match="0 of 8"),
        ):
            await scheduler_service.run_subway_collection()

    @pytest.mark.asyncio
    async def test_path_collection_failure_propagates(self, scheduler_service):
        """PATH API failure must reach run_with_freshness_check (#2099)."""
        import httpx

        with (
            _patched(),
            patch("trackrat.services.scheduler.get_session", _fake_session),
            patch("trackrat.collectors.path.collector.get_session", _fake_session),
            patch(
                "trackrat.collectors.path.ridepath_client.RidePathClient.get_all_arrivals",
                side_effect=httpx.ConnectError("RidePATH down"),
            ),
            pytest.raises(httpx.ConnectError),
        ):
            await scheduler_service.run_path_collection()

    @pytest.mark.asyncio
    async def test_bart_collection_failure_propagates(self, scheduler_service):
        """BART feed failure must reach run_with_freshness_check (#2099)."""
        import httpx

        from trackrat.collectors.base import FeedFetchError

        with (
            _patched(),
            patch("trackrat.services.scheduler.get_session", _fake_session),
            patch("trackrat.collectors.bart.collector.get_session", _fake_session),
            patch(
                "httpx.AsyncClient.get",
                side_effect=httpx.ConnectError("BART unreachable"),
            ),
            pytest.raises(FeedFetchError),
        ):
            await scheduler_service.run_bart_collection()

    @pytest.mark.asyncio
    async def test_mbta_collection_failure_propagates(self, scheduler_service):
        """MBTA feed failure must reach run_with_freshness_check (#2099)."""
        import httpx

        from trackrat.collectors.base import FeedFetchError

        with (
            _patched(),
            patch("trackrat.services.scheduler.get_session", _fake_session),
            patch("trackrat.collectors.mbta.collector.get_session", _fake_session),
            patch(
                "httpx.AsyncClient.get",
                side_effect=httpx.ConnectError("MBTA unreachable"),
            ),
            pytest.raises(FeedFetchError),
        ):
            await scheduler_service.run_mbta_collection()

    @pytest.mark.asyncio
    async def test_service_alerts_total_outage_propagates(self, scheduler_service):
        """Total service-alert outage must reach run_with_freshness_check (#2099)."""
        import httpx

        from trackrat.collectors.base import FeedFetchError
        from trackrat.collectors.njt.client import NJTransitAPIError

        with (
            _patched(),
            patch("trackrat.services.scheduler.get_session", _fake_session),
            patch("trackrat.collectors.service_alerts.get_session", _fake_session),
            patch(
                "trackrat.collectors.service_alerts.deactivate_disabled_source_alerts",
                AsyncMock(return_value=0),
            ),
            patch(
                "trackrat.collectors.service_alerts.fetch_and_parse_alerts",
                AsyncMock(side_effect=httpx.ConnectError("alerts down")),
            ),
            patch(
                "trackrat.collectors.service_alerts.fetch_and_parse_njt_alerts",
                AsyncMock(side_effect=NJTransitAPIError("njt down")),
            ),
            patch(
                "trackrat.collectors.service_alerts._fetch_and_parse_wmata_alerts",
                AsyncMock(side_effect=httpx.ConnectError("wmata down")),
            ),
            pytest.raises(FeedFetchError),
        ):
            await scheduler_service.run_service_alerts_collection()

    @pytest.mark.asyncio
    async def test_run_with_freshness_check_preserves_last_successful_run_on_feed_error(
        self,
    ):
        """When a collector raises FeedFetchError, run_with_freshness_check
        must return False, roll back, and NOT stamp last_successful_run."""
        from datetime import UTC, datetime, timedelta
        from unittest.mock import MagicMock

        from trackrat.collectors.base import FeedFetchError
        from trackrat.utils.scheduler_utils import run_with_freshness_check

        previous_success = datetime.now(UTC) - timedelta(hours=1)
        task_run = MagicMock()
        task_run.last_successful_run = previous_success
        task_run.run_count = 5
        task_run.average_duration_ms = 100.0

        select_result = MagicMock()
        select_result.scalar_one_or_none.return_value = task_run

        db = AsyncMock()
        # Call 1: upsert SchedulerTaskRun; Call 2: SELECT ... FOR UPDATE SKIP LOCKED
        db.execute = AsyncMock(side_effect=[MagicMock(), select_result])

        async def failing_collector():
            raise FeedFetchError("upstream feed outage")

        executed = await run_with_freshness_check(
            db=db,
            task_name="lirr_collection",
            minimum_interval_seconds=60,
            task_func=failing_collector,
        )

        assert executed is False
        assert task_run.last_successful_run == previous_success
        assert task_run.run_count == 5
        db.rollback.assert_awaited()
        db.commit.assert_not_awaited()
