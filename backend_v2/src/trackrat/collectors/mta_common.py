"""
Shared utilities for MTA GTFS-RT based collectors (LIRR, Metro-North, and NYC Subway).

Provides time-based departure inference, journey metadata tracking,
and completion detection — logic that both collectors need but that
the MTA GTFS-RT feed doesn't provide explicitly.

Follows the patterns established in the PATH collector.
"""

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.utils.logging import get_logger
from trackrat.utils.time import normalize_to_et

logger = get_logger(__name__)

JOURNEY_UPDATE_LOAD_OPTIONS = (
    selectinload(TrainJourney.stops),
    selectinload(TrainJourney.segment_times),
    selectinload(TrainJourney.dwell_times),
    selectinload(TrainJourney.progress),
    selectinload(TrainJourney.progress_snapshots),
)

# Terminal stations where outbound trains originate (direction_id=0).
# Used as a fallback when GTFS static backfill is unavailable.
LIRR_ORIGIN_TERMINALS = frozenset({"NY", "LAT", "GCT", "HPA"})
MNR_ORIGIN_TERMINALS = frozenset({"GCT"})
METRA_ORIGIN_TERMINALS = frozenset({"CUS", "OTC", "LSS", "MILLENNIUM"})
MBTA_ORIGIN_TERMINALS = frozenset({"BOS", "BNST"})

_ORIGIN_TERMINAL_CONFIG: dict[str, tuple[frozenset[str], str | None]] = {
    "LIRR": (LIRR_ORIGIN_TERMINALS, "NY"),  # Penn Station is most common
    "MNR": (MNR_ORIGIN_TERMINALS, "GCT"),  # Grand Central is the only terminal
    "MBTA": (MBTA_ORIGIN_TERMINALS, "BOS"),  # South Station is most common
    # Subway has too many terminals for a single default; origin inference
    # is best-effort since GTFS-RT usually includes all stops for subway trips.
    "SUBWAY": (frozenset(), None),
    # Metra has 4 downtown Chicago terminals; default to CUS (most lines)
    "METRA": (METRA_ORIGIN_TERMINALS, "CUS"),
}

# Rough estimate of travel time from origin terminal to first visible RT stop.
# Used when synthesizing a departed origin stop without GTFS static data.
ORIGIN_TRAVEL_BUFFER = timedelta(minutes=10)

# How far a trip's encoded origin must lead its first visible stop before we
# believe an earlier stop was dropped. In the captured feed sample the encoded
# origin matches the first visible stop *exactly* when that stop is the trip's
# own origin, while every trip whose origin really was dropped led it by at
# least 1.5 minutes — a minute of slack sits cleanly between the two.
NYCT_ORIGIN_LEAD_TOLERANCE = timedelta(minutes=1)

# How far ahead of now a trip's last live estimate may sit, when the feed stops
# listing it, for the run to count as finished rather than lost. Feeds drop a
# trip on arrival at its terminal, so its last live estimate can sit ahead of
# ``now`` by a collection cycle plus drift; two cycles covers it. A trip dropped
# mid-route, or dropped and re-added at its origin (#1982), still has its
# terminal estimate far ahead and is only expired; a trip dropped before
# departing its origin (even a short shuttle whose whole run fits inside this
# grace, #2131) is guarded by the run-started check in expire_unseen_journey.
UNSEEN_COMPLETION_GRACE = timedelta(minutes=10)


def infer_missing_origin(
    first_arrival_station: str,
    direction_id: int,
    data_source: str,
) -> str | None:
    """Infer the origin terminal when GTFS-RT drops it for outbound trains.

    GTFS-RT feeds omit stops the train has already passed. For outbound trains
    (direction_id=0), the origin terminal is the first stop dropped. This function
    detects that case and returns the most likely origin station code.

    Args:
        first_arrival_station: Station code of the first visible RT stop.
        direction_id: 0 = outbound (from terminal), 1 = inbound (to terminal).
        data_source: "LIRR", "MNR", or "SUBWAY".

    Returns:
        Inferred origin station code, or None if no inference needed
        (inbound train or first stop is already a terminal).
    """
    if direction_id != 0:
        return None

    config = _ORIGIN_TERMINAL_CONFIG.get(data_source)
    if not config:
        return None

    terminals, default_origin = config

    # If the first RT stop is already a terminal, the origin wasn't dropped
    if first_arrival_station in terminals:
        return None

    return default_origin


