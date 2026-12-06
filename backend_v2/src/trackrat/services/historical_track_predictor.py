"""
Simplified historical track prediction service.

Uses hierarchical historical data to predict tracks with high accuracy.
No ML models required - just SQL queries and simple logic.
"""

from collections.abc import Sequence
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import and_, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from trackrat.config.station_configs import get_station_config
from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.services.track_occupancy import get_track_occupancy_service
from trackrat.utils.time import ET, now_et

logger = get_logger(__name__)

# Configuration thresholds (evaluated against raw run counts, not weights)
MIN_TRAIN_ID_RECORDS = 10  # Need at least 10 historical records for train ID
MIN_TIME_LINE_RECORDS = 10  # Need at least 10 historical records for time+line code
MIN_LINE_CODE_RECORDS = 25  # Need at least 25 historical records for line code
MIN_SERVICE_PROVIDER_RECORDS = (
    250  # Need at least 250 historical records for service provider
)

# Time window for time+line code matching (±30 minutes)
TIME_WINDOW_MINUTES = 30

# Bound distribution queries to recent history so Postgres can use the
# journey_date index and avoid sorting/hashing the full retention window
# (which exhausted /dev/shm and surfaced as DiskFullError on staging —
# issue #1168). Track patterns are stable, so 60 days is far above all
# MIN_*_RECORDS thresholds at every modeled station, and it stays within
# the data retention window (TRACKRAT_RETENTION_DAYS, default 60) so the
# query never scans for journeys the retention sweep has already deleted.
HISTORICAL_LOOKBACK_DAYS = 60

# Recency and day-of-week weighting (issue #2078).
# Runs halve in weight every 28 days of age. Within a service type
# (weekday / Saturday / Sunday — never mixed), runs on the exact same
# weekday receive 1.35 and runs on other days of the same service type
# receive 0.8.
RECENCY_HALF_LIFE_DAYS = 28.0
SAME_WEEKDAY_WEIGHT = 1.35
OTHER_SAME_SERVICE_DAY_WEIGHT = 0.8


def _service_type(d: date) -> str:
    """Classify a calendar date into weekday, saturday, or sunday."""
    wd = d.weekday()
    if wd < 5:
        return "weekday"
    return "saturday" if wd == 5 else "sunday"


def _date_from_departure(scheduled_departure: datetime | None) -> date:
    """Resolve an Eastern-time service date from a scheduled departure."""
    if scheduled_departure is None:
        return now_et().date()
    if scheduled_departure.tzinfo is not None:
        return scheduled_departure.astimezone(ET).date()
    return scheduled_departure.date()


def _aggregate_weighted_distribution(
    rows: Sequence[tuple[str, date, int]],
    target_date: date,
    reference_date: date,
) -> dict[str, Any] | None:
    """Aggregate ``(track, journey_date, count)`` rows into a weighted distribution.

    Filters rows to the same service type as ``target_date`` (weekday /
    Saturday / Sunday), weights each run by recency (28-day half-life) and
    day-of-week affinity, and tracks ``total_records`` as the unweighted count
    of matching runs so ``MIN_*_RECORDS`` thresholds stay count-based.
    """
    target_service = _service_type(target_date)
    target_weekday = target_date.weekday()

    track_weights: dict[str, float] = {}
    total_records = 0

    for track, row_date, count in rows:
        if _service_type(row_date) != target_service:
            continue
        total_records += count
        age_days = max(0, (reference_date - row_date).days)
        recency_weight = 0.5 ** (age_days / RECENCY_HALF_LIFE_DAYS)
        dow_weight = (
            SAME_WEEKDAY_WEIGHT
            if row_date.weekday() == target_weekday
            else OTHER_SAME_SERVICE_DAY_WEIGHT
        )
        track_weights[track] = (
            track_weights.get(track, 0.0) + count * recency_weight * dow_weight
        )

    if total_records == 0:
        return None

    total_weight = sum(track_weights.values())
    if total_weight <= 0:
        return None

    sorted_tracks = sorted(track_weights.items(), key=lambda kv: kv[1], reverse=True)
    probabilities = {track: weight / total_weight for track, weight in sorted_tracks}
    return {"track_probabilities": probabilities, "total_records": total_records}


