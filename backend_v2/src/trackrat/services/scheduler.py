"""
In-process scheduler service for TrackRat V2.

Uses APScheduler to run periodic tasks within the FastAPI application.
"""

import asyncio
from datetime import date, datetime, timedelta
from typing import Any, cast

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import and_, func, select, text
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from trackrat.collectors.amtrak.discovery import AmtrakDiscoveryCollector
from trackrat.collectors.bart.collector import BARTCollector
from trackrat.collectors.lirr.collector import LIRRCollector
from trackrat.collectors.mbta.collector import MBTACollector
from trackrat.collectors.metra.collector import MetraCollector
from trackrat.collectors.mnr.collector import MNRCollector
from trackrat.collectors.njt.client import NJTransitClient, is_njt_quota_exhausted
from trackrat.collectors.njt.discovery import TrainDiscoveryCollector
from trackrat.collectors.njt.schedule import NJTScheduleCollector
from trackrat.collectors.path.collector import PathCollector
from trackrat.collectors.septa_metro.collector import SeptaMetroCollector
from trackrat.collectors.septa_rr.collector import SeptaRailCollector
from trackrat.collectors.service_alerts import collect_service_alerts
from trackrat.collectors.subway.collector import SubwayCollector
from trackrat.collectors.traintime import TrainTimeCollector
from trackrat.collectors.wmata.collector import WMATACollector
from trackrat.db.engine import (
    _is_postgresql_concurrency_error,
    get_session,
    retry_on_deadlock,
)
from trackrat.db.partitioning import (
    drop_old_partitions,
    ensure_future_partitions,
    run_legacy_backfill_batches,
)
from trackrat.models.database import LiveActivityToken, TrainJourney
from trackrat.services.alert_evaluator import (
    evaluate_morning_digests,
    evaluate_route_alerts,
    evaluate_service_alerts,
    prune_stale_device_registrations,
)
from trackrat.services.amtrak_pattern_scheduler import AmtrakPatternScheduler
from trackrat.services.apns import ApnsSendResult, SimpleAPNSService
from trackrat.services.jit import JustInTimeUpdateService
from trackrat.settings import Settings, get_settings
from trackrat.utils.scheduler_utils import (
    calculate_safe_interval,
    calculate_task_timeout,
    commit_with_retry,
    run_with_freshness_check,
)
from trackrat.utils.system_stats import get_disk_usage
from trackrat.utils.time import (
    ensure_timezone_aware,
    now_et,
    safe_datetime_subtract,
)
from trackrat.utils.train import (
    effective_njt_updated_times,
    live_activity_journey_query,
    stop_sequence_sort_key,
)

logger = get_logger(__name__)

# How far back an NJT journey's scheduled origin departure can be and still be
# treated as possibly in flight by schedule_periodic_updates. NJT's longest
# scheduled run (Atlantic City Line end to end) is well under two hours, so
# three hours leaves generous margin for a heavily delayed train while still
# excluding the day's already-run journeys — which linger with
# is_completed=False until the next day's expiry sweep and would otherwise
# dominate an oldest-updated-first batch (issue #1670).
ACTIVE_JOURNEY_LOOKBACK_HOURS = 3

# The container's boot filesystem, monitored alongside the mounted data disk by
# check_resource_usage. `settings.data_disk_path` deliberately points at the
# persistent disk and explicitly not at this one (issue #1344), so nothing was
# watching the filesystem that actually filled on 2026-09-01 — for 19 days,
# with /health reporting `healthy` throughout, because the data disk was fine
# (~57% used) the entire time (issue #1826).
#
# On Container-Optimized OS the container's `/` is an overlay whose upper layer
# lives under /var/lib/docker on the VM's boot disk, so statvfs here
# reports the filesystem that runs out — the same one `/health` and `/metrics`
# read before #1344 moved them to the data disk.
BOOT_DISK_PATH = "/"

# Retry budget for the retention partition top-up (issue #1920). Backoff waits
# 5 + 10 + 20 + 40 = 75s between attempts, longer than the pool's 55s
# statement_timeout, so any reader holding journey_stops when the first
# attempt hit its lock_timeout has finished before the last one.
PARTITION_TOPUP_MAX_ATTEMPTS = 5
PARTITION_TOPUP_RETRY_BASE_DELAY = 5.0


def _njt_stop_list_quota_latched(job: str) -> bool:
    """True, logged at debug, while getTrainStopList's daily quota is latched.

    Every job these NJT schedulers queue calls getTrainStopList, so while it is
    latched each one is a guaranteed skip that still opens a DB session and
    stamps ``last_updated_at``, which makes frozen stop data read as fresh
    (issue #2196).
    """
    if not is_njt_quota_exhausted("TrainData/getTrainStopList"):
        return False
    logger.debug("njt_scheduling_skipped_quota_exhausted", job=job)
    return True