def infer_subway_origin(
    line_code: str,
    terminal_station: str,
    first_arrival_station: str,
) -> str | None:
    """Infer the origin terminal for a subway trip using route topology.

    Unlike LIRR/MNR which have a single main terminal, each subway route has
    two terminals (one per direction). We determine the origin by looking at the
    train's destination (last visible stop in the feed): the origin is the
    opposite terminal. This is direction-agnostic — it works regardless of how
    the topology stations are ordered.

    Args:
        line_code: GTFS route_id (e.g., "7", "A", "FS").
        terminal_station: Station code of the train's destination (last RT stop).
        first_arrival_station: Station code of the first visible RT stop.

    Returns:
        Inferred origin station code, or None if inference is not possible.
    """
    from trackrat.config.route_topology import get_route_by_line_code

    route = get_route_by_line_code("SUBWAY", line_code)
    if not route or len(route.stations) < 2:
        return None

    # If first visible stop is already a terminal, no inference needed
    if first_arrival_station in (route.stations[0], route.stations[-1]):
        return None

    # The origin is the opposite terminal from the destination
    if terminal_station == route.stations[-1]:
        return route.stations[0]
    elif terminal_station == route.stations[0]:
        return route.stations[-1]

    # Terminal is mid-route (express shortline, etc.) — can't determine
    return None


def nyct_trip_begins_at_first_stop(
    trip_origin_time: datetime | None,
    first_arrival_time: datetime,
) -> bool:
    """Whether the trip's own origin is the first stop the feed still shows.

    ``synthetic_origin_departure`` can only ask whether the synthesized origin
    lands in the past, and two different situations land there: GTFS-RT dropped
    stops the train already passed (inference is right), and a short-turn trip
    first seen shortly before its real mid-route first stop (inference invents
    a terminal the train never calls at — issue #1704). The NYCT trip_id
    settles it, because it carries the trip's *own* origin departure: when that
    time coincides with the first visible stop, nothing was dropped.

    Args:
        trip_origin_time: Origin departure decoded from the NYCT trip_id, or
            None when the feed didn't carry a usable one.
        first_arrival_time: Arrival time of the first visible RT stop.

    Returns:
        True when the trip demonstrably starts at its first visible stop, so
        origin inference must be skipped. False when the id is unavailable —
        the caller's temporal guard then decides alone, as it did before.
    """
    if trip_origin_time is None:
        return False
    return first_arrival_time - trip_origin_time <= NYCT_ORIGIN_LEAD_TOLERANCE


def synthetic_origin_departure(
    first_arrival_time: datetime,
    now: datetime,
) -> datetime | None:
    """Time the train left an inferred origin, or None if the premise fails.

    An origin is only inferred because GTFS-RT drops stops the train has
    *already passed*, so the synthesized departure must lie in the past. The
    feed's first visible entry is the train's next stop — minutes away on the
    subway — so a legitimate inference lands well before ``now``.

    When it does not, the premise is contradicted: the train has not reached
    its first visible stop yet, so nothing was dropped and the trip genuinely
    begins there — a line truncated by a service change (issue #1689), or a
    not-yet-departed commuter-rail trip whose origin terminal is absent from
    RT. Callers must skip the inference rather than fabricate a stop,
    otherwise the terminal is served as a boardable departure at a fabricated
    time — for a train that never calls there, or at a time the real train
    may have long since left.

    On commuter rail this also declines a mid-journey express whose next stop
    is further out than ``ORIGIN_TRAVEL_BUFFER``, losing a legitimate origin
    backfill. Accepted trade-off: those callers only reach this path when
    GTFS static backfill already failed, and a declined origin is a departed
    stop that default departure boards hide anyway, while the fabricated
    future time it prevents is rider-visible.

    Args:
        first_arrival_time: Arrival time of the first visible RT stop.
        now: Current time, in the same timezone frame as the arrival.

    Returns:
        The synthesized origin departure time, or None if it is not in the past.
    """
    departure = first_arrival_time - ORIGIN_TRAVEL_BUFFER
    return departure if departure < now else None