class HistoricalTrackPredictor:
    """
    Simplified track prediction using historical patterns.

    Hierarchical approach:
    1. Try exact train ID (if >= 10 records)
    2. Fallback to static GTFS planned track when available (e.g., MNR GCT)
    3. Fallback to time-of-day + line code within ±30 min window (if >= 10 records)
    4. Fallback to line code (if >= 25 records)
    5. Fallback to service provider (if >= 250 records)
    6. Fallback to static distribution (configurable values)

    Historical levels filter to the target's service type (weekday / Saturday /
    Sunday) and weight runs by recency (28-day half-life) and day-of-week.

    Then remove occupied tracks (at every level, including the static
    fallback) and renormalize probabilities. If every candidate track is
    occupied, the distribution is served unfiltered instead.
    """

    def __init__(self) -> None:
        """Initialize the predictor."""
        self._occupancy_service: Any = None
        self._gtfs_service: Any = None

    @property
    def occupancy_service(self) -> Any:
        if self._occupancy_service is None:
            self._occupancy_service = get_track_occupancy_service()
        return self._occupancy_service

    @property
    def gtfs_service(self) -> Any:
        if self._gtfs_service is None:
            from trackrat.services.gtfs import GTFSService

            self._gtfs_service = GTFSService()
        return self._gtfs_service

    async def predict_track(
        self,
        station_code: str,
        train_id: str,
        line_code: str | None,
        data_source: str,
        scheduled_departure: datetime,
        db: AsyncSession,
        target_date: date | None = None,
    ) -> dict[str, Any] | None:
        """
        Predict track assignment using historical data.

        Args:
            station_code: Station code (e.g., 'NY')
            train_id: Train identifier (e.g., '3427')
            line_code: Line code (e.g., 'No', 'Mo')
            data_source: Service provider ('NJT' or 'AMTRAK')
            scheduled_departure: When the train is scheduled to depart
            db: Database session
            target_date: Optional service date override for day-of-week
                weighting and GTFS service lookup (defaults to
                ``scheduled_departure`` in ET)

        Returns:
            Dictionary with track probabilities and metadata, or None if
            insufficient data to make a prediction.
        """
        effective_target_date = target_date or _date_from_departure(scheduled_departure)

        logger.info(
            "historical_prediction_start",
            station_code=station_code,
            train_id=train_id,
            line_code=line_code,
            data_source=data_source,
        )

        # Steps 1-2: Walk the hierarchy from most to least specific, querying
        # each level only if the previous ones didn't already meet their
        # confidence threshold. Each level is the most expensive scan we run
        # (station+source spans every train at the station), so skipping
        # levels once a higher-priority match is found avoids running all
        # aggregates on every request.
        selected_dist = None
        prediction_level = None

        train_id_dist = await self._get_train_id_distribution(
            db, station_code, train_id, target_date=effective_target_date
        )
        if train_id_dist and train_id_dist["total_records"] >= MIN_TRAIN_ID_RECORDS:
            selected_dist = train_id_dist
            prediction_level = "train_id"
            logger.info(
                "using_train_id_prediction",
                train_id=train_id,
                records=train_id_dist["total_records"],
            )

        if selected_dist is None:
            planned_dist = await self._get_planned_track_distribution(
                db,
                station_code,
                train_id,
                data_source,
                effective_target_date,
            )
            if planned_dist:
                selected_dist = planned_dist
                prediction_level = "planned_track"
                logger.info(
                    "using_planned_track_prediction",
                    train_id=train_id,
                    station_code=station_code,
                    data_source=data_source,
                )

        if selected_dist is None and line_code and scheduled_departure:
            time_line_dist = await self._get_time_line_distribution(
                db,
                station_code,
                line_code,
                scheduled_departure,
                target_date=effective_target_date,
            )
            if (
                time_line_dist
                and time_line_dist["total_records"] >= MIN_TIME_LINE_RECORDS
            ):
                selected_dist = time_line_dist
                prediction_level = "time_line_code"
                logger.info(
                    "using_time_line_prediction",
                    line_code=line_code,
                    records=time_line_dist["total_records"],
                )

        if selected_dist is None and line_code:
            line_code_dist = await self._get_line_code_distribution(
                db, station_code, line_code, target_date=effective_target_date
            )
            if (
                line_code_dist
                and line_code_dist["total_records"] >= MIN_LINE_CODE_RECORDS
            ):
                selected_dist = line_code_dist
                prediction_level = "line_code"
                logger.info(
                    "using_line_code_prediction",
                    line_code=line_code,
                    records=line_code_dist["total_records"],
                )

        service_dist = None
        if selected_dist is None:
            service_dist = await self._get_service_distribution(
                db, station_code, data_source, target_date=effective_target_date
            )
            if (
                service_dist
                and service_dist["total_records"] >= MIN_SERVICE_PROVIDER_RECORDS
            ):
                selected_dist = service_dist
                prediction_level = "service_provider"
                logger.info(
                    "using_service_prediction",
                    data_source=data_source,
                    records=service_dist["total_records"],
                )

        if selected_dist is None:
            # Final fallback: static distribution (configured stations only).
            # It flows through the same occupancy filtering below — previously
            # this path skipped filtering entirely (issue #1676).
            selected_dist = self._get_static_distribution(station_code, data_source)
            if selected_dist is None:
                return None
            prediction_level = "static_fallback"
            logger.info(
                "using_static_fallback",
                station_code=station_code,
                train_id=train_id,
                service_records=service_dist["total_records"] if service_dist else 0,
                reason="insufficient_historical_data",
            )

        # Step 3: Get occupied tracks
        occupied_response = await self.occupancy_service.get_occupied_tracks(
            station_code
        )
        occupied_tracks = set(occupied_response.occupied_tracks)

        logger.info(
            "occupied_tracks_fetched",
            station_code=station_code,
            count=len(occupied_tracks),
            tracks=list(occupied_tracks),
        )

        # Step 4: Remove occupied tracks and renormalize
        available_probs = {
            track: prob
            for track, prob in selected_dist["track_probabilities"].items()
            if track not in occupied_tracks
        }
        occupied_removed = len(selected_dist["track_probabilities"]) - len(
            available_probs
        )

        # Renormalize so probabilities sum to 1.0
        total_available_prob = sum(available_probs.values())
        if total_available_prob > 0:
            normalized_probs = {
                track: prob / total_available_prob
                for track, prob in available_probs.items()
            }
        else:
            # Every candidate track is occupied. One of them will free up for
            # this train, and this distribution is still the best signal for
            # which — serve it unfiltered rather than swapping to the
            # provider-wide static table, which knows nothing about this train.
            logger.warning(
                "all_candidate_tracks_occupied",
                station_code=station_code,
                candidate_tracks=list(selected_dist["track_probabilities"].keys()),
                occupied_tracks=list(occupied_tracks),
            )
            normalized_probs = dict(selected_dist["track_probabilities"])
            occupied_removed = 0

        # Step 5: Convert tracks to platforms for NY Penn
        platform_probs = self._convert_tracks_to_platforms(
            normalized_probs, station_code
        )

        # Step 6: Get top platforms (for compatibility, though iOS doesn't use these)
        sorted_platforms = sorted(
            platform_probs.items(), key=lambda x: x[1], reverse=True
        )

        primary_platform = sorted_platforms[0][0] if sorted_platforms else "Unknown"
        confidence = sorted_platforms[0][1] if sorted_platforms else 0.0
        top_3_platforms = [platform for platform, _ in sorted_platforms[:3]]

        # Step 7: Build response with platform probabilities
        return {
            "platform_probabilities": platform_probs,  # Now contains platforms, not tracks
            "primary_prediction": primary_platform,  # Platform name for compatibility
            "confidence": confidence,  # Keep for compatibility
            "top_3": top_3_platforms,  # Platform names for compatibility
            "model_version": f"historical_v1_{prediction_level}",
            "features_used": {
                "prediction_level": prediction_level,
                "historical_records": selected_dist["total_records"],
                "unique_tracks_in_history": len(selected_dist["track_probabilities"]),
                "occupied_tracks_removed": occupied_removed,
                "occupied_tracks": sorted(occupied_tracks),
                "train_id": train_id,
                "line_code": line_code,
                "data_source": data_source,
                "station_code": station_code,
            },
        }

    async def _query_weighted_distribution(
        self,
        db: AsyncSession,
        station_code: str,
        extra_filters: list[Any],
        target_date: date | None = None,
    ) -> dict[str, Any] | None:
        """Query partition-pruned ``(track, journey_date, count)`` history and weight it."""
        today = now_et().date()
        cutoff_date = today - timedelta(days=HISTORICAL_LOOKBACK_DAYS)
        max_date = today + timedelta(days=1)
        effective_target_date = target_date or today

        query = (
            select(
                JourneyStop.track,
                TrainJourney.journey_date,
                func.count(JourneyStop.id).label("count"),
            )
            .join(
                TrainJourney,
                and_(
                    JourneyStop.journey_id == TrainJourney.id,
                    JourneyStop.journey_date == TrainJourney.journey_date,
                ),
            )
            .where(
                and_(
                    JourneyStop.station_code == station_code,
                    TrainJourney.journey_date >= cutoff_date,
                    JourneyStop.journey_date >= cutoff_date,
                    JourneyStop.journey_date <= max_date,
                    JourneyStop.track.is_not(None),
                    *extra_filters,
                )
            )
            .group_by(JourneyStop.track, TrainJourney.journey_date)
        )

        result = await db.execute(query)
        rows = result.all()

        if not rows:
            return None

        return _aggregate_weighted_distribution(
            [(row[0], row[1], row[2]) for row in rows],
            target_date=effective_target_date,
            reference_date=today,
        )

    async def _get_train_id_distribution(
        self,
        db: AsyncSession,
        station_code: str,
        train_id: str,
        target_date: date | None = None,
    ) -> dict[str, Any] | None:
        """Get weighted track distribution for specific train ID."""
        dist = await self._query_weighted_distribution(
            db,
            station_code,
            [TrainJourney.train_id == train_id],
            target_date=target_date,
        )
        if dist:
            logger.debug(
                "train_id_distribution",
                train_id=train_id,
                total_records=dist["total_records"],
                unique_tracks=len(dist["track_probabilities"]),
            )
        return dist

    async def _get_planned_track_distribution(
        self,
        db: AsyncSession,
        station_code: str,
        train_id: str,
        data_source: str,
        target_date: date,
    ) -> dict[str, Any] | None:
        """Get a point distribution from the static GTFS planned track, if any."""
        planned_track = await self.gtfs_service.get_planned_track_at_station(
            db=db,
            data_source=data_source,
            train_id=train_id,
            target_date=target_date,
            station_code=station_code,
        )
        if not planned_track:
            return None
        logger.debug(
            "planned_track_distribution",
            train_id=train_id,
            station_code=station_code,
            data_source=data_source,
            track=planned_track,
        )
        return {"track_probabilities": {planned_track: 1.0}, "total_records": 0}

    async def _get_time_line_distribution(
        self,
        db: AsyncSession,
        station_code: str,
        line_code: str,
        scheduled_departure: datetime,
        target_date: date | None = None,
    ) -> dict[str, Any] | None:
        """Get weighted track distribution for trains on this line at a similar time of day.

        Matches stops where the scheduled departure is within ±TIME_WINDOW_MINUTES
        of the target time, handling midnight wraparound.
        """
        target_minutes = scheduled_departure.hour * 60 + scheduled_departure.minute

        stop_minutes = func.extract(
            "hour", JourneyStop.scheduled_departure
        ) * 60 + func.extract("minute", JourneyStop.scheduled_departure)

        # Absolute difference in minutes, handling midnight wraparound via
        # LEAST(|diff|, 1440 - |diff|)
        raw_diff = func.abs(stop_minutes - target_minutes)
        circular_diff = case(
            (raw_diff <= 720, raw_diff),
            else_=1440 - raw_diff,
        )

        effective_target_date = target_date or _date_from_departure(scheduled_departure)
        dist = await self._query_weighted_distribution(
            db,
            station_code,
            [
                TrainJourney.line_code == line_code,
                JourneyStop.scheduled_departure.is_not(None),
                circular_diff <= TIME_WINDOW_MINUTES,
            ],
            target_date=effective_target_date,
        )
        if dist:
            logger.debug(
                "time_line_distribution",
                line_code=line_code,
                target_minutes=target_minutes,
                total_records=dist["total_records"],
                unique_tracks=len(dist["track_probabilities"]),
            )
        return dist

    async def _get_line_code_distribution(
        self,
        db: AsyncSession,
        station_code: str,
        line_code: str,
        target_date: date | None = None,
    ) -> dict[str, Any] | None:
        """Get weighted track distribution for trains on this line."""
        dist = await self._query_weighted_distribution(
            db,
            station_code,
            [TrainJourney.line_code == line_code],
            target_date=target_date,
        )
        if dist:
            logger.debug(
                "line_code_distribution",
                line_code=line_code,
                total_records=dist["total_records"],
                unique_tracks=len(dist["track_probabilities"]),
            )
        return dist

    async def _get_service_distribution(
        self,
        db: AsyncSession,
        station_code: str,
        data_source: str,
        target_date: date | None = None,
    ) -> dict[str, Any] | None:
        """Get weighted track distribution for service provider."""
        dist = await self._query_weighted_distribution(
            db,
            station_code,
            [TrainJourney.data_source == data_source],
            target_date=target_date,
        )
        if dist:
            logger.debug(
                "service_distribution",
                data_source=data_source,
                total_records=dist["total_records"],
                unique_tracks=len(dist["track_probabilities"]),
            )
        return dist

    def _get_static_distribution(
        self, station_code: str, data_source: str
    ) -> dict[str, Any] | None:
        """
        Static track distribution based on configured values.

        This is the final fallback when we don't have enough historical data
        even at the service provider level (< 250 records). Returns the same
        ``{"track_probabilities", "total_records"}`` shape as the historical
        levels so occupancy filtering and platform conversion apply uniformly.

        Returns None if no static distribution is configured for this station,
        indicating that predictions should not be shown.
        """

        # Static distributions based on historical data (NY Penn only)
        # Raw counts: NJT = [536,602,629,546,12,77,211,157,236,262,210,226,289,64,37,5,0,0,0,0,0]
        #           Amtrak = [0,0,2,0,213,187,146,217,142,170,165,214,165,419,179,22,0,0,0,0,2]

        # Calculate probabilities from raw counts
        njt_counts = [
            536,
            602,
            629,
            546,
            12,
            77,
            211,
            157,
            236,
            262,
            210,
            226,
            289,
            64,
            37,
            5,
            0,
            0,
            0,
            0,
            0,
        ]
        njt_total = sum(njt_counts)
        njt_probs = {}
        for i, count in enumerate(njt_counts, 1):
            if count > 0:  # Only include tracks with non-zero probability
                njt_probs[str(i)] = count / njt_total

        amtrak_counts = [
            0,
            0,
            2,
            0,
            213,
            187,
            146,
            217,
            142,
            170,
            165,
            214,
            165,
            419,
            179,
            22,
            0,
            0,
            0,
            0,
            2,
        ]
        amtrak_total = sum(amtrak_counts)
        amtrak_probs = {}
        for i, count in enumerate(amtrak_counts, 1):
            if count > 0:  # Only include tracks with non-zero probability
                amtrak_probs[str(i)] = count / amtrak_total

        static_distributions = {
            "NY": {"NJT": njt_probs, "AMTRAK": amtrak_probs}
            # Other stations can be added here as historical data accumulates
        }

        # Get static distribution for this station and service
        if station_code not in static_distributions:
            # No static distribution for this station - don't show predictions
            logger.info(
                "no_static_distribution",
                station_code=station_code,
                reason="station_not_configured",
            )
            return None

        if data_source not in static_distributions[station_code]:
            # No static distribution for this service at this station
            logger.info(
                "no_static_distribution",
                station_code=station_code,
                data_source=data_source,
                reason="service_not_configured",
            )
            return None

        return {
            "track_probabilities": static_distributions[station_code][data_source],
            "total_records": 0,
        }

    def _convert_tracks_to_platforms(
        self, track_probabilities: dict[str, float], station_code: str
    ) -> dict[str, float]:
        """
        Convert individual track probabilities to platform probabilities.

        For stations with platform_mappings in station_configs (e.g., NY Penn, GCT),
        tracks sharing an island platform are grouped and their probabilities summed.
        For stations without platform_mappings, tracks are returned as-is.

        Args:
            track_probabilities: Dictionary of track -> probability
            station_code: Station code (e.g., 'NY', 'GCT')

        Returns:
            Dictionary of platform -> probability
        """
        config = get_station_config(station_code)
        platform_mappings = config.get("platform_mappings")

        if not platform_mappings:
            return track_probabilities

        # Build inverse mapping: platform_name -> [track, ...]
        inverse: dict[str, list[str]] = {}
        for track, platform_name in platform_mappings.items():
            inverse.setdefault(platform_name, []).append(track)

        platform_probabilities: dict[str, float] = {}

        for platform_name, tracks in inverse.items():
            total_prob = sum(track_probabilities.get(track, 0.0) for track in tracks)
            if total_prob > 0:
                platform_probabilities[platform_name] = total_prob

        # Include tracks not in any platform mapping (e.g., LIRR Madison tracks at GCT)
        mapped_tracks = set(platform_mappings.keys())
        for track, prob in track_probabilities.items():
            if track not in mapped_tracks and prob > 0:
                platform_probabilities[track] = prob

        return platform_probabilities


# Create singleton instance
historical_track_predictor = HistoricalTrackPredictor()