class SchedulerService:
    """Manages scheduled tasks for data collection."""

    def __init__(
        self,
        settings: Settings | None = None,
        apns_service: SimpleAPNSService | None = None,
    ) -> None:
        """Initialize the scheduler service."""
        self.settings = settings or get_settings()
        self.apns_service = apns_service

        # Configure APScheduler with proper async executor
        from apscheduler.executors.asyncio import AsyncIOExecutor

        executors = {"default": AsyncIOExecutor()}

        job_defaults = {"coalesce": False, "max_instances": 1}

        self.scheduler = AsyncIOScheduler(
            executors=executors, job_defaults=job_defaults, timezone="America/New_York"
        )
        self.njt_client: NJTransitClient | None = None
        self.jit_service: JustInTimeUpdateService | None = None
        self._running_tasks: dict[str, asyncio.Task[Any]] = {}
        self._startup_tasks: set[asyncio.Task[Any]] = set()
        self._sync_engine: Any = None  # Lazily created sync engine for NJT
        self._njt_collection_semaphore = asyncio.Semaphore(
            10
        )  # Cap concurrent NJT collections

    def _get_sync_engine(self) -> Any:
        """Get or create a cached synchronous database engine."""
        if self._sync_engine is None:
            from sqlalchemy import create_engine

            self._sync_engine = create_engine(
                self.settings.database_url_sync,
                pool_pre_ping=True,
                pool_size=10,
                max_overflow=20,
                pool_timeout=30,
                pool_recycle=3600,
                connect_args={
                    "application_name": "trackrat-v2-sync",
                    "options": "-c statement_timeout=60000 -c jit=off -c timezone=America/New_York",
                },
            )
        return self._sync_engine

    @staticmethod
    def _log_task_exception(task: asyncio.Task[Any]) -> None:
        """Log unhandled exceptions from fire-and-forget tasks."""
        if not task.cancelled() and task.exception() is not None:
            logger.error(
                "background_task_failed",
                task_name=task.get_name(),
                error=str(task.exception()),
                error_type=type(task.exception()).__name__,
            )

    async def start(self) -> None:
        """Start the scheduler and configure jobs."""
        logger.info("starting_scheduler_service")

        # Initialize NJ Transit client
        self.njt_client = NJTransitClient(self.settings)

        # Initialize JIT service with the NJ Transit client
        self.jit_service = JustInTimeUpdateService(self.njt_client)

        # Reference time for staggering interval triggers to prevent thundering herd
        now = now_et()

        # Schedule NJT discovery job
        self.scheduler.add_job(
            self.run_njt_discovery,
            trigger=IntervalTrigger(
                minutes=self.settings.discovery_interval_minutes, jitter=60
            ),
            id="njt_train_discovery",
            name="NJT Train Discovery",
            replace_existing=True,
            max_instances=1,  # Prevent overlapping runs
            misfire_grace_time=300,  # 5 minute grace period
        )

        # Schedule Amtrak discovery job - staggered 5min from NJT
        self.scheduler.add_job(
            self.run_amtrak_discovery,
            trigger=IntervalTrigger(
                minutes=self.settings.discovery_interval_minutes,
                start_date=now + timedelta(minutes=5),
                jitter=60,
            ),
            id="amtrak_train_discovery",
            name="Amtrak Train Discovery",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=300,
        )

        # Schedule 4-min collectors staggered 1 minute apart to prevent
        # all four from hitting CPU/network simultaneously
        self.scheduler.add_job(
            self.run_path_collection,
            trigger=IntervalTrigger(minutes=4, jitter=30),
            id="path_collection",
            name="PATH Collection",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=120,
        )

        self.scheduler.add_job(
            self.run_lirr_collection,
            trigger=IntervalTrigger(
                minutes=4, start_date=now + timedelta(minutes=1), jitter=30
            ),
            id="lirr_collection",
            name="LIRR Collection",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=120,
        )

        self.scheduler.add_job(
            self.run_mnr_collection,
            trigger=IntervalTrigger(
                minutes=4, start_date=now + timedelta(minutes=2), jitter=30
            ),
            id="mnr_collection",
            name="MNR Collection",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=120,
        )

        self.scheduler.add_job(
            self.run_wmata_collection,
            trigger=IntervalTrigger(minutes=3, jitter=30),
            id="wmata_collection",
            name="WMATA Collection",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=120,
        )

        self.scheduler.add_job(
            self.run_subway_collection,
            trigger=IntervalTrigger(
                minutes=4, start_date=now + timedelta(minutes=3), jitter=30
            ),
            id="subway_collection",
            name="Subway Collection",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=120,
        )

        self.scheduler.add_job(
            self.run_metra_collection,
            trigger=IntervalTrigger(
                minutes=4, start_date=now + timedelta(minutes=3, seconds=30), jitter=30
            ),
            id="metra_collection",
            name="Metra Collection",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=120,
        )

        self.scheduler.add_job(
            self.run_bart_collection,
            trigger=IntervalTrigger(
                minutes=4,
                start_date=now + timedelta(minutes=3, seconds=45),
                jitter=30,
            ),
            id="bart_collection",
            name="BART Collection",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=120,
        )

        self.scheduler.add_job(
            self.run_mbta_collection,
            trigger=IntervalTrigger(
                minutes=4, start_date=now + timedelta(seconds=210), jitter=30
            ),
            id="mbta_collection",
            name="MBTA Collection",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=120,
        )

        self.scheduler.add_job(
            self.run_septa_rr_collection,
            # 2 min, not 4: the feed is delay-only, so a train losing time drifts
            # from SEPTA by up to a full cycle between collections (issue #2001).
            trigger=IntervalTrigger(
                minutes=2, start_date=now + timedelta(seconds=240), jitter=30
            ),
            id="septa_rr_collection",
            name="SEPTA Regional Rail Collection",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=120,
        )

        self.scheduler.add_job(
            self.run_septa_metro_collection,
            trigger=IntervalTrigger(
                minutes=4, start_date=now + timedelta(seconds=270), jitter=30
            ),
            id="septa_metro_collection",
            name="SEPTA Metro Collection",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=120,
        )

        self.scheduler.add_job(
            self.run_traintime_collection,
            # Starts after the LIRR/MNR collectors have created today's journeys.
            trigger=IntervalTrigger(
                minutes=2, start_date=now + timedelta(seconds=300), jitter=30
            ),
            id="traintime_collection",
            name="TrainTime Crowding Collection",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=120,
        )

        # Schedule journey collection check (every 5 minutes)
        # This checks for trains needing updates and schedules them
        self.scheduler.add_job(
            self.check_journey_updates,
            trigger=IntervalTrigger(minutes=5, jitter=30),
            id="journey_update_check",
            name="Journey Update Check",
            replace_existing=True,
            max_instances=1,
        )

        # Schedule NJT journey maintenance sweeps (every 15 minutes)
        # Expires long-stale rows and marks silently-cancelled NJT trains
        # (re-homed from the dead JourneyCollector.collect() pipeline, #1497).
        self.scheduler.add_job(
            self.run_njt_journey_maintenance,
            trigger=IntervalTrigger(
                minutes=15, start_date=now + timedelta(minutes=5), jitter=60
            ),
            id="njt_journey_maintenance",
            name="NJT Journey Maintenance",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=120,
        )

        # Schedule Live Activity updates (every minute)
        self.scheduler.add_job(
            self.update_live_activities,
            trigger=IntervalTrigger(minutes=1, jitter=10),
            id="live_activity_updates",
            name="Live Activity Updates",
            replace_existing=True,
            max_instances=1,
        )

        # Schedule Live Activity token cleanup (every hour)
        self.scheduler.add_job(
            self.cleanup_expired_live_activity_tokens,
            trigger=IntervalTrigger(hours=1, jitter=120),
            id="live_activity_token_cleanup",
            name="Live Activity Token Cleanup",
            replace_existing=True,
            max_instances=1,
        )

        # Schedule congestion API cache pre-computation (every 15 minutes)
        self.scheduler.add_job(
            self.precompute_congestion_cache,
            trigger=IntervalTrigger(minutes=15, jitter=60),
            id="congestion_cache_precompute",
            name="Congestion Cache Pre-computation",
            replace_existing=True,
            max_instances=1,
        )

        # Schedule data disk / database size check (every 15 minutes)
        self.scheduler.add_job(
            self.check_resource_usage,
            trigger=IntervalTrigger(minutes=15, jitter=60),
            id="resource_usage_check",
            name="Resource Usage Check",
            replace_existing=True,
            max_instances=1,
        )

        # Schedule departures API cache pre-computation (every 90 seconds)
        self.scheduler.add_job(
            self.precompute_departure_cache,
            trigger=IntervalTrigger(seconds=90, jitter=15),
            id="departure_cache_precompute",
            name="Departure Cache Pre-computation",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )

        # Schedule route history API cache pre-computation (every 5 minutes)
        self.scheduler.add_job(
            self.precompute_route_history_cache,
            trigger=IntervalTrigger(minutes=5, jitter=30),
            id="route_history_cache_precompute",
            name="Route History Cache Pre-computation",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )

        # Schedule train validation (every hour, offset 10min from token cleanup)
        self.scheduler.add_job(
            self.run_train_validation,
            trigger=IntervalTrigger(
                hours=1, start_date=now + timedelta(minutes=10), jitter=120
            ),
            id="train_validation",
            name="End-to-End Train Validation",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=300,
        )

        # Schedule NJT schedule collection (daily at 12:30 AM)
        self.scheduler.add_job(
            self.collect_njt_schedules,
            trigger=CronTrigger(hour=0, minute=30, timezone="America/New_York"),
            id="njt_schedule_collection",
            name="NJT Daily Schedule Collection",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=900,  # 15 minute grace period
        )

        # Schedule Amtrak pattern-based schedule generation (daily at 12:45 AM)
        self.scheduler.add_job(
            self.generate_amtrak_schedules,
            trigger=CronTrigger(hour=0, minute=45, timezone="America/New_York"),
            id="amtrak_schedule_generation",
            name="Amtrak Pattern Schedule Generation",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=900,  # 15 minute grace period
        )

        # Schedule lock manager cleanup (daily at 1:00 AM)
        self.scheduler.add_job(
            self.cleanup_old_locks,
            trigger=CronTrigger(hour=1, minute=0, timezone="America/New_York"),
            id="lock_manager_cleanup",
            name="Lock Manager Cleanup",
            replace_existing=True,
            max_instances=1,
        )

        # Schedule GTFS static schedule refresh (daily at 3:00 AM)
        # This downloads and parses GTFS feeds for future date schedules
        self.scheduler.add_job(
            self.refresh_gtfs_feeds,
            trigger=CronTrigger(hour=3, minute=0, timezone="America/New_York"),
            id="gtfs_feed_refresh",
            name="GTFS Static Schedule Refresh",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=3600,  # 1 hour grace period
        )

        # Schedule route alert evaluation (every 5 minutes, offset from journey check)
        self.scheduler.add_job(
            self.run_alert_evaluation,
            trigger=IntervalTrigger(
                minutes=5, start_date=now + timedelta(minutes=2), jitter=30
            ),
            id="route_alert_evaluation",
            name="Route Alert Evaluation",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=300,  # 5 minute grace period (matches interval)
        )

        # Schedule morning digest evaluation (every 5 minutes, offset from alert eval)
        self.scheduler.add_job(
            self.run_morning_digest_evaluation,
            trigger=IntervalTrigger(
                minutes=5, start_date=now + timedelta(minutes=3), jitter=30
            ),
            id="morning_digest_evaluation",
            name="Morning Digest Evaluation",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=300,
        )

        # Schedule service alerts collection (every 15 minutes) - MTA + NJT
        self.scheduler.add_job(
            self.run_service_alerts_collection,
            trigger=IntervalTrigger(
                minutes=15, start_date=now + timedelta(minutes=4), jitter=60
            ),
            id="service_alerts_collection",
            name="Service Alerts Collection (MTA + NJT)",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=900,  # 15 minute grace period
        )

        # Schedule data retention cleanup (daily at 3:30 AM ET, after GTFS refresh)
        self.scheduler.add_job(
            self.retention_cleanup,
            trigger=CronTrigger(hour=3, minute=30, timezone="America/New_York"),
            id="retention_cleanup",
            name="Data Retention Cleanup",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=3600,
        )

        # One-time #1343 backfill: copy the recent retention window from the
        # *_legacy tables into the new partitions, then drop each legacy table.
        # Runs every 2 min until complete, then no-ops cheaply (legacy tables
        # gone). Coordinated across replicas via the freshness check inside.
        self.scheduler.add_job(
            self.backfill_legacy_partitions,
            trigger=IntervalTrigger(
                minutes=2, start_date=now + timedelta(minutes=3), jitter=30
            ),
            id="legacy_partition_backfill",
            name="Legacy Partition Backfill (#1343)",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=120,
        )

        # Start the scheduler
        self.scheduler.start()

        # Run initial collections staggered to avoid startup CPU spike
        asyncio.create_task(self._run_startup_collectors()).add_done_callback(
            self._log_task_exception
        )

        # Check and initialize GTFS feeds on startup (downloads if missing)
        asyncio.create_task(self.check_and_initialize_gtfs_feeds()).add_done_callback(
            self._log_task_exception
        )

        logger.info(
            "scheduler_started", jobs=[job.id for job in self.scheduler.get_jobs()]
        )
        if self.settings.disabled_data_source_set:
            logger.info(
                "data_sources_disabled",
                sources=sorted(self.settings.disabled_data_source_set),
            )

    async def _run_startup_collectors(self) -> None:
        """Launch startup collectors with staggered delays to avoid CPU spike."""
        collectors = [
            ("njt_discovery", self.run_njt_discovery),
            ("amtrak_discovery", self.run_amtrak_discovery),
            ("path_collection", self.run_path_collection),
            ("lirr_collection", self.run_lirr_collection),
            ("mnr_collection", self.run_mnr_collection),
            ("subway_collection", self.run_subway_collection),
            ("metra_collection", self.run_metra_collection),
            ("wmata_collection", self.run_wmata_collection),
            ("bart_collection", self.run_bart_collection),
            ("mbta_collection", self.run_mbta_collection),
            ("septa_rr_collection", self.run_septa_rr_collection),
            ("septa_metro_collection", self.run_septa_metro_collection),
        ]
        for name, collector in collectors:
            logger.info("startup_collector_launch", collector=name)
            task = asyncio.create_task(collector(), name=f"startup_{name}")
            task.add_done_callback(self._log_task_exception)
            task.add_done_callback(self._startup_tasks.discard)
            self._startup_tasks.add(task)
            await asyncio.sleep(10)

    async def stop(self) -> None:
        """Stop the scheduler and cleanup."""
        logger.info("stopping_scheduler_service")

        # Cancel any startup tasks still running
        for task in self._startup_tasks:
            if not task.done():
                logger.info("cancelling_task", task_id=task.get_name())
                task.cancel()
        self._startup_tasks.clear()

        # Cancel any running tasks
        for task_id, task in self._running_tasks.items():
            if not task.done():
                logger.info("cancelling_task", task_id=task_id)
                task.cancel()

        # Shutdown scheduler
        self.scheduler.shutdown(wait=True)

        # Close NJ Transit client
        if self.njt_client:
            await self.njt_client.close()

        # Dispose cached sync engine
        if self._sync_engine is not None:
            self._sync_engine.dispose()
            self._sync_engine = None

        logger.info("scheduler_stopped")

    async def run_njt_discovery(self) -> None:
        """Run NJ Transit train discovery for all configured stations."""
        if self.settings.is_data_source_disabled("NJT"):
            return
        task_id = f"njt_discovery_{now_et().isoformat()}"

        async def do_discovery_work() -> None:
            """The actual discovery work, wrapped for freshness checking."""
            try:
                logger.info(
                    "starting_train_discovery_task",
                    task="njt_discovery",
                    scheduled_interval_minutes=self.settings.discovery_interval_minutes,
                )

                # Track running task
                task = asyncio.current_task()
                if task:
                    self._running_tasks[task_id] = task

                # Run discovery
                if not self.njt_client:
                    raise RuntimeError(
                        "NJTransitClient not initialized - call start() first"
                    )
                collector = TrainDiscoveryCollector(self.njt_client)
                result = await collector.run()

                logger.info(
                    "train_discovery_completed",
                    task="njt_discovery",
                    total_discovered=result.get("total_discovered", 0),
                    total_new=result.get("total_new", 0),
                    safe_interval_seconds=calculate_safe_interval(
                        self.settings.discovery_interval_minutes
                    ),
                )

                # Schedule batch collection for ALL discovered trains
                # This ensures all trains have their journey details collected
                if result.get("total_discovered", 0) > 0:
                    await self.schedule_njt_batch_collection(result)

            finally:
                # Remove from running tasks
                self._running_tasks.pop(task_id, None)

        # Use freshness check to prevent duplicate runs across replicas
        async with get_session() as db:
            # Calculate safe interval based on configured discovery interval
            safe_interval = calculate_safe_interval(
                self.settings.discovery_interval_minutes
            )

            executed = await run_with_freshness_check(
                db=db,
                task_name="njt_discovery",
                minimum_interval_seconds=safe_interval,
                task_func=do_discovery_work,
                timeout_seconds=calculate_task_timeout(
                    self.settings.discovery_interval_minutes
                ),
            )

            if not executed:
                logger.debug("njt_discovery_skipped_still_fresh")

    async def run_amtrak_discovery(self) -> None:
        """Run Amtrak train discovery for trains serving NYP."""
        if self.settings.is_data_source_disabled("AMTRAK"):
            return
        task_id = f"amtrak_discovery_{now_et().isoformat()}"

        async def do_amtrak_discovery_work() -> None:
            """The actual Amtrak discovery work, wrapped for freshness checking."""
            try:
                logger.info("starting_amtrak_discovery_task")

                # Track running task
                task = asyncio.current_task()
                if task:
                    self._running_tasks[task_id] = task

                # Run Amtrak discovery
                collector = AmtrakDiscoveryCollector()
                result = await collector.run()

                logger.info(
                    "amtrak_discovery_completed",
                    discovered_count=result.get("discovered_trains", 0),
                )

                # Clean up any conflicting jobs first
                await self.cleanup_conflicting_amtrak_jobs()

                # Schedule journey collection for discovered trains
                if result.get("discovered_trains", 0) > 0:
                    await self.schedule_amtrak_journey_collections(
                        result.get("train_ids", [])
                    )

            finally:
                # Remove from running tasks
                self._running_tasks.pop(task_id, None)

        # Use freshness check to prevent duplicate runs across replicas
        async with get_session() as db:
            # Calculate safe interval based on configured discovery interval
            safe_interval = calculate_safe_interval(
                self.settings.discovery_interval_minutes
            )

            executed = await run_with_freshness_check(
                db=db,
                task_name="amtrak_discovery",
                minimum_interval_seconds=safe_interval,
                task_func=do_amtrak_discovery_work,
                timeout_seconds=calculate_task_timeout(
                    self.settings.discovery_interval_minutes
                ),
            )

            if not executed:
                logger.debug("amtrak_discovery_skipped_still_fresh")

    async def run_path_collection(self) -> None:
        """Run unified PATH collection (discovery + journey updates)."""
        if self.settings.is_data_source_disabled("PATH"):
            return
        task_id = f"path_collection_{now_et().isoformat()}"

        async def do_path_collection_work() -> dict[str, Any]:
            """The actual PATH collection work, wrapped for freshness checking."""
            try:
                logger.info("starting_path_collection")

                # Track running task
                task = asyncio.current_task()
                if task:
                    self._running_tasks[task_id] = task

                # Run unified PATH collection
                collector = PathCollector()
                result = await collector.run()

                logger.info(
                    "path_collection_completed",
                    arrivals_fetched=result.get("arrivals_fetched", 0),
                    new_journeys=result.get("new_journeys", 0),
                    updated=result.get("updated", 0),
                    completed=result.get("completed", 0),
                )
                return result

            finally:
                # Remove from running tasks
                self._running_tasks.pop(task_id, None)

        # Use freshness check to prevent duplicate runs across replicas
        async with get_session() as db:
            # 4 minute interval, use 90% = 216 seconds safe interval
            safe_interval = calculate_safe_interval(4)

            executed = await run_with_freshness_check(
                db=db,
                task_name="path_collection",
                minimum_interval_seconds=safe_interval,
                task_func=do_path_collection_work,
                timeout_seconds=calculate_task_timeout(4),
            )

            if not executed:
                logger.debug("path_collection_skipped_still_fresh")

    async def run_lirr_collection(self) -> None:
        """Run unified LIRR collection (discovery + journey updates)."""
        if self.settings.is_data_source_disabled("LIRR"):
            return
        task_id = f"lirr_collection_{now_et().isoformat()}"

        async def do_lirr_collection_work() -> dict[str, Any]:
            """The actual LIRR collection work, wrapped for freshness checking."""
            try:
                logger.info("starting_lirr_collection")

                # Track running task
                task = asyncio.current_task()
                if task:
                    self._running_tasks[task_id] = task

                # Run unified LIRR collection
                collector = LIRRCollector()
                try:
                    result = await collector.run()

                    logger.info(
                        "lirr_collection_completed",
                        total_arrivals=result.get("total_arrivals", 0),
                        discovered=result.get("discovered", 0),
                        updated=result.get("updated", 0),
                        errors=result.get("errors", 0),
                    )
                    return result
                finally:
                    await collector.close()

            finally:
                # Remove from running tasks
                self._running_tasks.pop(task_id, None)

        # Use freshness check to prevent duplicate runs across replicas
        async with get_session() as db:
            # 4 minute interval, use 90% = 216 seconds safe interval
            safe_interval = calculate_safe_interval(4)

            executed = await run_with_freshness_check(
                db=db,
                task_name="lirr_collection",
                minimum_interval_seconds=safe_interval,
                task_func=do_lirr_collection_work,
                timeout_seconds=calculate_task_timeout(4),
            )

            if not executed:
                logger.debug("lirr_collection_skipped_still_fresh")

    async def run_mnr_collection(self) -> None:
        """Run unified Metro-North collection (discovery + journey updates)."""
        if self.settings.is_data_source_disabled("MNR"):
            return
        task_id = f"mnr_collection_{now_et().isoformat()}"

        async def do_mnr_collection_work() -> dict[str, Any]:
            """The actual MNR collection work, wrapped for freshness checking."""
            try:
                logger.info("starting_mnr_collection")

                # Track running task
                task = asyncio.current_task()
                if task:
                    self._running_tasks[task_id] = task

                # Run unified MNR collection
                collector = MNRCollector()
                try:
                    result = await collector.run()

                    logger.info(
                        "mnr_collection_completed",
                        total_arrivals=result.get("total_arrivals", 0),
                        discovered=result.get("discovered", 0),
                        updated=result.get("updated", 0),
                        errors=result.get("errors", 0),
                    )
                    return result
                finally:
                    await collector.close()

            finally:
                # Remove from running tasks
                self._running_tasks.pop(task_id, None)

        # Use freshness check to prevent duplicate runs across replicas
        async with get_session() as db:
            # 4 minute interval, use 90% = 216 seconds safe interval
            safe_interval = calculate_safe_interval(4)

            executed = await run_with_freshness_check(
                db=db,
                task_name="mnr_collection",
                minimum_interval_seconds=safe_interval,
                task_func=do_mnr_collection_work,
                timeout_seconds=calculate_task_timeout(4),
            )

            if not executed:
                logger.debug("mnr_collection_skipped_still_fresh")

    async def run_subway_collection(self) -> None:
        """Run unified NYC Subway collection (discovery + journey updates)."""
        if self.settings.is_data_source_disabled("SUBWAY"):
            return
        task_id = f"subway_collection_{now_et().isoformat()}"

        async def do_subway_collection_work() -> dict[str, Any]:
            """The actual Subway collection work, wrapped for freshness checking."""
            try:
                logger.info("starting_subway_collection")

                task = asyncio.current_task()
                if task:
                    self._running_tasks[task_id] = task

                collector = SubwayCollector()
                try:
                    result = await collector.run()

                    logger.info(
                        "subway_collection_completed",
                        total_arrivals=result.get("total_arrivals", 0),
                        discovered=result.get("discovered", 0),
                        updated=result.get("updated", 0),
                        errors=result.get("errors", 0),
                    )
                    return result
                finally:
                    await collector.close()

            finally:
                self._running_tasks.pop(task_id, None)

        async with get_session() as db:
            safe_interval = calculate_safe_interval(4)

            executed = await run_with_freshness_check(
                db=db,
                task_name="subway_collection",
                minimum_interval_seconds=safe_interval,
                task_func=do_subway_collection_work,
                timeout_seconds=calculate_task_timeout(4),
            )

            if not executed:
                logger.debug("subway_collection_skipped_still_fresh")

    async def run_metra_collection(self) -> None:
        """Run unified Metra collection (discovery + journey updates)."""
        if self.settings.is_data_source_disabled("METRA"):
            return
        task_id = f"metra_collection_{now_et().isoformat()}"

        async def do_metra_collection_work() -> dict[str, Any]:
            """The actual Metra collection work, wrapped for freshness checking."""
            try:
                logger.info("starting_metra_collection")

                task = asyncio.current_task()
                if task:
                    self._running_tasks[task_id] = task

                collector = MetraCollector()
                try:
                    result = await collector.run()

                    logger.info(
                        "metra_collection_completed",
                        total_arrivals=result.get("total_arrivals", 0),
                        discovered=result.get("discovered", 0),
                        updated=result.get("updated", 0),
                        errors=result.get("errors", 0),
                    )
                    return result
                finally:
                    await collector.close()

            finally:
                self._running_tasks.pop(task_id, None)

        async with get_session() as db:
            safe_interval = calculate_safe_interval(4)

            executed = await run_with_freshness_check(
                db=db,
                task_name="metra_collection",
                minimum_interval_seconds=safe_interval,
                task_func=do_metra_collection_work,
                timeout_seconds=calculate_task_timeout(4),
            )

            if not executed:
                logger.debug("metra_collection_skipped_still_fresh")

    async def run_wmata_collection(self) -> None:
        """Run unified WMATA collection (discovery + journey updates)."""
        if self.settings.is_data_source_disabled("WMATA"):
            return
        task_id = f"wmata_collection_{now_et().isoformat()}"

        async def do_wmata_collection_work() -> dict[str, Any]:
            """The actual WMATA collection work, wrapped for freshness checking."""
            try:
                logger.info("starting_wmata_collection")

                task = asyncio.current_task()
                if task:
                    self._running_tasks[task_id] = task

                collector = WMATACollector()
                try:
                    result = await collector.run()

                    logger.info(
                        "wmata_collection_completed",
                        arrivals_fetched=result.get("arrivals_fetched", 0),
                        new_journeys=result.get("new_journeys", 0),
                        updated=result.get("updated", 0),
                        completed=result.get("completed", 0),
                    )
                    return result
                finally:
                    if collector.client:
                        await collector.client.close()

            finally:
                self._running_tasks.pop(task_id, None)

        async with get_session() as db:
            # 3 minute interval, use 90% = 162 seconds safe interval
            safe_interval = calculate_safe_interval(3)

            executed = await run_with_freshness_check(
                db=db,
                task_name="wmata_collection",
                minimum_interval_seconds=safe_interval,
                task_func=do_wmata_collection_work,
                timeout_seconds=calculate_task_timeout(3),
            )

            if not executed:
                logger.debug("wmata_collection_skipped_still_fresh")

    async def run_bart_collection(self) -> None:
        """Run unified BART collection (discovery + journey updates)."""
        if self.settings.is_data_source_disabled("BART"):
            return
        task_id = f"bart_collection_{now_et().isoformat()}"

        async def do_bart_collection_work() -> dict[str, Any]:
            """The actual BART collection work, wrapped for freshness checking."""
            try:
                logger.info("starting_bart_collection")

                task = asyncio.current_task()
                if task:
                    self._running_tasks[task_id] = task

                collector = BARTCollector()
                try:
                    result = await collector.run()

                    logger.info(
                        "bart_collection_completed",
                        total_arrivals=result.get("total_arrivals", 0),
                        discovered=result.get("discovered", 0),
                        updated=result.get("updated", 0),
                        errors=result.get("errors", 0),
                    )
                    return result
                finally:
                    await collector.close()

            finally:
                self._running_tasks.pop(task_id, None)

        async with get_session() as db:
            safe_interval = calculate_safe_interval(4)

            executed = await run_with_freshness_check(
                db=db,
                task_name="bart_collection",
                minimum_interval_seconds=safe_interval,
                task_func=do_bart_collection_work,
                timeout_seconds=calculate_task_timeout(4),
            )

            if not executed:
                logger.debug("bart_collection_skipped_still_fresh")

    async def run_mbta_collection(self) -> None:
        """Run unified MBTA collection (discovery + journey updates)."""
        if self.settings.is_data_source_disabled("MBTA"):
            return
        task_id = f"mbta_collection_{now_et().isoformat()}"

        async def do_mbta_collection_work() -> dict[str, Any]:
            """The actual MBTA collection work, wrapped for freshness checking."""
            try:
                logger.info("starting_mbta_collection")

                task = asyncio.current_task()
                if task:
                    self._running_tasks[task_id] = task

                collector = MBTACollector()
                try:
                    result = await collector.run()

                    logger.info(
                        "mbta_collection_completed",
                        total_arrivals=result.get("total_arrivals", 0),
                        discovered=result.get("discovered", 0),
                        updated=result.get("updated", 0),
                        errors=result.get("errors", 0),
                    )
                    return result
                finally:
                    await collector.close()

            finally:
                self._running_tasks.pop(task_id, None)

        async with get_session() as db:
            safe_interval = calculate_safe_interval(4)

            executed = await run_with_freshness_check(
                db=db,
                task_name="mbta_collection",
                minimum_interval_seconds=safe_interval,
                task_func=do_mbta_collection_work,
                timeout_seconds=calculate_task_timeout(4),
            )

            if not executed:
                logger.debug("mbta_collection_skipped_still_fresh")

    async def run_septa_rr_collection(self) -> None:
        """Run unified SEPTA Regional Rail collection (discovery + updates)."""
        if self.settings.is_data_source_disabled("SEPTA_RR"):
            return
        task_id = f"septa_rr_collection_{now_et().isoformat()}"

        async def do_septa_rr_collection_work() -> dict[str, Any]:
            try:
                logger.info("starting_septa_rr_collection")
                task = asyncio.current_task()
                if task:
                    self._running_tasks[task_id] = task
                collector = SeptaRailCollector()
                try:
                    result = await collector.run()
                    logger.info(
                        "septa_rr_collection_completed",
                        trips=result.get("trips", 0),
                        discovered=result.get("discovered", 0),
                        updated=result.get("updated", 0),
                        skipped_no_static=result.get("skipped_no_static", 0),
                        errors=result.get("errors", 0),
                    )
                    return result
                finally:
                    await collector.close()
            finally:
                self._running_tasks.pop(task_id, None)

        async with get_session() as db:
            executed = await run_with_freshness_check(
                db=db,
                task_name="septa_rr_collection",
                minimum_interval_seconds=calculate_safe_interval(2),
                task_func=do_septa_rr_collection_work,
                timeout_seconds=calculate_task_timeout(2),
            )
            if not executed:
                logger.debug("septa_rr_collection_skipped_still_fresh")

    async def run_traintime_collection(self) -> None:
        """Collect Metro-North and LIRR crowding and car counts from TrainTime."""
        if self.settings.is_data_source_disabled("TRAINTIME") or all(
            self.settings.is_data_source_disabled(s) for s in ("MNR", "LIRR")
        ):
            return
        task_id = f"traintime_collection_{now_et().isoformat()}"

        async def do_traintime_collection_work() -> dict[str, Any]:
            task = asyncio.current_task()
            if task:
                self._running_tasks[task_id] = task
            try:
                return await TrainTimeCollector().run()
            finally:
                self._running_tasks.pop(task_id, None)

        async with get_session() as db:
            executed = await run_with_freshness_check(
                db=db,
                task_name="traintime_collection",
                minimum_interval_seconds=calculate_safe_interval(2),
                task_func=do_traintime_collection_work,
                timeout_seconds=calculate_task_timeout(2),
            )
            if not executed:
                logger.debug("traintime_collection_skipped_still_fresh")

    async def run_septa_metro_collection(self) -> None:
        """Run unified SEPTA Metro collection (subway + trolley)."""
        if self.settings.is_data_source_disabled("SEPTA_METRO"):
            return
        task_id = f"septa_metro_collection_{now_et().isoformat()}"

        async def do_septa_metro_collection_work() -> dict[str, Any]:
            try:
                logger.info("starting_septa_metro_collection")
                task = asyncio.current_task()
                if task:
                    self._running_tasks[task_id] = task
                collector = SeptaMetroCollector()
                try:
                    result = await collector.run()
                    logger.info(
                        "septa_metro_collection_completed",
                        total_arrivals=result.get("total_arrivals", 0),
                        discovered=result.get("discovered", 0),
                        updated=result.get("updated", 0),
                        errors=result.get("errors", 0),
                    )
                    return result
                finally:
                    await collector.close()
            finally:
                self._running_tasks.pop(task_id, None)

        async with get_session() as db:
            executed = await run_with_freshness_check(
                db=db,
                task_name="septa_metro_collection",
                minimum_interval_seconds=calculate_safe_interval(4),
                task_func=do_septa_metro_collection_work,
                timeout_seconds=calculate_task_timeout(4),
            )
            if not executed:
                logger.debug("septa_metro_collection_skipped_still_fresh")

    async def check_journey_updates(self) -> None:
        """Check for trains needing journey updates."""
        task_id = f"journey_check_{now_et().isoformat()}"

        # Use freshness check to prevent duplicate runs across replicas
        # This runs every 5 minutes, so use a 4-minute minimum interval
        async with get_session() as db:
            safe_interval = calculate_safe_interval(5)  # 5-minute scheduled interval

            async def do_journey_check_work() -> None:
                """The actual journey check work, wrapped for freshness checking.

                Reuses the freshness-check session (db) instead of opening a
                second get_session(). This avoids consuming two async pool
                connections simultaneously, which caused TimeoutError under
                peak collector load.
                """
                try:
                    logger.info("checking_journey_updates")

                    task = asyncio.current_task()
                    if task:
                        self._running_tasks[task_id] = task

                    # Trains that need initial collection (at departure time)
                    await self.schedule_departure_collections(db)

                    # Trains that need periodic updates (every 15 minutes)
                    await self.schedule_periodic_updates(db)

                finally:
                    self._running_tasks.pop(task_id, None)

            executed = await run_with_freshness_check(
                db=db,
                task_name="journey_update_check",
                minimum_interval_seconds=safe_interval,
                task_func=do_journey_check_work,
            )

            if not executed:
                logger.debug("journey_update_check_skipped_still_fresh")

    async def schedule_departure_collections(self, session: AsyncSession) -> None:
        """Schedule collection for trains at their departure time and hot train updates.

        This function handles two types of updates:
        1. Departure-time collection: For trains without complete journey data,
           schedule collection at their departure time.
        2. Hot train updates: For trains departing within the hot window (default 15 min)
           that have stale data (default >120s old), schedule immediate updates.
           This ensures track assignments, delays, and status changes are captured
           more frequently near departure time.
        """
        if _njt_stop_list_quota_latched("departure_collections"):
            return

        window_start = now_et()
        hot_window_end = window_start + timedelta(
            minutes=self.settings.hot_train_window_minutes
        )
        hot_staleness_cutoff = window_start - timedelta(
            seconds=self.settings.hot_train_update_interval_seconds
        )

        # Query 1: Trains without complete journey data (schedule at departure time)
        # Use 10-minute window for departure-time collection (original behavior)
        departure_window_end = window_start + timedelta(minutes=10)
        stmt_incomplete = (
            select(TrainJourney)
            .where(
                and_(
                    TrainJourney.data_source == "NJT",
                    TrainJourney.has_complete_journey.is_not(True),
                    TrainJourney.is_cancelled.is_not(True),
                    TrainJourney.scheduled_departure >= window_start,
                    TrainJourney.scheduled_departure <= departure_window_end,
                )
            )
            .limit(100)
        )

        result_incomplete = await session.execute(stmt_incomplete)
        incomplete_trains = list(result_incomplete.scalars().all())

        # Query 2: Hot trains with complete journey but stale data (schedule immediately)
        stmt_hot = (
            select(TrainJourney)
            .where(
                and_(
                    TrainJourney.data_source == "NJT",
                    TrainJourney.has_complete_journey.is_(True),
                    TrainJourney.is_cancelled.is_not(True),
                    TrainJourney.is_completed.is_not(True),
                    TrainJourney.is_expired.is_not(True),
                    TrainJourney.scheduled_departure >= window_start,
                    TrainJourney.scheduled_departure <= hot_window_end,
                    TrainJourney.last_updated_at < hot_staleness_cutoff,
                )
            )
            .limit(100)
        )

        result_hot = await session.execute(stmt_hot)
        hot_trains = list(result_hot.scalars().all())

        departure_scheduled_count = 0
        hot_update_count = 0

        # Schedule departure-time collection for incomplete trains
        for train in incomplete_trains:
            job_id = f"departure_collection_{train.train_id}_{train.journey_date}"

            if not self.scheduler.get_job(job_id) and train.scheduled_departure:
                self.scheduler.add_job(
                    self.collect_journey,
                    trigger=DateTrigger(
                        run_date=ensure_timezone_aware(train.scheduled_departure)
                    ),
                    args=[train.train_id, train.journey_date],
                    id=job_id,
                    name=f"Departure collection for {train.train_id}",
                    replace_existing=True,
                )
                departure_scheduled_count += 1

        # Schedule immediate updates for hot trains with stale data
        for train in hot_trains:
            job_id = f"hot_update_{train.train_id}_{train.journey_date}"

            if not self.scheduler.get_job(job_id):
                self.scheduler.add_job(
                    self.collect_journey,
                    trigger=DateTrigger(run_date=now_et()),
                    args=[train.train_id, train.journey_date],
                    id=job_id,
                    name=f"Hot update for {train.train_id}",
                    replace_existing=True,
                    max_instances=1,
                )
                hot_update_count += 1

        # Log batch summaries
        if departure_scheduled_count > 0:
            logger.info(
                "scheduler.departure.scheduled",
                count=departure_scheduled_count,
                window_minutes=10,
            )

        if hot_update_count > 0:
            logger.info(
                "scheduler.hot_train.scheduled",
                count=hot_update_count,
                window_minutes=self.settings.hot_train_window_minutes,
                staleness_seconds=self.settings.hot_train_update_interval_seconds,
            )

    async def schedule_periodic_updates(self, session: AsyncSession) -> None:
        """Schedule periodic updates for trains that are currently running.

        Selection is deliberately narrow *and* fair (issue #1670). Both
        properties are required — the previous implementation had neither and
        a running train could go over an hour with no real-time collection:

        - **Narrow.** The nightly schedule collector writes a
          ``has_complete_journey=True`` row for *every* NJT train of the day,
          and journeys that never reach a terminal stop keep
          ``is_completed=False`` until the next day's expiry sweep. Selecting
          on the lifecycle flags alone therefore matches hundreds of rows that
          are not running — trains that departed hours ago and trains that do
          not depart for hours. The ``scheduled_departure`` window restricts
          the candidate set to journeys that can plausibly be in flight right
          now, which is the only set worth spending NJT API calls on.
        - **Fair.** Staleness is filtered in SQL and the batch is ordered
          oldest-updated-first, so the per-tick limit skims the stalest
          trains instead of an arbitrary slice of the heap. Previously the
          ``LIMIT`` was applied *before* the staleness filter (which ran in
          Python) with no ``ORDER BY``, so which trains got refreshed was up
          to Postgres' physical row order and a given train could be passed
          over indefinitely.

        The eligible count is logged alongside the scheduled count so a
        saturated batch is visible: the old log reported the post-limit list
        length as ``total_active_trains``, which is clamped by the limit and
        so could never reveal a backlog.
        """
        if _njt_stop_list_quota_latched("periodic_updates"):
            return

        # Find trains that need periodic updates
        current_time = now_et()
        cutoff_time = current_time - timedelta(
            minutes=self.settings.journey_update_interval_minutes
        )

        # Only consider today and yesterday (for midnight-crossing trains)
        min_journey_date = current_time.date() - timedelta(days=1)

        # In-flight window on the origin departure: trains that have left but
        # cannot yet have finished. The lower bound comfortably exceeds NJT's
        # longest run, so nothing still moving is excluded. The upper bound is
        # now — trains that have not departed belong to
        # schedule_departure_collections, which covers the hot window before
        # departure on a much faster cadence; ending the window here keeps the
        # two from queueing a duplicate collection for the same train.
        # scheduled_departure is NOT NULL, so no null handling is needed.
        departure_window_start = current_time - timedelta(
            hours=ACTIVE_JOURNEY_LOOKBACK_HOURS
        )

        stale_active_filter = and_(
            TrainJourney.data_source == "NJT",
            TrainJourney.has_complete_journey.is_(True),
            TrainJourney.is_cancelled.is_not(True),
            TrainJourney.is_completed.is_not(True),
            TrainJourney.is_expired.is_not(True),  # Exclude expired trains
            TrainJourney.journey_date >= min_journey_date,
            TrainJourney.scheduled_departure >= departure_window_start,
            TrainJourney.scheduled_departure <= current_time,
            TrainJourney.last_updated_at < cutoff_time,
        )

        eligible_count = (
            await session.scalar(
                select(func.count())
                .select_from(TrainJourney)
                .where(stale_active_filter)
            )
        ) or 0

        batch_size = self.settings.journey_update_batch_size
        stmt = (
            select(TrainJourney)
            .where(stale_active_filter)
            .order_by(TrainJourney.last_updated_at.asc())
            .limit(batch_size)
        )

        result = await session.execute(stmt)
        trains = list(result.scalars().all())

        scheduled_count = 0
        for train in trains:
            # Use deterministic job ID to prevent duplicate updates
            job_id = f"periodic_update_{train.train_id}_{train.journey_date}"

            # Check if update job already exists
            if not self.scheduler.get_job(job_id):
                self.scheduler.add_job(
                    self.collect_journey,
                    trigger=DateTrigger(run_date=now_et()),
                    args=[train.train_id, train.journey_date],
                    id=job_id,
                    name=f"Periodic update for {train.train_id}",
                    replace_existing=True,
                    max_instances=1,  # Prevent overlapping instances
                )
                scheduled_count += 1

        # Log batch summary instead of individual trains. `backlog` is the
        # number of stale in-flight trains this tick could not reach; a
        # persistently non-zero value means journey_update_batch_size is too
        # small for the fleet and trains are being refreshed slower than
        # journey_update_interval_minutes.
        if scheduled_count > 0 or eligible_count > 0:
            logger.info(
                "scheduler.periodic.scheduled",
                count=scheduled_count,
                eligible_count=eligible_count,
                batch_size=batch_size,
                backlog=max(0, eligible_count - len(trains)),
            )

    async def collect_journey(self, train_id: str, journey_date: datetime) -> None:
        """Collect journey data for a specific train."""
        task_id = f"journey_{train_id}_{now_et().isoformat()}"

        try:
            # Debug level for individual collection start
            logger.debug(
                "journey.collection.started",
                train_id=train_id,
                journey_date=journey_date,
            )

            # Track running task
            task = asyncio.current_task()
            if task:
                self._running_tasks[task_id] = task

            # Collect journey data
            if not self.njt_client:
                raise RuntimeError(
                    "NJTransitClient not initialized - call start() first"
                )

            # Use the safe collection method that handles greenlet issues
            # This wraps the collection in a new async task to ensure proper context
            j_date = (
                journey_date.date()
                if isinstance(journey_date, datetime)
                else journey_date
            )
            result = await asyncio.create_task(
                self._collect_single_njt_journey_safe(train_id, j_date)
            )

            if result and result.get("success"):
                logger.debug(
                    "journey.collection.completed",
                    train_id=train_id,
                    is_completed=result.get("is_completed", False),
                    stops_count=result.get("stops_count", 0),
                )
            elif result and result.get("skipped"):
                logger.debug(
                    "journey.collection.skipped",
                    train_id=train_id,
                    reason=result.get("reason"),
                )
            elif result:
                logger.info(
                    "journey.collection.unsuccessful",
                    train_id=train_id,
                    error=result.get("error"),
                )
            else:
                logger.error(
                    "journey.collection.failed",
                    train_id=train_id,
                    error="No result returned from collection",
                )

        except Exception as e:
            logger.error(
                "journey.collection.error",
                train_id=train_id,
                error=str(e),
                error_type=type(e).__name__,
            )
        finally:
            # Remove from running tasks
            self._running_tasks.pop(task_id, None)

    async def schedule_new_train_collections(
        self, discovery_result: dict[str, Any]
    ) -> None:
        """Schedule initial collection for newly discovered trains."""
        async with get_session() as session:
            for station_result in discovery_result.get("station_results", {}).values():
                for train_id in station_result.get("new_train_ids", []):
                    # Get the journey record
                    # Look for journeys from today or tomorrow to handle midnight edge case
                    current_date = now_et().date()
                    stmt = select(TrainJourney).where(
                        and_(
                            TrainJourney.train_id == train_id,
                            TrainJourney.journey_date.in_(
                                [current_date, current_date + timedelta(days=1)]
                            ),
                            TrainJourney.data_source == "NJT",
                        )
                    )
                    journey = await session.scalar(stmt)

                    if journey and journey.scheduled_departure:
                        # Ensure timezone-aware comparison
                        scheduled_tz = ensure_timezone_aware(
                            journey.scheduled_departure
                        )
                        current_time = now_et()

                        logger.debug(
                            "comparing_datetimes",
                            train_id=train_id,
                            scheduled_naive=journey.scheduled_departure,
                            scheduled_aware=scheduled_tz,
                            current_time=current_time,
                            scheduled_has_tz=journey.scheduled_departure.tzinfo
                            is not None,
                        )

                        if scheduled_tz > current_time:
                            # Schedule collection at departure time
                            job_id = (
                                f"initial_collection_{train_id}_{journey.journey_date}"
                            )

                            self.scheduler.add_job(
                                self.collect_journey,
                                trigger=DateTrigger(run_date=scheduled_tz),
                                args=[train_id, journey.journey_date],
                                id=job_id,
                                name=f"Initial collection for {train_id}",
                                replace_existing=True,
                            )

                            logger.info(
                                "scheduled_initial_collection",
                                train_id=train_id,
                                departure_time=(
                                    scheduled_tz.isoformat() if scheduled_tz else None
                                ),
                            )

    async def schedule_njt_batch_collection(
        self, discovery_result: dict[str, Any]
    ) -> None:
        """Schedule batch collection for all discovered NJ Transit trains.

        Args:
            discovery_result: Result from train discovery containing all train IDs
        """
        if _njt_stop_list_quota_latched("njt_batch_collection"):
            return

        # Collect all train IDs from all stations
        all_train_ids = []
        for station_result in discovery_result.get("station_results", {}).values():
            # Get ALL train IDs from this station
            all_train_ids.extend(station_result.get("all_train_ids", []))

        if not all_train_ids:
            logger.debug("no_njt_trains_to_schedule")
            return

        # Remove duplicates (trains can appear at multiple stations)
        unique_train_ids = list(set(all_train_ids))

        logger.debug(
            "processing_njt_trains_for_collection",
            total_trains=len(all_train_ids),
            unique_trains=len(unique_train_ids),
        )

        # Filter trains that need collection
        trains_to_collect = []
        current_date = now_et().date()

        async with get_session() as session:
            for train_id in unique_train_ids:
                stmt = select(TrainJourney).where(
                    and_(
                        TrainJourney.train_id == train_id,
                        TrainJourney.journey_date == current_date,
                        TrainJourney.data_source == "NJT",
                    )
                )
                journey = await session.scalar(stmt)

                if journey:
                    # Skip expired, completed, or cancelled trains
                    if (
                        journey.is_expired
                        or journey.is_completed
                        or journey.is_cancelled
                    ):
                        continue

                    # Collect if no complete journey data or data is stale (>15 minutes)
                    needs_collection = (
                        not journey.has_complete_journey
                        or journey.last_updated_at is None
                        or safe_datetime_subtract(
                            now_et(), ensure_timezone_aware(journey.last_updated_at)
                        ).total_seconds()
                        > 900
                    )

                    if needs_collection:
                        trains_to_collect.append(train_id)
                    else:
                        logger.debug(
                            "njt_journey_recently_updated",
                            train_id=train_id,
                            last_updated=(
                                ensure_timezone_aware(
                                    journey.last_updated_at
                                ).isoformat()
                                if journey.last_updated_at
                                else None
                            ),
                        )

        if not trains_to_collect:
            logger.info(
                "no_njt_trains_need_collection", checked_count=len(unique_train_ids)
            )
            return

        # Schedule immediate batch collection
        job_id = f"njt_batch_collection_{now_et().isoformat()}"
        run_time = now_et() + timedelta(seconds=5)

        self.scheduler.add_job(
            self.collect_njt_journeys_batch,
            trigger=DateTrigger(run_date=run_time),
            args=[trains_to_collect, current_date],
            id=job_id,
            name=f"NJT batch collection ({len(trains_to_collect)} trains)",
            replace_existing=True,
            max_instances=1,
        )

        logger.info(
            "scheduled_njt_batch_collection",
            train_count=len(trains_to_collect),
            job_id=job_id,
            run_time=run_time.isoformat(),
        )

    async def schedule_amtrak_journey_collections(self, train_ids: list[str]) -> None:
        """Schedule journey collection for discovered Amtrak trains using batch processing.

        Args:
            train_ids: List of Amtrak train IDs to collect
        """
        if not train_ids:
            logger.debug("no_amtrak_trains_to_schedule")
            return

        # Process train IDs and create a deduplicated set based on train number
        unique_trains = {}
        for train_id in train_ids:
            train_num = train_id.split("-")[0] if "-" in train_id else train_id
            internal_train_id = f"A{train_num}"
            # Keep the first occurrence of each train number
            if internal_train_id not in unique_trains:
                unique_trains[internal_train_id] = train_id

        logger.debug(
            "deduplicating_amtrak_trains",
            original_count=len(train_ids),
            deduplicated_count=len(unique_trains),
        )

        # Filter out trains that already have OBSERVED journeys.
        # SCHEDULED trains still need collection to promote them to OBSERVED.
        trains_to_collect = []
        current_date = now_et().date()

        async with get_session() as session:
            for internal_train_id, original_train_id in unique_trains.items():
                # Check if journey already exists
                stmt = select(TrainJourney).where(
                    and_(
                        TrainJourney.train_id == internal_train_id,
                        TrainJourney.journey_date == current_date,
                        TrainJourney.data_source == "AMTRAK",
                    )
                )
                existing_journey = await session.scalar(stmt)

                if not existing_journey:
                    trains_to_collect.append(original_train_id)
                elif existing_journey.observation_type == "SCHEDULED":
                    # SCHEDULED trains need collection to promote to OBSERVED
                    trains_to_collect.append(original_train_id)
                    logger.debug(
                        "amtrak_scheduled_needs_promotion",
                        train_id=original_train_id,
                        internal_id=internal_train_id,
                    )
                elif existing_journey.is_expired and not existing_journey.is_completed:
                    # The train is present in the live feed (that's how it
                    # entered unique_trains), so a prior expiry was transient
                    # (feed gap). Re-collect so the collector clears
                    # is_expired (issue #1500) — JIT cannot do it:
                    # needs_refresh() blocks expired rows, so without this
                    # hook a wrongly-expired train with no Live Activity
                    # stays frozen for the rest of its run. Completed rows
                    # are excluded: their run is finalized and re-collection
                    # could only overwrite recorded history.
                    trains_to_collect.append(original_train_id)
                    logger.info(
                        "amtrak_expired_reobserved_requeued",
                        train_id=original_train_id,
                        internal_id=internal_train_id,
                    )
                else:
                    logger.debug(
                        "amtrak_journey_already_observed",
                        train_id=original_train_id,
                        internal_id=internal_train_id,
                    )

        if not trains_to_collect:
            logger.debug("no_new_amtrak_trains_to_collect")
            return

        # Create single batch collection job
        batch_job_id = f"amtrak_batch_collection_{current_date}"
        existing_batch_job = self.scheduler.get_job(batch_job_id)

        if not existing_batch_job:
            # Schedule batch collection with minimal delay
            run_time = now_et() + timedelta(seconds=5)

            self.scheduler.add_job(
                self.collect_all_amtrak_journeys_batch,
                trigger=DateTrigger(run_date=run_time),
                args=[trains_to_collect],
                id=batch_job_id,
                name=f"Amtrak batch collection ({len(trains_to_collect)} trains)",
                replace_existing=True,
                max_instances=1,
            )

            logger.info(
                "scheduled_amtrak_batch_collection",
                train_count=len(trains_to_collect),
                job_id=batch_job_id,
                run_time=run_time.isoformat(),
            )
        else:
            logger.debug(
                "amtrak_batch_collection_already_scheduled",
                job_id=batch_job_id,
                train_count=len(trains_to_collect),
            )

    async def collect_amtrak_journey(self, amtrak_train_id: str) -> None:
        """Collect journey data for a specific Amtrak train.

        NOTE: This method is deprecated in favor of batch processing via
        collect_all_amtrak_journeys_batch(). Individual collection is less
        efficient due to redundant API calls.

        Args:
            amtrak_train_id: Amtrak train ID (e.g., "2150-4")
        """
        task_id = f"amtrak_journey_{amtrak_train_id}_{now_et().isoformat()}"

        try:
            logger.info("collecting_amtrak_journey", train_id=amtrak_train_id)

            # Track running task
            task = asyncio.current_task()
            if task:
                self._running_tasks[task_id] = task

            # Import and collect journey data using Amtrak collector
            from trackrat.collectors.amtrak.journey import AmtrakJourneyCollector

            collector = AmtrakJourneyCollector()
            journey = await collector.collect_journey(amtrak_train_id)

            if journey:
                logger.info(
                    "amtrak_journey_collection_completed",
                    train_id=amtrak_train_id,
                    internal_id=journey.train_id,
                    stops_count=journey.stops_count,
                )
            else:
                logger.error(
                    "amtrak_journey_collection_failed",
                    train_id=amtrak_train_id,
                    error="Collection returned None",
                )

        except Exception as e:
            logger.error(
                "amtrak_journey_collection_error",
                train_id=amtrak_train_id,
                error=str(e),
                error_type=type(e).__name__,
            )
        finally:
            # Remove from running tasks
            self._running_tasks.pop(task_id, None)

    async def cleanup_conflicting_amtrak_jobs(self) -> None:
        """Clean up any conflicting Amtrak collection jobs with inconsistent IDs."""
        current_date = now_et().date()
        jobs_to_remove = []

        # Find jobs with old ID format that might conflict
        for job in self.scheduler.get_jobs():
            if job.id.startswith("amtrak_collection_") and str(current_date) in job.id:
                # Check if this uses the old format (train-instance_date instead of internal_date)
                id_parts = job.id.split("amtrak_collection_")[1].split("_")
                if len(id_parts) > 0 and "-" in id_parts[0]:
                    # This is an old-format job ID, mark for removal
                    jobs_to_remove.append(job.id)

        # Remove conflicting jobs
        for job_id in jobs_to_remove:
            try:
                self.scheduler.remove_job(job_id)
                logger.info("removed_conflicting_amtrak_job", job_id=job_id)
            except Exception as e:
                logger.warning(
                    "failed_to_remove_conflicting_job", job_id=job_id, error=str(e)
                )

    async def collect_all_amtrak_journeys_batch(self, train_ids: list[str]) -> None:
        """Collect journey data for all Amtrak trains in a single batch operation.

        This method replaces the individual train collection approach with efficient
        batch processing to minimize API calls and improve performance.

        Args:
            train_ids: List of Amtrak train IDs to collect
        """
        if not train_ids:
            logger.info("no_amtrak_trains_to_collect")
            return

        # Process train IDs and create a deduplicated set based on train number
        unique_trains = {}
        for train_id in train_ids:
            train_num = train_id.split("-")[0] if "-" in train_id else train_id
            internal_train_id = f"A{train_num}"
            # Keep the first occurrence of each train number
            if internal_train_id not in unique_trains:
                unique_trains[internal_train_id] = train_id

        logger.info(
            "starting_amtrak_batch_collection",
            original_count=len(train_ids),
            deduplicated_count=len(unique_trains),
            train_ids=list(unique_trains.keys()),
        )

        # Import here to avoid circular imports
        from trackrat.collectors.amtrak.client import (
            AmtrakClient,
            AmtrakCooldownError,
        )

        try:
            # Make single API call to get all train data
            async with AmtrakClient() as client:
                all_trains_data = await client.get_all_trains()

            logger.info(
                "amtrak_batch_api_call_completed",
                stations_count=len(all_trains_data),
                total_trains=sum(len(trains) for trains in all_trains_data.values()),
            )

            # Create a lookup map of train ID -> train data for efficient access
            train_data_map = {}
            for train_list in all_trains_data.values():
                for train_data in train_list:
                    train_data_map[train_data.trainID] = train_data

            # Filter to only trains we're interested in
            target_trains = []
            for internal_id, original_id in unique_trains.items():
                if original_id in train_data_map:
                    target_trains.append(
                        (internal_id, original_id, train_data_map[original_id])
                    )
                else:
                    logger.warning(
                        "amtrak_train_not_found_in_api",
                        internal_id=internal_id,
                        original_id=original_id,
                    )

            logger.info("amtrak_trains_found_for_collection", count=len(target_trains))

            # Process trains sequentially for consistent performance
            # This eliminates all database transaction conflicts
            all_results: list[Any] = []

            for i, (internal_id, original_id, train_data) in enumerate(target_trains):
                logger.debug(
                    "processing_amtrak_train_sequential",
                    train_number=i + 1,
                    total_trains=len(target_trains),
                    internal_id=internal_id,
                )

                try:
                    # Process each train sequentially
                    await self._collect_single_amtrak_journey_from_data(
                        internal_id, original_id, train_data
                    )
                    all_results.append(True)  # Success marker
                except Exception as e:
                    all_results.append(e)
                    logger.error(
                        "amtrak_sequential_collection_failed",
                        internal_id=internal_id,
                        error=str(e),
                        error_type=type(e).__name__,
                    )

                # Small delay between trains to be gentle on the database
                if i < len(target_trains) - 1:
                    await asyncio.sleep(0.05)

            # Process results
            results = all_results

            # Log results
            if results:
                success_count = 0
                error_count = 0
                for i, result in enumerate(results):
                    if isinstance(result, Exception):
                        error_count += 1
                        internal_id = target_trains[i][0]
                        logger.error(
                            "amtrak_batch_collection_task_failed",
                            internal_id=internal_id,
                            error=str(result),
                            error_type=type(result).__name__,
                        )
                    else:
                        success_count += 1

                logger.info(
                    "amtrak_batch_collection_completed",
                    total_trains=len(target_trains),
                    success_count=success_count,
                    error_count=error_count,
                )
            else:
                logger.warning("no_valid_amtrak_trains_found_for_collection")

        except AmtrakCooldownError as e:
            logger.warning(
                "amtrak_batch_collection_skipped_cooldown",
                error=str(e),
                train_count=len(unique_trains),
            )
        except Exception as e:
            logger.error(
                "amtrak_batch_collection_failed",
                error=str(e),
                error_type=type(e).__name__,
                train_count=len(unique_trains),
            )

    async def _collect_single_amtrak_journey_from_data(
        self, internal_train_id: str, original_train_id: str, train_data: Any
    ) -> None:
        """Collect a single Amtrak journey using pre-fetched train data.

        Args:
            internal_train_id: Internal train ID (e.g., "A2150")
            original_train_id: Original Amtrak train ID (e.g., "2150-4")
            train_data: Pre-fetched AmtrakTrainData object
        """
        from trackrat.utils.locks import with_train_lock
        from trackrat.utils.time import now_et

        journey_date = now_et().date().isoformat()

        try:
            # Use the same locking mechanism as individual collection
            result = await with_train_lock(
                internal_train_id,
                journey_date,
                self._collect_journey_from_data_locked,
                train_data,
            )

            if result:
                logger.info(
                    "amtrak_batch_journey_collected",
                    internal_id=internal_train_id,
                    original_id=original_train_id,
                    stops_count=result.stops_count,
                )
            else:
                logger.warning(
                    "amtrak_batch_journey_collection_failed",
                    internal_id=internal_train_id,
                    original_id=original_train_id,
                )

        except Exception as e:
            logger.error(
                "amtrak_batch_journey_collection_error",
                internal_id=internal_train_id,
                original_id=original_train_id,
                error=str(e),
                error_type=type(e).__name__,
            )

    async def _collect_journey_from_data_locked(
        self, train_data: Any
    ) -> "TrainJourney | None":
        """Collect journey from pre-fetched data with locking applied.

        Args:
            train_data: Pre-fetched AmtrakTrainData object

        Returns:
            TrainJourney object if successful, None if failed
        """
        from trackrat.db.engine import get_session

        # Sequential processing eliminates most concurrency issues, so simpler retry logic
        try:
            async with get_session() as session:
                from trackrat.collectors.amtrak.journey import AmtrakJourneyCollector

                collector = AmtrakJourneyCollector()
                # Use the collector's conversion method directly with pre-fetched data
                journey = await collector._convert_to_journey(session, train_data)
                if journey:
                    await session.commit()
                    return journey
                return None
        except Exception as e:
            logger.error(
                "journey_conversion_locked_failed",
                error=str(e),
                error_type=type(e).__name__,
            )
            return None

    async def _collect_single_njt_journey_safe(
        self, train_id: str, journey_date: date | None = None
    ) -> dict[str, Any] | None:
        """Safely collect a single NJT journey.

        Phase 1 (sync): Quick lookup of journey_id to confirm it exists.
        Phase 2 (async): NJT API call with no DB connection held.
        Phase 3 (async): Write via shared collect_journey_details() path,
            which uses merge/preserve semantics (frozen arrivals,
            departure_source non-downgrade, etc.).

        Args:
            train_id: The train ID to collect
            journey_date: The journey date to filter by (defaults to today if not provided)

        Returns:
            Dict with journey info. Keys: success (bool), and optionally
            skipped (bool) + reason (str) for benign no-ops, or
            error (str) for handled failures. None only for genuine errors.
        """
        try:
            from sqlalchemy import and_, select
            from sqlalchemy.orm import sessionmaker

            from trackrat.collectors.njt.client import (
                NJTransitAPIError,
                NJTransitCooldownError,
                NJTransitNullDataError,
                TrainNotFoundError,
            )
            from trackrat.collectors.njt.refresh_outcome import (
                mark_refresh_attempted,
                mark_refresh_failed,
            )
            from trackrat.utils.time import now_et

            if journey_date is None:
                journey_date = now_et().date()

            SyncSession = sessionmaker(self._get_sync_engine())
            with SyncSession() as session:
                stmt = select(
                    TrainJourney.id,
                    TrainJourney.is_expired,
                    TrainJourney.api_error_count,
                ).where(
                    and_(
                        TrainJourney.train_id == train_id,
                        TrainJourney.journey_date == journey_date,
                        TrainJourney.data_source == "NJT",
                    )
                )
                row = session.execute(stmt).first()

            # Connection returned to pool here

            if not row:
                logger.warning("journey_not_found_sync", train_id=train_id)
                return {
                    "train_id": train_id,
                    "success": False,
                    "skipped": True,
                    "reason": "journey_not_found",
                }

            journey_id = row.id
            journey_is_expired = row.is_expired
            journey_api_error_count = row.api_error_count or 0

            if journey_is_expired:
                logger.debug("skipping_expired_train_sync", train_id=train_id)
                return {
                    "train_id": train_id,
                    "success": False,
                    "skipped": True,
                    "reason": "already_expired",
                }

            # ── Phase 2: Call NJT API (no DB connection held) ──
            # Semaphore caps concurrent API calls to prevent overwhelming
            # the NJT API and downstream DB write contention.
            if not self.njt_client:
                logger.error("njt_client_not_initialized", train_id=train_id)
                return None

            try:
                async with self._njt_collection_semaphore:
                    train_data = await self.njt_client.get_train_stop_list(train_id)
            except NJTransitNullDataError:
                # NJT has no stop-list coverage for this train — persistent, not
                # our failure, so no strike (see NJTransitNullDataError). But the
                # freshness clock must still advance or this journey stays at the
                # head of the oldest-first batch forever (issue #1748).
                with SyncSession() as session:
                    journey = session.get(TrainJourney, journey_id)
                    if journey:
                        mark_refresh_attempted(journey)
                        commit_with_retry(session, log_context={"train_id": train_id})

                logger.info(
                    "train_null_data_skipped_sync",
                    train_id=train_id,
                    journey_id=journey_id,
                    api_error_count=journey_api_error_count,
                )
                return {
                    "train_id": train_id,
                    "success": False,
                    "skipped": True,
                    "reason": "no_upstream_data",
                    "expired": False,
                }
            except TrainNotFoundError:
                # Train is genuinely not available — increment error count.
                is_now_expired = False

                with SyncSession() as session:
                    journey = session.get(TrainJourney, journey_id)
                    if journey:
                        is_now_expired = mark_refresh_failed(journey)
                        if is_now_expired:
                            journey.is_expired = True
                            logger.warning(
                                "train_marked_expired_sync",
                                train_id=train_id,
                                journey_id=journey_id,
                                error_count=journey.api_error_count,
                            )
                        commit_with_retry(session, log_context={"train_id": train_id})

                return {
                    "train_id": train_id,
                    "success": False,
                    "error": "Train not found",
                    "expired": is_now_expired,
                }
            except NJTransitAPIError as e:
                # Upstream failed (HTTP error, timeout, non-JSON body). This arm
                # must stay *below* the two subclass arms above, which inherit
                # from it and carry their own semantics.
                #
                # Before issue #1827 this fell through to the generic
                # `except Exception` at the bottom, which logs and returns None
                # while touching neither the freshness clock nor the strike
                # counter. Since the batch is `ORDER BY last_updated_at ASC`,
                # every journey NJT refused stayed at the head of the queue and
                # was re-asked on every 5-minute tick — 100 journeys × 288 ticks
                # = 28,800 wasted calls/day against a 40,000/day quota, while
                # the trains behind them went unrefreshed.
                #
                # Stamp, no strike — same reasoning as the collector's arm in
                # collectors/njt/journey.py: an HTTP error is evidence about
                # NJT, not about this train, and striking would expire every
                # in-flight journey minutes into a provider-wide outage while
                # also priming the shared counter so the next genuine
                # TrainNotFoundError expires on its first occurrence.
                with SyncSession() as session:
                    journey = session.get(TrainJourney, journey_id)
                    if journey:
                        mark_refresh_attempted(journey)
                        commit_with_retry(session, log_context={"train_id": train_id})
                        error_count = journey.api_error_count
                    else:
                        error_count = journey_api_error_count

                # A cooldown or quota skip never called NJT, and repeats for
                # every queued train until it lifts: debug, not warning (#2196).
                log = (
                    logger.debug
                    if isinstance(e, NJTransitCooldownError)
                    else logger.warning
                )
                log(
                    "train_upstream_error_skipped_sync",
                    train_id=train_id,
                    journey_id=journey_id,
                    error_count=error_count,
                    error=str(e) or repr(e),
                    error_type=type(e).__name__,
                )

                return {
                    "train_id": train_id,
                    "success": False,
                    "error": "NJT upstream error",
                    "expired": False,
                }

            if not train_data:
                logger.warning("no_train_data_received_sync", train_id=train_id)
                return None

            # ── Phase 3: Write results via shared async collector path ──
            # Uses the same merge/preserve semantics as the async collector
            # (frozen arrivals, departure_source non-downgrade, etc.) instead
            # of the old DELETE+INSERT that caused lock contention with JIT and
            # destroyed previously captured data.
            from trackrat.collectors.njt.journey import (
                JourneyCollector,
                _journey_eager_options,
            )

            async with get_session() as session:
                load_stmt = (
                    select(TrainJourney)
                    .where(TrainJourney.id == journey_id)
                    .options(*_journey_eager_options())
                    .execution_options(populate_existing=True)
                )
                journey = await session.scalar(load_stmt)
                if not journey:
                    logger.warning(
                        "journey_disappeared_before_write",
                        train_id=train_id,
                        journey_id=journey_id,
                    )
                    return {
                        "train_id": train_id,
                        "success": False,
                        "skipped": True,
                        "reason": "journey_disappeared",
                    }

                collector = JourneyCollector(self.njt_client)
                await collector.collect_journey_details(
                    session,
                    journey,
                    skip_enhancement=True,
                    prefetched_train_data=train_data,
                )
                await session.commit()

            logger.info(
                "journey_collection_completed_sync",
                train_id=train_id,
                journey_id=journey_id,
                stops_count=len(train_data.STOPS),
                is_completed=journey.is_completed,
            )

            return {
                "train_id": train_id,
                "stops_count": len(train_data.STOPS),
                "destination": train_data.DESTINATION,
                "success": True,
                "is_completed": journey.is_completed,
            }

        except Exception as e:
            if _is_postgresql_concurrency_error(e):
                logger.warning(
                    "safe_journey_collection_transient_error",
                    train_id=train_id,
                    error=str(e),
                    error_type=type(e).__name__,
                )
                return {
                    "train_id": train_id,
                    "success": False,
                    "error": "Transient DB error",
                    "retry_needed": True,
                }
            else:
                logger.error(
                    "safe_journey_collection_failed",
                    train_id=train_id,
                    error=str(e),
                    error_type=type(e).__name__,
                )
                return None

    async def collect_njt_journeys_batch(
        self, train_ids: list[str], journey_date: date | None = None
    ) -> None:
        """Collect journey data for multiple NJ Transit trains in batch.

        Args:
            train_ids: List of NJ Transit train IDs to collect
            journey_date: The journey date for these trains (defaults to today)
        """
        if not train_ids:
            logger.info("no_njt_trains_to_collect")
            return

        task_id = f"njt_batch_collection_{now_et().isoformat()}"

        try:
            logger.info(
                "starting_njt_batch_collection",
                train_count=len(train_ids),
                train_ids=train_ids[:10],  # Log first 10 for debugging
            )

            # Track running task
            task = asyncio.current_task()
            if task:
                self._running_tasks[task_id] = task

            # Initialize NJT client if needed
            if not self.njt_client:
                raise RuntimeError("NJTransitClient not initialized")

            # Use synchronous processing to avoid greenlet issues with APScheduler
            # This is similar to the approach used in update_live_activities
            success_count = 0
            error_count = 0

            for i, train_id in enumerate(train_ids):
                try:
                    logger.debug(
                        "collecting_njt_journey",
                        train_id=train_id,
                        progress=f"{i+1}/{len(train_ids)}",
                    )

                    # Process each train in a fresh async context to avoid greenlet issues
                    # This creates a new task for each collection to ensure proper context
                    result = await asyncio.create_task(
                        self._collect_single_njt_journey_safe(train_id, journey_date)
                    )

                    if result:
                        if result.get("retry_needed"):
                            # Database was locked, wait and retry
                            logger.info(
                                "retrying_njt_journey_collection",
                                train_id=train_id,
                                reason="Database locked",
                            )
                            await asyncio.sleep(1.0)  # Wait a bit before retry
                            retry_result = await asyncio.create_task(
                                self._collect_single_njt_journey_safe(
                                    train_id, journey_date
                                )
                            )
                            if retry_result and retry_result.get("success"):
                                success_count += 1
                                logger.debug(
                                    "njt_journey_collected_on_retry",
                                    train_id=train_id,
                                    stops_count=retry_result.get("stops_count", 0),
                                )
                            elif retry_result and retry_result.get("skipped"):
                                logger.debug(
                                    "njt_journey_batch_skipped",
                                    train_id=train_id,
                                    reason=retry_result.get("reason"),
                                )
                            else:
                                error_count += 1
                                logger.warning(
                                    "njt_journey_retry_failed",
                                    train_id=train_id,
                                )
                        elif result.get("success"):
                            success_count += 1
                            logger.debug(
                                "njt_journey_collected",
                                train_id=train_id,
                                stops_count=result.get("stops_count", 0),
                            )
                        elif result.get("skipped"):
                            logger.debug(
                                "njt_journey_batch_skipped",
                                train_id=train_id,
                                reason=result.get("reason"),
                            )
                        else:
                            error_count += 1
                            logger.warning(
                                "njt_journey_collection_error",
                                train_id=train_id,
                                error=result.get("error", "Unknown error"),
                            )
                    else:
                        error_count += 1
                        logger.warning(
                            "njt_journey_not_found",
                            train_id=train_id,
                        )

                    # Small delay between trains to be gentle on the API/database
                    if i < len(train_ids) - 1:
                        await asyncio.sleep(0.1)

                except Exception as e:
                    error_count += 1
                    logger.error(
                        "njt_journey_collection_failed",
                        train_id=train_id,
                        error=str(e),
                        error_type=type(e).__name__,
                        is_client_error="Client not initialized" in str(e),
                    )

            logger.info(
                "njt_batch_collection_completed",
                total_trains=len(train_ids),
                success_count=success_count,
                error_count=error_count,
            )

        except Exception as e:
            logger.error(
                "njt_batch_collection_error",
                error=str(e),
                error_type=type(e).__name__,
                train_count=len(train_ids),
            )
        finally:
            # Remove from running tasks
            self._running_tasks.pop(task_id, None)

    def _calculate_live_activity_content_state(
        self,
        journey: TrainJourney,
        token: LiveActivityToken,
        session: AsyncSession | Any,
    ) -> dict[str, Any]:
        """Calculate Live Activity content state for a specific token's journey segment."""
        import time

        from trackrat.utils.time import calculate_delay, ensure_timezone_aware, now_et

        # Calculate simple progress
        current_stop = None
        next_stop = None
        journey_progress = 0.0
        calculated_delay = 0  # Default delay

        if journey and journey.stops:
            # Sort stops by sequence to ensure proper ordering
            sorted_stops = sorted(journey.stops, key=stop_sequence_sort_key)

            # Find user's origin and destination indices
            origin_index = None
            destination_index = None
            for i, stop in enumerate(sorted_stops):
                if stop.station_code == token.origin_code:
                    origin_index = i
                if stop.station_code == token.destination_code:
                    destination_index = i

            # If we found both, filter stops to user's journey
            if origin_index is not None and destination_index is not None:
                # Filter to only the user's journey segment
                user_journey_stops = sorted_stops[origin_index : destination_index + 1]

                # Enhanced logging for debugging progress calculation differences
                stop_sequence_info = [
                    {
                        "sequence": s.stop_sequence,
                        "code": s.station_code,
                        "name": s.station_name,
                        "departed": s.has_departed_station,
                    }
                    for s in user_journey_stops
                ]

                logger.info(
                    "backend_progress_calculation_debug",
                    train_number=journey.train_id,
                    origin_code=token.origin_code,
                    destination_code=token.destination_code,
                    user_journey_stop_count=len(user_journey_stops),
                    total_stop_count=len(sorted_stops),
                    journey_stops=stop_sequence_info,
                )

                # Calculate progress based on user's journey only (includes destination in denominator)
                total_user_stops = len(user_journey_stops)
                departed_user_stops = sum(
                    1 for stop in user_journey_stops if stop.has_departed_station
                )
                journey_progress = (
                    departed_user_stops / total_user_stops
                    if total_user_stops > 0
                    else 0.0
                )

                logger.info(
                    "backend_progress_calculation_result",
                    train_number=journey.train_id,
                    total_stops=total_user_stops,
                    departed_stops=departed_user_stops,
                    progress=journey_progress,
                    calculation_method="departed_stops / total_stops (includes destination)",
                    note="iOS calculates progress as: departed_stops / (total_stops - 1) excluding destination",
                )

                # Find current and next stops within user's journey
                origin_station = user_journey_stops[0]
                has_departed_origin = origin_station.has_departed_station

                if not has_departed_origin:
                    # Train hasn't left origin yet - determine actual current position
                    # Don't assume train is at origin just because it hasn't departed
                    actual_current_stop = None
                    for stop in sorted_stops:
                        if (
                            journey.data_source == "AMTRAK"
                            and stop.raw_amtrak_status == "Station"
                        ) or (
                            journey.data_source == "NJT"
                            and stop.track
                            and not stop.has_departed_station
                        ):
                            actual_current_stop = stop
                            break

                    # If train is actually at the user's origin, show that
                    if (
                        actual_current_stop
                        and actual_current_stop.station_code == token.origin_code
                    ):
                        current_stop = actual_current_stop
                        next_stop = actual_current_stop
                    else:
                        # Train hasn't reached user's origin yet - show actual location or none
                        current_stop = actual_current_stop
                        next_stop = origin_station
                    logger.debug(
                        "user_journey_before_origin",
                        train_number=journey.train_id,
                        actual_current_stop=(
                            current_stop.station_name if current_stop else "Unknown"
                        ),
                        next_stop_name=(
                            next_stop.station_name if next_stop else "Unknown"
                        ),
                        user_journey_stops=total_user_stops,
                        train_at_origin=actual_current_stop
                        and actual_current_stop.station_code == token.origin_code,
                    )
                else:
                    # Train has departed origin - find progression through journey
                    for i, stop in enumerate(user_journey_stops):
                        if not stop.has_departed_station and i > 0:
                            current_stop = user_journey_stops[i - 1]
                            next_stop = stop
                            # Log the stop sequence for debugging
                            logger.debug(
                                "user_journey_next_stop_found",
                                train_number=journey.train_id,
                                current_stop=current_stop.station_name,
                                current_stop_sequence=current_stop.stop_sequence,
                                next_stop=next_stop.station_name,
                                next_stop_sequence=next_stop.stop_sequence,
                                user_journey_stops=total_user_stops,
                                stop_index=i,
                            )
                            break
            else:
                # Fallback to all stops if we can't find origin/destination
                logger.warning(
                    "origin_destination_not_found",
                    train_number=journey.train_id,
                    origin_code=token.origin_code,
                    destination_code=token.destination_code,
                    available_stops=[s.station_code for s in sorted_stops],
                )
                total_stops = len(sorted_stops)
                departed_stops = sum(
                    1 for stop in sorted_stops if stop.has_departed_station
                )
                journey_progress = (
                    departed_stops / total_stops if total_stops > 0 else 0.0
                )

        # Calculate delay from stops (similar to API logic)
        if journey and journey.stops:
            # Find the most recent departed stop with timing info
            stops_for_delay = (
                sorted_stops
                if "sorted_stops" in locals()
                else sorted(journey.stops, key=stop_sequence_sort_key)
            )
            for stop in reversed(stops_for_delay):
                if stop.has_departed_station:
                    if stop.actual_departure and stop.scheduled_departure:
                        calculated_delay = calculate_delay(
                            stop.scheduled_departure, stop.actual_departure
                        )
                        break
                    elif stop.actual_arrival and stop.scheduled_arrival:
                        calculated_delay = calculate_delay(
                            stop.scheduled_arrival, stop.actual_arrival
                        )
                        break

        # Determine if train has departed from user's origin
        has_train_departed = False
        scheduled_departure_time = None
        scheduled_arrival_time = None
        next_stop_arrival_time = None

        # Find the user's origin and destination stops
        origin_stop = None
        destination_stop = None

        # Use sorted_stops if available, otherwise sort journey.stops
        stops_to_check = (
            sorted_stops
            if "sorted_stops" in locals()
            else (
                sorted(journey.stops, key=stop_sequence_sort_key)
                if journey and journey.stops
                else []
            )
        )

        for stop in stops_to_check:
            if stop.station_code == token.origin_code:
                origin_stop = stop
                # NJT inversion correction (issue #1504): at NJT intermediate
                # stops the raw updated_departure is the immutable schedule
                # (DEP_TIME) while the live delayed estimate sits in
                # updated_arrival (TIME). Reading updated_departure directly
                # pushed the schedule to the lock screen, so a delayed train
                # rendered as on time. The user's boarding stop is never the
                # journey terminal here (they board to travel onward), so the
                # intermediate-stop max() semantics apply.
                eff_arrival, eff_departure = effective_njt_updated_times(
                    stop, journey.data_source if journey else None
                )
                # Convert to ISO8601 string for iOS
                dep_time = eff_departure or eff_arrival or stop.scheduled_departure
                scheduled_departure_time = dep_time.isoformat() if dep_time else None
                # Check if departed

                # Use has_departed_station as authoritative source
                if stop.has_departed_station:
                    has_train_departed = True
                elif dep_time:
                    # Infer departure from the best-known (delay-aware)
                    # departure estimate, not the raw schedule — wall-clock
                    # passing the *scheduled* time on a delayed train showed
                    # "departed on time" while it was still at the platform.
                    best_departure = ensure_timezone_aware(dep_time)
                    current_time = now_et()
                    if best_departure < current_time:
                        has_train_departed = True
            if stop.station_code == token.destination_code:
                destination_stop = stop
                # Convert to ISO8601 string for iOS
                arr_time = stop.updated_arrival or stop.scheduled_arrival
                scheduled_arrival_time = arr_time.isoformat() if arr_time else None

        # Get next stop arrival time
        if next_stop:
            # Convert to ISO8601 string for iOS
            next_arr_time = next_stop.updated_arrival or next_stop.scheduled_arrival
            next_stop_arrival_time = (
                next_arr_time.isoformat() if next_arr_time else None
            )

        # Determine status based on user's journey context
        if not has_train_departed:
            # Train hasn't left user's origin yet
            if current_stop and current_stop.station_code == token.origin_code:
                # Train is at user's origin
                if current_stop.track:
                    journey_status = "BOARDING"
                else:
                    journey_status = "ARRIVED_AT_ORIGIN"
            else:
                # Train hasn't reached user's origin yet
                journey_status = "NOT_DEPARTED"
        else:
            # Train has departed user's origin
            if journey and journey.is_cancelled:
                journey_status = "CANCELLED"
            elif journey and journey.is_completed:
                journey_status = "COMPLETED"
            else:
                journey_status = "EN ROUTE"

        # Create content state with all required fields
        content_state = {
            "status": journey_status,
            "track": (origin_stop.track if origin_stop and origin_stop.track else None),
            "currentStopName": (
                current_stop.station_name if current_stop else "Unknown"
            ),
            "nextStopName": next_stop.station_name if next_stop else None,
            "nextStopCode": next_stop.station_code if next_stop else None,
            "delayMinutes": calculated_delay,
            "journeyProgress": journey_progress,
            "dataTimestamp": int(time.time()),  # Unix timestamp for data freshness
            # New fields for enhanced Live Activity display
            "scheduledDepartureTime": scheduled_departure_time,
            "scheduledArrivalTime": scheduled_arrival_time,
            "nextStopArrivalTime": next_stop_arrival_time,
            "hasTrainDeparted": has_train_departed,
            "originStationCode": token.origin_code,
            "destinationStationCode": token.destination_code,
        }

        # Enhanced debug logging for Live Activity payload
        logger.info(
            "live_activity_content_state_detailed",
            train_number=journey.train_id,
            # Progress tracking
            journey_progress=journey_progress,
            user_journey_stops=(
                len(user_journey_stops) if "user_journey_stops" in locals() else "N/A"
            ),
            # Departure/arrival data
            has_departed=has_train_departed,
            scheduled_departure_time=scheduled_departure_time,
            scheduled_arrival_time=scheduled_arrival_time,
            next_stop_arrival_time=next_stop_arrival_time,
            # Current state
            current_stop=(current_stop.station_name if current_stop else None),
            current_stop_code=(current_stop.station_code if current_stop else None),
            next_stop=next_stop.station_name if next_stop else None,
            next_stop_code=next_stop.station_code if next_stop else None,
            # Track and status
            track=content_state.get("track"),
            status=content_state.get("status"),
            delay_minutes=content_state.get("delayMinutes"),
            # User journey
            origin_code=token.origin_code,
            destination_code=token.destination_code,
            # Data validation
            has_origin_stop=origin_stop is not None,
            has_destination_stop=destination_stop is not None,
            # Full payload for debugging
            full_content_state=content_state,
        )

        return content_state

    async def cleanup_expired_live_activity_tokens(self) -> None:
        """Clean up expired Live Activity tokens by marking them as inactive."""

        # Define the actual work as a nested function for freshness checking
        async def do_cleanup_work() -> None:
            try:
                logger.info("starting_live_activity_token_cleanup")

                # Use sync database access for consistency with other scheduler methods
                from sqlalchemy import update
                from sqlalchemy.orm import sessionmaker

                SyncSession = sessionmaker(self._get_sync_engine())

                with SyncSession() as session:
                    # Find expired tokens that are still active
                    current_time = now_et()

                    # Update expired tokens to inactive
                    result = cast(
                        CursorResult[tuple[()]],
                        session.execute(
                            update(LiveActivityToken)
                            .where(
                                and_(
                                    LiveActivityToken.is_active.is_(True),
                                    LiveActivityToken.expires_at <= current_time,
                                )
                            )
                            .values(is_active=False)
                        ),
                    )

                    session.commit()

                    cleaned_count = result.rowcount or 0
                    logger.info(
                        "live_activity_token_cleanup_completed",
                        tokens_cleaned=cleaned_count,
                        cutoff_time=current_time.isoformat(),
                    )

            except Exception as e:
                logger.error(
                    "live_activity_token_cleanup_failed",
                    error=str(e),
                    error_type=type(e).__name__,
                )
                # Re-raise so run_with_freshness_check records a failed run
                # instead of bumping last_successful_run (issue #1507, same
                # pattern as retention_cleanup).
                raise

        # Use freshness check to prevent duplicate runs across replicas
        # This runs daily, so use a 23-hour minimum interval
        async with get_session() as db:
            safe_interval = calculate_safe_interval(24 * 60)  # 24 hours in minutes

            executed = await run_with_freshness_check(
                db=db,
                task_name="live_activity_token_cleanup",
                minimum_interval_seconds=safe_interval,
                task_func=do_cleanup_work,
            )

            if not executed:
                logger.debug("live_activity_token_cleanup_skipped_still_fresh")

    async def cleanup_old_locks(self) -> None:
        """Clean up old train locks to prevent memory leaks.

        This runs daily to remove locks for past journey dates that are no longer needed.
        """
        try:
            from trackrat.utils.locks import get_lock_manager

            lock_manager = get_lock_manager()
            removed_count = await lock_manager.cleanup_old_locks()

            logger.info(
                "lock_manager_cleanup_completed",
                removed_count=removed_count,
                status=lock_manager.get_status(),
            )
        except Exception as e:
            logger.error(
                "lock_manager_cleanup_failed",
                error=str(e),
                error_type=type(e).__name__,
            )

    async def retention_cleanup(self) -> None:
        """Delete old train journey data and auxiliary records.

        Deletes train_journeys older than retention_days (cascading to
        journey_progress and station_dwell_times via ON DELETE CASCADE;
        journey_stops and segment_transit_times are partitioned by month
        (issue #1343) and are instead reclaimed by dropping whole aged-out
        partitions — see phase 5). Also prunes discovery_runs,
        validation_results, inactive service_alerts that haven't been
        refreshed by the collector, and stale subscription-less device
        registrations (phase 6).
        """
        settings = get_settings()
        cutoff_days = settings.retention_days
        subway_cutoff_days = settings.subway_retention_days
        device_cutoff_days = settings.device_registration_retention_days

        async def do_retention_work() -> None:
            batch_size = 1000
            total_journeys = 0
            total_discovery = 0
            total_validation = 0
            total_service_alerts = 0
            total_devices = 0
            partitions_dropped: dict[str, list[str]] = {}

            try:
                logger.info(
                    "starting_retention_cleanup",
                    cutoff_days=cutoff_days,
                    subway_cutoff_days=subway_cutoff_days,
                )

                # Phase 0: top up the rolling partition window for
                # journey_stops / segment_transit_times so upcoming writes
                # (including schedule-generated future journeys) always have
                # a partition to land in. Idempotent. Isolated: phases 1-5
                # don't depend on it, so a failure here is re-raised only after
                # they run — one bad partition must not halt all retention
                # (issue #1877). Retried on a lock timeout or deadlock: the
                # top-up re-reads its state each pass, and the backoff spans
                # more than the 55s statement_timeout, so a long reader
                # holding journey_stops finishes between attempts (#1920).
                topup_error: Exception | None = None
                try:
                    async with get_session() as db:
                        await retry_on_deadlock(
                            db,
                            lambda: ensure_future_partitions(db),
                            max_attempts=PARTITION_TOPUP_MAX_ATTEMPTS,
                            base_delay=PARTITION_TOPUP_RETRY_BASE_DELAY,
                        )
                except Exception as e:
                    topup_error = e
                    logger.error(
                        "retention_partition_topup_failed",
                        error=str(e),
                        error_type=type(e).__name__,
                    )

                # Phase 1: Delete old train_journeys in batches.
                # SUBWAY uses a shorter retention window than other providers: it
                # is the highest-volume data source (~70% of journey storage) and
                # is real-time / frequency-based, so old subway journeys have little
                # analytical value. The per-provider cutoff is applied via a CASE
                # so the batched subquery shape (and its index usage) is unchanged.
                # Deletes cascade to journey_stops / segment_transit_times /
                # station_dwell_times / journey_progress / journey_snapshots via
                # ON DELETE CASCADE.
                while True:
                    async with get_session() as db:
                        result = cast(
                            CursorResult[tuple[()]],
                            await db.execute(
                                text(
                                    "DELETE FROM train_journeys "
                                    "WHERE id IN ("
                                    "  SELECT id FROM train_journeys "
                                    "  WHERE journey_date < CURRENT_DATE - make_interval(days => "
                                    "    CASE WHEN data_source = 'SUBWAY' "
                                    "         THEN CAST(:subway_days AS int) "
                                    "         ELSE CAST(:days AS int) END"
                                    "  ) "
                                    "  LIMIT :batch_size"
                                    ")"
                                ),
                                {
                                    "days": cutoff_days,
                                    "subway_days": subway_cutoff_days,
                                    "batch_size": batch_size,
                                },
                            ),
                        )
                        deleted = result.rowcount or 0
                    total_journeys += deleted
                    if deleted < batch_size:
                        break

                # Phase 2: Delete old discovery_runs in batches
                while True:
                    async with get_session() as db:
                        result = cast(
                            CursorResult[tuple[()]],
                            await db.execute(
                                text(
                                    "DELETE FROM discovery_runs "
                                    "WHERE id IN ("
                                    "  SELECT id FROM discovery_runs "
                                    "  WHERE run_at < NOW() - make_interval(days => CAST(:days AS int))"
                                    "  LIMIT :batch_size"
                                    ")"
                                ),
                                {"days": cutoff_days, "batch_size": batch_size},
                            ),
                        )
                        deleted = result.rowcount or 0
                    total_discovery += deleted
                    if deleted < batch_size:
                        break

                # Phase 3: Delete old validation_results in batches
                while True:
                    async with get_session() as db:
                        result = cast(
                            CursorResult[tuple[()]],
                            await db.execute(
                                text(
                                    "DELETE FROM validation_results "
                                    "WHERE id IN ("
                                    "  SELECT id FROM validation_results "
                                    "  WHERE run_at < NOW() - make_interval(days => CAST(:days AS int))"
                                    "  LIMIT :batch_size"
                                    ")"
                                ),
                                {"days": cutoff_days, "batch_size": batch_size},
                            ),
                        )
                        deleted = result.rowcount or 0
                    total_validation += deleted
                    if deleted < batch_size:
                        break

                # Phase 4: Delete old inactive service_alerts in batches.
                # Active alerts are kept regardless of age — the collector
                # marks alerts inactive when they disappear from the feed,
                # so this prunes long-resolved alerts the collector has
                # stopped refreshing.
                while True:
                    async with get_session() as db:
                        result = cast(
                            CursorResult[tuple[()]],
                            await db.execute(
                                text(
                                    "DELETE FROM service_alerts "
                                    "WHERE id IN ("
                                    "  SELECT id FROM service_alerts "
                                    "  WHERE is_active = false "
                                    "    AND updated_at < NOW() - make_interval(days => CAST(:days AS int))"
                                    "  LIMIT :batch_size"
                                    ")"
                                ),
                                {"days": cutoff_days, "batch_size": batch_size},
                            ),
                        )
                        deleted = result.rowcount or 0
                    total_service_alerts += deleted
                    if deleted < batch_size:
                        break

                # Phase 5: Drop journey_stops / segment_transit_times
                # partitions that are entirely older than cutoff_days. Uses
                # the general (longer) cutoff, not SUBWAY's shorter one,
                # because a monthly partition mixes rows from every data
                # source — dropping it early would discard non-SUBWAY rows
                # still inside their retention window. SUBWAY rows within a
                # not-yet-dropped partition are still pruned granularly by
                # phase 1's cascade delete; the partition catches up once
                # fully aged out. DROP TABLE is instant and returns space to
                # the filesystem immediately, unlike DELETE + autovacuum.
                cutoff_date = date.today() - timedelta(days=cutoff_days)
                async with get_session() as db:
                    partitions_dropped = await drop_old_partitions(db, cutoff_date)

                # Phase 6: Delete device registrations with no alert
                # subscriptions that haven't re-registered within
                # device_cutoff_days (issue #1858). Hundreds of rows, so a
                # single statement; route_preferences cascade.
                async with get_session() as db:
                    total_devices = await prune_stale_device_registrations(
                        db, device_cutoff_days
                    )

                if topup_error is not None:
                    raise topup_error

                logger.info(
                    "retention_cleanup_completed",
                    cutoff_days=cutoff_days,
                    journeys_deleted=total_journeys,
                    discovery_runs_deleted=total_discovery,
                    validation_results_deleted=total_validation,
                    service_alerts_deleted=total_service_alerts,
                    partitions_dropped=partitions_dropped,
                    device_cutoff_days=device_cutoff_days,
                    stale_device_registrations_deleted=total_devices,
                )

            except Exception as e:
                logger.error(
                    "retention_cleanup_failed",
                    error=str(e),
                    error_type=type(e).__name__,
                    journeys_deleted_so_far=total_journeys,
                    discovery_runs_deleted_so_far=total_discovery,
                    validation_results_deleted_so_far=total_validation,
                    service_alerts_deleted_so_far=total_service_alerts,
                    partitions_dropped_so_far=partitions_dropped,
                    stale_device_registrations_deleted_so_far=total_devices,
                )
                # Re-raise so run_with_freshness_check records this as a failed
                # run. Swallowing it here let a failed cleanup masquerade as a
                # success: the freshness wrapper only updates last_successful_run
                # when task_func returns without raising, so every failure was
                # bumping the timestamp — masking the failure in
                # scheduler_task_runs and skipping the next scheduled run as
                # "still fresh" for ~21h.
                raise

        async with get_session() as db:
            safe_interval = calculate_safe_interval(24 * 60)

            executed = await run_with_freshness_check(
                db=db,
                task_name="retention_cleanup",
                minimum_interval_seconds=safe_interval,
                task_func=do_retention_work,
            )

            if not executed:
                logger.debug("retention_cleanup_skipped_still_fresh")

    async def backfill_legacy_partitions(self) -> None:
        """One-time #1343 backfill: copy the recent retention window from the
        `*_legacy` tables (renamed by migration 03db10760b28) into the new
        partitioned tables, in bounded batches newest-first, then drop each
        legacy table once its copy completes.

        Restores read-continuity for route history / congestion / segment
        analytics after the partition cutover, and reclaims the ~33 GB in one
        `DROP TABLE` instead of over a 60-day cascade drain. Idempotent and
        resumable via `partition_backfill_state`; a cheap no-op once the legacy
        tables are gone. Coordinated across replicas by the freshness check so
        only one runner advances the cursor per interval (segment rows have no
        unique key, so concurrent runners could otherwise duplicate).
        """
        settings = get_settings()

        async def do_backfill_work() -> None:
            cutoff_date = date.today() - timedelta(days=settings.retention_days)
            async with get_session() as db:
                summary = await run_legacy_backfill_batches(db, cutoff_date)
                await db.commit()
            if any(v["rows_copied"] or v["completed"] for v in summary.values()):
                logger.info("legacy_partition_backfill_run", summary=summary)

        async with get_session() as db:
            safe_interval = calculate_safe_interval(2)

            executed = await run_with_freshness_check(
                db=db,
                task_name="legacy_partition_backfill",
                minimum_interval_seconds=safe_interval,
                task_func=do_backfill_work,
            )

            if not executed:
                logger.debug("legacy_partition_backfill_skipped_still_fresh")

    # High-churn tables monitored for vacuum/analyze staleness by
    # check_resource_usage. Kept in sync with the tables tuned by migration
    # fd85e7f3abb3 (autovacuum_vacuum_cost_limit / scale_factor overrides).
    VACUUM_MONITORED_TABLES = (
        "journey_stops",
        "train_journeys",
        "segment_transit_times",
    )

    async def check_resource_usage(self) -> None:
        """Log disk utilization, Postgres database size, and per-table
        vacuum/analyze staleness for the high-churn tables.

        Emits structured log events that Terraform log-based metrics
        (`infra_v2/terraform/metrics.tf`) turn into Cloud Monitoring alerts,
        so disk exhaustion is caught automatically instead of found by
        manually SSHing in and running `df -h` (issue #1344).

        **Both** filesystems are reported: `settings.data_disk_path` (the
        mounted persistent disk) and `BOOT_DISK_PATH`. Only the first was
        checked until issue #1826, which is how the boot disk filled on
        2026-09-01 and stayed full for 19 days with no alert — the data disk
        was healthy throughout, so `/metrics` reported
        `system_disk_usage_percent 57.5` while `/` sat at 100%.

        Note that this task's own reporting path runs through the logs the
        full disk breaks, so it cannot be the only defence: the
        "Application Logs Absent" policy in `monitoring.tf` alerts on these
        metrics going silent, whatever the cause.

        The vacuum-staleness check exists because `journey_stops` (35M+ rows,
        updated continuously by every 4-min GTFS-RT collector) was found with
        zero completed vacuum/analyze passes in its lifetime, causing a stale
        visibility map and a ~34% query slowdown that surfaced as production
        TimeoutErrors on route-history precompute (issue #1359). Autovacuum
        itself wasn't broken (other tables kept vacuuming fine) — the bloat
        just went undetected until a query started timing out. This check
        surfaces `dead_tuple_ratio_pct` per table so Cloud Monitoring pages
        before that happens again, instead of after.
        """
        settings = get_settings()

        async def do_check_work() -> None:
            disk = get_disk_usage(settings.data_disk_path)
            if disk:
                logger.info(
                    "data_disk_usage_check",
                    usage_percent=disk["usage_percent"],
                    used_gb=disk["used_gb"],
                    total_gb=disk["total_gb"],
                )
            else:
                logger.warning(
                    "data_disk_usage_check_unavailable",
                    path=settings.data_disk_path,
                )

            # Separate event, not an extra label on the one above: the alerts
            # read these metrics as a mean over the window, so folding both
            # filesystems into one series would let a healthy data disk average
            # a full boot disk back under the threshold — which is exactly the
            # shape of the 2026-09-01 miss.
            boot_disk = get_disk_usage(BOOT_DISK_PATH)
            if boot_disk:
                logger.info(
                    "boot_disk_usage_check",
                    usage_percent=boot_disk["usage_percent"],
                    used_gb=boot_disk["used_gb"],
                    total_gb=boot_disk["total_gb"],
                )
            else:
                logger.warning(
                    "boot_disk_usage_check_unavailable",
                    path=BOOT_DISK_PATH,
                )

            async with get_session() as db:
                result = await db.execute(
                    text("SELECT pg_database_size(current_database())")
                )
                size_bytes = result.scalar() or 0
                logger.info(
                    "database_size_check",
                    size_gb=round(size_bytes / (1024**3), 2),
                )

                # journey_stops and segment_transit_times are partitioned
                # (issue #1343): their parent row in pg_stat_user_tables always
                # reports 0 tuples, so matching the parent by name would mask
                # real bloat. Expand each monitored partitioned parent into its
                # child partitions (reported individually, so a single bloated
                # hot month still trips the >30% alert) while non-partitioned
                # tables like train_journeys report themselves. The transient
                # *_legacy tables are excluded — they aren't partitions of a
                # monitored parent and their expected drain-bloat isn't
                # actionable.
                vacuum_result = await db.execute(
                    text("""
                        SELECT relname AS table_name, n_live_tup, n_dead_tup,
                               last_vacuum, last_autovacuum,
                               last_analyze, last_autoanalyze
                        FROM pg_stat_user_tables s
                        WHERE (
                            s.relname = ANY(:table_names)
                            AND s.relid NOT IN (SELECT inhparent FROM pg_inherits)
                        )
                        OR s.relid IN (
                            SELECT i.inhrelid
                            FROM pg_inherits i
                            JOIN pg_class p ON p.oid = i.inhparent
                            WHERE p.relname = ANY(:table_names)
                        )
                        """),
                    {"table_names": list(self.VACUUM_MONITORED_TABLES)},
                )
                for row in vacuum_result.mappings():
                    live = row["n_live_tup"] or 0
                    dead = row["n_dead_tup"] or 0
                    dead_ratio_pct = round(dead / max(live + dead, 1) * 100, 2)
                    logger.info(
                        "table_vacuum_health_check",
                        table_name=row["table_name"],
                        dead_tuple_ratio_pct=dead_ratio_pct,
                        live_tup=live,
                        dead_tup=dead,
                        last_vacuum=(
                            row["last_vacuum"].isoformat()
                            if row["last_vacuum"]
                            else None
                        ),
                        last_autovacuum=(
                            row["last_autovacuum"].isoformat()
                            if row["last_autovacuum"]
                            else None
                        ),
                        last_analyze=(
                            row["last_analyze"].isoformat()
                            if row["last_analyze"]
                            else None
                        ),
                        last_autoanalyze=(
                            row["last_autoanalyze"].isoformat()
                            if row["last_autoanalyze"]
                            else None
                        ),
                    )

        async with get_session() as db:
            safe_interval = calculate_safe_interval(15)

            executed = await run_with_freshness_check(
                db=db,
                task_name="resource_usage_check",
                minimum_interval_seconds=safe_interval,
                task_func=do_check_work,
            )

            if not executed:
                logger.debug("resource_usage_check_skipped_still_fresh")

    # All GTFS feed sources — add new systems here
    GTFS_SOURCES = (
        "NJT",
        "AMTRAK",
        "PATH",
        "PATCO",
        "LIRR",
        "MNR",
        "SUBWAY",
        "METRA",
        "WMATA",
        "BART",
        "MBTA",
        "SEPTA_RR",
        "SEPTA_METRO",
    )

    async def refresh_gtfs_feeds(self) -> None:
        """Refresh GTFS static schedule data for all transit systems.

        This downloads and parses GTFS feeds to enable future date schedule queries.
        The GTFSService handles rate limiting (max once per 24 hours per source).
        """
        task_id = f"gtfs_refresh_{now_et().isoformat()}"

        async def do_gtfs_work() -> None:
            try:
                logger.info("starting_gtfs_feed_refresh")

                # Track running task
                task = asyncio.current_task()
                if task:
                    self._running_tasks[task_id] = task

                from trackrat.services.gtfs import (
                    GTFS_STALE_FEED_HOURS,
                    GTFSRefreshOutcome,
                    GTFSService,
                )

                gtfs_service = GTFSService()

                results: dict[str, GTFSRefreshOutcome] = {}
                async with get_session() as db:
                    active_sources = [
                        s
                        for s in self.GTFS_SOURCES
                        if not self.settings.is_data_source_disabled(s)
                    ]
                    for source in active_sources:
                        outcome = await gtfs_service.refresh_feed(db, source)
                        results[source] = outcome
                        logger.info(
                            f"gtfs_{source.lower()}_refresh_complete",
                            refreshed=outcome.refreshed,
                            outcome=outcome.value,
                        )

                    # The durable check. A source can report a plausible-looking
                    # outcome every night and still be serving a frozen schedule
                    # — SUBWAY and MNR did exactly that for thirteen nights
                    # (issue #1646). Age of the last successful parse is the
                    # only signal that cannot be satisfied by a well-behaved
                    # failure, so it is what alarms.
                    stale = [
                        s
                        for s in await gtfs_service.get_feed_statuses(
                            db, active_sources
                        )
                        if s.is_stale
                    ]

                failed = {s: o.value for s, o in results.items() if o.is_failure}
                per_source: dict[str, Any] = {
                    f"{s.lower()}_refreshed": o.refreshed for s, o in results.items()
                }
                # A declined bundle is not a failure — the agency published next
                # week's feed early and the stored one is still the correct
                # thing to serve (issue #1769) — but it must not read as an
                # ordinary skip either. `{source}_refreshed: false` alone is the
                # indistinguishable-from-routine state that hid #1646, so name
                # it explicitly.
                declined = {
                    s: o.value
                    for s, o in results.items()
                    if o is GTFSRefreshOutcome.SKIPPED_NOT_YET_ACTIVE
                }
                if declined:
                    per_source["declined_sources"] = declined
                if failed or stale:
                    logger.error(
                        "gtfs_feed_refresh_complete",
                        failed_sources=failed,
                        stale_sources={s.data_source: s.age_hours for s in stale},
                        stale_after_hours=GTFS_STALE_FEED_HOURS,
                        **per_source,
                    )
                else:
                    logger.info("gtfs_feed_refresh_complete", **per_source)

            except Exception as e:
                logger.error(
                    "gtfs_feed_refresh_failed",
                    error=str(e),
                    error_type=type(e).__name__,
                )
                # Re-raise so run_with_freshness_check records a failed run
                # instead of bumping last_successful_run (issue #1507, same
                # pattern as retention_cleanup).
                raise
            finally:
                self._running_tasks.pop(task_id, None)

        # Use freshness check to prevent duplicate runs across replicas
        # GTFS refresh has built-in 24hr rate limiting, but add additional protection
        async with get_session() as db:
            safe_interval = calculate_safe_interval(12 * 60)  # 12 hours in minutes

            executed = await run_with_freshness_check(
                db=db,
                task_name="gtfs_feed_refresh",
                minimum_interval_seconds=safe_interval,
                task_func=do_gtfs_work,
            )

            if not executed:
                logger.debug("gtfs_feed_refresh_skipped_still_fresh")

    async def check_and_initialize_gtfs_feeds(self) -> None:
        """Check if GTFS data exists and trigger initial download if needed.

        Called on startup to ensure GTFS data is available for future date queries.
        Only triggers download if no data exists (empty database or first run).
        """
        try:
            from trackrat.services.gtfs import GTFSService

            gtfs_service = GTFSService()

            async with get_session() as db:
                availability: dict[str, bool] = {}
                for source in self.GTFS_SOURCES:
                    if self.settings.is_data_source_disabled(source):
                        continue
                    availability[source] = await gtfs_service.is_feed_available(
                        db, source
                    )

                if all(availability.values()):
                    logger.info(
                        "gtfs_data_already_available",
                        **{s.lower(): v for s, v in availability.items()},
                    )
                    return

                logger.info(
                    "gtfs_data_missing_triggering_initial_download",
                    **{f"{s.lower()}_available": v for s, v in availability.items()},
                )

                for source, available in availability.items():
                    if not available:
                        outcome = await gtfs_service.refresh_feed(
                            db, source, force=True
                        )
                        logger.info(
                            f"gtfs_{source.lower()}_initial_download_complete",
                            success=outcome.refreshed,
                            outcome=outcome.value,
                        )

        except Exception as e:
            logger.error(
                "gtfs_initialization_check_failed",
                error=str(e),
                error_type=type(e).__name__,
            )
            # Don't raise - this is a startup optimization, not a critical failure

    async def precompute_congestion_cache(self) -> None:
        """Pre-compute congestion API responses for common parameter combinations."""
        task_id = f"congestion_cache_{now_et().isoformat()}"

        # Define the actual work as a nested function for freshness checking
        async def do_cache_work() -> None:
            try:
                logger.info("starting_congestion_cache_precomputation")

                # Track running task
                task = asyncio.current_task()
                if task:
                    self._running_tasks[task_id] = task

                # Import here to avoid circular imports
                from trackrat.services.api_cache import ApiCacheService

                # Wrap in create_task to ensure fresh greenlet context.
                # APScheduler's AsyncIOExecutor doesn't reliably initialize
                # SQLAlchemy's greenlet bridge (same pattern as departure cache).
                async def _inner() -> None:
                    async with get_session() as session:
                        cache_service = ApiCacheService()

                        # Pre-compute congestion responses
                        await cache_service.precompute_congestion_responses(session)

                        # Clean up expired cache entries while we're here
                        deleted_count = await cache_service.cleanup_expired_cache(
                            session
                        )

                        if deleted_count > 0:
                            logger.info(
                                "cleaned_up_expired_api_cache_entries",
                                deleted_count=deleted_count,
                            )

                await asyncio.create_task(_inner())

                logger.info("congestion_cache_precomputation_completed")
            finally:
                # Remove from running tasks
                self._running_tasks.pop(task_id, None)

        # Use freshness check to prevent duplicate runs across replicas
        # This runs every 15 minutes, so use a 13-minute minimum interval
        async with get_session() as db:
            safe_interval = calculate_safe_interval(15)  # 15-minute scheduled interval

            executed = await run_with_freshness_check(
                db=db,
                task_name="congestion_cache_precompute",
                minimum_interval_seconds=safe_interval,
                task_func=do_cache_work,
            )

            if not executed:
                logger.debug("congestion_cache_precompute_skipped_still_fresh")

    async def precompute_departure_cache(self) -> None:
        """Pre-compute departure API responses for popular station pairs."""
        task_id = f"departure_cache_{now_et().isoformat()}"

        async def do_cache_work() -> None:
            try:
                logger.info("starting_departure_cache_precomputation")

                task = asyncio.current_task()
                if task:
                    self._running_tasks[task_id] = task

                from trackrat.services.api_cache import ApiCacheService

                # Wrap in create_task to ensure fresh greenlet context
                # APScheduler's AsyncIOExecutor doesn't reliably initialize
                # SQLAlchemy's greenlet bridge (see also line 1734)
                async def _inner() -> None:
                    async with get_session() as session:
                        cache_service = ApiCacheService()
                        await cache_service.precompute_departure_responses(session)

                await asyncio.create_task(_inner())

                logger.info("departure_cache_precomputation_completed")
            finally:
                self._running_tasks.pop(task_id, None)

        async with get_session() as db:
            safe_interval = calculate_safe_interval(2)  # Round up 1.5 to 2 minutes

            executed = await run_with_freshness_check(
                db=db,
                task_name="departure_cache_precompute",
                minimum_interval_seconds=safe_interval,
                task_func=do_cache_work,
            )

            if not executed:
                logger.debug("departure_cache_precompute_skipped_still_fresh")

    async def precompute_route_history_cache(self) -> None:
        """Pre-compute route history API responses for recently-requested param combinations."""
        task_id = f"route_history_cache_{now_et().isoformat()}"

        async def do_cache_work() -> None:
            try:
                logger.info("starting_route_history_cache_precomputation")

                task = asyncio.current_task()
                if task:
                    self._running_tasks[task_id] = task

                from trackrat.services.api_cache import ApiCacheService

                async def _inner() -> None:
                    async with get_session() as session:
                        cache_service = ApiCacheService()
                        await cache_service.precompute_route_history_responses(session)

                await asyncio.create_task(_inner())

                logger.info("route_history_cache_precomputation_completed")
            finally:
                self._running_tasks.pop(task_id, None)

        async with get_session() as db:
            safe_interval = calculate_safe_interval(5)  # 5-minute scheduled interval

            executed = await run_with_freshness_check(
                db=db,
                task_name="route_history_cache_precompute",
                minimum_interval_seconds=safe_interval,
                task_func=do_cache_work,
                # Up to 50 param sets x the 45s per-call cap (#2031) is ~37 min,
                # all while holding this task's row lock (issue #1993).
                timeout_seconds=calculate_task_timeout(5),
            )

            if not executed:
                logger.debug("route_history_cache_precompute_skipped_still_fresh")

    async def update_live_activities(self) -> None:
        """Update all active Live Activities with current train data."""
        task_id = f"live_activity_update_{now_et().isoformat()}"

        # Define the actual work as a nested function for freshness checking
        async def do_live_activity_work() -> None:
            try:
                logger.info("starting_live_activity_updates")

                # Track running task
                task = asyncio.current_task()
                if task:
                    self._running_tasks[task_id] = task

                from sqlalchemy import and_, select
                from sqlalchemy.orm import selectinload, sessionmaker

                # Use synchronous database access to avoid greenlet issues in scheduler context
                SyncSession = sessionmaker(self._get_sync_engine())

                with SyncSession() as session:
                    # Get active tokens that haven't expired
                    stmt = select(LiveActivityToken).where(
                        and_(
                            LiveActivityToken.is_active.is_(True),
                            LiveActivityToken.expires_at > now_et(),
                        )
                    )
                    # Use synchronous query execution
                    result = session.execute(stmt)
                    active_tokens = list(result.scalars())

                    if not active_tokens:
                        logger.debug("no_active_live_activity_tokens")
                        return

                    # Group by (train_number, data_source). When a train_id
                    # collides across systems (e.g. NJT and Amtrak), grouping
                    # only by train_number routes both groups' updates to
                    # whichever journey the unfiltered query happens to return.
                    # data_source is None for tokens registered by older iOS
                    # clients that never sent it; those keep the legacy
                    # unfiltered behavior. journey_date splits same-numbered
                    # runs (this morning's and tonight's overnight run, issue
                    # #2046); None for older clients, which keep the window.
                    trains_to_update: dict[
                        tuple[str, str | None, date | None], list[Any]
                    ] = {}
                    for token in active_tokens:
                        if not token.train_number:
                            continue
                        key = (
                            token.train_number,
                            token.data_source,
                            token.journey_date,
                        )
                        trains_to_update.setdefault(key, []).append(token)

                    logger.info(
                        "live_activity_tokens_found",
                        token_count=len(active_tokens),
                        train_count=len(trains_to_update),
                    )

                    # Check if APNS service is available
                    if not self.apns_service:
                        logger.warning(
                            "apns_service_not_available",
                            reason="Service not initialized during startup",
                        )
                        return

                    # Update each train's Live Activities
                    for (
                        train_number,
                        data_source,
                        journey_date,
                    ), tokens in trains_to_update.items():
                        journey_stmt = live_activity_journey_query(
                            train_number, data_source, journey_date
                        ).options(
                            selectinload(TrainJourney.stops),
                            selectinload(TrainJourney.segment_times),
                            selectinload(TrainJourney.dwell_times),
                            selectinload(TrainJourney.progress),
                            selectinload(TrainJourney.progress_snapshots),
                        )

                        journey = session.scalar(journey_stmt)

                        if not journey:
                            logger.warning(
                                "journey_not_found_for_live_activity",
                                train_number=train_number,
                                data_source=data_source,
                                journey_date=(
                                    str(journey_date) if journey_date else None
                                ),
                            )
                            continue

                        # Refresh stale active journeys before checking termination
                        # or building push payloads. Already-completed/cancelled
                        # journeys skip straight to the end-of-activity block below.
                        if self.jit_service and not (
                            journey.is_completed or journey.is_cancelled
                        ):
                            # Force JIT refresh for trains with active LAs awaiting track assignment
                            # This ensures we poll the transit API every LA cycle (~1 min) for
                            # trains approaching departure without a track, rather than waiting
                            # for the normal staleness threshold (~60s).
                            force_refresh_for_track = False
                            if journey.data_source in ("NJT", "LIRR", "MNR"):
                                for t in tokens:
                                    if t.track_notified_at is not None:
                                        continue
                                    origin_stop = next(
                                        (
                                            s
                                            for s in (journey.stops or [])
                                            if s.station_code == t.origin_code
                                        ),
                                        None,
                                    )
                                    if not origin_stop or origin_stop.track:
                                        continue  # Already has track or stop not found
                                    # Delay-aware estimate (issue #1504): the raw
                                    # updated_departure is the schedule at NJT
                                    # intermediate stops, which would force track
                                    # polling earlier than needed for late trains.
                                    (
                                        eff_arrival,
                                        eff_departure,
                                    ) = effective_njt_updated_times(
                                        origin_stop, journey.data_source
                                    )
                                    dep_time = (
                                        eff_departure
                                        or eff_arrival
                                        or origin_stop.scheduled_departure
                                    )
                                    if (
                                        dep_time
                                        and (
                                            ensure_timezone_aware(dep_time) - now_et()
                                        ).total_seconds()
                                        < 1800
                                    ):
                                        force_refresh_for_track = True
                                        logger.info(
                                            "force_refresh_for_track_assignment",
                                            train_number=train_number,
                                            origin_code=t.origin_code,
                                        )
                                        break

                            if (
                                force_refresh_for_track
                                or self.jit_service.needs_refresh(journey)
                            ):
                                logger.info(
                                    "live_activity_journey_stale",
                                    train_number=train_number,
                                    last_updated=(
                                        ensure_timezone_aware(
                                            journey.last_updated_at
                                        ).isoformat()
                                        if journey.last_updated_at
                                        else None
                                    ),
                                )

                                try:
                                    # Create an async session for the JIT service.
                                    # Re-query AFTER this block exits so jit_session
                                    # has committed and our separate SyncSession
                                    # (READ COMMITTED) sees the new writes (#2086).
                                    async with get_session() as jit_session:
                                        refreshed_journey = (
                                            await self.jit_service.ensure_fresh_data(
                                                jit_session,
                                                train_number,
                                                journey.journey_date,
                                                force_refresh=force_refresh_for_track,
                                                data_source=data_source,
                                            )
                                        )

                                    if refreshed_journey:
                                        # populate_existing reloads both scalar columns
                                        # and eagerly-loaded relationships (stops,
                                        # progress, etc.) in this session's identity map.
                                        refreshed_journey_obj = session.scalar(
                                            journey_stmt.execution_options(
                                                populate_existing=True
                                            )
                                        )
                                        if refreshed_journey_obj:
                                            journey = refreshed_journey_obj
                                            logger.info(
                                                "live_activity_journey_refreshed",
                                                train_number=train_number,
                                                new_last_updated=(
                                                    ensure_timezone_aware(
                                                        journey.last_updated_at
                                                    ).isoformat()
                                                    if journey.last_updated_at
                                                    else None
                                                ),
                                            )
                                except Exception as e:
                                    logger.warning(
                                        "live_activity_refresh_failed",
                                        train_number=train_number,
                                        error=str(e),
                                        error_type=type(e).__name__,
                                    )
                                    # Continue with stale data rather than failing

                        # End the Live Activity only on actual journey termination.
                        # `is_expired` is a collector-side bookkeeping flag (data feed
                        # stopped, validator mismatch, yesterday's leftover) and can
                        # flip transiently while the user's trip is still in progress,
                        # so it must not drive end-of-activity pushes.
                        # Checked after JIT refresh so a journey marked completed or
                        # cancelled during refresh ends in the same tick (#2086).
                        should_end = journey.is_completed or journey.is_cancelled

                        if should_end:
                            end_reason = (
                                "completed" if journey.is_completed else "cancelled"
                            )

                            logger.info(
                                "live_activity_ending",
                                train_number=train_number,
                                reason=end_reason,
                                tokens_count=len(tokens),
                            )

                            # Send end event to each token
                            for token in tokens:
                                try:
                                    # Calculate final content state
                                    final_content_state = (
                                        self._calculate_live_activity_content_state(
                                            journey, token, session
                                        )
                                    )
                                    # Add end reason to content state
                                    final_content_state["endReason"] = end_reason

                                    # Same defensive handling as the update path:
                                    # only deactivate on definitive outcomes
                                    # (SUCCESS or INVALID_TOKEN). A transient
                                    # APNS failure on the end push must NOT
                                    # flip is_active=False, otherwise the next
                                    # scheduler tick won't retry and the user's
                                    # Live Activity stays on the lock screen
                                    # until iOS auto-expires it (8–12h).
                                    if self.apns_service:
                                        send_result = await self.apns_service.send_live_activity_end(
                                            token.push_token, final_content_state
                                        )
                                        if send_result in (
                                            ApnsSendResult.SUCCESS,
                                            ApnsSendResult.INVALID_TOKEN,
                                            ApnsSendResult.TOKEN_REJECTED,
                                        ):
                                            token.is_active = False
                                            session.commit()
                                    else:
                                        # No APNS service configured — nothing
                                        # to retry, deactivate to free the slot.
                                        token.is_active = False
                                        session.commit()

                                except Exception as e:
                                    logger.error(
                                        "live_activity_end_failed",
                                        train_number=train_number,
                                        error=str(e),
                                        error_type=type(e).__name__,
                                    )

                            continue  # Skip normal update processing

                        # Process each token individually to calculate personalized content state
                        for token in tokens:
                            try:
                                # Calculate content state specific to this token's journey segment
                                content_state = (
                                    self._calculate_live_activity_content_state(
                                        journey, token, session
                                    )
                                )

                                # Inject alertMetadata when track is newly assigned
                                track_just_assigned = (
                                    content_state.get("track") is not None
                                    and token.track_notified_at is None
                                )
                                if track_just_assigned:
                                    content_state["alertMetadata"] = {
                                        "alert_type": "track_assigned",
                                        "train_id": journey.train_id,
                                        "dynamic_island_priority": "high",
                                    }
                                    logger.info(
                                        "track_assignment_notification",
                                        train_number=train_number,
                                        track=content_state["track"],
                                        origin_code=token.origin_code,
                                    )

                                # Send token-specific update via APNS
                                send_result = (
                                    await self.apns_service.send_live_activity_update(
                                        token.push_token, content_state
                                    )
                                )

                                if (
                                    send_result == ApnsSendResult.SUCCESS
                                    and track_just_assigned
                                ):
                                    token.track_notified_at = now_et()
                                    session.commit()

                                # Only deactivate the token when APNS reports a
                                # permanent token failure — 410 Unregistered
                                # (INVALID_TOKEN) or a permanent 400 such as
                                # BadDeviceToken (TOKEN_REJECTED). Transient
                                # failures (5xx, timeouts, network errors, JWT
                                # issues) must NOT kill the Live Activity —
                                # they are routinely retried on the next
                                # scheduler tick.
                                #
                                # Both permanent outcomes act alike here
                                # because deactivating one row is cheap and
                                # reversible; the alert path, whose reaction is
                                # a cascading delete, acts only on
                                # INVALID_TOKEN (issue #1794).
                                if send_result in (
                                    ApnsSendResult.INVALID_TOKEN,
                                    ApnsSendResult.TOKEN_REJECTED,
                                ):
                                    token.is_active = False
                                    session.commit()

                            except Exception as e:
                                logger.error(
                                    "live_activity_update_failed",
                                    train_number=train_number,
                                    error=str(e),
                                    error_type=type(e).__name__,
                                )

                    logger.info(
                        "live_activity_updates_completed",
                        trains_updated=len(trains_to_update),
                    )

            except Exception as e:
                # Add more context for debugging
                try:
                    import greenlet  # type: ignore[import-untyped]

                    greenlet_info = str(greenlet.getcurrent())
                except ImportError:
                    greenlet_info = "greenlet not available"

                logger.error(
                    "live_activity_update_error",
                    error=str(e),
                    error_type=type(e).__name__,
                    has_running_loop=asyncio._get_running_loop() is not None,
                    current_task_name=(
                        task.get_name()
                        if (task := asyncio.current_task()) is not None
                        else None
                    ),
                    greenlet_current=greenlet_info,
                )
            finally:
                # Remove from running tasks
                self._running_tasks.pop(task_id, None)

        # Use freshness check to prevent duplicate runs across replicas
        # Live Activities update every 30 seconds, so use a 25-second minimum interval
        async with get_session() as db:
            safe_interval = 25  # 25 seconds (slightly less than 30 to ensure updates)

            executed = await run_with_freshness_check(
                db=db,
                task_name="live_activity_updates",
                minimum_interval_seconds=safe_interval,
                task_func=do_live_activity_work,
            )

            if not executed:
                logger.debug("live_activity_updates_skipped_still_fresh")

    async def run_train_validation(self) -> None:
        """Run end-to-end validation of train discovery and API accessibility."""
        task_id = f"train_validation_{now_et().isoformat()}"

        async def do_validation_work() -> None:
            """The actual validation work."""
            try:
                logger.info("starting_train_validation_task")

                # Track running task
                task = asyncio.current_task()
                if task:
                    self._running_tasks[task_id] = task

                # Import and run validation
                # Create session here (before HTTP I/O) to avoid greenlet issues
                # when _save_validation_result needs DB access deep in the call chain
                from trackrat.services.validation import TrainValidationService

                async with get_session() as validation_db:
                    async with TrainValidationService(self.settings) as validator:
                        results = await validator.run_validation(db=validation_db)

                        # Summary metrics
                        total_missing = sum(len(r.missing_trains) for r in results)
                        routes_with_issues = sum(1 for r in results if r.missing_trains)

                        logger.info(
                            "train_validation_completed",
                            total_routes_checked=len(results),
                            routes_with_issues=routes_with_issues,
                            total_missing_trains=total_missing,
                        )

            except Exception as e:
                logger.error(
                    "train_validation_failed",
                    error=str(e),
                    error_type=type(e).__name__,
                )
                # Re-raise so run_with_freshness_check records a failed run
                # instead of bumping last_successful_run (issue #1507, same
                # pattern as retention_cleanup).
                raise
            finally:
                # Remove from running tasks
                self._running_tasks.pop(task_id, None)

        # Use freshness check with 55-minute interval (for hourly runs)
        async with get_session() as db:
            safe_interval = 55 * 60  # 55 minutes

            executed = await run_with_freshness_check(
                db=db,
                task_name="train_validation",
                minimum_interval_seconds=safe_interval,
                task_func=do_validation_work,
            )

            if not executed:
                logger.debug("train_validation_skipped_still_fresh")

    def _is_stale(self, last_updated: datetime, threshold_seconds: int = 60) -> bool:
        """Check if data is older than threshold.

        Args:
            last_updated: Last update timestamp
            threshold_seconds: Staleness threshold in seconds (default: 60)

        Returns:
            True if data is stale, False otherwise
        """
        return (
            safe_datetime_subtract(now_et(), last_updated).total_seconds()
            > threshold_seconds
        )

    async def collect_njt_schedules(self) -> None:
        """Collect NJT schedule data once daily at 12:30 AM.

        This task fetches 27-hour schedule data from NJ Transit API
        and creates SCHEDULED journey records for trains that haven't
        been observed yet.
        """
        if self.settings.is_data_source_disabled("NJT"):
            return
        task_id = f"njt_schedules_{now_et().isoformat()}"

        async def do_schedule_collection() -> None:
            """The actual schedule collection work."""
            try:
                logger.info("starting_njt_schedule_collection_task")

                # Track running task
                task = asyncio.current_task()
                if task:
                    self._running_tasks[task_id] = task

                # Ensure NJT client is initialized
                if not self.njt_client:
                    raise RuntimeError(
                        "NJTransitClient not initialized - call start() first"
                    )

                # Run schedule collection
                collector = NJTScheduleCollector(self.njt_client)
                result = await collector.collect_all_schedules()

                logger.info(
                    "njt_schedule_collection_completed",
                    total_schedules=result.get("total_schedules", 0),
                    new_schedules=result.get("new_schedules", 0),
                    updated_schedules=result.get("updated_schedules", 0),
                    skipped_observed=result.get("skipped_observed", 0),
                    errors=result.get("errors", 0),
                )

            except Exception as e:
                logger.error(
                    "njt_schedule_collection_failed",
                    error=str(e),
                    error_type=type(e).__name__,
                )
                # Re-raise so run_with_freshness_check records a failed run
                # instead of bumping last_successful_run (issue #1507, same
                # pattern as retention_cleanup). A masked failure here means
                # empty future departure boards all day while monitoring
                # reads healthy.
                raise
            finally:
                # Remove from running tasks
                self._running_tasks.pop(task_id, None)

        # Use freshness check with 23-hour minimum interval (safe for once-daily task)
        async with get_session() as db:
            executed = await run_with_freshness_check(
                db=db,
                task_name="njt_schedule_collection",
                minimum_interval_seconds=23 * 60 * 60,  # 23 hours
                task_func=do_schedule_collection,
            )

            if not executed:
                logger.debug("njt_schedule_collection_skipped_still_fresh")

    async def run_njt_journey_maintenance(self) -> None:
        """Periodic NJT journey housekeeping (every 15 minutes).

        Re-homes the two database sweeps that previously lived in the NJT
        ``JourneyCollector.collect()`` pipeline, which nothing in production
        called (issue #1497):

        - ``_reconcile_unobserved_trains`` — the only mechanism that flags
          trains NJT drops from the real-time feed (rather than marking stops
          "Cancelled") as cancelled. Needs to run through the day so
          silent-cancellations are caught near their scheduled departure.
        - ``_expire_old_journeys`` — ages out long-stale incomplete rows.

        Both are set-based, idempotent UPDATEs, so periodic re-runs are safe.
        """
        if self.settings.is_data_source_disabled("NJT"):
            return
        if not self.njt_client:
            logger.warning("njt_journey_maintenance_skipped_no_client")
            return
        njt_client = self.njt_client
        task_id = f"njt_journey_maintenance_{now_et().isoformat()}"

        async def do_maintenance_work() -> None:
            """The actual maintenance sweeps."""
            from trackrat.collectors.njt.journey import JourneyCollector

            try:
                task = asyncio.current_task()
                if task:
                    self._running_tasks[task_id] = task

                collector = JourneyCollector(njt_client)
                # The sweeps do not commit; own the session and commit here.
                async with get_session() as work_db:
                    await collector._expire_old_journeys(work_db)
                    await collector._reconcile_unobserved_trains(work_db)
                    await work_db.commit()
            except Exception as e:
                logger.error(
                    "njt_journey_maintenance_failed",
                    error=str(e),
                    error_type=type(e).__name__,
                )
                # Re-raise so run_with_freshness_check records a failed run
                # instead of bumping last_successful_run (issue #1507, same
                # pattern as retention_cleanup).
                raise
            finally:
                self._running_tasks.pop(task_id, None)

        async with get_session() as db:
            executed = await run_with_freshness_check(
                db=db,
                task_name="njt_journey_maintenance",
                minimum_interval_seconds=calculate_safe_interval(15),
                task_func=do_maintenance_work,
            )

            if not executed:
                logger.debug("njt_journey_maintenance_skipped_still_fresh")

    async def generate_amtrak_schedules(self) -> None:
        """Generate Amtrak schedules based on historical patterns.

        This task runs daily at 12:45 AM and analyzes the past 22 days of
        Amtrak train data to identify patterns and create SCHEDULED journey
        records for trains that are expected to run today.
        """
        if self.settings.is_data_source_disabled("AMTRAK"):
            return
        task_id = f"amtrak_schedules_{now_et().isoformat()}"

        async def do_schedule_generation() -> None:
            """The actual schedule generation work."""
            try:
                logger.info("starting_amtrak_schedule_generation_task")

                # Track running task
                task = asyncio.current_task()
                if task:
                    self._running_tasks[task_id] = task

                # Create the pattern scheduler
                pattern_scheduler = AmtrakPatternScheduler()

                # Generate schedules for today
                today = now_et().date()
                result = await pattern_scheduler.generate_daily_schedules(today)

                logger.info(
                    "amtrak_schedule_generation_completed",
                    created=result.get("created", 0),
                    updated=result.get("updated", 0),
                    skipped=result.get("skipped", 0),
                    errors=result.get("errors", 0),
                    target_date=today.isoformat(),
                )

                # Also generate for tomorrow for better planning
                tomorrow = today + timedelta(days=1)
                tomorrow_result = await pattern_scheduler.generate_daily_schedules(
                    tomorrow
                )

                logger.info(
                    "amtrak_tomorrow_schedule_generation_completed",
                    created=tomorrow_result.get("created", 0),
                    updated=tomorrow_result.get("updated", 0),
                    skipped=tomorrow_result.get("skipped", 0),
                    errors=tomorrow_result.get("errors", 0),
                    target_date=tomorrow.isoformat(),
                )

                # Clean up old scheduled records that never became observed
                deleted_count = await pattern_scheduler.cleanup_old_scheduled_records(
                    days_to_keep=1
                )

                logger.info(
                    "amtrak_schedule_cleanup_completed",
                    deleted_count=deleted_count,
                )

            except Exception as e:
                logger.error(
                    "amtrak_schedule_generation_failed",
                    error=str(e),
                    error_type=type(e).__name__,
                )
                # Re-raise so run_with_freshness_check records a failed run
                # instead of bumping last_successful_run (issue #1507, same
                # pattern as retention_cleanup).
                raise
            finally:
                # Remove from running tasks
                self._running_tasks.pop(task_id, None)

        # Use freshness check with 23-hour minimum interval (safe for once-daily task)
        async with get_session() as db:
            executed = await run_with_freshness_check(
                db=db,
                task_name="amtrak_schedule_generation",
                minimum_interval_seconds=23 * 60 * 60,  # 23 hours
                task_func=do_schedule_generation,
            )

            if not executed:
                logger.debug("amtrak_schedule_generation_skipped_still_fresh")

    async def run_alert_evaluation(self) -> None:
        """Evaluate route alert subscriptions and send notifications."""

        async def do_alert_evaluation_work() -> None:
            if not self.apns_service:
                logger.debug("alert_evaluation_skipped_no_apns")
                return

            async with get_session() as session:
                await evaluate_route_alerts(session, self.apns_service)

            # Also evaluate service alerts (planned work) in the same cycle
            async with get_session() as session:
                await evaluate_service_alerts(session, self.apns_service)

        async with get_session() as db:
            safe_interval = calculate_safe_interval(5)

            executed = await run_with_freshness_check(
                db=db,
                task_name="route_alert_evaluation",
                minimum_interval_seconds=safe_interval,
                task_func=do_alert_evaluation_work,
            )

            if not executed:
                logger.debug("route_alert_evaluation_skipped_still_fresh")

    async def run_morning_digest_evaluation(self) -> None:
        """Evaluate morning digest subscriptions and send notifications."""

        async def do_digest_work() -> None:
            if not self.apns_service:
                logger.debug("morning_digest_skipped_no_apns")
                return

            async with get_session() as session:
                await evaluate_morning_digests(session, self.apns_service)

        async with get_session() as db:
            safe_interval = calculate_safe_interval(5)

            executed = await run_with_freshness_check(
                db=db,
                task_name="morning_digest_evaluation",
                minimum_interval_seconds=safe_interval,
                task_func=do_digest_work,
            )

            if not executed:
                logger.debug("morning_digest_evaluation_skipped_still_fresh")

    async def run_service_alerts_collection(self) -> None:
        """Collect service alerts from MTA GTFS-RT feeds and NJT API."""

        async def do_service_alerts_work() -> None:
            result = await collect_service_alerts()
            logger.info("service_alerts_collection_complete", stats=result)

        async with get_session() as db:
            safe_interval = calculate_safe_interval(15)

            executed = await run_with_freshness_check(
                db=db,
                task_name="service_alerts_collection",
                minimum_interval_seconds=safe_interval,
                task_func=do_service_alerts_work,
                timeout_seconds=calculate_task_timeout(15),
            )

            if not executed:
                logger.debug("service_alerts_collection_skipped_still_fresh")

    def get_status(self) -> dict[str, Any]:
        """Get scheduler status and job information."""
        jobs = []
        for job in self.scheduler.get_jobs():
            jobs.append(
                {
                    "id": job.id,
                    "name": job.name,
                    "next_run": (
                        job.next_run_time.isoformat() if job.next_run_time else None
                    ),
                    "pending": job.pending,
                }
            )

        return {
            "running": self.scheduler.running,
            "jobs_count": len(jobs),
            "jobs": jobs,
            "active_tasks": list(self._running_tasks.keys()),
        }


# Global scheduler instance
_scheduler: SchedulerService | None = None


def get_scheduler(apns_service: SimpleAPNSService | None = None) -> SchedulerService:
    """Get the global scheduler instance."""
    global _scheduler
    if _scheduler is None:
        _scheduler = SchedulerService(apns_service=apns_service)
    return _scheduler