def infer_direction_from_terminals(
    last_stop_code: str,
    data_source: str,
) -> int:
    """Infer direction_id from stop order when the feed doesn't provide it.

    MNR GTFS-RT never sets direction_id (defaults to 0), so all trips look
    outbound. This function checks whether the last stop is a known terminal
    to determine the actual direction.

    Args:
        last_stop_code: Station code of the last stop by arrival time.
        data_source: "LIRR", "MNR", or "SUBWAY".

    Returns:
        1 if inbound (last stop is a terminal), 0 otherwise.
    """
    config = _ORIGIN_TERMINAL_CONFIG.get(data_source)
    if not config:
        return 0

    terminals, _ = config
    return 1 if last_stop_code in terminals else 0


def build_complete_stops(
    realtime_arrivals: list[Any],
    static_stops: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], str, str]:
    """Merge GTFS-RT arrivals with GTFS static stops to produce a complete stop list.

    GTFS-RT feeds may omit already-passed stops (e.g., LIRR drops the origin
    terminal from outbound trips). This function backfills those missing stops
    from the static schedule.

    Args:
        realtime_arrivals: LirrArrival or MnrArrival objects (sorted by arrival_time).
            Expected attributes: station_code, arrival_time, departure_time,
            delay_seconds, track.
        static_stops: Dicts from GTFSService.get_static_stop_times(), ordered by
            stop_sequence. Keys: station_code, stop_sequence, arrival_time,
            departure_time.

    Returns:
        Tuple of (stops, origin_code, terminal_code) where stops is a list of dicts:
            station_code, stop_sequence, scheduled_arrival, scheduled_departure,
            actual_arrival, actual_departure, track, has_departed.
        origin_code and terminal_code are from the full static schedule.
    """
    # Filter out static stops with no internal station_code mapping.
    # GTFS feeds can contain stops not in our station map (event-only platforms,
    # recently added stations, etc.).  Their station_code is NULL in the DB.
    static_stops = [s for s in static_stops if s.get("station_code")]

    if not static_stops:
        # All stops were unmapped — fall back to RT-only path
        return [], realtime_arrivals[0].station_code, realtime_arrivals[-1].station_code

    # Index RT arrivals by station_code for O(1) lookup
    rt_by_station: dict[str, Any] = {}
    for arr in realtime_arrivals:
        rt_by_station[arr.station_code] = arr

    # Find the static stop_sequence of the earliest RT arrival to identify
    # which static stops the train has already passed
    first_rt_static_seq = None
    for static_stop in static_stops:
        if static_stop["station_code"] in rt_by_station:
            first_rt_static_seq = static_stop["stop_sequence"]
            break

    origin_code = static_stops[0]["station_code"]
    terminal_code = static_stops[-1]["station_code"]

    merged: list[dict[str, Any]] = []
    for static_stop in static_stops:
        code = static_stop["station_code"]
        seq = static_stop["stop_sequence"]
        arr = rt_by_station.pop(code, None)

        if arr is not None:
            # RT data available — use real-time times with static as scheduled.
            # GTFS-RT `time` is the predicted (actual) time; delay is the
            # offset from schedule.  Do NOT add delay to arrival_time.
            merged.append(
                {
                    "station_code": code,
                    "stop_sequence": seq,
                    "scheduled_arrival": static_stop["arrival_time"],
                    "scheduled_departure": static_stop["departure_time"],
                    "actual_arrival": arr.arrival_time,
                    "actual_departure": arr.departure_time,
                    "updated_arrival": arr.arrival_time,
                    "updated_departure": arr.departure_time,
                    "track": arr.track,
                    "has_departed": False,
                }
            )
        else:
            # No RT data — backfill from static schedule
            already_passed = (
                first_rt_static_seq is not None and seq < first_rt_static_seq
            )
            merged.append(
                {
                    "station_code": code,
                    "stop_sequence": seq,
                    "scheduled_arrival": static_stop["arrival_time"],
                    "scheduled_departure": static_stop["departure_time"],
                    "actual_arrival": None,
                    "actual_departure": None,
                    "updated_arrival": None,
                    "updated_departure": None,
                    "track": None,
                    "has_departed": already_passed,
                }
            )

    # Safety fallback: RT arrivals not in static (unmapped stops).
    # Append at end to avoid losing data.
    # GTFS-RT `time` is the predicted time; derive scheduled by subtracting delay.
    for code, arr in rt_by_station.items():
        delay = timedelta(seconds=arr.delay_seconds)
        merged.append(
            {
                "station_code": code,
                "stop_sequence": len(merged) + 1,
                "scheduled_arrival": arr.arrival_time - delay,
                "scheduled_departure": (arr.departure_time or arr.arrival_time) - delay,
                "actual_arrival": arr.arrival_time,
                "actual_departure": arr.departure_time,
                "updated_arrival": arr.arrival_time,
                "updated_departure": arr.departure_time,
                "track": arr.track,
                "has_departed": False,
            }
        )
        logger.warning(
            "mta_rt_stop_not_in_static",
            station_code=code,
            trip_arrivals=len(realtime_arrivals),
        )

    # Deduplicate by station_code — the unique_journey_stop constraint
    # requires one stop per station per journey. Static schedules can map
    # multiple GTFS stops to the same internal station_code.
    # Keep the entry with real-time data when there's a conflict.
    seen: dict[str, int] = {}
    deduped: list[dict[str, Any]] = []
    for stop in merged:
        code = stop["station_code"]
        if code in seen:
            idx = seen[code]
            if (
                deduped[idx]["actual_arrival"] is None
                and stop["actual_arrival"] is not None
            ):
                deduped[idx] = stop
            continue
        seen[code] = len(deduped)
        deduped.append(stop)

    return deduped, origin_code, terminal_code


