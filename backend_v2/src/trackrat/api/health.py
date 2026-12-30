"""
Health and monitoring endpoints for TrackRat V2.
"""

from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from trackrat.collectors.njt.client import get_njt_quota_status
from trackrat.db.engine import get_db
from trackrat.models.database import DiscoveryRun, TrainJourney
from trackrat.services.departure import ALL_DATA_SOURCES
from trackrat.services.gtfs import (
    GTFS_FEED_URLS,
    GTFS_STALE_FEED_HOURS,
    GTFSService,
)
from trackrat.services.scheduler import get_scheduler
from trackrat.settings import Settings, get_settings
from trackrat.utils.system_stats import get_disk_usage, get_memory_usage
from trackrat.utils.time import now_et

logger = get_logger(__name__)

router = APIRouter(tags=["health"])


@router.get("/health")
async def health_check(
    db: AsyncSession = Depends(get_db), settings: Settings = Depends(get_settings)
) -> dict[str, Any]:
    """Comprehensive health check covering database, scheduler, data freshness, and discovery."""
    # Health check logging handled by middleware to reduce noise

    health_status: dict[str, Any] = {
        "status": "healthy",
        "timestamp": now_et().isoformat(),
        "version": "2.0.0",
        "environment": settings.environment,
        # Which transit systems this deployment actually collects and serves.
        # `disabled` reflects TRACKRAT_DISABLED_DATA_SOURCES; clients (and the
        # E2E suite) read this to avoid querying systems that are turned off.
        "data_sources": {
            "all": ALL_DATA_SOURCES,
            "active": [
                s for s in ALL_DATA_SOURCES if not settings.is_data_source_disabled(s)
            ],
            "disabled": sorted(settings.disabled_data_source_set),
        },
        "checks": {},
    }

    # Database check
    try:
        result = await db.execute(select(func.count(TrainJourney.id)))
        journey_count = result.scalar()
        health_status["checks"]["database"] = {
            "status": "healthy",
            "journey_count": journey_count,
        }
    except Exception as e:
        health_status["status"] = "unhealthy"
        health_status["checks"]["database"] = {"status": "unhealthy", "error": str(e)}

    # Scheduler check
    try:
        scheduler = get_scheduler()
        scheduler_status = scheduler.get_status()
        health_status["checks"]["scheduler"] = {
            "status": "healthy" if scheduler_status["running"] else "unhealthy",
            "running": scheduler_status["running"],
            "jobs_count": scheduler_status["jobs_count"],
            "active_tasks": len(scheduler_status["active_tasks"]),
        }
    except Exception as e:
        health_status["status"] = "unhealthy"
        health_status["checks"]["scheduler"] = {"status": "unhealthy", "error": str(e)}

    # Data freshness check
    try:
        cutoff = now_et() - timedelta(hours=2)
        stmt = select(func.count(TrainJourney.id)).where(
            and_(
                TrainJourney.last_updated_at > cutoff,
                TrainJourney.is_completed.is_not(True),
                TrainJourney.is_cancelled.is_not(True),
            )
        )
        result = await db.execute(stmt)
        fresh_count = result.scalar()

        health_status["checks"]["data_freshness"] = {
            "status": (
                "healthy" if fresh_count is not None and fresh_count > 0 else "warning"
            ),
            "fresh_journeys": fresh_count,
            "cutoff_hours": 2,
        }
    except Exception as e:
        health_status["checks"]["data_freshness"] = {
            "status": "unhealthy",
            "error": str(e),
        }

    # Recent discovery runs
    try:
        discovery_stmt = (
            select(DiscoveryRun)
            .where(DiscoveryRun.run_at > now_et() - timedelta(hours=2))
            .order_by(DiscoveryRun.run_at.desc())
            .limit(5)
        )

        discovery_result = await db.execute(discovery_stmt)
        recent_discoveries: list[DiscoveryRun] = list(discovery_result.scalars().all())

        runs_count = len(recent_discoveries)
        discovery_stats = {
            "recent_runs": runs_count,
            "last_run": (
                recent_discoveries[0].run_at.isoformat()
                if recent_discoveries and recent_discoveries[0].run_at
                else None
            ),
            "success_rate": (
                sum(1 for d in recent_discoveries if d.success) / runs_count * 100
                if recent_discoveries
                else 0
            ),
        }

        health_status["checks"]["discovery"] = {
            "status": "healthy" if runs_count > 0 else "warning",
            **discovery_stats,
        }
    except Exception as e:
        health_status["checks"]["discovery"] = {"status": "unhealthy", "error": str(e)}

    # NJT daily-quota latch (issue #2195). While an endpoint is latched every
    # call to it is skipped until the next ET midnight, yet discovery and
    # data_freshness keep reporting healthy, because mark_refresh_attempted
    # still advances last_updated_at. That let a week of getTrainStopList
    # exhaustion pass unnoticed. The check is a `warning` so /health degrades.
    # /health/ready is left alone: a MIG restart would wipe the in-memory latch
    # and spend the next request re-tripping it.
    quota_latched = get_njt_quota_status()
    health_status["checks"]["njt_quota"] = {
        "status": "warning" if quota_latched else "healthy",
        "exhausted_endpoints": {
            endpoint: reset_at.isoformat()
            for endpoint, reset_at in sorted(quota_latched.items())
        },
    }

    # GTFS static feed freshness.
    #
    # `gtfs_feed_info` records every refresh outcome durably, including the
    # persisted error text — but until now nothing read it, so a source could
    # serve a frozen static schedule indefinitely with the only evidence sitting
    # in a table no endpoint exposed (issue #1646). Reported as `warning` rather
    # than `unhealthy` on purpose: a stale schedule degrades trip search and
    # origin/passed-stop backfill, it does not make the deployment unservable,
    # and the container probes must not start failing over it.
    try:
        gtfs_sources = [
            s for s in GTFS_FEED_URLS if not settings.is_data_source_disabled(s)
        ]
        statuses = await GTFSService().get_feed_statuses(db, gtfs_sources)
        stale = [s for s in statuses if s.is_stale]
        # A lapsed bundle is a separate failure from a stale one and neither
        # implies the other: a feed re-downloaded nightly reports a healthy
        # `age_hours` while the calendar inside it expired, and every trip it
        # generates is then fabricated from a dead timetable. Invisible to the
        # staleness check, and invisible to coverage sweeps too, since
        # departures keep appearing (issue #1634).
        lapsed = [s for s in statuses if s.is_lapsed]
        # The mirror image of a lapse, and just as invisible to the two checks
        # above: an agency publishes next week's bundle early, the refresh job
        # adopts it, and the source serves nothing until its start date. Freshly
        # downloaded, weeks from expiry, and completely dark. SEPTA Regional
        # Rail spent a day and a half in exactly that state reporting `healthy`
        # (issue #1770).
        not_yet_active = [s for s in statuses if s.is_not_yet_active]
        health_status["checks"]["gtfs_feeds"] = {
            "status": "warning" if stale or lapsed or not_yet_active else "healthy",
            "stale_after_hours": GTFS_STALE_FEED_HOURS,
            "stale_sources": [s.data_source for s in stale],
            "lapsed_sources": [s.data_source for s in lapsed],
            "not_yet_active_sources": [s.data_source for s in not_yet_active],
            "feeds": {
                s.data_source: {
                    "last_successful_parse_at": (
                        s.last_successful_parse_at.isoformat()
                        if s.last_successful_parse_at
                        else None
                    ),
                    "age_hours": s.age_hours,
                    "trip_count": s.trip_count,
                    "error_message": s.error_message,
                    "feed_end_date": (
                        s.feed_end_date.isoformat() if s.feed_end_date else None
                    ),
                    "days_until_feed_end": s.days_until_feed_end,
                    "feed_start_date": (
                        s.feed_start_date.isoformat() if s.feed_start_date else None
                    ),
                    "days_until_feed_start": s.days_until_feed_start,
                }
                for s in statuses
            },
        }
    except Exception as e:
        health_status["checks"]["gtfs_feeds"] = {"status": "unhealthy", "error": str(e)}

    # Disk space check (persistent data disk, not the container's boot filesystem)
    disk = get_disk_usage(settings.data_disk_path)
    if disk:
        pct = disk["usage_percent"]
        if pct >= 95:
            disk_status = "unhealthy"
        elif pct >= 90:
            disk_status = "warning"
        else:
            disk_status = "healthy"
        health_status["checks"]["disk"] = {
            "status": disk_status,
            **disk,
        }

    # Memory check
    memory = get_memory_usage()
    if memory:
        pct = memory["usage_percent"]
        if pct >= 95:
            mem_status = "warning"
        else:
            mem_status = "healthy"
        health_status["checks"]["memory"] = {
            "status": mem_status,
            **memory,
        }

    # Overall status
    if any(
        check.get("status") == "unhealthy" for check in health_status["checks"].values()
    ):
        health_status["status"] = "unhealthy"
    elif any(
        check.get("status") == "warning" for check in health_status["checks"].values()
    ):
        health_status["status"] = "degraded"

    return health_status


@router.get("/health/live")
async def liveness_probe() -> dict[str, str]:
    """Simple liveness probe for container orchestration."""
    return {"status": "alive"}


@router.get("/health/ready", response_model=None)
async def readiness_probe(
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any] | JSONResponse:
    """Readiness probe that verifies database connectivity and scheduler status."""
    try:
        # Quick database check
        await db.execute(select(1))

        # Check scheduler is running
        scheduler = get_scheduler()
        if not scheduler.scheduler.running:
            return JSONResponse(
                status_code=503,
                content={"status": "not_ready", "reason": "scheduler_not_running"},
            )

        return {"status": "ready"}
    except Exception as e:
        logger.error("readiness_check_failed", error=str(e))
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready", "reason": str(e)},
        )


@router.get("/scheduler/status")
async def scheduler_status() -> dict[str, Any]:
    """Get detailed scheduler status including job list, run counts, and active tasks."""
    scheduler = get_scheduler()
    return scheduler.get_status()
