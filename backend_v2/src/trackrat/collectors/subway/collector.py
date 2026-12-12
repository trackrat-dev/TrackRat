"""
NYC Subway unified collector for train discovery and journey updates.

Uses the SubwayClient to fetch GTFS-RT data from all 8 feeds and creates/updates
TrainJourney records. Follows the same pattern as the LIRR/MNR collectors.

Key differences from LIRR/MNR:
- Uses NYCT train_id extension for stable train identification
- Snapshot-based expiry: recently active trains missing from 2 consecutive
  succeeded snapshots are expired (vs 3-strike for stale/commuter-rail feeds)
- 8 feeds fetched concurrently via SubwayClient
"""

import asyncio
import hashlib
import logging
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from trackrat.collectors.base import FeedFetchError
from trackrat.collectors.mta_common import (
    JOURNEY_UPDATE_LOAD_OPTIONS,
    ORIGIN_TRAVEL_BUFFER,
    build_complete_stops,
    check_journey_completed,
    expire_unseen_journey,
    group_candidate_trips_by_overlap,
    infer_subway_origin,
    nyct_trip_begins_at_first_stop,
    origin_actual_departure,
    select_matching_trip,
    set_stop_track,
    synthetic_origin_departure,
    update_journey_metadata,
    update_stop_departure_status,
)
from trackrat.collectors.subway.client import (
    _ROUTE_TO_FEED,
    SubwayArrival,
    SubwayClient,
)
from trackrat.config.stations import (
    SUBWAY_GTFS_RT_FEED_URLS,
    SUBWAY_ROUTES,
    get_station_name,
)
from trackrat.db.engine import get_session
from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.services.gtfs import GTFSService
from trackrat.services.transit_analyzer import TransitAnalyzer
from trackrat.utils.time import ET, now_et

logger = logging.getLogger(__name__)

# Subway replacement window and consecutive-miss thresholds. Recently active
# journeys missing from a succeeded feed require 2 consecutive missed snapshots
# (~4–8 min, within SUBWAY_REALTIME_STALE_AFTER = 10 min) rather than 1, so a
# single NYCT flicker at an origin terminal does not black out an imminent
# departure for a full 4-minute poll cycle (#2130). Older journeys outside this
# window keep the standard 3-strike threshold.
_REPLACEMENT_WINDOW = timedelta(minutes=30)
_REPLACEMENT_MISS_THRESHOLD = 2
_STALE_MISS_THRESHOLD = 3

# Outer bound on the multi-feed fetch. Generous relative to the per-feed phase
# timeouts, but still leaves the bulk of the 480s scheduler budget for DB work
# when the upstream MTA endpoints are degraded.
_FEED_FETCH_TIMEOUT_SECONDS = 60.0


def _generate_train_id(trip_id: str, route_id: str) -> str:
    """
    Generate a stable train ID for subway trains.

    Uses a hash of the trip_id to produce consistent IDs like "S7-a1b2c3".
    The trip_id is stable across the is_assigned transition (when MTA assigns
    a physical train to the trip), unlike nyct_train_id which only appears
    after assignment — causing ID changes and duplicate journeys.
    """
    h = hashlib.md5(trip_id.encode(), usedforsecurity=False).hexdigest()[:8]
    return f"S{route_id}-{h}"


