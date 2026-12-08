"""
Train discovery collector for TrackRat V2.

Discovers active trains by polling station departure boards.
"""

from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import and_, exists, func, literal, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from structlog import get_logger

from trackrat.collectors.base import BaseDiscoveryCollector
from trackrat.collectors.njt.capacity import apply_njt_capacity
from trackrat.collectors.njt.client import NJTransitClient
from trackrat.collectors.njt.journey import (
    STALE_PRIOR_RUN_THRESHOLD_SECONDS,
    njt_row_for_board_item,
)
from trackrat.config.stations import DISCOVERY_STATIONS
from trackrat.db.engine import get_session
from trackrat.models.database import DiscoveryRun, JourneyStop, TrainJourney
from trackrat.utils.sanitize import sanitize_track
from trackrat.utils.time import now_et, parse_njt_time, validate_journey_date
from trackrat.utils.train import (
    NJT_DESTINATION_SEC_MARKER_PATTERN,
    NJT_DESTINATION_TRANSIT_CENTER_PATTERN,
    is_amtrak_train,
    is_njt_stop_cancelled,
    njt_cancellation_reason,
    normalize_njt_destination,
    parse_njt_line_code,
)

logger = get_logger(__name__)


class TrainDiscoveryCollector(BaseDiscoveryCollector):
    """Discovers active trains from station schedules."""

    def __init__(self, njt_client: NJTransitClient) -> None:
        """Initialize the discovery collector.

        Args:
            njt_client: NJ Transit API client
        """
        self.njt_client = njt_client

    async def discover_trains(self) -> list[str]:
        """Discover active train IDs from all stations.

        Returns:
            List of discovered train IDs
        """
        discovered_ids = []
        for station_code in DISCOVERY_STATIONS:
            try:
                schedule_response = await self.njt_client.get_train_schedule_with_stops(
                    station_code
                )
                trains_data = schedule_response.get("ITEMS") or []
                for train_data in trains_data:
                    train_id = train_data.get("TRAIN_ID", "").strip()
                    if train_id and train_id not in discovered_ids:
                        discovered_ids.append(train_id)
            except Exception as e:
                logger.error(
                    "failed_to_discover_from_station",
                    station=station_code,
                    error=str(e),
                )
                continue

        return discovered_ids

    async def run(self) -> dict[str, Any]:
        """Run the collector.

        Returns:
            Collection results
        """
        return await self.collect()

    async def collect(self) -> dict[str, Any]:
        """Run discovery for all configured stations.

        Uses a separate database session per station to minimize lock hold time
        and prevent deadlocks with concurrent journey collection.

        Returns:
            Discovery results summary
        """
        logger.info("discovery.njt.started", stations=DISCOVERY_STATIONS)

        total_discovered = 0
        total_new = 0
        station_results = {}

        for station_code in DISCOVERY_STATIONS:
            async with get_session() as session:
                result = await self.discover_station_trains(session, station_code)
            station_results[station_code] = result
            total_discovered += result["trains_discovered"]
            total_new += result["new_trains"]

        logger.info(
            "discovery.njt.completed",
            total_discovered=total_discovered,
            total_new=total_new,
            stations_processed=len(DISCOVERY_STATIONS),
        )

        return {
            "stations_processed": len(DISCOVERY_STATIONS),
            "total_discovered": total_discovered,
            "total_new": total_new,
            "station_results": station_results,
        }

    async def discover_station_trains(
        self, session: AsyncSession, station_code: str
    ) -> dict[str, Any]:
        """Discover trains from a single station.

        Args:
            session: Database session
            station_code: Two-character station code

        Returns:
            Discovery results for this station
        """
        start_time = now_et()
        discovery_run = DiscoveryRun(station_code=station_code, run_at=start_time)

        try:
            # Get train schedule data with embedded stops
            schedule_response = await self.njt_client.get_train_schedule_with_stops(
                station_code
            )
            trains_data = schedule_response.get("ITEMS") or []

            # Track ALL train IDs for batch collection
            all_train_ids = []
            amtrak_train_ids = []
            for train_data in trains_data:
                train_id = train_data.get("TRAIN_ID", "").strip()
                if train_id:
                    all_train_ids.append(train_id)
                    if is_amtrak_train(train_id):
                        track = train_data.get("TRACK", "")
                        amtrak_train_ids.append(f"{train_id}[track={track or 'none'}]")

            # Process discovered trains (creates/updates journey records)
            new_train_ids = await self.process_discovered_trains(
                session, station_code, trains_data
            )

            # Update discovery run
            duration_ms = int((now_et() - start_time).total_seconds() * 1000)
            discovery_run.trains_discovered = len(trains_data)
            discovery_run.new_trains = len(new_train_ids)
            discovery_run.duration_ms = duration_ms
            discovery_run.success = True

            session.add(discovery_run)
            await session.flush()

            logger.info(
                "station_discovery_complete",
                station_code=station_code,
                trains_discovered=len(trains_data),
                new_trains=len(new_train_ids),
                amtrak_trains=len(amtrak_train_ids),
                amtrak_detail=amtrak_train_ids if amtrak_train_ids else None,
                duration_ms=duration_ms,
            )

            return {
                "trains_discovered": len(trains_data),
                "new_trains": len(new_train_ids),
                "new_train_ids": list(new_train_ids),
                "all_train_ids": all_train_ids,  # Return ALL discovered train IDs
            }

        except Exception as e:
            # Track failure
            logger.error(
                "station_discovery_failed",
                station_code=station_code,
                error=str(e),
                error_type=type(e).__name__,
            )

            discovery_run.success = False
            discovery_run.error_details = str(e)
            session.add(discovery_run)
            await session.flush()

            return {"trains_discovered": 0, "new_trains": 0, "error": str(e)}

    async def _update_stop_track_if_needed(
        self,
        session: AsyncSession,
        journey: TrainJourney,
        station_code: str,
        track: str,
    ) -> None:
        """Update track for a specific journey stop, creating the stop if needed.

        Args:
            session: Database session
            journey: The journey to update
            station_code: Station code where track was discovered
            track: Track number to assign
        """
        # Find the stop for this station
        stmt = select(JourneyStop).where(
            and_(
                JourneyStop.journey_id == journey.id,
                JourneyStop.station_code == station_code,
            )
        )
        stop = await session.scalar(stmt)

        if stop:
            # Stop exists - update track if not already set
            if not stop.track:
                sanitized_track = sanitize_track(track)
                if sanitized_track:
                    stop.track = sanitized_track
                    stop.track_assigned_at = now_et()
                    logger.info(
                        "updated_existing_stop_track_during_discovery",
                        train_id=journey.train_id,
                        station_code=station_code,
                        track=sanitized_track,
                    )
        else:
            # Stop doesn't exist - create it with the track
            # Use savepoint to handle race with journey collector creating the same stop
            from trackrat.config.stations import get_station_name

            sanitized_track = sanitize_track(track)
            if sanitized_track:
                try:
                    async with session.begin_nested():
                        stop = JourneyStop(
                            journey_id=journey.id,
                            journey_date=journey.journey_date,
                            station_code=station_code,
                            station_name=get_station_name(station_code),
                            # Don't set stop_sequence - let journey collector handle it exclusively
                            track=sanitized_track,
                            track_assigned_at=now_et(),
                        )
                        session.add(stop)
                        await session.flush()
                    logger.info(
                        "created_stop_with_track_during_discovery",
                        train_id=journey.train_id,
                        station_code=station_code,
                        track=sanitized_track,
                    )
                except IntegrityError:
                    # Race: journey collector created this stop concurrently
                    # Re-query and update track on the existing stop
                    stop = await session.scalar(stmt)
                    if stop and not stop.track:
                        stop.track = sanitized_track
                        stop.track_assigned_at = now_et()
                    logger.info(
                        "stop_created_by_concurrent_process_updating_track",
                        train_id=journey.train_id,
                        station_code=station_code,
                        track=sanitized_track,
                    )

    @staticmethod
    def _board_reports_departed(stop_data: dict[str, Any], stop: JourneyStop) -> bool:
        """True if the station board says this stop has been departed.

        Discovery consumes the same embedded STOPS payload as
        ``DepartureService._update_stops_from_embedded_data`` but historically
        recorded only the time fields, leaving ``has_departed_station`` to the
        15-minute ``getTrainStopList`` collection — while still bumping the
        journey's ``last_updated_at``. A journey whose stops were populated by
        discovery could therefore carry ``has_departed_station=False`` for a
        train that had actually departed on time, with nothing to distinguish
        it from a train that genuinely had not moved (issue #1670 review).

        Mirrors the two guards the departure-board path applies:

        - a cancelled stop never physically departed;
        - a stop whose scheduled departure is still in the future is never
          marked departed, so stale NJT rows cannot mark a future train as
          already gone.

        Only ever reports True — reverting a departed stop is not this path's
        job, since NJT's DEPARTED flag is inconsistent between calls.
        """
        if stop.has_departed_station:
            return False
        if (stop_data.get("DEPARTED") or "").upper() != "YES":
            return False
        if is_njt_stop_cancelled(stop_data.get("STOP_STATUS")):
            return False
        if stop.scheduled_departure and stop.scheduled_departure > now_et():
            return False
        return True

    async def _populate_stop_times_from_discovery(
        self,
        session: AsyncSession,
        journey: TrainJourney,
        stops_data: list[dict[str, Any]],
    ) -> None:
        """Populate real-time stop times from embedded STOPS data during discovery.

        The getTrainSchedule response includes per-stop TIME and DEP_TIME fields
        that are identical to those from getTrainStopList. This method uses them
        to fill in updated_arrival/updated_departure on JourneyStop rows,
        eliminating the 15-minute gap between OBSERVED status and real-time data
        availability.

        For existing stops, only writes when the field is NULL — the journey
        collector's data (from the dedicated getTrainStopList API) is more
        authoritative and is never overwritten.

        For missing stops (e.g., brand new journeys), creates the stop row with
        times so the departure endpoint has data immediately.
        """
        from trackrat.config.stations import get_station_name

        for stop_data in stops_data:
            station_code = (stop_data.get("STATION_2CHAR") or "").strip()
            if not station_code:
                continue

            time_str = stop_data.get("TIME")
            dep_time_str = stop_data.get("DEP_TIME")
            if not time_str and not dep_time_str:
                continue

            # Parse time fields (same format as journey collector)
            time_field = parse_njt_time(time_str) if time_str else None
            dep_time_field = parse_njt_time(dep_time_str) if dep_time_str else None

            # Find existing stop
            stmt = select(JourneyStop).where(
                and_(
                    JourneyStop.journey_id == journey.id,
                    JourneyStop.station_code == station_code,
                )
            )
            stop = await session.scalar(stmt)

            if stop:
                # Only fill in NULL fields — never overwrite journey collector data
                changed = False
                if stop.updated_arrival is None and time_field:
                    stop.updated_arrival = time_field
                    changed = True
                if stop.updated_departure is None and dep_time_field:
                    stop.updated_departure = dep_time_field
                    changed = True
                if self._board_reports_departed(stop_data, stop):
                    stop.has_departed_station = True
                    stop.raw_njt_departed_flag = "YES"
                    changed = True
                if changed:
                    logger.debug(
                        "populated_stop_times_during_discovery",
                        train_id=journey.train_id,
                        station_code=station_code,
                        updated_arrival=time_field.isoformat() if time_field else None,
                        updated_departure=(
                            dep_time_field.isoformat() if dep_time_field else None
                        ),
                    )
            else:
                # Stop doesn't exist — create it with times.
                # Use savepoint to handle race with journey collector.
                try:
                    async with session.begin_nested():
                        stop = JourneyStop(
                            journey_id=journey.id,
                            journey_date=journey.journey_date,
                            station_code=station_code,
                            station_name=get_station_name(station_code),
                            updated_arrival=time_field,
                            updated_departure=dep_time_field,
                        )
                        session.add(stop)
                        await session.flush()
                    logger.debug(
                        "created_stop_with_times_during_discovery",
                        train_id=journey.train_id,
                        station_code=station_code,
                        updated_arrival=time_field.isoformat() if time_field else None,
                        updated_departure=(
                            dep_time_field.isoformat() if dep_time_field else None
                        ),
                    )
                except IntegrityError:
                    # Race: journey collector created this stop concurrently.
                    # Re-query and fill in times if still NULL.
                    stop = await session.scalar(stmt)
                    if stop:
                        if stop.updated_arrival is None and time_field:
                            stop.updated_arrival = time_field
                        if stop.updated_departure is None and dep_time_field:
                            stop.updated_departure = dep_time_field

    async def _find_matching_scheduled_train(
        self,
        session: AsyncSession,
        station_code: str,
        destination: str,
        scheduled_departure: datetime,
        journey_date: date,
        time_tolerance_minutes: int = 5,
    ) -> TrainJourney | None:
        """Find a SCHEDULED NJT train that matches by route and time.

        Used when a real-time train ID doesn't match any existing record.
        NJT sometimes assigns different train numbers in the published schedule
        vs the real-time feed for the same physical train.

        Matches via JourneyStop at the discovery station (not TrainJourney.scheduled_departure)
        because the journey's origin may differ from the discovery station.

        Follows the same pattern as PATH's _find_matching_journey().

        Destination comparison strips the generic schedule-API " TRANSIT
        CENTER" suffix and the real-time feed's Secaucus-connection marker
        (see ``normalize_njt_destination``) — the schedule API returns
        "TRENTON TRANSIT CENTER" / "LONG BRANCH" while the real-time feed
        returns "Trenton" / "Long Branch -SEC &#9992" for the same station,
        and without normalization the two never match here, leaving a
        duplicate "Train TBD" SCHEDULED row alongside the real OBSERVED train
        (issues #1329, #1839).

        Args:
            session: Database session
            station_code: Discovery station code
            destination: Train destination from real-time API
            scheduled_departure: Departure time at discovery station
            journey_date: Date of the journey
            time_tolerance_minutes: Max minutes difference for time matching

        Returns:
            Matching SCHEDULED TrainJourney if found, None otherwise
        """
        time_window = timedelta(minutes=time_tolerance_minutes)
        time_min = scheduled_departure - time_window
        time_max = scheduled_departure + time_window
        dest_normalized = normalize_njt_destination(destination)

        stmt = (
            select(TrainJourney)
            .join(JourneyStop, JourneyStop.journey_id == TrainJourney.id)
            .where(
                and_(
                    TrainJourney.data_source == "NJT",
                    TrainJourney.journey_date == journey_date,
                    TrainJourney.observation_type == "SCHEDULED",
                    TrainJourney.is_cancelled.is_(False),
                    func.regexp_replace(
                        func.regexp_replace(
                            func.lower(func.trim(TrainJourney.destination)),
                            NJT_DESTINATION_SEC_MARKER_PATTERN,
                            "",
                        ),
                        NJT_DESTINATION_TRANSIT_CENTER_PATTERN,
                        "",
                    )
                    == dest_normalized,
                    JourneyStop.station_code == station_code,
                    JourneyStop.scheduled_departure.is_not(None),
                    JourneyStop.scheduled_departure >= time_min,
                    JourneyStop.scheduled_departure <= time_max,
                )
            )
            .order_by(
                func.abs(
                    func.extract("epoch", JourneyStop.scheduled_departure)
                    - func.extract("epoch", literal(scheduled_departure))
                )
            )
            .with_for_update(skip_locked=True)
            .limit(1)
        )

        result: TrainJourney | None = await session.scalar(stmt)
        return result

    async def _resolve_journey_date(
        self,
        session: AsyncSession,
        train_id: str,
        station_code: str,
        train_data: dict[str, Any],
        board_departure: datetime,
    ) -> date | None:
        """Pick the journey_date a board sighting belongs to, or None to skip.

        Uses ``njt_row_for_board_item`` over ``{sighting_date - 1, sighting_date}``
        — the same rule ``DepartureService`` uses — so both station-board
        writers agree around midnight (issue #2066). Only sightings within
        ``STALE_PRIOR_RUN_THRESHOLD_SECONDS`` after midnight can belong to a
        run dated the previous day, so daytime sightings return
        ``sighting_date`` directly.

        Returns ``None`` when no candidate matches and ``sighting_date``
        already holds a row for a *different* run, so discovery skips the
        sighting instead of overwriting that other run's row.
        """
        sighting_date = board_departure.date()
        since_midnight = timedelta(
            hours=board_departure.hour,
            minutes=board_departure.minute,
            seconds=board_departure.second,
        )
        if since_midnight.total_seconds() > STALE_PRIOR_RUN_THRESHOLD_SECONDS:
            return sighting_date

        previous_date = sighting_date - timedelta(days=1)
        result = await session.execute(
            select(TrainJourney)
            .where(
                TrainJourney.train_id == train_id,
                TrainJourney.journey_date.in_([previous_date, sighting_date]),
                TrainJourney.data_source == "NJT",
            )
            .options(selectinload(TrainJourney.stops))
            .order_by(TrainJourney.id)
        )
        candidates = list(result.scalars().all())
        if not candidates:
            return sighting_date

        matched = njt_row_for_board_item(
            candidates, train_data, sighting_date, station_code=station_code
        )
        if matched is not None:
            return matched.journey_date

        if any(c.journey_date == sighting_date for c in candidates):
            logger.debug(
                "discovery_skipped_different_run",
                train_id=train_id,
                station_code=station_code,
                sighting_date=sighting_date.isoformat(),
            )
            return None

        return sighting_date

    async def process_discovered_trains(
        self,
        session: AsyncSession,
        station_code: str,
        trains_data: list[dict[str, Any]],
    ) -> set[str]:
        """Process discovered trains and create journey records.

        Args:
            session: Database session
            station_code: Station where trains were discovered
            trains_data: Raw train data from API

        Returns:
            Set of newly discovered train IDs
        """
        new_train_ids = set()

        # Process each train inside a savepoint so one failure
        # doesn't poison the session for subsequent trains.
        for train_data in trains_data:
            try:
                # Extract key fields (no DB access - safe outside savepoint)
                train_id = train_data.get("TRAIN_ID", "").strip()
                if not train_id:
                    continue

                # Skip Amtrak trains (format: A + digits)
                if is_amtrak_train(train_id):
                    continue

                # Parse scheduled departure time
                sched_dep_str = train_data.get("SCHED_DEP_DATE", "")
                if not sched_dep_str:
                    continue

                scheduled_departure = parse_njt_time(sched_dep_str)

                # Disable autoflush inside savepoint to prevent implicit
                # lock acquisition during SELECTs that can deadlock with
                # concurrent journey collection. Explicit flush() still works.
                async with session.begin_nested():
                    with session.no_autoflush:
                        journey_date = await self._resolve_journey_date(
                            session,
                            train_id,
                            station_code,
                            train_data,
                            scheduled_departure,
                        )
                        if journey_date is None:
                            continue

                        if not validate_journey_date(journey_date):
                            logger.warning(
                                "rejecting_invalid_journey_date",
                                train_id=train_id,
                                journey_date=journey_date.isoformat(),
                                raw_sched_dep=sched_dep_str,
                            )
                            continue

                        # Check if journey already exists.
                        # FOR UPDATE SKIP LOCKED prevents deadlocks with
                        # concurrent journey collection by skipping rows
                        # that are locked by another process, matching the
                        # pattern used by PATH and Amtrak collectors.
                        stmt = (
                            select(TrainJourney)
                            .where(
                                TrainJourney.train_id == train_id,
                                TrainJourney.journey_date == journey_date,
                                TrainJourney.data_source == "NJT",
                            )
                            .order_by(TrainJourney.id)
                            .with_for_update(skip_locked=True)
                        )
                        existing = await session.scalar(stmt)

                        if existing is None:
                            # Distinguish "row doesn't exist" from "row is
                            # locked by another process" (skip_locked).
                            # A non-locking existence check avoids inserting
                            # a duplicate that would violate unique_train_journey.
                            row_exists = await session.scalar(
                                select(
                                    exists().where(
                                        TrainJourney.train_id == train_id,
                                        TrainJourney.journey_date == journey_date,
                                        TrainJourney.data_source == "NJT",
                                    )
                                )
                            )
                            if row_exists:
                                # Row is locked by concurrent collection — skip
                                logger.debug(
                                    "discovery_skipped_locked_row",
                                    train_id=train_id,
                                    journey_date=journey_date,
                                )
                                continue

                        if existing:
                            # Re-activate expired trains that reappear in discovery
                            if existing.is_expired:
                                existing.is_expired = False
                                existing.api_error_count = 0
                                logger.info(
                                    "reactivated_expired_train",
                                    train_id=train_id,
                                    journey_date=journey_date,
                                )

                            # Clear a stale cancellation when the train reappears
                            # live *and the live feed no longer marks it
                            # cancelled*. is_cancelled is otherwise a one-way
                            # door: JIT (jit.py) and every scheduler NJT
                            # candidate query exclude cancelled rows, and
                            # discovery's fuzzy re-match filters them out, so
                            # nothing else can undo it. If NJT un-annuls a train
                            # (restored service, or a transient glitch that
                            # briefly showed the terminal stop CANCELLED), the
                            # cancelled row would otherwise shadow the running
                            # train for the rest of the day (issue #1498).
                            #
                            # But a train NJT is *still* annulling also reappears
                            # on the board — with its terminal (or every) stop
                            # STOP_STATUS=CANCELLED. Clearing then would show it
                            # as running: _populate_stop_times_from_discovery
                            # (below) bumps last_updated_at, so the next batch/JIT
                            # collection can skip the row as fresh, leaving the
                            # re-set from collect_journey_details until it goes
                            # stale. So gate the clear on the embedded STOPS not
                            # indicating cancellation (same rule as
                            # collect_journey_details). Absent/ambiguous STOPS
                            # clear as before, preserving the #1498 recovery.
                            #
                            # The converse also holds and is applied here: the
                            # board's STOP_STATUS values are the same evidence
                            # collect_journey_details acts on, and
                            # _populate_stop_times_from_discovery bumps
                            # last_updated_at below, so if discovery sees an
                            # annulled train and does nothing, the row reads
                            # fresh-and-running until it goes stale enough for
                            # a full collection (issue #1670).
                            board_cancellation = njt_cancellation_reason(
                                [
                                    stop.get("STOP_STATUS")
                                    for stop in (train_data.get("STOPS") or [])
                                ]
                            )
                            if existing.is_cancelled and not board_cancellation:
                                existing.is_cancelled = False
                                existing.cancellation_reason = None
                                logger.info(
                                    "reactivated_cancelled_train",
                                    train_id=train_id,
                                    journey_date=journey_date,
                                )
                            elif board_cancellation and not existing.is_cancelled:
                                existing.is_cancelled = True
                                existing.cancellation_reason = board_cancellation
                                logger.info(
                                    "cancelled_train_detected_during_discovery",
                                    train_id=train_id,
                                    journey_date=journey_date,
                                    reason=board_cancellation,
                                )

                            # Mark as observed if it was previously scheduled
                            if existing.observation_type == "SCHEDULED":
                                existing.observation_type = "OBSERVED"
                                # Fix line_code: schedule collector may have
                                # stored a truncated full name (e.g., "No"
                                # from "Northeast Corridor" instead of "NE")
                                rt_line = train_data.get("LINE", "").strip()
                                if rt_line:
                                    existing.line_code = parse_njt_line_code(rt_line)
                                    existing.line_name = (
                                        train_data.get("LINE_NAME", "")
                                        or existing.line_name
                                    )
                                logger.info(
                                    "upgraded_scheduled_to_observed",
                                    train_id=train_id,
                                    journey_date=journey_date,
                                )

                            # Update track directly in journey stop
                            track = train_data.get("TRACK")
                            if track and station_code:
                                await self._update_stop_track_if_needed(
                                    session, existing, station_code, track
                                )

                            # Populate real-time stop times from embedded STOPS data.
                            # Only bump last_updated_at when stops are actually
                            # populated — otherwise later collection passes skip
                            # this train as "fresh" despite having no real-time data.
                            stops_data = train_data.get("STOPS") or []
                            if stops_data:
                                await self._populate_stop_times_from_discovery(
                                    session, existing, stops_data
                                )
                                # The board carries the same CAPACITY block the
                                # board refresh and stop list store; dropping it
                                # here while marking the row fresh hid the train's
                                # crowding until its next full collection.
                                await apply_njt_capacity(
                                    session, existing, train_data.get("CAPACITY")
                                )
                                existing.last_updated_at = now_et()

                            continue

                        # Before creating a new record, check if a SCHEDULED
                        # train matches by destination and departure time.
                        # NJT sometimes uses different train numbers in the
                        # published schedule vs the real-time feed.
                        destination = train_data.get("DESTINATION", "").strip()
                        scheduled_match = (
                            await self._find_matching_scheduled_train(
                                session,
                                station_code,
                                destination,
                                scheduled_departure,
                                journey_date,
                            )
                            if destination
                            else None
                        )

                        if scheduled_match:
                            try:
                                async with session.begin_nested():
                                    old_train_id = scheduled_match.train_id
                                    scheduled_match.train_id = train_id
                                    scheduled_match.observation_type = "OBSERVED"
                                    scheduled_match.last_updated_at = now_et()
                                    # Fix line_code from real-time API
                                    rt_line = train_data.get("LINE", "").strip()
                                    if rt_line:
                                        scheduled_match.line_code = parse_njt_line_code(
                                            rt_line
                                        )
                                        scheduled_match.line_name = (
                                            train_data.get("LINE_NAME", "")
                                            or scheduled_match.line_name
                                        )

                                    track = train_data.get("TRACK")
                                    if track and station_code:
                                        await self._update_stop_track_if_needed(
                                            session,
                                            scheduled_match,
                                            station_code,
                                            track,
                                        )

                                    # Populate real-time stop times from embedded STOPS data
                                    stops_data = train_data.get("STOPS") or []
                                    if stops_data:
                                        await self._populate_stop_times_from_discovery(
                                            session, scheduled_match, stops_data
                                        )
                                        await apply_njt_capacity(
                                            session,
                                            scheduled_match,
                                            train_data.get("CAPACITY"),
                                        )

                                logger.info(
                                    "fuzzy_matched_scheduled_to_observed",
                                    old_train_id=old_train_id,
                                    new_train_id=train_id,
                                    destination=destination,
                                    station_code=station_code,
                                    journey_date=journey_date,
                                )
                            except IntegrityError:
                                # Race: another process already created a journey
                                # with this train_id — skip the fuzzy match
                                logger.info(
                                    "fuzzy_match_skipped_duplicate_train_id",
                                    train_id=train_id,
                                    scheduled_train_id=scheduled_match.train_id,
                                    journey_date=journey_date,
                                )
                            continue

                        # Create new journey
                        # NOTE: We temporarily use the discovery station as origin,
                        # but this might be an intermediate stop. The journey
                        # collector will correct this when it fetches full details.
                        try:
                            async with session.begin_nested():
                                journey = TrainJourney(
                                    train_id=train_id,
                                    journey_date=journey_date,
                                    line_code=parse_njt_line_code(
                                        train_data.get("LINE", "").strip()
                                    ),
                                    line_name=train_data.get("LINE_NAME", ""),
                                    destination=train_data.get(
                                        "DESTINATION", ""
                                    ).strip(),
                                    origin_station_code=station_code,
                                    terminal_station_code=station_code,
                                    scheduled_departure=scheduled_departure,
                                    data_source="NJT",
                                    observation_type="OBSERVED",
                                    first_seen_at=now_et(),
                                    last_updated_at=now_et(),
                                    has_complete_journey=False,
                                    update_count=1,
                                )

                                if "BACKCOLOR" in train_data:
                                    journey.line_color = train_data["BACKCOLOR"].strip()

                                session.add(journey)
                                await session.flush()

                            new_train_ids.add(train_id)

                            track = train_data.get("TRACK")
                            if track and station_code:
                                await self._update_stop_track_if_needed(
                                    session, journey, station_code, track
                                )

                            stops_data = train_data.get("STOPS") or []
                            if stops_data:
                                await self._populate_stop_times_from_discovery(
                                    session, journey, stops_data
                                )
                                await apply_njt_capacity(
                                    session, journey, train_data.get("CAPACITY")
                                )

                            logger.debug(
                                "new_journey_discovered",
                                train_id=train_id,
                                journey_date=journey_date,
                                line=journey.line_code,
                                destination=journey.destination,
                                departure=scheduled_departure.isoformat(),
                                track=track,
                            )
                        except IntegrityError:
                            # Race: another process (concurrent discovery
                            # or schedule collector) already inserted this
                            # journey. Safe to skip — next cycle will find
                            # and update the existing journey.
                            logger.info(
                                "discovery_insert_race_skipped",
                                train_id=train_id,
                                journey_date=journey_date,
                            )

            except Exception as e:
                logger.error(
                    "failed_to_process_train", train_data=train_data, error=str(e)
                )
                continue

        return new_train_ids
