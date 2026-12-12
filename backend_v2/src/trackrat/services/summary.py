"""
Operations summary service - Template-based natural language generation for train operations summaries.

Generates brief, human-readable summaries of recent train operations at three scopes:
- Network: Overall system status across all lines
- Route: Performance between specific origin and destination
- Train: Historical performance of a specific train
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import and_, case, func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from trackrat.config.stations import expand_station_codes
from trackrat.models.database import JourneyStop, TrainJourney, load_journey_stops
from trackrat.services.congestion_types import FREQUENCY_FIRST_SOURCES
from trackrat.services.departure import REAL_TIME_DATA_SOURCES, active_data_sources
from trackrat.utils.time import now_et
from trackrat.utils.train import (
    effective_njt_updated_times,
    stop_sequence_sort_key,
)

logger = get_logger(__name__)

# Time window for summaries (2 hours to capture long-haul Amtrak trains)
SUMMARY_TIME_WINDOW_MINUTES = 120

# Delay thresholds for categorization (in minutes)
ON_TIME_THRESHOLD_MINUTES = 5
SLIGHT_DELAY_THRESHOLD_MINUTES = 15

# How far past its own live estimate a not-yet-departed stop must be before the
# estimate is treated as stale and the wall clock takes over (in minutes).
# Absorbs ordinary feed lag — providers routinely publish an estimate a few
# seconds to a minute after the moment it describes.
STALE_ESTIMATE_GRACE_MINUTES = 2

# Data freshness threshold for delay calculation (in seconds)
# When journey data is older than this, we don't trust the absence of
# actual_departure to mean the train is delayed - it may have departed
# on time but we just don't have the update yet.
DATA_FRESHNESS_THRESHOLD_SECONDS = 60

# Delay category names
DELAY_CATEGORY_ON_TIME = "on_time"
DELAY_CATEGORY_SLIGHT_DELAY = "slight_delay"
DELAY_CATEGORY_DELAYED = "delayed"
DELAY_CATEGORY_CANCELLED = "cancelled"

# Headway bin names (gap since previous train departed)
HEADWAY_BIN_0_5 = "0_5_min"
HEADWAY_BIN_5_10 = "5_10_min"
HEADWAY_BIN_10_20 = "10_20_min"
HEADWAY_BIN_20_PLUS = "20_plus_min"

# Carrier data source to display name mapping
CARRIER_DISPLAY_NAMES: dict[str, str] = {
    "NJT": "NJ Transit",
    "AMTRAK": "Amtrak",
    "PATH": "PATH",
    "PATCO": "PATCO",
    "LIRR": "LIRR",
    "MNR": "Metro-North",
    "SUBWAY": "NYC Subway",
    "METRA": "Metra",
    "WMATA": "DC Metro",
    "BART": "BART",
    "MBTA": "MBTA Commuter Rail",
    "SEPTA_RR": "SEPTA Regional Rail",
    "SEPTA_METRO": "SEPTA Metro",
}


@dataclass
class LineStats:
    """Statistics for a single line.

    `arrival_data_count` is the number of non-cancelled trains with usable
    arrival data (real actual_arrival + scheduled_arrival, with
    arrival_source != "scheduled_fallback"). It is the correct denominator
    for on-time percentage and average delay; `train_count` is informational
    only and includes scheduled_fallback / in-progress trains that don't
    contribute to delay calculations.
    """

    line_name: str
    line_code: str
    train_count: int
    on_time_count: int
    cancellation_count: int
    total_delay_minutes: float
    data_source: str
    arrival_data_count: int = 0

    @property
    def on_time_percentage(self) -> float:
        if self.arrival_data_count <= 0:
            return 0.0
        return (self.on_time_count / self.arrival_data_count) * 100

    @property
    def average_delay_minutes(self) -> float:
        if self.arrival_data_count <= 0:
            return 0.0
        return self.total_delay_minutes / self.arrival_data_count


@dataclass
class SummaryMetrics:
    """Raw metrics for summary generation."""

    # Departure stats
    on_time_percentage: float | None = None
    average_delay_minutes: float | None = None
    # Arrival stats (None if no arrival data available)
    arrival_on_time_percentage: float | None = None
    arrival_average_delay_minutes: float | None = None
    # Counts
    cancellation_count: int | None = None
    train_count: int | None = None
    trains_by_category: dict[str, list[TrainDelaySummary]] | None = None
    # Headway bins for frequency-first systems (gap since previous departure)
    trains_by_headway: dict[str, list[TrainDelaySummary]] | None = None


@dataclass
class OnTimeStats:
    """Statistics for on-time departure performance.

    Used consistently across train, route, and network summaries.
    Calculates stats based on departure delay from origin station.
    """

    on_time_percentage: float
    average_delay_minutes: float
    total_count: int  # Non-cancelled trains with departure data
    cancellation_count: int
    carrier_name: str | None = None  # Optional, used for route summary
    trains_by_category: dict[str, list[TrainDelaySummary]] | None = None

    @property
    def has_data(self) -> bool:
        return self.total_count > 0 or self.cancellation_count > 0

    @property
    def non_cancelled_count(self) -> int:
        return self.total_count

    @property
    def train_count_with_cancellations(self) -> int:
        return self.total_count + self.cancellation_count


@dataclass
class TrainDelaySummary:
    """Summary of a single train's delay for visualization."""

    train_id: str
    delay_minutes: float
    category: str  # on_time, slight_delay, delayed, cancelled
    scheduled_departure: datetime


@dataclass
class OperationsSummary:
    """Complete operations summary with headline and body."""

    headline: str
    body: str
    scope: Literal["network", "route", "train"]
    time_window_minutes: int
    data_freshness_seconds: int
    generated_at: datetime
    metrics: SummaryMetrics | None = None