class SubwayCollector:
    """
    Unified NYC Subway collector that discovers trains and updates journeys.

    Polls all 8 GTFS-RT feeds every collection cycle to:
    1. Discover new trains (create TrainJourney records)
    2. Update existing trains with real-time data (delays, stops)
    3. Expire trains missing from consecutive snapshots
    """

    def __init__(self, client: SubwayClient | None = None) -> None:
        self.client = client or SubwayClient()
        self._owns_client = client is None
        self._gtfs_service = GTFSService()

    async def run(self) -> dict[str, Any]:
        """Main entry point. Creates a database session and runs collection."""
        try:
            async with get_session() as session:
                return await self.collect(session)
        finally:
            if self._owns_client:
                await self.client.close()

    async def collect(self, session: AsyncSession) -> dict[str, Any]:
        """
        Collect NYC Subway train data.

        1. Fetch all arrivals from all 8 GTFS-RT feeds concurrently
        2. Group by trip_id to identify unique trains
        3. For each train, create or update TrainJourney record
        4. Expire journeys missing from consecutive snapshots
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

            # Fetch all arrivals from all 8 feeds. Wrap in wait_for so that an
            # upstream MTA outage (hung connects, stalled reads beyond the
            # phase timeouts) can't consume the whole 480s scheduler budget —
            # abort with FeedFetchError so run_with_freshness_check preserves
            # last_successful_run and retries next cycle.
            try:
                arrivals, succeeded_feeds = await asyncio.wait_for(
                    self.client.get_all_arrivals(),
                    timeout=_FEED_FETCH_TIMEOUT_SECONDS,
                )
            except TimeoutError as e:
                logger.warning(
                    "subway_feed_fetch_timed_out | timeout_s=%.1f",
                    _FEED_FETCH_TIMEOUT_SECONDS,
                )
                raise FeedFetchError("Subway feed fetch timed out") from e

            if not succeeded_feeds:
                raise FeedFetchError(
                    f"Subway collection failed: 0 of {len(SUBWAY_GTFS_RT_FEED_URLS)} "
                    "MTA feeds succeeded"
                )

            stats["total_arrivals"] = len(arrivals)

            if not arrivals:
                logger.warning("No subway arrivals found in GTFS-RT feeds")
                return stats

            # Static GTFS can refresh independently of this long-lived
            # collector. Rebuild its normalized trip index once per cycle so a
            # refresh can never leave deleted database IDs cached indefinitely.
            self._gtfs_service.clear_subway_realtime_trip_cache()

            # Group arrivals by trip_id
            trips: dict[str, list[SubwayArrival]] = {}
            for arrival in arrivals:
                if arrival.trip_id not in trips:
                    trips[arrival.trip_id] = []
                trips[arrival.trip_id].append(arrival)

            logger.info(f"Found {len(trips)} subway trips in GTFS-RT feeds")

            # Pre-compute the (train_id, journey_date) key for every trip so
            # we can bulk-load matching journeys in one query. Without this,
            # each _process_trip did its own SELECT + 6-way selectinload —
            # ~500 trips × 7 round-trips per cycle. See issue #962 context.
            trip_meta: list[tuple[str, str, date, list[SubwayArrival]]] = (
                []
            )  # (trip_id, train_id, journey_date, arrivals)
            for trip_id, trip_arrivals in trips.items():
                if not trip_arrivals:
                    continue
                first_arrival = min(trip_arrivals, key=lambda a: a.arrival_time)
                tid = _generate_train_id(trip_id, first_arrival.route_id)
                jd = first_arrival.arrival_time.astimezone(ET).date()
                trip_meta.append((trip_id, tid, jd, trip_arrivals))

            existing_by_key: dict[tuple[str, date], TrainJourney] = {}
            if trip_meta:
                train_ids = {m[1] for m in trip_meta}
                journey_dates = {m[2] for m in trip_meta}
                existing_q = await session.execute(
                    select(TrainJourney)
                    .where(
                        TrainJourney.data_source == "SUBWAY",
                        TrainJourney.train_id.in_(train_ids),
                        TrainJourney.journey_date.in_(journey_dates),
                    )
                    .options(*JOURNEY_UPDATE_LOAD_OPTIONS)
                )
                existing_by_key = {
                    (j.train_id, j.journey_date): j
                    for j in existing_q.scalars()
                    if j.train_id is not None and j.journey_date is not None
                }

            # Process each trip inside a savepoint, committing in batches
            # to preserve partial progress on timeout or late-stage failure.
            batch_size = 50
            seen_journey_ids: set[int] = set()
            analyzed_journeys: list[TrainJourney] = []
            trips_in_batch = 0
            for trip_id, tid, jd, trip_arrivals in trip_meta:
                try:
                    async with session.begin_nested():
                        result, journey = await self._process_trip(
                            session,
                            trip_id,
                            trip_arrivals,
                            existing_by_key.get((tid, jd)),
                        )
                        if result == "discovered":
                            stats["discovered"] += 1
                        elif result == "updated":
                            stats["updated"] += 1
                        if journey is not None and journey.id is not None:
                            seen_journey_ids.add(journey.id)
                            analyzed_journeys.append(journey)
                except Exception as e:
                    logger.error(f"Error processing subway trip {trip_id}: {e}")
                    stats["errors"] += 1

                trips_in_batch += 1
                if trips_in_batch >= batch_size:
                    await session.commit()
                    trips_in_batch = 0

            if stats["errors"] > 0 and stats["discovered"] + stats["updated"] == 0:
                raise RuntimeError(
                    f"Subway collection: all {stats['errors']} trips failed"
                )

            # Batched segment analysis for all processed journeys. Moving this
            # out of the per-trip loop reduces O(trips * stops) per-segment
            # SELECTs to two total queries regardless of fleet size — critical
            # for subway's ~500 trips per cycle.
            transit_analyzer = TransitAnalyzer()
            await transit_analyzer.analyze_new_segments_bulk(session, analyzed_journeys)

            # Snapshot expiration: subway feeds are complete snapshots, but
            # NYCT routinely drops and re-adds trips for a single poll (often
            # at origin terminals before train assignment — #1982, #2130).
            # Require 2 consecutive missed snapshots for recently active trips
            # (~4–8 min, within SUBWAY_REALTIME_STALE_AFTER) and 3 for older
            # ones so a single transient drop never blacks out a departure.
            today = collection_start.date()
            stale_result = await session.execute(
                select(TrainJourney).where(
                    TrainJourney.data_source == "SUBWAY",
                    TrainJourney.observation_type == "OBSERVED",
                    TrainJourney.journey_date >= today - timedelta(days=1),
                    TrainJourney.is_completed == False,  # noqa: E712
                    TrainJourney.is_expired == False,  # noqa: E712
                    TrainJourney.is_cancelled == False,  # noqa: E712
                    TrainJourney.last_updated_at < collection_start,
                )
            )
            for journey in stale_result.scalars():
                if journey.id in seen_journey_ids:
                    continue
                # Skip expiration for trains whose feed failed this cycle
                route_feed = _ROUTE_TO_FEED.get(journey.line_code or "")
                if route_feed and route_feed not in succeeded_feeds:
                    continue
                journey.api_error_count = (journey.api_error_count or 0) + 1
                recently_active = bool(
                    journey.last_updated_at
                    and (
                        collection_start - journey.last_updated_at.astimezone(ET)
                        < _REPLACEMENT_WINDOW
                    )
                )
                threshold = (
                    _REPLACEMENT_MISS_THRESHOLD
                    if recently_active
                    else _STALE_MISS_THRESHOLD
                )
                if journey.api_error_count >= threshold:
                    await expire_unseen_journey(session, journey, collection_start)
                    stats["expired"] += 1

            await session.commit()
            logger.info(
                f"Subway collection complete: {stats['discovered']} discovered, "
                f"{stats['updated']} updated, {stats['expired']} expired, "
                f"{stats['errors']} errors"
            )

        except Exception as e:
            logger.error(f"Subway collection failed: {e}")
            await session.rollback()
            raise

        return stats

    async def _process_trip(
        self,
        session: AsyncSession,
        trip_id: str,
        arrivals: list[SubwayArrival],
        existing_journey: TrainJourney | None,
    ) -> tuple[str | None, TrainJourney | None]:
        """
        Process a single trip from the GTFS-RT feed.

        Args:
            existing_journey: Pre-fetched TrainJourney for this (train_id,
                journey_date, data_source) key, or None if no existing
                record. The caller bulk-loads these before the per-trip
                loop so we avoid ~500 per-trip SELECTs per cycle; see
                collect().

        Returns:
            Tuple of (result_type, journey) where result_type is
            "discovered", "updated", or None. The journey reference is
            returned so the caller can batch post-processing (e.g.,
            TransitAnalyzer) after the per-trip loop completes.
        """
        if not arrivals:
            return None, None

        arrivals.sort(key=lambda a: a.arrival_time)

        first_arrival = arrivals[0]
        last_arrival = arrivals[-1]
        route_id = first_arrival.route_id

        # Get route info
        route_info = SUBWAY_ROUTES.get(route_id)
        if route_info:
            line_code, line_name, line_color = route_info
        else:
            line_code = f"SUBWAY-{route_id}"
            line_name = f"Subway {route_id}"
            line_color = "#0039A6"

        origin_code = first_arrival.station_code
        terminal_code = last_arrival.station_code

        # Generate stable train ID from trip_id
        train_id = _generate_train_id(trip_id, route_id)

        # Determine journey date in Eastern time
        arrival_et = first_arrival.arrival_time.astimezone(ET)
        journey_date = arrival_et.date()

        journey = existing_journey

        if journey is None:
            # Try GTFS static backfill
            static_service_date = first_arrival.service_date or journey_date
            static_stops = await self._gtfs_service.get_static_stop_times(
                session, "SUBWAY", trip_id, static_service_date
            )
            merged_stops = None
            if static_stops:
                merged_stops, origin_code, terminal_code = build_complete_stops(
                    arrivals, static_stops
                )
                if not merged_stops:
                    logger.debug(
                        "Subway GTFS backfill returned no usable stops for trip %s",
                        trip_id,
                    )

            inferred_origin: str | None = None
            origin_actual: datetime | None = None
            if not merged_stops:
                candidate_origin = infer_subway_origin(
                    line_code, terminal_code, first_arrival.station_code
                )
                # A topology-only origin is the last-resort path when neither
                # static GTFS nor a decodable NYCT identity can establish the
                # trip's real extent.
                trip_begins_at_first_stop = nyct_trip_begins_at_first_stop(
                    first_arrival.trip_origin_time, first_arrival.arrival_time
                )
                # Once the trip ID and service date are known, a failed static
                # match leaves the origin ambiguous: the live time may include
                # an unpublished delay. Do not turn that uncertainty into a
                # topology terminal the feed never sent (#1704). The temporal
                # fallback remains only for feeds without a decodable identity.
                can_use_temporal_fallback = first_arrival.trip_origin_time is None
                if (
                    candidate_origin
                    and not trip_begins_at_first_stop
                    and can_use_temporal_fallback
                ):
                    origin_actual = synthetic_origin_departure(
                        first_arrival.arrival_time, now_et()
                    )
                    if origin_actual:
                        inferred_origin = candidate_origin
                        origin_code = candidate_origin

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

            journey = TrainJourney(
                train_id=train_id,
                journey_date=journey_date,
                data_source="SUBWAY",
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

            logger.debug(f"Discovered subway train {train_id}")
            return "discovered", journey

        else:
            # Update existing journey (update_journey_metadata clears transient
            # omission expiry and resets api_error_count for live runs).
            journey.actual_arrival = last_arrival.arrival_time

            # Use in-memory lookup from eagerly-loaded stops (avoids N+1 queries)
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
                        existing_stop, arr.track, "SUBWAY", journey.train_id, now_et()
                    )

            now = now_et()
            journey_stops = sorted(journey.stops, key=lambda s: s.stop_sequence or 0)
            update_stop_departure_status(journey_stops, now)
            journey.actual_departure = origin_actual_departure(journey_stops)
            update_journey_metadata(journey, now, journey_stops)
            check_journey_completed(journey, journey_stops)

            logger.debug(f"Updated subway train {train_id}")
            return "updated", journey

    async def collect_journey_details(
        self, session: AsyncSession, journey: TrainJourney
    ) -> None:
        """JIT update for a single journey."""
        if journey.data_source != "SUBWAY":
            return

        # Fetch only the relevant feed based on route, not all 8
        arrivals = await self.client.get_feed_arrivals(journey.line_code or "")

        journey_station_codes = {
            s.station_code for s in journey.stops if s.station_code
        }
        matching_trips = group_candidate_trips_by_overlap(
            arrivals, journey_station_codes
        )

        route_id = journey.line_code or ""
        best_trip = select_matching_trip(
            matching_trips,
            journey,
            journey_station_codes,
            lambda trip_id: _generate_train_id(trip_id, route_id),
            "SUBWAY",
        )

        if not best_trip:
            logger.debug(
                f"No matching subway trip found for journey {journey.train_id}"
            )
            return

        # Use in-memory lookup from eagerly-loaded stops (avoids N+1 queries)
        stops_by_code = {s.station_code: s for s in journey.stops}
        for arr in best_trip:
            stop = stops_by_code.get(arr.station_code)
            if stop:
                stop.actual_arrival = arr.arrival_time
                stop.updated_arrival = arr.arrival_time
                stop.arrival_source = "api_observed"
                if arr.departure_time:
                    stop.actual_departure = arr.departure_time
                    stop.updated_departure = arr.departure_time
                set_stop_track(stop, arr.track, "SUBWAY", journey.train_id, now_et())

        last_stop = max(best_trip, key=lambda a: a.arrival_time)
        journey.actual_arrival = last_stop.arrival_time

        now = now_et()
        journey_stops = sorted(journey.stops, key=lambda s: s.stop_sequence or 0)
        update_stop_departure_status(journey_stops, now)
        journey.actual_departure = origin_actual_departure(journey_stops)
        update_journey_metadata(journey, now, journey_stops)
        check_journey_completed(journey, journey_stops)

        logger.debug(f"JIT updated subway journey {journey.train_id}")

    async def close(self) -> None:
        """Close the client if we own it."""
        if self._owns_client:
            await self.client.close()