def set_stop_track(
    stop: JourneyStop,
    new_track: str | None,
    data_source: str,
    train_id: str | None,
    now: datetime,
) -> None:
    """Assign a new track to a stop, updating ``track_assigned_at`` and logging.

    No-op when ``new_track`` is falsy or equal to the existing value. Emits a
    structured ``journey_stop_track_changed`` INFO log on every real transition
    (None → value, or value → value). Callers must validate ``new_track`` before
    calling (see :func:`trackrat.utils.sanitize.validate_track`).

    Args:
        stop: The JourneyStop to mutate.
        new_track: Track value from the upstream feed.
        data_source: Collector identifier for logging (e.g., "LIRR", "MNR").
        train_id: Train identifier for log correlation.
        now: Current time (used to stamp ``track_assigned_at`` on first assignment).
    """
    if not new_track or new_track == stop.track:
        return
    old = stop.track
    if not old:
        stop.track_assigned_at = now
    stop.track = new_track
    logger.info(
        "journey_stop_track_changed",
        train_id=train_id,
        station_code=stop.station_code,
        old_track=old,
        new_track=new_track,
        data_source=data_source,
    )


def group_candidate_trips_by_overlap(
    arrivals: list[Any], journey_station_codes: set[str]
) -> dict[str, list[Any]]:
    """Group full live trips that share at least one station with a journey.

    Callers use this before fuzzy matching so candidate stop-set comparison sees
    the entire visible trip, including stops that are not on the stored journey.
    """
    trips: dict[str, list[Any]] = {}
    for arrival in arrivals:
        if arrival.trip_id not in trips:
            trips[arrival.trip_id] = []
        trips[arrival.trip_id].append(arrival)

    return {
        trip_id: trip_arrivals
        for trip_id, trip_arrivals in trips.items()
        if {arrival.station_code for arrival in trip_arrivals} & journey_station_codes
    }


