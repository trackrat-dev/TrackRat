"""
Metro-North unified collector for train discovery and journey updates.

Uses the MNRClient to fetch GTFS-RT data and creates/updates TrainJourney records.
Follows the same pattern as the LIRR collector for consistency.
"""

import asyncio
import logging
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from trackrat.collectors.base import FeedFetchError
from trackrat.collectors.mnr.client import MnrArrival, MNRClient
from trackrat.collectors.mta_common import (
    JOURNEY_UPDATE_LOAD_OPTIONS,
    ORIGIN_TRAVEL_BUFFER,
    build_complete_stops,
    check_journey_completed,
    expire_unseen_journey,
    group_candidate_trips_by_overlap,
    infer_direction_from_terminals,
    infer_missing_origin,
    origin_actual_departure,
    select_matching_trip,
    set_stop_track,
    synthetic_origin_departure,
    update_journey_metadata,
    update_stop_departure_status,
)
from trackrat.config.stations import (
    MNR_ROUTES,
    get_station_name,
)
from trackrat.db.engine import get_session
from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.services.gtfs import GTFSService
from trackrat.services.transit_analyzer import TransitAnalyzer
from trackrat.utils.time import ET, normalize_to_et, now_et

logger = logging.getLogger(__name__)

# Outer bound on the feed fetch. Generous relative to the per-phase timeouts in
# MNRClient, but still leaves the bulk of the 480s scheduler budget for DB
# work when the upstream MTA endpoint is degraded.
_FEED_FETCH_TIMEOUT_SECONDS = 60.0

# Max acceptable divergence between live RT arrival times and a candidate
# journey or static schedule. Wide enough to absorb severe commuter-rail delays
# while rejecting wrong-day matches (~23-24h apart).
_MAX_TIME_DRIFT = timedelta(hours=5)

# Early-morning ET hour cutoff below which an unmatched trip checks the
# previous service day's GTFS static schedule. Live MNR static GTFS encodes
# late-night runs up to 24:10-26:01 (00:10-02:01 ET) on the previous service
# day alongside pre-midnight runs that cross midnight; 04:00 sits cleanly in
# the overnight dead zone before morning service begins.
_EARLY_MORNING_ROLLOVER_HOUR = 4


def _generate_train_id(train_number: str) -> str:
    """
    Generate a stable train ID for Metro-North trains.

    Format: M{train_number} (e.g. "M671"). Keyed on the public train number
    rather than the GTFS-RT trip_id, which changes on every run and so never
    links a train to its own history.
    """
    return f"M{train_number}"


def _is_plausible_continuation(
    arrival_time: datetime,
    scheduled_departure: Any,
    scheduled_arrival: Any,
    actual_arrival: Any,
) -> bool:
    """Whether ``arrival_time`` lies within a plausible window of a journey.

    Guards cross-midnight service-day resolution and JIT matching against
    attaching a live run to a different day's journey with the same train_id.
    """
    ref_times = [
        normalize_to_et(t)
        for t in (scheduled_departure, scheduled_arrival, actual_arrival)
        if isinstance(t, datetime)
    ]
    if not ref_times:
        return True
    arrival_et = normalize_to_et(arrival_time)
    return (
        min(ref_times) - _MAX_TIME_DRIFT
        <= arrival_et
        <= max(ref_times) + _MAX_TIME_DRIFT
    )


def _static_stops_match_arrivals(
    arrivals: list[MnrArrival], static_stops: list[dict[str, Any]]
) -> bool:
    """Whether GTFS static stop times plausibly belong to the same run as RT.

    Rejects wrong-day static schedules (e.g. Tuesday night's 23:45 schedule or
    a 24:xx trip parsed on the wrong service day, ~23-24h away from live RT).
    """
    static_by_station: dict[str, datetime] = {}
    static_times: list[datetime] = []
    for stop in static_stops:
        code = stop.get("station_code")
        arr_time = stop.get("arrival_time")
        if code and isinstance(arr_time, datetime):
            arr_et = normalize_to_et(arr_time)
            static_by_station.setdefault(code, arr_et)
            static_times.append(arr_et)

    if not static_times:
        return False

    shared_diffs = [
        abs(normalize_to_et(arr.arrival_time) - static_by_station[arr.station_code])
        for arr in arrivals
        if arr.station_code in static_by_station
    ]
    if shared_diffs:
        return max(shared_diffs) <= _MAX_TIME_DRIFT

    first_et = normalize_to_et(arrivals[0].arrival_time)
    return (
        min(static_times) - _MAX_TIME_DRIFT
        <= first_et
        <= max(static_times) + _MAX_TIME_DRIFT
    )