class SummaryService:
    """Service for generating operations summaries."""

    def __init__(self) -> None:
        self._cache: dict[str, tuple[OperationsSummary, datetime]] = {}
        self._cache_ttl = 300  # 5 minutes cache

    async def get_network_summary(
        self,
        db: AsyncSession,
        data_source: str | None = None,
    ) -> OperationsSummary:
        """
        Generate a network-wide operations summary.

        Args:
            db: Database session
            data_source: Optional filter by data source (NJT or AMTRAK)

        Returns:
            OperationsSummary with headline and body
        """
        cache_key = f"network_{data_source or 'all'}"
        if cache_key in self._cache:
            cached_data, timestamp = self._cache[cache_key]
            age_seconds = (now_et() - timestamp).total_seconds()
            if age_seconds < self._cache_ttl:
                logger.debug(
                    "returning_cached_network_summary",
                    cache_age_seconds=age_seconds,
                )
                return cached_data

        cutoff_time = now_et() - timedelta(minutes=SUMMARY_TIME_WINDOW_MINUTES)

        line_stats = await self._query_line_stats_sql(db, cutoff_time, data_source)

        total_trains = sum(ls.train_count for ls in line_stats.values())
        logger.info(
            "network_summary_query",
            line_count=len(line_stats),
            total_trains=total_trains,
            time_window_minutes=SUMMARY_TIME_WINDOW_MINUTES,
            data_source=data_source,
        )

        # Generate summary
        summary = self._generate_network_summary(line_stats)

        # Cache the result
        self._cache[cache_key] = (summary, now_et())

        return summary

    async def _query_line_stats_sql(
        self,
        db: AsyncSession,
        cutoff_time: datetime,
        data_source: str | None = None,
    ) -> dict[str, LineStats]:
        """Compute per-line stats via SQL aggregation.

        Uses a LATERAL top-1 lookup to find each journey's last stop
        (by stop_sequence), then aggregates delay/on-time/cancellation
        counts grouped by line. This avoids loading thousands of ORM
        objects + stops that can exhaust /dev/shm on large result sets.
        """
        conditions = [TrainJourney.last_updated_at >= cutoff_time]
        # Constrain to active sources: a specific one when given, else every
        # enabled source — so globally-disabled feeds are excluded from the
        # network/all-sources aggregate, not only when a source is named.
        conditions.append(
            TrainJourney.data_source.in_(
                active_data_sources([data_source] if data_source else None)
            )
        )

        # Last stop per journey (highest stop_sequence), as a LATERAL top-1
        # probe per recent journey. A DISTINCT ON subquery (issues #1365,
        # #1366) let Postgres satisfy its journey_id ordering by walking all of
        # train_journeys in primary-key order and probing every journey_stops
        # partition per row, routinely taking 40-55s (issue #1993). Matching
        # journey_date — the partition key, denormalized from train_journeys —
        # prunes each probe to the one partition holding the journey's stops.
        last_stops = (
            select(
                JourneyStop.actual_arrival,
                JourneyStop.scheduled_arrival,
                JourneyStop.arrival_source,
            )
            .where(
                JourneyStop.journey_id == TrainJourney.id,
                JourneyStop.journey_date == TrainJourney.journey_date,
            )
            .order_by(JourneyStop.stop_sequence.desc().nulls_last())
            .limit(1)
            .lateral("last_stops")
        )

        line_key_expr = func.coalesce(
            func.nullif(TrainJourney.line_name, ""),
            func.nullif(TrainJourney.line_code, ""),
            "Unknown",
        )

        # Last stop has real (non-fallback) arrival data
        has_arrival = and_(
            TrainJourney.is_cancelled.isnot(True),
            last_stops.c.actual_arrival.isnot(None),
            last_stops.c.scheduled_arrival.isnot(None),
            last_stops.c.arrival_source.is_distinct_from("scheduled_fallback"),
        )

        delay_minutes = (
            func.extract(
                "epoch",
                last_stops.c.actual_arrival - last_stops.c.scheduled_arrival,
            )
            / 60.0
        )

        stmt = (
            select(
                line_key_expr.label("line_key"),
                TrainJourney.line_name,
                TrainJourney.line_code,
                TrainJourney.data_source,
                func.count().label("train_count"),
                func.count()
                .filter(TrainJourney.is_cancelled.is_(True))
                .label("cancellation_count"),
                func.count().filter(has_arrival).label("arrival_data_count"),
                func.count()
                .filter(and_(has_arrival, delay_minutes <= ON_TIME_THRESHOLD_MINUTES))
                .label("on_time_count"),
                func.coalesce(
                    func.sum(func.greatest(0, delay_minutes)).filter(has_arrival),
                    0.0,
                ).label("total_delay_minutes"),
            )
            .outerjoin(last_stops, true())
            .where(and_(*conditions))
            .group_by(
                line_key_expr,
                TrainJourney.line_name,
                TrainJourney.line_code,
                TrainJourney.data_source,
            )
        )

        result = await db.execute(stmt)
        rows = result.all()

        line_stats: dict[str, LineStats] = {}
        for row in rows:
            key = (
                row.line_key
                if data_source
                else f"{row.data_source or 'UNKNOWN'}:{row.line_key}"
            )
            line_stats[key] = LineStats(
                line_name=row.line_name or row.line_key,
                line_code=row.line_code or "",
                train_count=row.train_count,
                on_time_count=row.on_time_count,
                cancellation_count=row.cancellation_count,
                total_delay_minutes=float(row.total_delay_minutes),
                data_source=row.data_source or "",
                arrival_data_count=row.arrival_data_count,
            )
        return line_stats

    async def get_route_summary(
        self,
        db: AsyncSession,
        from_station: str,
        to_station: str,
        data_source: str | None = None,
        line_codes: list[str] | None = None,
    ) -> OperationsSummary:
        """
        Generate a route-specific operations summary.

        Args:
            db: Database session
            from_station: Origin station code
            to_station: Destination station code
            data_source: Optional filter by data source (NJT or AMTRAK)
            line_codes: Optional line codes to scope the summary to, so lines
                sharing terminal stations (e.g. NJT Main/Bergen HB-SF) get
                distinct summaries. Raw match against TrainJourney.line_code,
                same semantics as the /routes/history `lines` filter.

        Returns:
            OperationsSummary with headline and body
        """
        lines_key = ",".join(line_codes) if line_codes else "all"
        cache_key = (
            f"route_{from_station}_{to_station}_{data_source or 'all'}_{lines_key}"
        )
        if cache_key in self._cache:
            cached_data, timestamp = self._cache[cache_key]
            age_seconds = (now_et() - timestamp).total_seconds()
            if age_seconds < self._cache_ttl:
                logger.debug(
                    "returning_cached_route_summary",
                    cache_age_seconds=age_seconds,
                )
                return cached_data

        current_time = now_et()
        cutoff_time = current_time - timedelta(minutes=SUMMARY_TIME_WINDOW_MINUTES)
        today = current_time.date()
        # 3-day lookback covers multi-day Amtrak trains whose journey_date is
        # their origin departure date (e.g. California Zephyr, Southwest Chief).
        min_journey_date = cutoff_time.date() - timedelta(days=3)
        max_journey_date = today + timedelta(days=1)

        # Query trains that departed from the origin station within the time window
        # Must be: >= cutoff_time AND <= now (already departed, not future scheduled)
        # Use actual_departure if available, otherwise scheduled_departure
        conditions = [
            TrainJourney.journey_date >= min_journey_date,
            TrainJourney.journey_date <= max_journey_date,
            JourneyStop.journey_date >= min_journey_date,
            JourneyStop.journey_date <= max_journey_date,
            or_(
                # Has actual departure within window
                and_(
                    JourneyStop.actual_departure >= cutoff_time,
                    JourneyStop.actual_departure <= current_time,
                ),
                # No actual departure yet, but scheduled within window and in the past
                and_(
                    JourneyStop.actual_departure.is_(None),
                    JourneyStop.scheduled_departure >= cutoff_time,
                    JourneyStop.scheduled_departure <= current_time,
                ),
            ),
        ]
        # Constrain to active sources (see get_network_summary): a specific one
        # when given, else every enabled source, so disabled feeds are excluded.
        conditions.append(
            TrainJourney.data_source.in_(
                active_data_sources([data_source] if data_source else None)
            )
        )
        if line_codes:
            conditions.append(TrainJourney.line_code.in_(line_codes))

        # Prioritize journeys with actual departure data over scheduled-only
        # This ensures when deduplicating by train_id, we keep the most accurate record
        from_codes = expand_station_codes(from_station)
        to_codes_set = set(expand_station_codes(to_station))
        from_codes_set = set(from_codes)
        stmt = (
            select(TrainJourney)
            .join(
                JourneyStop,
                and_(
                    JourneyStop.journey_id == TrainJourney.id,
                    JourneyStop.journey_date == TrainJourney.journey_date,
                    JourneyStop.station_code.in_(from_codes),
                ),
            )
            .where(and_(*conditions))
            .options(load_journey_stops(min_journey_date, max_journey_date))
            .order_by(
                # Prioritize today's journeys over stale records
                case((TrainJourney.journey_date == today, 0), else_=1),
                # Then prioritize journeys with actual departure data
                case((JourneyStop.actual_departure.isnot(None), 0), else_=1),
                # Finally by scheduled time
                JourneyStop.scheduled_departure,
            )
        )

        result = await db.execute(stmt)
        # Use .unique() to deduplicate journeys that may appear multiple times
        # when the JOIN produces multiple matching rows (e.g., duplicate stop records)
        all_journeys = list(result.scalars().unique().all())

        # Filter to journeys that actually travel to the destination
        # AND deduplicate by train_id (keep first occurrence, which is most relevant
        # due to the ORDER BY prioritization above)
        route_journeys = []
        seen_train_ids: set[str] = set()
        for journey in all_journeys:
            # Skip duplicate train_ids
            if journey.train_id in seen_train_ids:
                continue

            from_stop = None
            to_stop = None
            for stop in journey.stops:
                if stop.station_code in from_codes_set:
                    from_stop = stop
                elif stop.station_code in to_codes_set:
                    to_stop = stop

            if (
                from_stop
                and to_stop
                and stop_sequence_sort_key(from_stop) < stop_sequence_sort_key(to_stop)
            ):
                route_journeys.append(journey)
                if journey.train_id:
                    seen_train_ids.add(journey.train_id)

        logger.info(
            "route_summary_query",
            journey_count=len(route_journeys),
            from_station=from_station,
            to_station=to_station,
        )

        # Generate summary
        summary = self._generate_route_summary(route_journeys, from_station, to_station)

        # Cache the result
        self._cache[cache_key] = (summary, now_et())

        return summary

    async def _get_similar_trains_journeys(
        self,
        db: AsyncSession,
        from_station: str,
        to_station: str,
        data_source: str,
    ) -> list[TrainJourney]:
        """
        Get journeys from similar trains (same route + carrier) that departed
        from the origin station within the configured time window.
        """
        current_time = now_et()
        today = current_time.date()
        cutoff_time = current_time - timedelta(minutes=SUMMARY_TIME_WINDOW_MINUTES)
        # 3-day lookback covers multi-day Amtrak trains whose journey_date is
        # their origin departure date (e.g. California Zephyr, Southwest Chief).
        min_journey_date = cutoff_time.date() - timedelta(days=3)
        max_journey_date = today + timedelta(days=1)

        # Query trains that departed from the origin station within the time window
        # Must be: >= cutoff_time AND <= now (already departed, not future scheduled)
        # Use actual_departure if available, otherwise scheduled_departure
        sim_from_codes = expand_station_codes(from_station)
        sim_from_codes_set = set(sim_from_codes)
        sim_to_codes_set = set(expand_station_codes(to_station))
        stmt = (
            select(TrainJourney)
            .join(
                JourneyStop,
                and_(
                    JourneyStop.journey_id == TrainJourney.id,
                    JourneyStop.journey_date == TrainJourney.journey_date,
                    JourneyStop.station_code.in_(sim_from_codes),
                ),
            )
            .where(
                and_(
                    TrainJourney.data_source == data_source,
                    TrainJourney.journey_date >= min_journey_date,
                    TrainJourney.journey_date <= max_journey_date,
                    JourneyStop.journey_date >= min_journey_date,
                    JourneyStop.journey_date <= max_journey_date,
                    or_(
                        # Has actual departure within window
                        and_(
                            JourneyStop.actual_departure >= cutoff_time,
                            JourneyStop.actual_departure <= current_time,
                        ),
                        # No actual departure yet, but scheduled within window and in the past
                        and_(
                            JourneyStop.actual_departure.is_(None),
                            JourneyStop.scheduled_departure >= cutoff_time,
                            JourneyStop.scheduled_departure <= current_time,
                        ),
                    ),
                )
            )
            .options(load_journey_stops(min_journey_date, max_journey_date))
            .order_by(
                # Prioritize today's journeys over stale records
                case((TrainJourney.journey_date == today, 0), else_=1),
                # Then prioritize journeys with actual departure data
                case((JourneyStop.actual_departure.isnot(None), 0), else_=1),
                # Finally by scheduled time
                JourneyStop.scheduled_departure,
            )
        )

        result = await db.execute(stmt)
        # Use .unique() to deduplicate journeys that may appear multiple times
        # when the JOIN produces multiple matching rows (e.g., duplicate stop records)
        all_journeys = list(result.scalars().unique().all())

        # Filter to journeys that actually travel to the destination
        # AND deduplicate by train_id (keep first occurrence, which is most relevant
        # due to the ORDER BY prioritization above)
        route_journeys = []
        seen_train_ids: set[str] = set()
        for journey in all_journeys:
            # Skip duplicate train_ids
            if journey.train_id in seen_train_ids:
                continue

            from_stop = None
            to_stop = None
            for stop in journey.stops:
                if stop.station_code in sim_from_codes_set:
                    from_stop = stop
                elif stop.station_code in sim_to_codes_set:
                    to_stop = stop

            if (
                from_stop
                and to_stop
                and stop_sequence_sort_key(from_stop) < stop_sequence_sort_key(to_stop)
            ):
                route_journeys.append(journey)
                if journey.train_id:
                    seen_train_ids.add(journey.train_id)

        return route_journeys

    async def get_train_summary(
        self,
        db: AsyncSession,
        train_id: str,
        from_station: str | None = None,
        to_station: str | None = None,
    ) -> OperationsSummary:
        """
        Generate a train-specific operations summary combining:
        1. Similar trains' performance (same route + carrier) from the configured time window
        2. This specific train's historical performance

        Args:
            db: Database session
            train_id: Train number (e.g., "3847")
            from_station: Optional origin station code for route context
            to_station: Optional destination station code for route context

        Returns:
            OperationsSummary with headline and body
        """
        cache_key = f"train_{train_id}_{from_station or 'any'}_{to_station or 'any'}"
        if cache_key in self._cache:
            cached_data, timestamp = self._cache[cache_key]
            age_seconds = (now_et() - timestamp).total_seconds()
            if age_seconds < self._cache_ttl:
                logger.debug(
                    "returning_cached_train_summary",
                    cache_age_seconds=age_seconds,
                )
                return cached_data

        # For train summaries, look back 30 days for historical context
        today = now_et().date()
        cutoff_date = today - timedelta(days=30)
        max_journey_date = today + timedelta(days=1)

        stmt = (
            select(TrainJourney)
            .where(
                and_(
                    TrainJourney.train_id == train_id,
                    TrainJourney.journey_date >= cutoff_date,
                    TrainJourney.journey_date <= max_journey_date,
                )
            )
            .options(load_journey_stops(cutoff_date, max_journey_date))
            .order_by(TrainJourney.journey_date.desc())
        )

        result = await db.execute(stmt)
        train_journeys = list(result.scalars().all())

        logger.info(
            "train_summary_query",
            train_id=train_id,
            journey_count=len(train_journeys),
            days=30,
        )

        # Determine data_source: first check historical journeys, then query today's journey
        data_source: str | None = None
        if train_journeys:
            data_source = train_journeys[0].data_source or "NJT"
        elif from_station and to_station:
            # No historical data - look up today's journey to get data_source
            today = now_et().date()
            today_stmt = select(TrainJourney.data_source).where(
                and_(
                    TrainJourney.train_id == train_id,
                    TrainJourney.journey_date == today,
                )
            )
            today_result = await db.execute(today_stmt)
            today_data_source = today_result.scalar()
            if today_data_source:
                data_source = today_data_source
                logger.info(
                    "train_summary_data_source_from_today",
                    train_id=train_id,
                    data_source=data_source,
                )

        # Get similar trains if we have route context and data_source
        similar_journeys: list[TrainJourney] = []

        if from_station and to_station and data_source:
            similar_journeys = await self._get_similar_trains_journeys(
                db, from_station, to_station, data_source
            )
            logger.info(
                "similar_trains_query",
                train_id=train_id,
                similar_count=len(similar_journeys),
                data_source=data_source,
            )

        # Generate summary
        summary = self._generate_train_summary(
            train_journeys,
            similar_journeys,
            train_id,
            from_station,
            to_station,
            data_source,
        )

        # Cache the result
        self._cache[cache_key] = (summary, now_et())

        return summary

    def _generate_network_summary(
        self, line_stats: dict[str, LineStats]
    ) -> OperationsSummary:
        """Generate network-wide summary from line statistics."""
        if not line_stats:
            logger.info(
                "network_summary_empty",
                reason="no_line_stats",
                message="Returning empty body - no train data in time window",
            )
            return OperationsSummary(
                headline="",
                body="",
                scope="network",
                time_window_minutes=SUMMARY_TIME_WINDOW_MINUTES,
                data_freshness_seconds=0,
                generated_at=now_et(),
                metrics=None,
            )

        # Aggregate totals. OTP and avg_delay use `arrival_data_count` as the
        # denominator (trains with usable arrival data), NOT `train_count`.
        # Including scheduled_fallback or in-progress trains in the denominator
        # would deflate OTP for frequency-first systems (PATH, Subway) where
        # GTFS-RT often emits scheduled_fallback arrivals.
        total_trains = sum(ls.train_count for ls in line_stats.values())
        total_on_time = sum(ls.on_time_count for ls in line_stats.values())
        total_cancellations = sum(ls.cancellation_count for ls in line_stats.values())
        total_delay = sum(ls.total_delay_minutes for ls in line_stats.values())
        total_with_arrival = sum(ls.arrival_data_count for ls in line_stats.values())

        if total_with_arrival == 0 and total_cancellations == 0:
            # No usable arrival data and no cancellations to report — hide
            # the section entirely (empty headline/body is the iOS signal).
            logger.info(
                "network_summary_empty",
                reason="no_arrival_data",
                total_trains=total_trains,
                line_count=len(line_stats),
                message="Returning empty body - no usable arrival data",
            )
            return OperationsSummary(
                headline="",
                body="",
                scope="network",
                time_window_minutes=SUMMARY_TIME_WINDOW_MINUTES,
                data_freshness_seconds=0,
                generated_at=now_et(),
                metrics=None,
            )

        on_time_pct: float | None
        avg_delay: float | None
        if total_with_arrival > 0:
            on_time_pct = total_on_time / total_with_arrival * 100
            avg_delay = total_delay / total_with_arrival
            headline, body = self._format_network_headline_body(
                on_time_pct, avg_delay, total_cancellations
            )
        else:
            # Cancellations only — report them without claiming an OTP we
            # can't compute.
            on_time_pct = None
            avg_delay = None
            cancel_word = (
                "cancellation" if total_cancellations == 1 else "cancellations"
            )
            train_word = "train" if total_cancellations == 1 else "trains"
            headline = f"{total_cancellations} {cancel_word}"
            body = f"{total_cancellations} {train_word} cancelled."

        logger.info(
            "network_summary_generated",
            total_trains=total_trains,
            total_with_arrival=total_with_arrival,
            on_time_pct=round(on_time_pct, 1) if on_time_pct is not None else None,
            avg_delay=round(avg_delay, 1) if avg_delay is not None else None,
            cancellations=total_cancellations,
            line_count=len(line_stats),
            headline=headline,
            body_length=len(body),
        )

        return OperationsSummary(
            headline=headline,
            body=body,
            scope="network",
            time_window_minutes=SUMMARY_TIME_WINDOW_MINUTES,
            data_freshness_seconds=0,
            generated_at=now_et(),
            metrics=SummaryMetrics(
                on_time_percentage=on_time_pct,
                average_delay_minutes=avg_delay,
                arrival_on_time_percentage=on_time_pct,  # Network uses arrival stats
                arrival_average_delay_minutes=avg_delay,
                cancellation_count=total_cancellations,
                train_count=total_trains,
            ),
        )

    def _format_network_headline_body(
        self, on_time_pct: float, avg_delay: float, cancellations: int
    ) -> tuple[str, str]:
        """
        Format headline and body for network summary.

        Rules:
        - Cancellations lead the headline when present
        - Network scope shows arrival-based stats (trains completing journeys)
        """
        # Determine headline - cancellations take priority
        if cancellations > 0:
            cancel_word = "cancellation" if cancellations == 1 else "cancellations"
            headline = f"{cancellations} {cancel_word}"
        elif on_time_pct >= 95 and avg_delay < 5:
            headline = "Trains running smoothly"
        elif on_time_pct >= 85:
            headline = "Mostly on time"
        elif on_time_pct >= 75:
            headline = "Some network delays"
        else:
            headline = "Significant delays"

        # Build body
        body_parts = []

        # Cancellation notice first
        if cancellations > 0:
            train_word = "train" if cancellations == 1 else "trains"
            body_parts.append(f"{cancellations} {train_word} cancelled.")

        # Main status message. Cancelled trains are excluded from the on-time
        # denominator, so qualify the population when a cancellation is being
        # reported in the same breath — otherwise "1 train cancelled. 100% of
        # trains arriving on time." reads as self-contradictory (issue #1670).
        subject = "of the trains that ran" if cancellations > 0 else "of trains"
        if avg_delay < 1:
            body_parts.append(f"{on_time_pct:.0f}% {subject} arriving on time.")
        else:
            body_parts.append(
                f"{on_time_pct:.0f}% {subject} arriving on time with "
                f"average delays of {avg_delay:.0f} minutes."
            )

        return headline, " ".join(body_parts)

    def _categorize_delay(self, delay_minutes: float) -> str:
        """Categorize a delay into on_time, slight_delay, or delayed."""
        if delay_minutes <= ON_TIME_THRESHOLD_MINUTES:
            return DELAY_CATEGORY_ON_TIME
        elif delay_minutes <= SLIGHT_DELAY_THRESHOLD_MINUTES:
            return DELAY_CATEGORY_SLIGHT_DELAY
        else:
            return DELAY_CATEGORY_DELAYED

    def _merge_trains_by_category(
        self, *stats_list: OnTimeStats | None
    ) -> dict[str, list[TrainDelaySummary]]:
        """Merge trains_by_category from multiple OnTimeStats into one dict."""
        merged: dict[str, list[TrainDelaySummary]] = {
            DELAY_CATEGORY_ON_TIME: [],
            DELAY_CATEGORY_SLIGHT_DELAY: [],
            DELAY_CATEGORY_DELAYED: [],
            DELAY_CATEGORY_CANCELLED: [],
        }
        for stats in stats_list:
            if stats and stats.trains_by_category:
                for category, trains in stats.trains_by_category.items():
                    merged[category].extend(trains)
        # Sort each category by scheduled departure
        for category in merged:
            merged[category].sort(key=lambda t: t.scheduled_departure)
        return merged

    @staticmethod
    def _compute_trains_by_headway(
        trains_by_category: dict[str, list[TrainDelaySummary]],
    ) -> dict[str, list[TrainDelaySummary]]:
        """Bucket non-cancelled trains by headway (gap since previous departure).

        The first train in the window is excluded since it has no prior reference.
        """
        # Collect all non-cancelled trains, sorted by departure time
        all_trains: list[TrainDelaySummary] = []
        for category, trains in trains_by_category.items():
            if category != DELAY_CATEGORY_CANCELLED:
                all_trains.extend(trains)
        all_trains.sort(key=lambda t: t.scheduled_departure)

        bins: dict[str, list[TrainDelaySummary]] = {
            HEADWAY_BIN_0_5: [],
            HEADWAY_BIN_5_10: [],
            HEADWAY_BIN_10_20: [],
            HEADWAY_BIN_20_PLUS: [],
        }

        # Skip the first train (no prior departure to compare)
        for i in range(1, len(all_trains)):
            gap_minutes = (
                all_trains[i].scheduled_departure
                - all_trains[i - 1].scheduled_departure
            ).total_seconds() / 60.0

            if gap_minutes < 5:
                bins[HEADWAY_BIN_0_5].append(all_trains[i])
            elif gap_minutes < 10:
                bins[HEADWAY_BIN_5_10].append(all_trains[i])
            elif gap_minutes < 20:
                bins[HEADWAY_BIN_10_20].append(all_trains[i])
            else:
                bins[HEADWAY_BIN_20_PLUS].append(all_trains[i])

        return bins

    def _calculate_departure_stats(
        self,
        journeys: list[TrainJourney],
        from_station: str,
        carrier_name: str | None = None,
        current_time: datetime | None = None,
    ) -> OnTimeStats:
        """
        Calculate on-time departure statistics for a list of journeys.

        Uses departure delay from the origin station, which is more reliable
        than arrival delay for recent trains that haven't completed their journey.

        Args:
            journeys: List of journeys to analyze
            from_station: Origin station code to measure departure delay
            carrier_name: Optional carrier name for route summaries
            current_time: Current time for calculating delay of not-yet-departed trains

        Returns:
            OnTimeStats with percentage, delay, counts, and trains by category
        """
        if current_time is None:
            current_time = now_et()

        from_codes_set = set(expand_station_codes(from_station))

        on_time_count = 0
        cancellation_count = 0
        total_delay = 0.0
        counted_trains = 0

        # Collect trains by category for visualization
        trains_by_category: dict[str, list[TrainDelaySummary]] = {
            DELAY_CATEGORY_ON_TIME: [],
            DELAY_CATEGORY_SLIGHT_DELAY: [],
            DELAY_CATEGORY_DELAYED: [],
            DELAY_CATEGORY_CANCELLED: [],
        }

        for journey in journeys:
            # Skip journeys without train_id (required for TrainDelaySummary)
            if not journey.train_id:
                continue

            if journey.is_cancelled:
                cancellation_count += 1
                # Find scheduled departure for cancelled trains
                from_stop = next(
                    (s for s in journey.stops if s.station_code in from_codes_set),
                    None,
                )
                if from_stop and from_stop.scheduled_departure:
                    trains_by_category[DELAY_CATEGORY_CANCELLED].append(
                        TrainDelaySummary(
                            train_id=journey.train_id,
                            delay_minutes=0.0,
                            category=DELAY_CATEGORY_CANCELLED,
                            scheduled_departure=from_stop.scheduled_departure,
                        )
                    )
                continue

            # Find the origin stop for departure delay calculation
            from_stop = next(
                (s for s in journey.stops if s.station_code in from_codes_set),
                None,
            )

            if from_stop and from_stop.scheduled_departure:
                counted_trains += 1
                if from_stop.actual_departure:
                    delay = (
                        from_stop.actual_departure - from_stop.scheduled_departure
                    ).total_seconds() / 60
                    delay = max(0, delay)
                    total_delay += delay
                    if delay <= ON_TIME_THRESHOLD_MINUTES:
                        on_time_count += 1
                    category = self._categorize_delay(delay)
                else:
                    # No actual departure yet. Prefer the live estimate — the same
                    # source /api/v2/trains/departures uses — so the summary's
                    # notion of "late" matches the per-train delay shown in the
                    # departures list on the same screen (issue #1282).
                    # effective_njt_updated_times applies the NJT TIME/DEP_TIME
                    # inversion correction, which matters because the boarding
                    # station is often an intermediate stop of the train's journey.
                    # Fall back to the arrival estimate when departure is absent
                    # so GTFS-RT feeds that only carry arr.arrival_time (e.g. MTA
                    # subway stops with no scheduled dwell) still register the
                    # train as delayed, matching departures.py's gate:
                    #   max(updated_departure, updated_arrival)
                    #     if both else updated_departure or updated_arrival
                    _eff_arr, eff_dep = effective_njt_updated_times(
                        from_stop, journey.data_source
                    )
                    eff_estimate = eff_dep if eff_dep is not None else _eff_arr
                    if eff_estimate is not None:
                        delay = max(
                            0.0,
                            (
                                eff_estimate - from_stop.scheduled_departure
                            ).total_seconds()
                            / 60,
                        )
                        # A live estimate that is already in the past cannot be
                        # taken at face value for a train that has not departed:
                        # the earliest it can now leave is *now*, so it is at
                        # least that late. Without this floor a stalled train
                        # whose provider keeps republishing an unchanged on-time
                        # estimate counts as on time indefinitely — NJT 3918 sat
                        # dead at Trenton for 65 minutes while every remaining
                        # stop still read its original schedule, and the route
                        # summary reported "100% on time" the whole way through
                        # (issue #1670).
                        #
                        # Gated to real-time sources and OBSERVED journeys: for
                        # schedule-first sources (PATCO, SEPTA Metro) and for
                        # never-observed rows, updated_* is the timetable rather
                        # than a live estimate, so it being in the past says
                        # nothing about the train.
                        if (
                            journey.data_source in REAL_TIME_DATA_SOURCES
                            and journey.observation_type == "OBSERVED"
                            and not from_stop.has_departed_station
                        ):
                            minutes_past_estimate = (
                                current_time - eff_estimate
                            ).total_seconds() / 60
                            if minutes_past_estimate > STALE_ESTIMATE_GRACE_MINUTES:
                                delay = max(
                                    delay,
                                    (
                                        current_time - from_stop.scheduled_departure
                                    ).total_seconds()
                                    / 60,
                                )
                        total_delay += delay
                        if delay <= ON_TIME_THRESHOLD_MINUTES:
                            on_time_count += 1
                        category = self._categorize_delay(delay)
                    else:
                        # No live estimate yet - fall back to a wall-clock heuristic
                        # based on how far past the scheduled time we are.
                        time_since_scheduled = (
                            current_time - from_stop.scheduled_departure
                        ).total_seconds() / 60
                        if time_since_scheduled <= ON_TIME_THRESHOLD_MINUTES:
                            # Just scheduled, might still depart on time
                            on_time_count += 1
                            delay = 0.0
                            category = DELAY_CATEGORY_ON_TIME
                        else:
                            # Past scheduled time with no actual departure data.
                            # Check if journey data is fresh enough to trust the
                            # absence of actual_departure as an indication of delay.
                            data_age_seconds = (
                                (current_time - journey.last_updated_at).total_seconds()
                                if journey.last_updated_at
                                else float("inf")
                            )

                            if data_age_seconds <= DATA_FRESHNESS_THRESHOLD_SECONDS:
                                # Fresh data - trust that no departure means delayed
                                delay = time_since_scheduled
                                total_delay += time_since_scheduled
                                category = self._categorize_delay(delay)
                            else:
                                # Stale data - don't assume delay; train may have
                                # departed on time but we don't have the update.
                                on_time_count += 1
                                delay = 0.0
                                category = DELAY_CATEGORY_ON_TIME

                trains_by_category[category].append(
                    TrainDelaySummary(
                        train_id=journey.train_id,
                        delay_minutes=delay,
                        category=category,
                        scheduled_departure=from_stop.scheduled_departure,
                    )
                )

        if counted_trains == 0 and cancellation_count == 0:
            return OnTimeStats(
                on_time_percentage=0.0,
                average_delay_minutes=0.0,
                total_count=0,
                cancellation_count=0,
                carrier_name=carrier_name,
                trains_by_category=trains_by_category,
            )

        # On-time percentage based on non-cancelled trains
        on_time_pct = (
            (on_time_count / counted_trains * 100) if counted_trains > 0 else 0.0
        )
        avg_delay = (total_delay / counted_trains) if counted_trains > 0 else 0.0

        return OnTimeStats(
            on_time_percentage=on_time_pct,
            average_delay_minutes=avg_delay,
            total_count=counted_trains,
            cancellation_count=cancellation_count,
            carrier_name=carrier_name,
            trains_by_category=trains_by_category,
        )

    def _calculate_arrival_stats(
        self,
        journeys: list[TrainJourney],
        to_station: str,
    ) -> OnTimeStats | None:
        """
        Calculate on-time arrival statistics for a list of journeys.

        Uses arrival delay at the destination station. Only includes journeys
        with real arrival data: actual_arrival is set, scheduled_arrival is
        set, and arrival_source is not "scheduled_fallback". Fallback arrivals
        always show 0 delay (collector wrote actual = scheduled because the
        feed didn't supply a real arrival timestamp) and would inflate OTP.

        Args:
            journeys: List of journeys to analyze
            to_station: Destination station code to measure arrival delay

        Returns:
            OnTimeStats with arrival data, or None if no arrival data available
        """
        on_time_count = 0
        total_delay = 0.0
        counted_trains = 0
        to_codes_set = set(expand_station_codes(to_station))

        for journey in journeys:
            # Skip cancelled journeys
            if journey.is_cancelled:
                continue

            # Find the destination stop for arrival delay calculation
            to_stop = next(
                (s for s in journey.stops if s.station_code in to_codes_set), None
            )

            if (
                to_stop
                and to_stop.scheduled_arrival
                and to_stop.actual_arrival
                and to_stop.arrival_source != "scheduled_fallback"
            ):
                counted_trains += 1
                delay = (
                    to_stop.actual_arrival - to_stop.scheduled_arrival
                ).total_seconds() / 60
                delay = max(0, delay)
                total_delay += delay
                if delay <= ON_TIME_THRESHOLD_MINUTES:
                    on_time_count += 1

        # Return None if no arrival data available
        if counted_trains == 0:
            return None

        on_time_pct = on_time_count / counted_trains * 100
        avg_delay = total_delay / counted_trains

        return OnTimeStats(
            on_time_percentage=on_time_pct,
            average_delay_minutes=avg_delay,
            total_count=counted_trains,
            cancellation_count=0,  # Already filtered out
            trains_by_category=None,
        )

    def _format_carrier_description(self, stats: OnTimeStats) -> str:
        """Format a single carrier's statistics as a sentence fragment."""
        total = stats.train_count_with_cancellations
        train_word = "train" if total == 1 else "trains"

        # Base: "there were 9 NJ Transit trains on your route with 100% departing on time"
        desc = (
            f"there {'was' if total == 1 else 'were'} {total} {stats.carrier_name} {train_word} on your route "
            f"with {stats.on_time_percentage:.0f}% departing on time"
        )

        # Add delay and/or cancellation info in parentheses if applicable
        extras = []
        if stats.total_count > 0 and stats.average_delay_minutes >= 1:
            extras.append(f"{stats.average_delay_minutes:.0f} min avg delay")
        if stats.cancellation_count > 0:
            extras.append(f"{stats.cancellation_count} cancelled")

        if extras:
            desc += f" ({', '.join(extras)})"

        return desc

    def _generate_route_summary(
        self,
        journeys: list[TrainJourney],
        from_station: str,
        to_station: str,
    ) -> OperationsSummary:
        """Generate route-specific summary with departure and arrival stats."""
        current_time = now_et()

        if not journeys:
            return OperationsSummary(
                headline="",
                body="No trains travelled your route in the past 2 hours.",
                scope="route",
                time_window_minutes=SUMMARY_TIME_WINDOW_MINUTES,
                data_freshness_seconds=0,
                generated_at=current_time,
                metrics=None,
            )

        # Calculate stats for each carrier
        carrier_dep_stats: dict[str, OnTimeStats] = {}
        carrier_arr_stats: dict[str, OnTimeStats] = {}

        for data_source, display_name in CARRIER_DISPLAY_NAMES.items():
            carrier_journeys = [j for j in journeys if j.data_source == data_source]
            if carrier_journeys:
                carrier_dep_stats[data_source] = self._calculate_departure_stats(
                    carrier_journeys, from_station, display_name, current_time
                )
                arr_stats = self._calculate_arrival_stats(carrier_journeys, to_station)
                if arr_stats is not None:
                    carrier_arr_stats[data_source] = arr_stats

        # Aggregate departure metrics from all carriers
        total_trains = sum(
            s.train_count_with_cancellations for s in carrier_dep_stats.values()
        )
        total_non_cancelled = sum(s.total_count for s in carrier_dep_stats.values())
        total_cancellations = sum(
            s.cancellation_count for s in carrier_dep_stats.values()
        )

        # Merge trains by category from all carriers
        merged_trains = self._merge_trains_by_category(*carrier_dep_stats.values())

        # Handle all-cancelled scenario
        if total_non_cancelled == 0 and total_cancellations > 0:
            cancel_word = (
                "cancellation" if total_cancellations == 1 else "cancellations"
            )
            return OperationsSummary(
                headline=f"{total_cancellations} {cancel_word}",
                body="All scheduled trains were cancelled in the past 2 hours.",
                scope="route",
                time_window_minutes=SUMMARY_TIME_WINDOW_MINUTES,
                data_freshness_seconds=0,
                generated_at=current_time,
                metrics=SummaryMetrics(
                    on_time_percentage=0.0,
                    average_delay_minutes=0.0,
                    arrival_on_time_percentage=None,
                    arrival_average_delay_minutes=None,
                    cancellation_count=total_cancellations,
                    train_count=total_trains,
                    trains_by_category=merged_trains,
                ),
            )

        # Calculate weighted departure averages
        if total_non_cancelled > 0:
            dep_on_time_pct = (
                sum(
                    s.on_time_percentage * s.total_count
                    for s in carrier_dep_stats.values()
                )
                / total_non_cancelled
            )
            dep_avg_delay = (
                sum(
                    s.average_delay_minutes * s.total_count
                    for s in carrier_dep_stats.values()
                )
                / total_non_cancelled
            )
        else:
            dep_on_time_pct = 0.0
            dep_avg_delay = 0.0

        # Calculate weighted arrival averages (may be None if no arrival data)
        arr_on_time_pct: float | None = None
        arr_avg_delay: float | None = None
        arr_total = sum(s.total_count for s in carrier_arr_stats.values())
        if arr_total > 0:
            arr_on_time_pct = (
                sum(
                    s.on_time_percentage * s.total_count
                    for s in carrier_arr_stats.values()
                )
                / arr_total
            )
            arr_avg_delay = (
                sum(
                    s.average_delay_minutes * s.total_count
                    for s in carrier_arr_stats.values()
                )
                / arr_total
            )

        # Detect if this is a frequency-first route (subway, PATH, PATCO)
        is_frequency_route = all(
            ds in FREQUENCY_FIRST_SOURCES for ds in carrier_dep_stats
        )

        # Compute headway bins for frequency-first routes
        headway_bins = (
            self._compute_trains_by_headway(merged_trains)
            if is_frequency_route
            else None
        )

        # Generate headline and body
        if is_frequency_route:
            headline, body = self._format_frequency_route_headline_body(
                total_non_cancelled,
                total_cancellations,
            )
        else:
            headline, body = self._format_route_headline_body(
                dep_on_time_pct,
                dep_avg_delay,
                arr_on_time_pct,
                arr_avg_delay,
                total_cancellations,
            )

        return OperationsSummary(
            headline=headline,
            body=body,
            scope="route",
            time_window_minutes=SUMMARY_TIME_WINDOW_MINUTES,
            data_freshness_seconds=0,
            generated_at=current_time,
            metrics=SummaryMetrics(
                on_time_percentage=dep_on_time_pct,
                average_delay_minutes=dep_avg_delay,
                arrival_on_time_percentage=arr_on_time_pct,
                arrival_average_delay_minutes=arr_avg_delay,
                cancellation_count=total_cancellations,
                train_count=total_trains,
                trains_by_category=merged_trains,
                trains_by_headway=headway_bins,
            ),
        )

    def _format_route_headline_body(
        self,
        dep_on_time_pct: float,
        dep_avg_delay: float,
        arr_on_time_pct: float | None,
        arr_avg_delay: float | None,
        cancellations: int,
    ) -> tuple[str, str]:
        """
        Format headline and body for route summary.

        Body format: "{status}, {arrival}."
        - Status based on cancellations or departure on-time percentage
        - Arrival based on average arrival delay
        """
        # Headline - cancellations lead when present
        if cancellations > 0:
            cancel_word = "cancellation" if cancellations == 1 else "cancellations"
            headline = f"{cancellations} {cancel_word}"
        else:
            headline = f"Past two hours: {dep_on_time_pct:.0f}% on time"

        # Status clause
        if cancellations > 0:
            status = "Trains cancelled"
            connector = ", the rest "
        elif dep_on_time_pct >= 90:
            status = "Trains departing on time"
            connector = ", "
        elif dep_on_time_pct >= 65:
            status = "Most trains departing on time"
            connector = ", "
        else:
            status = "Trains delayed"
            connector = ", "

        # Arrival clause
        if arr_avg_delay is not None and arr_avg_delay >= 1:
            mins = int(round(arr_avg_delay))
            minute_word = "minute" if mins == 1 else "minutes"
            arrival = f"arriving {mins} {minute_word} late"
        elif arr_on_time_pct is not None:
            arrival = "arriving roughly on schedule"
        else:
            arrival = None

        # Combine
        if arrival:
            body = f"{status}{connector}{arrival}."
        else:
            body = f"{status}."

        return headline, body

    def _format_frequency_route_headline_body(
        self,
        train_count: int,
        cancellations: int,
    ) -> tuple[str, str]:
        """
        Format headline and body for frequency-first route summary (subway, PATH, PATCO).

        Emphasizes train count and headway rather than on-time percentage,
        since riders of frequent-service systems care about "how often"
        not "is the 3:42 on time."
        """
        if cancellations > 0:
            cancel_word = "cancellation" if cancellations == 1 else "cancellations"
            headline = f"{cancellations} {cancel_word}"
        elif train_count > 0:
            headway = SUMMARY_TIME_WINDOW_MINUTES / train_count
            headline = f"Past two hours: every ~{headway:.0f} min"
        else:
            headline = "Past two hours: 0 trains"

        # Body
        body_parts = []
        if cancellations > 0:
            remaining = train_count
            cancel_word = "train was" if cancellations == 1 else "trains were"
            body_parts.append(f"{cancellations} {cancel_word} cancelled.")
            if remaining > 0:
                headway = SUMMARY_TIME_WINDOW_MINUTES / remaining
                body_parts.append(
                    f"{remaining} others departed, averaging every {headway:.0f} minutes."
                )
        elif train_count > 0:
            headway = SUMMARY_TIME_WINDOW_MINUTES / train_count
            body_parts.append(f"Trains running every {headway:.0f} minutes.")
        else:
            body_parts.append(
                f"No trains departed in the past {SUMMARY_TIME_WINDOW_MINUTES // 60} hours."
            )

        return headline, " ".join(body_parts)

    def _calculate_historical_departure_stats(
        self,
        journeys: list[TrainJourney],
    ) -> OnTimeStats:
        """
        Calculate on-time departure stats for historical journeys.

        Uses each journey's actual origin station (first stop) for departure delay,
        since historical journeys may have different origins.

        Args:
            journeys: List of historical journeys to analyze

        Returns:
            OnTimeStats with percentage, delay, and counts
        """
        on_time_count = 0
        cancellation_count = 0
        total_delay = 0.0
        counted_trains = 0

        for journey in journeys:
            if journey.is_cancelled:
                cancellation_count += 1
                continue

            if not journey.stops:
                continue

            # Use the first stop (origin) for departure delay
            first_stop = min(journey.stops, key=stop_sequence_sort_key)

            if first_stop and first_stop.scheduled_departure:
                counted_trains += 1
                if first_stop.actual_departure:
                    delay = (
                        first_stop.actual_departure - first_stop.scheduled_departure
                    ).total_seconds() / 60
                    delay = max(0, delay)
                    total_delay += delay
                    if delay <= ON_TIME_THRESHOLD_MINUTES:
                        on_time_count += 1
                else:
                    # Has scheduled but no actual - assume on time
                    on_time_count += 1

        if counted_trains == 0 and cancellation_count == 0:
            return OnTimeStats(
                on_time_percentage=0.0,
                average_delay_minutes=0.0,
                total_count=0,
                cancellation_count=0,
                trains_by_category=None,
            )

        on_time_pct = (
            (on_time_count / counted_trains * 100) if counted_trains > 0 else 0.0
        )
        avg_delay = (total_delay / counted_trains) if counted_trains > 0 else 0.0

        return OnTimeStats(
            on_time_percentage=on_time_pct,
            average_delay_minutes=avg_delay,
            total_count=counted_trains,
            cancellation_count=cancellation_count,
            trains_by_category=None,
        )

    def _generate_train_summary(
        self,
        train_journeys: list[TrainJourney],
        similar_journeys: list[TrainJourney],
        train_id: str,
        from_station: str | None,
        to_station: str | None,
        data_source: str | None,
    ) -> OperationsSummary:
        """
        Generate train-specific summary combining similar trains and historical data.

        Args:
            train_journeys: Historical journeys for this specific train
            similar_journeys: Recent journeys from similar trains (same route + carrier)
            train_id: Train number
            from_station: Origin station code
            to_station: Destination station code
            data_source: Carrier (NJT or AMTRAK)
        """
        current_time = now_et()

        # Calculate departure stats for similar trains (configured time window)
        if from_station and similar_journeys:
            similar_dep_stats = self._calculate_departure_stats(
                similar_journeys, from_station, current_time=current_time
            )
        else:
            similar_dep_stats = OnTimeStats(
                on_time_percentage=0.0,
                average_delay_minutes=0.0,
                total_count=0,
                cancellation_count=0,
            )

        # Calculate arrival stats for similar trains
        similar_arr_stats: OnTimeStats | None = None
        if to_station and similar_journeys:
            similar_arr_stats = self._calculate_arrival_stats(
                similar_journeys, to_station
            )

        # Calculate stats for this specific train (historical)
        train_stats = self._calculate_historical_departure_stats(train_journeys)

        carrier_name = CARRIER_DISPLAY_NAMES.get(data_source or "")

        # Total cancellations from similar trains
        total_cancellations = similar_dep_stats.cancellation_count

        # Get destination for display (used for PATH/PATCO friendly names)
        destination = train_journeys[0].destination if train_journeys else None

        # Generate headline and body
        is_frequency_system = data_source in FREQUENCY_FIRST_SOURCES
        if is_frequency_system:
            headline, body = self._format_frequency_train_headline_body(
                similar_dep_stats,
                train_stats,
                total_cancellations,
                destination=destination,
            )
        else:
            headline, body = self._format_train_headline_body(
                similar_dep_stats,
                similar_arr_stats,
                train_stats,
                train_id,
                carrier_name,
                total_cancellations,
                destination=destination,
                data_source=data_source,
            )

        if not headline:
            # No data at all
            return OperationsSummary(
                headline="",
                body="",
                scope="train",
                time_window_minutes=SUMMARY_TIME_WINDOW_MINUTES,
                data_freshness_seconds=0,
                generated_at=current_time,
                metrics=None,
            )

        # Build metrics
        arr_on_time_pct = (
            similar_arr_stats.on_time_percentage if similar_arr_stats else None
        )
        arr_avg_delay = (
            similar_arr_stats.average_delay_minutes if similar_arr_stats else None
        )

        if train_stats.has_data:
            metrics = SummaryMetrics(
                on_time_percentage=train_stats.on_time_percentage,
                average_delay_minutes=train_stats.average_delay_minutes,
                arrival_on_time_percentage=arr_on_time_pct,
                arrival_average_delay_minutes=arr_avg_delay,
                cancellation_count=train_stats.cancellation_count,
                train_count=train_stats.total_count,
            )
        elif similar_dep_stats.has_data:
            metrics = SummaryMetrics(
                on_time_percentage=similar_dep_stats.on_time_percentage,
                average_delay_minutes=similar_dep_stats.average_delay_minutes,
                arrival_on_time_percentage=arr_on_time_pct,
                arrival_average_delay_minutes=arr_avg_delay,
                cancellation_count=similar_dep_stats.cancellation_count,
                train_count=similar_dep_stats.total_count,
            )
        else:
            metrics = None

        return OperationsSummary(
            headline=headline,
            body=body,
            scope="train",
            time_window_minutes=SUMMARY_TIME_WINDOW_MINUTES,
            data_freshness_seconds=0,
            generated_at=current_time,
            metrics=metrics,
        )

    def _format_historical_train_stats(
        self,
        train_stats: OnTimeStats,
        train_display: str,
    ) -> str:
        """
        Format the 30-day history sentence for one specific train.

        `total_count` counts only runs that operated, so the on-time percentage
        never describes the cancelled ones. Stating it bare alongside a
        cancellation count reads as covering every run on record — the #1669
        contradiction. So the wording is scoped when both are present, and the
        percentage is dropped entirely when nothing ran, since
        `on_time_percentage` is then a `0.0` fallback rather than a measurement.

        Shared by the on-time and frequency-first bodies so the two cannot
        drift apart.

        Args:
            train_stats: 30-day stats for this train
            train_display: How to name the train, e.g. "Train 3918"

        Returns:
            The history sentence(s), ready to append to a summary body
        """
        cancelled_note = (
            f" Cancelled {train_stats.cancellation_count} "
            f"time{'s' if train_stats.cancellation_count != 1 else ''} in past 30 days."
        )
        if train_stats.total_count == 0:
            # Every recorded run was cancelled — no punctuality to report.
            return f"{train_display} has no completed runs on record.{cancelled_note}"
        if train_stats.cancellation_count > 0:
            return (
                f"{train_display} departed on time on "
                f"{train_stats.on_time_percentage:.0f}% of the runs that "
                f"operated.{cancelled_note}"
            )
        return (
            f"{train_display} historically departs on time "
            f"{train_stats.on_time_percentage:.0f}% of the time."
        )

    def _format_train_headline_body(
        self,
        dep_stats: OnTimeStats,
        arr_stats: OnTimeStats | None,
        train_stats: OnTimeStats,
        train_id: str,
        carrier_name: str | None,
        cancellations: int,
        destination: str | None = None,
        data_source: str | None = None,
    ) -> tuple[str, str]:
        """
        Format headline and body for train summary.

        Rules:
        - Cancellations lead the headline when present
        - Show departure % and arrival delay for similar trains
        - Show historical stats for this specific train

        Cancelled journeys never reach `OnTimeStats.total_count`, which is the
        on-time percentage's denominator, so any percentage stated here
        describes only the trains that ran. Where cancellations exist the text
        says so, and where nothing ran it is omitted rather than reporting the
        `0.0` fallback as a real statistic (issue #1669). Route scope solves
        the same problem with its ", the rest " connector, network scope by
        dropping the figure; this is the train-scope equivalent.
        """
        body_parts = []

        # Determine headline - always show on-time percentage
        if cancellations > 0:
            cancel_word = "cancellation" if cancellations == 1 else "cancellations"
            headline = f"{cancellations} {cancel_word}"
        elif dep_stats.total_count > 0:
            headline = f"Past two hours: {dep_stats.on_time_percentage:.0f}% on time"
        elif train_stats.total_count > 0:
            headline = f"Past two hours: {train_stats.on_time_percentage:.0f}% on time"
        elif train_stats.cancellation_count > 0:
            # Only cancellations on record for this train, so there is no
            # punctuality sample to quote a percentage from.
            cancel_word = (
                "cancellation"
                if train_stats.cancellation_count == 1
                else "cancellations"
            )
            headline = f"{train_stats.cancellation_count} {cancel_word} in past 30 days"
        else:
            return "", ""  # No data

        # Cancellation notice first
        if cancellations > 0:
            train_word = "train" if cancellations == 1 else "trains"
            body_parts.append(f"{cancellations} similar {train_word} cancelled.")

        # Similar trains stats (past 90 min). Requires at least one train that
        # actually ran — with an all-cancelled window the percentage is over an
        # empty population and "0% ... departing on time" is meaningless noise
        # next to the cancellation sentence already emitted above.
        if dep_stats.total_count > 0 and carrier_name:
            arr_avg = arr_stats.average_delay_minutes if arr_stats else None
            # Cancelled trains are excluded from the on-time denominator, so an
            # unqualified "100% of similar trains departing on time" directly
            # after "1 similar train cancelled" reads as a contradiction
            # (issue #1670). Name the population the percentage is actually
            # over whenever a cancellation is being reported alongside it.
            if cancellations > 0:
                subject = (
                    f"{dep_stats.on_time_percentage:.0f}% of the "
                    f"{dep_stats.total_count} similar {carrier_name} "
                    f"{'train' if dep_stats.total_count == 1 else 'trains'} that ran "
                    f"departed on time"
                )
            else:
                subject = (
                    f"{dep_stats.on_time_percentage:.0f}% of similar "
                    f"{carrier_name} trains departing on time"
                )

            if arr_avg is not None and arr_avg >= 1:
                body_parts.append(
                    f"{subject}, averaging {arr_avg:.0f} minutes late on arrival."
                )
            elif arr_stats is not None:
                body_parts.append(f"{subject}, arriving within schedule.")
            else:
                body_parts.append(f"{subject}.")

        # Historical stats for this train
        # For PATH/PATCO/LIRR/MNR, use destination instead of synthetic train_id
        if train_stats.has_data:
            if (
                data_source
                in (
                    "PATH",
                    "PATCO",
                    "LIRR",
                    "MNR",
                    "SUBWAY",
                    "METRA",
                    "MBTA",
                    "SEPTA_METRO",
                )
                and destination
            ):
                train_display = f"This {destination} train"
            else:
                train_display = f"Train {train_id}"
            body_parts.append(
                self._format_historical_train_stats(train_stats, train_display)
            )

        return headline, " ".join(body_parts)

    def _format_frequency_train_headline_body(
        self,
        dep_stats: OnTimeStats,
        train_stats: OnTimeStats,
        cancellations: int,
        destination: str | None = None,
    ) -> tuple[str, str]:
        """
        Format headline and body for frequency-first train summary (subway, PATH, PATCO).

        Emphasizes recent train count / headway for similar trains,
        and historical frequency for this specific train.
        """
        similar_count = dep_stats.total_count
        similar_total = similar_count + dep_stats.cancellation_count

        # Headline
        if cancellations > 0:
            cancel_word = "cancellation" if cancellations == 1 else "cancellations"
            headline = f"{cancellations} {cancel_word}"
        elif similar_total > 0:
            headway = SUMMARY_TIME_WINDOW_MINUTES / similar_total
            headline = f"Past two hours: every ~{headway:.0f} min"
        elif train_stats.has_data:
            headline = f"Historically ~{train_stats.total_count} trains per month"
        else:
            return "", ""

        # Body
        body_parts = []

        if cancellations > 0:
            cancel_word = "train" if cancellations == 1 else "trains"
            body_parts.append(f"{cancellations} similar {cancel_word} cancelled.")

        if similar_count > 0:
            headway = SUMMARY_TIME_WINDOW_MINUTES / similar_count
            body_parts.append(
                f"{similar_count} similar trains departed in the past "
                f"{SUMMARY_TIME_WINDOW_MINUTES // 60} hours, "
                f"averaging every {headway:.0f} minutes."
            )

        if train_stats.has_data:
            train_display = f"This {destination} train" if destination else "This train"
            body_parts.append(
                self._format_historical_train_stats(train_stats, train_display)
            )

        return headline, " ".join(body_parts)


summary_service = SummaryService()