def select_matching_trip(
    matching_trips: dict[str, list[Any]],
    journey: TrainJourney,
    journey_station_codes: set[str],
    make_train_id: Callable[[str], str],
    data_source: str,
) -> list[Any] | None:
    """Select the live trip that should refresh an existing GTFS-RT journey.

    Exact train-id matches are trusted even when the feed only contains a
    subset of the route, and only stored journey stops are returned for update.
    Fuzzy matches are intentionally stricter: if the candidate stop set differs
    from the existing journey, we reject it and let the normal collector path
    create/update the new trip row instead.
    """
    for trip_id_candidate, trip_arrivals in matching_trips.items():
        if make_train_id(trip_id_candidate) == journey.train_id:
            return [
                arrival
                for arrival in trip_arrivals
                if arrival.station_code in journey_station_codes
            ]

    best_trip: list[Any] | None = None
    best_overlap = 0
    best_time_diff = float("inf")
    scheduled_departure = getattr(journey, "scheduled_departure", None)

    for trip_arrivals in matching_trips.values():
        trip_stations = {a.station_code for a in trip_arrivals}
        overlap = len(trip_stations & journey_station_codes)

        time_diff = float("inf")
        if isinstance(scheduled_departure, datetime):
            first_arr = min(trip_arrivals, key=lambda a: a.arrival_time)
            time_diff = abs(
                (first_arr.arrival_time - scheduled_departure).total_seconds()
            )

        if overlap > best_overlap or (
            overlap == best_overlap and time_diff < best_time_diff
        ):
            best_overlap = overlap
            best_time_diff = time_diff
            best_trip = trip_arrivals

    if not best_trip:
        return None

    trip_station_codes = {a.station_code for a in best_trip}
    if trip_station_codes != journey_station_codes:
        logger.warning(
            "mta_fuzzy_trip_rejected_stop_set_mismatch",
            data_source=data_source,
            train_id=journey.train_id,
            journey_stations=sorted(journey_station_codes),
            candidate_stations=sorted(trip_station_codes),
            overlap=len(trip_station_codes & journey_station_codes),
        )
        return None

    logger.info(
        "mta_fuzzy_trip_matched",
        data_source=data_source,
        train_id=journey.train_id,
        station_count=len(trip_station_codes),
        time_diff_seconds=best_time_diff,
    )
    return best_trip