class MNRCollector:
    """
    Unified Metro-North collector that discovers trains and updates journeys.

    Polls the GTFS-RT feed every collection cycle to:
    1. Discover new trains (create TrainJourney records)
    2. Update existing trains with real-time data (delays, stops)

    Similar to LIRR's unified collector pattern.
    """

    def __init__(self, client: MNRClient | None = None) -> None:
        """Initialize collector.

        Args:
            client: Optional MNRClient instance. Creates new one if not provided.
        """
        self.client = client or MNRClient()
        self._owns_client = client is None
        self._gtfs_service = GTFSService()

    async def run(self) -> dict[str, Any]:
        """
        Main entry point for the collector.

        Creates a database session and runs collection.

        Returns:
            Statistics dict with discovery/update counts
        """
        try:
            async with get_session() as session:
                return await self.collect(session)
        finally:
            if self._owns_client:
                await self.client.close()

    async def _resolve_service_dates(
        self, session: AsyncSession, feed_arrivals: dict[str, datetime]
    ) -> dict[str, date]:
        """Pin each trip to the service day its live journey row is filed under.

        GTFS-RT prunes stops a train has already passed, so partway through a
        cross-midnight run (e.g. 23:45 Mon -> 00:45 Tue) the earliest remaining
        arrival rolls to Tuesday. Keying blindly on that date misses Monday's
        row, merges Monday's live arrivals onto Tuesday night's static schedule,
        and leaves a dead (train_id, Tue) row that poisons Tuesday's real run.

        A trip keeps its feed date unless an active (not completed, cancelled,
        or expired) previous-day row for the same train_id exists whose time
        span is plausibly this run, in which case it stays on feed_date - 1.
        """
        if not feed_arrivals:
            return {}

        feed_dates = {
            train_id: normalize_to_et(ts).date()
            for train_id, ts in feed_arrivals.items()
        }
        earliest = min(feed_dates.values()) - timedelta(days=1)
        latest = max(feed_dates.values())
        result = await session.execute(
            select(
                TrainJourney.train_id,
                TrainJourney.journey_date,
                TrainJourney.scheduled_departure,
                TrainJourney.scheduled_arrival,
                TrainJourney.actual_arrival,
            ).where(
                TrainJourney.data_source == "MNR",
                TrainJourney.train_id.in_(feed_dates.keys()),
                TrainJourney.journey_date >= earliest,
                TrainJourney.journey_date <= latest,
                TrainJourney.is_completed.is_not(True),
                TrainJourney.is_cancelled.is_not(True),
                TrainJourney.is_expired.is_not(True),
            )
        )
        live_rows: dict[
            tuple[str, date], tuple[datetime | None, datetime | None, datetime | None]
        ] = {}
        for train_id, jdate, sched_dep, sched_arr, act_arr in result.all():
            live_rows[(train_id, jdate)] = (sched_dep, sched_arr, act_arr)

        resolved: dict[str, date] = {}
        for train_id, feed_date in feed_dates.items():
            prev_date = feed_date - timedelta(days=1)
            if (train_id, feed_date) in live_rows:
                resolved[train_id] = feed_date
            elif (train_id, prev_date) in live_rows and _is_plausible_continuation(
                feed_arrivals[train_id], *live_rows[(train_id, prev_date)]
            ):
                resolved[train_id] = prev_date
            else:
                resolved[train_id] = feed_date
        return resolved

    async def collect(self, session: AsyncSession) -> dict[str, Any]:
        """
        Collect Metro-North train data.

        1. Fetch all arrivals from GTFS-RT feed
        2. Group by trip_id to identify unique trains
        3. For each train, create or update TrainJourney record

        Args:
            session: Database session

        Returns:
            Statistics dict
        """
        stats = {
            "discovered": 0,
            "updated": 0,
            "expired": 0,
            "errors": 0,
            "total_arrivals": 0,
        }

        try:
            collection_start = now_et()

            # Fetch all arrivals. Wrap in wait_for so an upstream MTA outage
            # (hung connects, stalled reads beyond the phase timeouts) can't
            # consume the whole 480s scheduler budget — abort with
            # FeedFetchError so run_with_freshness_check preserves
            # last_successful_run and retries next cycle.
            try:
                arrivals = await asyncio.wait_for(
                    self.client.get_all_arrivals(),
                    timeout=_FEED_FETCH_TIMEOUT_SECONDS,
                )
            except TimeoutError as e:
                logger.warning(
                    "mnr_feed_fetch_timed_out | timeout_s=%.1f",
                    _FEED_FETCH_TIMEOUT_SECONDS,
                )
                raise FeedFetchError("MNR feed fetch timed out") from e

            stats["total_arrivals"] = len(arrivals)

            if not arrivals:
                logger.warning("No MNR arrivals found in GTFS-RT feed")
                return stats

            # Group arrivals by trip_id
            trips: dict[str, list[MnrArrival]] = {}
            for arrival in arrivals:
                if arrival.trip_id not in trips:
                    trips[arrival.trip_id] = []
                trips[arrival.trip_id].append(arrival)

            # Resolve service dates once up front so _process_trip and the
            # unseen-journey expiry pass agree on every trip's key.
            feed_arrivals = {
                _generate_train_id(trip_arrivals[0].train_number): min(
                    a.arrival_time for a in trip_arrivals
                )
                for trip_arrivals in trips.values()
            }
            service_dates = await self._resolve_service_dates(session, feed_arrivals)
            present_journey_keys: set[tuple[str, date]] = set(service_dates.items())

            logger.info(f"Found {len(trips)} MNR trips in GTFS-RT feed")

            # Process each trip inside a savepoint, committing in batches
            # to preserve partial progress on timeout or late-stage failure.
            batch_size = 50
            trips_in_batch = 0
            analyzed_journeys: list[TrainJourney] = []
            for trip_id, trip_arrivals in trips.items():
                train_id = _generate_train_id(trip_arrivals[0].train_number)
                try:
                    async with session.begin_nested():
                        result, journey = await self._process_trip(
                            session,
                            trip_id,
                            trip_arrivals,
                            service_dates[train_id],
                        )
                        if result == "discovered":
                            stats["discovered"] += 1
                        elif result == "updated":
                            stats["updated"] += 1
                        if journey is not None:
                            if (
                                journey.train_id is not None
                                and journey.journey_date is not None
                            ):
                                present_journey_keys.add(
                                    (journey.train_id, journey.journey_date)
                                )
                            if journey.id is not None:
                                analyzed_journeys.append(journey)
                except Exception as e:
                    logger.error(f"Error processing MNR trip {trip_id}: {e}")
                    stats["errors"] += 1

                trips_in_batch += 1
                if trips_in_batch >= batch_size:
                    await session.commit()
                    trips_in_batch = 0

            # If every trip failed, raise so scheduler marks this run as failed
            if stats["errors"] > 0 and stats["discovered"] + stats["updated"] == 0:
                raise RuntimeError(
                    f"MNR collection: all {stats['errors']} trips failed, "
                    f"no successful discoveries or updates"
                )

            # Batched segment analysis for all processed journeys. Moving this
            # out of the per-trip loop eliminates the O(trips * stops)
            # per-segment SELECTs that dominate per-cycle cost.
            transit_analyzer = TransitAnalyzer()
            await transit_analyzer.analyze_new_segments_bulk(session, analyzed_journeys)

            # Expire active OBSERVED journeys not seen in this collection cycle.
            today = collection_start.date()
            stale_result = await session.execute(
                select(TrainJourney).where(
                    TrainJourney.data_source == "MNR",
                    TrainJourney.observation_type == "OBSERVED",
                    TrainJourney.journey_date >= today - timedelta(days=1),
                    TrainJourney.is_completed == False,  # noqa: E712
                    TrainJourney.is_expired == False,  # noqa: E712
                    TrainJourney.is_cancelled == False,  # noqa: E712
                    TrainJourney.last_updated_at < collection_start,
                )
            )
            for journey in stale_result.scalars():
                if (journey.train_id, journey.journey_date) in present_journey_keys:
                    continue
                journey.api_error_count = (journey.api_error_count or 0) + 1
                if journey.api_error_count >= 3:
                    await expire_unseen_journey(session, journey, collection_start)
                    stats["expired"] += 1
                    logger.info(
                        f"MNR journey expired: {journey.train_id} "
                        f"(error_count={journey.api_error_count})"
                    )

            await session.commit()
            logger.info(
                f"MNR collection complete: {stats['discovered']} discovered, "
                f"{stats['updated']} updated, {stats['expired']} expired, "
                f"{stats['errors']} errors"
            )

        except Exception as e:
            logger.error(f"MNR collection failed: {e}")
            await session.rollback()
            raise

        return stats

    async def _process_trip(
        self,
        session: AsyncSession,
        trip_id: str,
        arrivals: list[MnrArrival],
        journey_date: date | None = None,
    ) -> tuple[str | None, TrainJourney | None]:
        """
        Process a single trip from the GTFS-RT feed.

        Creates a new TrainJourney if this trip doesn't exist,
        or updates the existing one with new stop times.

        Args:
            session: Database session
            trip_id: GTFS trip_id
            arrivals: List of arrivals for this trip
            journey_date: Resolved service date (from :meth:`_resolve_service_dates`).
                Defaults to the ET date of the earliest arrival when omitted.

        Returns:
            Tuple of (result_type, journey) where result_type is
            "discovered", "updated", or None. The journey reference is
            returned so the caller can batch post-processing (e.g.,
            TransitAnalyzer) after the per-trip loop completes.
        """
        if not arrivals:
            return None, None

        # Sort arrivals by time to get stop sequence
        arrivals.sort(key=lambda a: a.arrival_time)

        # Get trip info from first arrival
        first_arrival = arrivals[0]
        last_arrival = arrivals[-1]
        route_id = first_arrival.route_id

        # Get route info
        route_info = MNR_ROUTES.get(route_id)
        if route_info:
            line_code, line_name, line_color = route_info
        else:
            line_code = f"MNR-{route_id}"
            line_name = f"Metro-North Route {route_id}"
            line_color = "#0039A6"  # Default MNR blue

        # Determine origin and destination
        origin_code = first_arrival.station_code
        terminal_code = last_arrival.station_code

        # Generate train ID
        train_id = _generate_train_id(first_arrival.train_number)

        # Determine journey date (in Eastern time)
        arrival_et = first_arrival.arrival_time.astimezone(ET)
        if journey_date is None:
            journey_date = arrival_et.date()

        # Check if journey already exists
        existing = await session.execute(
            select(TrainJourney)
            .where(
                TrainJourney.train_id == train_id,
                TrainJourney.journey_date == journey_date,
                TrainJourney.data_source == "MNR",
            )
            .options(*JOURNEY_UPDATE_LOAD_OPTIONS)
        )
        journey = existing.scalar_one_or_none()

        if journey is not None and (journey.is_completed or journey.is_cancelled):
            return None, None

        static_stops: list[dict[str, Any]] | None = None
        if journey is None:
            # Backfill missing stops from GTFS static (e.g., RT feed may
            # drop origin terminal from outbound trips)
            static_stops = await self._gtfs_service.get_static_stop_times(
                session, "MNR", first_arrival.train_number, journey_date
            )
            if static_stops and not _static_stops_match_arrivals(
                arrivals, static_stops
            ):
                logger.warning(
                    "MNR GTFS static backfill time mismatch for trip %s "
                    "(train %s on %s); rejecting mismatched schedule",
                    trip_id,
                    train_id,
                    journey_date,
                )
                static_stops = None

            # MNR encodes some post-midnight departures (24:xx/25:xx) and all
            # pre-midnight cross-midnight runs on the previous service day.
            # When an early-morning trip has no matching schedule on
            # journey_date, check journey_date - 1 before falling back to RT.
            if (
                static_stops is None
                and journey_date == arrival_et.date()
                and arrival_et.hour < _EARLY_MORNING_ROLLOVER_HOUR
            ):
                prev_date = journey_date - timedelta(days=1)
                prev_static = await self._gtfs_service.get_static_stop_times(
                    session, "MNR", first_arrival.train_number, prev_date
                )
                if prev_static and _static_stops_match_arrivals(arrivals, prev_static):
                    prev_existing = await session.execute(
                        select(TrainJourney)
                        .where(
                            TrainJourney.train_id == train_id,
                            TrainJourney.journey_date == prev_date,
                            TrainJourney.data_source == "MNR",
                        )
                        .options(*JOURNEY_UPDATE_LOAD_OPTIONS)
                    )
                    prev_journey = prev_existing.scalar_one_or_none()
                    journey_date = prev_date
                    if prev_journey is not None:
                        if prev_journey.is_completed or prev_journey.is_cancelled:
                            return None, None
                        journey = prev_journey
                    else:
                        static_stops = prev_static

        if journey is None:
            if static_stops:
                merged_stops, origin_code, terminal_code = build_complete_stops(
                    arrivals, static_stops
                )
                if not merged_stops:
                    # All static stops had unmapped station codes
                    logger.warning(
                        "MNR GTFS static backfill returned no usable stops "
                        "for trip %s; falling back to RT-only stops",
                        trip_id,
                    )
            else:
                merged_stops = None
                logger.warning(
                    "MNR GTFS static backfill unavailable for trip %s; "
                    "falling back to RT-only stops",
                    trip_id,
                )

            # When GTFS backfill produced no usable stops, infer origin
            # for outbound trains whose origin terminal was dropped from RT.
            # MNR GTFS-RT never sets direction_id, so infer from stop order.
            inferred_origin: str | None = None
            origin_actual: datetime | None = None
            if not merged_stops:
                effective_direction = infer_direction_from_terminals(
                    last_arrival.station_code, "MNR"
                )
                candidate_origin = infer_missing_origin(
                    first_arrival.station_code, effective_direction, "MNR"
                )
                if candidate_origin:
                    # Only accept the inference if the train could already have
                    # left that terminal; a future departure contradicts the
                    # already-passed premise — e.g. a not-yet-departed trip
                    # whose origin is simply absent from RT (#1689).
                    origin_actual = synthetic_origin_departure(
                        first_arrival.arrival_time, now_et()
                    )
                    if origin_actual:
                        inferred_origin = candidate_origin
                        origin_code = candidate_origin

            # Skip trips with fewer than 2 usable stops when no static
            # backfill is available.  A 1-stop journey with origin == destination
            # is nonsensical (train sitting at terminal with no predictions yet).
            effective_stop_count = (
                len(merged_stops)
                if merged_stops
                else len(arrivals) + (1 if inferred_origin else 0)
            )
            if effective_stop_count < 2:
                logger.debug(
                    "Skipping MNR trip %s: only %d usable stop(s)",
                    trip_id,
                    effective_stop_count,
                )
                return None, None

            # Compute scheduled times
            if merged_stops:
                sched_departure = merged_stops[0]["scheduled_departure"]
                sched_arrival = merged_stops[-1]["scheduled_arrival"]
            else:
                first_delay = timedelta(seconds=first_arrival.delay_seconds)
                last_delay = timedelta(seconds=last_arrival.delay_seconds)
                first_sched = first_arrival.arrival_time - first_delay
                sched_departure = (
                    first_sched - ORIGIN_TRAVEL_BUFFER
                    if inferred_origin
                    else first_sched
                )
                sched_arrival = last_arrival.arrival_time - last_delay

            # Create new journey
            journey = TrainJourney(
                train_id=train_id,
                journey_date=journey_date,
                data_source="MNR",
                observation_type="OBSERVED",
                line_code=line_code,
                line_name=line_name,
                line_color=line_color,
                destination=get_station_name(terminal_code),
                origin_station_code=origin_code,
                terminal_station_code=terminal_code,
                scheduled_departure=sched_departure,
                scheduled_arrival=sched_arrival,
                # Set from the origin stop once the stops exist, below.
                actual_departure=None,
                has_complete_journey=True,
                stops_count=(
                    len(merged_stops)
                    if merged_stops
                    else len(arrivals) + (1 if inferred_origin else 0)
                ),
                is_cancelled=False,
                is_completed=False,
                api_error_count=0,
                is_expired=False,
                discovery_station_code=first_arrival.station_code,
            )
            session.add(journey)
            await session.flush()

            # Create stops — collect into local list to avoid lazy-loading
            # journey.stops in async context (MissingGreenlet)
            created_stops: list[JourneyStop] = []
            if merged_stops:
                for stop_data in merged_stops:
                    stop = JourneyStop(
                        journey_id=journey.id,
                        journey_date=journey.journey_date,
                        station_code=stop_data["station_code"],
                        station_name=get_station_name(stop_data["station_code"]),
                        stop_sequence=stop_data["stop_sequence"],
                        scheduled_arrival=stop_data["scheduled_arrival"],
                        scheduled_departure=stop_data["scheduled_departure"],
                        actual_arrival=stop_data["actual_arrival"],
                        actual_departure=stop_data["actual_departure"],
                        updated_arrival=stop_data["updated_arrival"],
                        updated_departure=stop_data["updated_departure"],
                        track=stop_data["track"],
                        has_departed_station=stop_data["has_departed"],
                        arrival_source=(
                            "api_observed" if stop_data["actual_arrival"] else None
                        ),
                    )
                    session.add(stop)
                    created_stops.append(stop)
            else:
                # Synthesize a departed origin stop when the origin terminal
                # was dropped from GTFS-RT and static backfill is unavailable
                if inferred_origin and origin_actual:
                    stop = JourneyStop(
                        journey_id=journey.id,
                        journey_date=journey.journey_date,
                        station_code=inferred_origin,
                        station_name=get_station_name(inferred_origin),
                        stop_sequence=1,
                        scheduled_arrival=sched_departure,
                        scheduled_departure=sched_departure,
                        actual_arrival=origin_actual,
                        actual_departure=origin_actual,
                        updated_arrival=origin_actual,
                        updated_departure=origin_actual,
                        track=None,
                        has_departed_station=True,
                        departure_source="synthetic_origin",
                        arrival_source="scheduled_fallback",
                    )
                    session.add(stop)
                    created_stops.append(stop)

                start_seq = 2 if inferred_origin else 1
                seen_codes: set[str] = set()
                if inferred_origin:
                    seen_codes.add(inferred_origin)
                seq = start_seq
                for arr in arrivals:
                    if arr.station_code in seen_codes:
                        continue
                    seen_codes.add(arr.station_code)
                    delay = timedelta(seconds=arr.delay_seconds)
                    stop = JourneyStop(
                        journey_id=journey.id,
                        journey_date=journey.journey_date,
                        station_code=arr.station_code,
                        station_name=get_station_name(arr.station_code),
                        stop_sequence=seq,
                        scheduled_arrival=arr.arrival_time - delay,
                        scheduled_departure=(
                            (arr.departure_time - delay)
                            if arr.departure_time
                            else (arr.arrival_time - delay)
                        ),
                        actual_arrival=arr.arrival_time,
                        actual_departure=arr.departure_time,
                        updated_arrival=arr.arrival_time,
                        updated_departure=arr.departure_time,
                        track=arr.track,
                        has_departed_station=False,
                        arrival_source="api_observed",
                    )
                    session.add(stop)
                    created_stops.append(stop)
                    seq += 1

            # Infer departure status for trains discovered mid-journey
            await session.flush()
            now = now_et()
            update_stop_departure_status(created_stops, now)
            # A static backfill can put the origin ahead of the first stop the
            # feed still lists, so the journey's departure comes from that
            # origin stop — not from the first visible arrival, which pairs an
            # origin schedule with a downstream actual and reads as delay.
            journey.actual_departure = origin_actual_departure(created_stops)
            update_journey_metadata(journey, now, created_stops)
            check_journey_completed(journey, created_stops)

            logger.debug(f"Discovered MNR train {train_id}")
            return "discovered", journey

        else:
            # Update existing journey — arrival_time is already the predicted time.
            # Clear transient omission expiry when a running trip reappears.
            journey.is_expired = False
            journey.api_error_count = 0
            journey.actual_arrival = last_arrival.arrival_time

            # Use in-memory lookup from eagerly-loaded stops (avoids N+1 queries).
            # journey.stops was loaded via selectinload on the existence check above.
            stops_by_code = {s.station_code: s for s in journey.stops}
            for arr in arrivals:
                existing_stop = stops_by_code.get(arr.station_code)

                if existing_stop:
                    existing_stop.actual_arrival = arr.arrival_time
                    existing_stop.updated_arrival = arr.arrival_time
                    existing_stop.arrival_source = "api_observed"
                    if arr.departure_time:
                        existing_stop.actual_departure = arr.departure_time
                        existing_stop.updated_departure = arr.departure_time
                    set_stop_track(
                        existing_stop, arr.track, "MNR", journey.train_id, now_et()
                    )

            # Update departure status and journey metadata using the in-memory
            # stops collection — no re-query needed.
            now = now_et()
            journey_stops = sorted(journey.stops, key=lambda s: s.stop_sequence or 0)
            update_stop_departure_status(journey_stops, now)
            journey.actual_departure = origin_actual_departure(journey_stops)
            update_journey_metadata(journey, now, journey_stops)
            check_journey_completed(journey, journey_stops)

            logger.debug(f"Updated MNR train {train_id}")
            return "updated", journey

    async def collect_journey_details(
        self, session: AsyncSession, journey: TrainJourney
    ) -> None:
        """
        JIT update for a single journey.

        Called by DepartureService when a journey's data is stale.

        Args:
            session: Database session
            journey: TrainJourney to update
        """
        if journey.data_source != "MNR":
            return
        if journey.is_completed is True or journey.is_cancelled is True:
            return

        # Fetch latest arrivals for all stops of this journey
        arrivals = await self.client.get_all_arrivals()

        # Find arrivals that match this journey's stops
        journey_station_codes = {
            s.station_code for s in journey.stops if s.station_code
        }

        matching_trips = group_candidate_trips_by_overlap(
            arrivals, journey_station_codes
        )

        best_trip = select_matching_trip(
            matching_trips,
            journey,
            journey_station_codes,
            lambda trip_id: _generate_train_id(matching_trips[trip_id][0].train_number),
            "MNR",
        )

        if not best_trip:
            logger.debug(f"No matching MNR trip found for journey {journey.train_id}")
            return

        earliest_arrival = min(best_trip, key=lambda a: a.arrival_time).arrival_time
        if not _is_plausible_continuation(
            earliest_arrival,
            journey.scheduled_departure,
            journey.scheduled_arrival,
            journey.actual_arrival,
        ):
            logger.debug(
                "Skipping JIT update for MNR journey %s (%s): candidate trip "
                "arrivals do not match journey time window",
                journey.train_id,
                journey.journey_date,
            )
            return

        # Update journey with latest data
        for arr in best_trip:
            stop_result = await session.execute(
                select(JourneyStop).where(
                    JourneyStop.journey_id == journey.id,
                    JourneyStop.station_code == arr.station_code,
                )
            )
            stop = stop_result.scalar_one_or_none()

            if stop:
                stop.actual_arrival = arr.arrival_time
                stop.updated_arrival = arr.arrival_time
                stop.arrival_source = "api_observed"
                if arr.departure_time:
                    stop.actual_departure = arr.departure_time
                    stop.updated_departure = arr.departure_time
                set_stop_track(stop, arr.track, "MNR", journey.train_id, now_et())

        # Update journey-level times — arrival_time is already the predicted time
        last_stop = max(best_trip, key=lambda a: a.arrival_time)

        journey.actual_arrival = last_stop.arrival_time

        # Update departure status and journey metadata
        now = now_et()
        stop_result = await session.execute(
            select(JourneyStop)
            .where(JourneyStop.journey_id == journey.id)
            .order_by(JourneyStop.stop_sequence)
        )
        journey_stops = list(stop_result.scalars().all())
        update_stop_departure_status(journey_stops, now)
        journey.actual_departure = origin_actual_departure(journey_stops)
        update_journey_metadata(journey, now, journey_stops)
        check_journey_completed(journey, journey_stops)

        logger.debug(f"JIT updated MNR journey {journey.train_id}")

    async def close(self) -> None:
        """Close the client if we own it."""
        if self._owns_client:
            await self.client.close()