def update_stop_departure_status(stops: list[JourneyStop], now: datetime) -> None:
    """Infer departure status for MTA stops based on actual/scheduled times.

    Three inference paths:
    1. Stop has actual_departure (or actual_arrival) in the past -> departed
    2. Stop has no actuals but scheduled_arrival + grace period < now -> departed
    3. Sequential consistency: if stop N departed, all stops before N must have too

    A stop whose actual (the collectors' live estimate) is still in the future
    has not been reached, however late it runs against the timetable, so path 2
    never overrides it. Otherwise a late train's terminal reads as departed at
    its *scheduled* time and ``check_journey_completed`` freezes the journey
    while the train is still running (issue #2001). For the same reason path 2
    stops at the first stop whose live estimate is still ahead: the train
    cannot have passed a stop beyond one it has not reached, so a timetable-only
    stop after it (a skip-stop or short-turn stop backfilled from static) waits
    for the train too.

    Args:
        stops: Journey stops sorted by stop_sequence (or creation order).
        now: Current time (timezone-aware, Eastern).
    """
    now_et_normalized = normalize_to_et(now)
    max_departed_sequence = 0
    first_unreached_sequence = min(
        (
            stop.stop_sequence
            for stop in stops
            if stop.stop_sequence is not None
            and (live := stop.actual_departure or stop.actual_arrival) is not None
            and normalize_to_et(live) > now_et_normalized
        ),
        default=None,
    )

    for stop in stops:
        # Path A: actual times available and in the past
        effective_departure = stop.actual_departure or stop.actual_arrival
        if effective_departure:
            dep_et = normalize_to_et(effective_departure)
            if dep_et <= now_et_normalized:
                stop.has_departed_station = True
                if not stop.departure_source:
                    stop.departure_source = "time_inference"
                if stop.stop_sequence:
                    max_departed_sequence = max(
                        max_departed_sequence, stop.stop_sequence
                    )
            continue

        # Path B: no actual times, but scheduled time + grace period has passed
        # (only for stops before any the train has not reached yet)
        before_unreached = first_unreached_sequence is None or (
            stop.stop_sequence is not None
            and stop.stop_sequence < first_unreached_sequence
        )
        if (
            not stop.has_departed_station
            and stop.scheduled_arrival
            and before_unreached
        ):
            grace_period = timedelta(minutes=2)
            scheduled_et = normalize_to_et(stop.scheduled_arrival)
            if scheduled_et + grace_period < now_et_normalized:
                stop.has_departed_station = True
                stop.departure_source = "time_inference"
                if stop.stop_sequence:
                    max_departed_sequence = max(
                        max_departed_sequence, stop.stop_sequence
                    )

    # Path C: sequential consistency
    departed_sequences = [
        s.stop_sequence for s in stops if s.has_departed_station and s.stop_sequence
    ]
    if departed_sequences:
        max_departed = max(departed_sequences)
        for stop in stops:
            if (
                stop.stop_sequence
                and stop.stop_sequence < max_departed
                and not stop.has_departed_station
            ):
                stop.has_departed_station = True
                if not stop.actual_departure:
                    stop.actual_departure = stop.scheduled_arrival
                if not stop.actual_arrival:
                    stop.actual_arrival = stop.scheduled_arrival
                    stop.arrival_source = "scheduled_fallback"
                stop.departure_source = "sequential_consistency"
                logger.debug(
                    "mta_sequential_consistency_fix",
                    station_code=stop.station_code,
                    stop_sequence=stop.stop_sequence,
                    max_departed_sequence=max_departed,
                )


def update_journey_metadata(
    journey: TrainJourney, now: datetime, stops: list[JourneyStop] | None = None
) -> None:
    """Update journey freshness tracking fields on real-time observation.

    Every GTFS-RT collector calls this on both periodic feed updates and JIT
    refreshes. Reobserving a live (non-completed, non-cancelled) journey clears
    transient omission expiry and resets ``api_error_count`` so non-consecutive
    feed blips cannot accumulate to 3 strikes and permanently hide a running
    train (issues #1489, #1982, #2088). Completed and cancelled rows stay final.

    Args:
        journey: The journey to update.
        now: Current time (timezone-aware, Eastern).
        stops: Current stop collection, if available.
    """
    journey.last_updated_at = now
    journey.update_count = (journey.update_count or 0) + 1
    if journey.is_completed is not True and journey.is_cancelled is not True:
        journey.is_expired = False
        journey.api_error_count = 0
    if stops is not None:
        journey.stops_count = len(stops)


def origin_actual_departure(stops: list[JourneyStop]) -> datetime | None:
    """When the journey actually left its origin, or None if never observed.

    The counterpart to the terminal-stop rule in :func:`check_journey_completed`:
    a journey's ``actual_departure`` belongs to its origin stop, exactly as its
    final ``actual_arrival`` belongs to its terminal one.

    Returns None while the origin is only a static-schedule backfill. GTFS-RT
    prunes stops a trip has already passed, so a trip first seen mid-route
    carries no observation of its own origin — the real departure is unknown,
    and the first *visible* stop is not a stand-in for it. Substituting that
    stop pairs an origin ``scheduled_departure`` with a downstream
    ``actual_departure``, and every consumer that subtracts the two reads the
    running time from the origin as delay — most consequentially
    ``alert_evaluator._is_significantly_delayed``, which pushes it to users as a
    train-specific delay alert.

    Args:
        stops: Journey stops (must include the origin stop).
    """
    origin_stop = min(
        (s for s in stops if s.stop_sequence is not None),
        key=lambda s: s.stop_sequence,  # type: ignore[arg-type,return-value]
        default=None,
    )
    if origin_stop is None:
        return None
    # An observed stop can carry an arrival without a departure — GTFS-RT often
    # sends only one. The train was there either way, so the arrival stands in;
    # a backfilled stop has neither and correctly yields None.
    return origin_stop.actual_departure or origin_stop.actual_arrival


def check_journey_completed(journey: TrainJourney, stops: list[JourneyStop]) -> None:
    """Mark journey as completed if the terminal stop has departed.

    Args:
        journey: The journey to check.
        stops: Journey stops (must include terminal stop).
    """
    if not stops:
        return

    # Find terminal stop by max stop_sequence
    terminal_stop = max(
        (s for s in stops if s.stop_sequence is not None),
        key=lambda s: s.stop_sequence,  # type: ignore[arg-type,return-value]
        default=None,
    )
    if (
        terminal_stop
        and terminal_stop.has_departed_station
        and not journey.is_completed
    ):
        journey.is_completed = True
        journey.actual_arrival = (
            terminal_stop.actual_arrival or terminal_stop.scheduled_arrival
        )
        logger.info(
            "mta_journey_completed",
            train_id=journey.train_id,
            data_source=journey.data_source,
            actual_arrival=str(journey.actual_arrival),
        )


async def expire_unseen_journey(
    session: AsyncSession, journey: TrainJourney, now: datetime
) -> bool:
    """Expire a journey the feed no longer lists, completing it if the run finished.

    ``check_journey_completed`` only sees trips still in the feed, so a train that
    drops out before its last live estimate passes would otherwise never complete
    — and the Live Activity end push keys on ``is_completed``, not ``is_expired``.
    The run counts as finished only once it has started (at least one stop marked
    departed, or its earliest live estimate has reached ``now``) and its latest
    live estimate is no more than ``UNSEEN_COMPLETION_GRACE`` ahead of ``now``.
    Requiring the run to have started keeps short trips whose entire runtime fits
    inside ``UNSEEN_COMPLETION_GRACE`` (e.g. NYC Subway shuttles GS/FS/H) from
    being permanently marked completed on a pre-departure feed flicker (#2131).
    The row is still expired either way, so departure boards and congestion,
    which skip expired rows, are unchanged.

    Returns True when the journey was completed.
    """
    journey.is_expired = True
    live_time = func.coalesce(JourneyStop.actual_departure, JourneyStop.actual_arrival)
    first_live, last_live, any_departed = (
        await session.execute(
            select(
                func.min(live_time),
                func.max(live_time),
                func.max(
                    case((JourneyStop.has_departed_station.is_(True), 1), else_=0)
                ),
            ).where(
                JourneyStop.journey_id == journey.id,
                JourneyStop.journey_date == journey.journey_date,
            )
        )
    ).one()
    if last_live is None:
        return False

    now_et_normalized = normalize_to_et(now)
    has_started = bool(any_departed) or (
        first_live is not None and normalize_to_et(first_live) <= now_et_normalized
    )
    if (
        not has_started
        or normalize_to_et(last_live) > now_et_normalized + UNSEEN_COMPLETION_GRACE
    ):
        return False

    journey.is_completed = True
    journey.actual_arrival = last_live
    logger.info(
        "mta_journey_completed_on_expiry",
        train_id=journey.train_id,
        data_source=journey.data_source,
        actual_arrival=str(last_live),
    )
    return True
