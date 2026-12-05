"""
Unified PATH train collector for TrackRat V2.

Combines discovery and journey tracking into a single task that:
1. Discovers new trains at ALL stations (including mid-route)
2. Updates existing journeys with real-time arrival data

Runs every 4 minutes for responsive tracking with single API call.
"""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, NamedTuple

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from structlog import get_logger

from trackrat.collectors.path.ridepath_client import PathArrival, RidePathClient
from trackrat.collectors.path.segment_times import (
    SegmentTimesMap,
    get_cumulative_time,
    get_segment_times,
)
from trackrat.config.stations import (
    PATH_ROUTE_STOPS,
    PATH_ROUTES,
    get_path_route_and_stops,
    get_station_name,
)
from trackrat.db.engine import _is_postgresql_concurrency_error, get_session
from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.services.transit_analyzer import TransitAnalyzer
from trackrat.utils.locks import with_train_lock
from trackrat.utils.time import normalize_to_et, now_et, safe_datetime_subtract
from trackrat.utils.train import departed_stop_time

logger = get_logger(__name__)


# =============================================================================
# MATCHING TOLERANCES
# =============================================================================

# How far apart two times may be and still describe the same train, used by
# BOTH matching passes (discovery -> existing journey, arrival -> journey stop).
#
# RidePATH reports whole-minute countdowns and a journey's origin departure is
# back-calculated from GTFS segment times, so the same physical train seen at
# two stations produces origin estimates minutes apart. The window has to
# absorb that — but on JSQ-33 (2-4 minute headways) a window that wide also
# spans the neighbouring train, and narrowing it only trades swallowed trains
# for duplicate journeys. Both passes therefore pair whole runs of trains at
# once via ``_match_in_order``, so a wide window can no longer collapse N
# trains onto one row (#1723).
MATCH_TOLERANCE_MINUTES = 5

# Maximum spread between origin-departure estimates back-calculated from two
# sightings of the SAME train in one collection cycle, exclusive. It sits midway
# between one train (spread ~0) and the next on its line: PATH's tightest
# per-line headway is 4 minutes (JSQ-33 weekdays; NWK-WTC is 5, both Hoboken
# lines 8 — PATH GTFS, weekday 06:00-20:00), so at 2 minutes apart two
# estimates are as close to the neighbouring train as to each other.
#
# Measured against 12 live RidePATH snapshots (171 trains seen at 2+ stations,
# a Sunday afternoon in October 2026, issue #1752), same-train spread is median
# 0.50 / p99 1.44 / max 1.95 minutes; the max is JSQ-33H, whose reversal dwell
# at Hoboken a direction-agnostic segment median cannot place. That holds only
# while the inputs are sound: segment times looked up in the train's direction
# of travel, taken as the median across GTFS trips rather than one arbitrary
# (often construction-variant) trip, and countdowns from secondsToArrival.
# Before those fixes same-train sightings spread up to ~11 minutes and
# whole-minute countdowns landed pairs on exactly 2.00 — so a split here is a
# signal to check those inputs, not to widen this.
#
# Below that the ambiguity is irreducible: when two trains on the same line,
# origin and destination run closer together than the back-calculation noise,
# and each is seen at only one station, no time-based rule separates them —
# ordering does not help either, since there is only one sighting per station to
# order. What does hold structurally is that RidePATH never lists one train
# twice at a station, so multiple sightings there stay separate however close
# their estimates land.
SAME_TRAIN_TOLERANCE_MINUTES = 2


def _projected_pass_time(stop: JourneyStop) -> datetime | None:
    """When the train is projected to pass ``stop``, for inferring a passed stop.

    Every stop but the origin is projected by its ``scheduled_arrival``. The
    origin has no arrival side — the train starts there — so its projection is
    the departure: the averaged estimate ``_recompute_stop_times`` keeps in
    ``updated_departure`` until the stop departs, else the discovery anchor.
    Reading ``scheduled_arrival`` alone left the origin with nothing, so the
    departed-stop fallbacks stamped it with ``now`` and the ordering repair then
    dragged it onto the next stop's time — every departed PATH train showed its
    origin departure one segment late and lost its first segment (#2043).
    """
    return stop.scheduled_arrival or stop.updated_departure or stop.scheduled_departure


def _expected_stop_time(stop: JourneyStop) -> datetime | None:
    """Best current time estimate for matching or grace-period checking a stop.

    Prefers live recomputed estimates (``updated_arrival`` / ``updated_departure``)
    over the frozen discovery-time schedule so a held or delayed train tracks its
    own shifting ETA instead of drifting past ``MATCH_TOLERANCE_MINUTES`` or
    tripping the 2-minute grace period off its stale schedule. Falls back to the
    departure side for the origin stop, which has no ``scheduled_arrival`` (#2091).
    """
    return (
        stop.updated_arrival
        or stop.updated_departure
        or stop.scheduled_arrival
        or stop.scheduled_departure
    )


def _effective_origin_departure(
    journey: TrainJourney, stops: list[JourneyStop]
) -> datetime | None:
    """Current implied origin departure of an active journey.

    ``TrainJourney.scheduled_departure`` is the immutable discovery anchor, so
    once a held or delayed train drifts past ``MATCH_TOLERANCE_MINUTES`` (or
    ``SAME_TRAIN_TOLERANCE_MINUTES`` at its origin), Phase 1 stops matching it
    and mints a duplicate journey (#2091). Shifting by the live delay already
    recorded on the journey's stops keeps Phase 1 aligned with Phase 2 without
    mutating the anchor.
    """
    if journey.scheduled_departure is None:
        return None
    if not stops:
        return journey.scheduled_departure

    origin = stops[0]
    if not origin.has_departed_station and origin.updated_departure is not None:
        return origin.updated_departure

    terminal = stops[-1]
    if terminal.updated_arrival is not None and terminal.scheduled_arrival is not None:
        delay = safe_datetime_subtract(
            terminal.updated_arrival, terminal.scheduled_arrival
        )
        return journey.scheduled_departure + delay

    return journey.scheduled_departure


def _minutes_apart(first: datetime, second: datetime) -> float:
    """Absolute difference between two datetimes in minutes, timezone-safe."""
    return abs(safe_datetime_subtract(first, second).total_seconds()) / 60


def _match_in_order(
    left: list[datetime],
    right: list[datetime],
    tolerance_minutes: float | Sequence[float],
) -> dict[int, int]:
    """Pair two time-ordered runs of trains one-to-one, without crossing.

    PATH trains on a line do not overtake, so pairings cannot cross: if the i-th
    time on the left pairs with the j-th on the right, everything after i pairs
    after j. Within that constraint this maximizes the number of pairs first and
    minimizes total separation second.

    Ranking every candidate pair by distance and claiming greedily does neither.
    With existing trains at 10:00 and 10:04 and sightings at 10:03 and 10:08,
    the closest pair (10:03 -> 10:04) strands both neighbours — 10:00 gets
    nothing and 10:08 looks new — even though 10:03 -> 10:00 with 10:08 -> 10:04
    pairs all four inside the same tolerance.

    Args:
        left: Times to pair, ascending
        right: Times to pair against, ascending
        tolerance_minutes: Maximum separation of a pair, or one per ``left``
            entry when some times are known more precisely than others

    Returns:
        Mapping of left index -> right index
    """
    # best[i][j] = (pairs, -total separation) reachable from left[i:], right[j:].
    # Maximizing the tuple maximizes pairs, then minimizes separation.
    best: list[list[tuple[int, float]]] = [
        [(0, 0.0)] * (len(right) + 1) for _ in range(len(left) + 1)
    ]
    tolerances = (
        [tolerance_minutes] * len(left)
        if isinstance(tolerance_minutes, (int, float))
        else tolerance_minutes
    )

    for i in reversed(range(len(left))):
        for j in reversed(range(len(right))):
            options = [best[i + 1][j], best[i][j + 1]]
            separation = _minutes_apart(left[i], right[j])
            if separation <= tolerances[i]:
                pairs, cost = best[i + 1][j + 1]
                options.append((pairs + 1, cost - separation))
            best[i][j] = max(options)

    assignment: dict[int, int] = {}
    i = j = 0
    while i < len(left) and j < len(right):
        separation = _minutes_apart(left[i], right[j])
        if separation <= tolerances[i]:
            pairs, cost = best[i + 1][j + 1]
            if best[i][j] == (pairs + 1, cost - separation):
                assignment[i] = j
                i += 1
                j += 1
                continue
        if best[i][j] == best[i + 1][j]:
            i += 1
        else:
            j += 1

    return assignment


# =============================================================================
# HEADSIGN MAPPING CONSTANTS
# =============================================================================

# Mapping from headsign keywords to station codes (SUBSTRINGS matched against headsign)
HEADSIGN_TO_STATION_MAP: dict[str, str] = {
    "world trade": "PWC",
    "wtc": "PWC",
    "hoboken": "PHO",
    "newark": "PNK",
    "journal square": "PJS",
    "jsq": "PJS",
    "33rd": "P33",
    "33 st": "P33",
    "grove": "PGR",
    "harrison": "PHR",
    "exchange": "PEX",
    "newport": "PNP",
    "christopher": "PCH",
    "9th": "P9S",
    "14th": "P14",
    "23rd": "P23",
}

# Mapping from headsign to line info (line_code, line_name, line_color)
HEADSIGN_TO_LINE_INFO: dict[str, tuple[str, str, str]] = {
    "via hoboken": ("JSQ-33H", "Journal Square - 33rd Street via Hoboken", "#ff9900"),
    "hoboken": ("HOB-33", "Hoboken - 33rd Street", "#4d92fb"),
    "33rd street": ("HOB-33", "Hoboken - 33rd Street", "#4d92fb"),
    "33rd st": ("HOB-33", "Hoboken - 33rd Street", "#4d92fb"),
    "world trade center": ("NWK-WTC", "Newark - World Trade Center", "#d93a30"),
    "wtc": ("NWK-WTC", "Newark - World Trade Center", "#d93a30"),
    "newark": ("NWK-WTC", "Newark - World Trade Center", "#d93a30"),
    "journal square": ("JSQ-33", "Journal Square - 33rd Street", "#ff9900"),
    "jsq": ("JSQ-33", "Journal Square - 33rd Street", "#ff9900"),
}

# NWK-WTC line color is exclusive — no other PATH route uses it.
# The RidePATH API shows intermediate stops as headsigns at NWK-WTC terminus
# stations (e.g., "Harrison" at NWK instead of "World Trade Center"), causing
# truncated journeys and duplicates. Use color + direction to override.
NWK_WTC_COLOR = "#d93a30"
NWK_WTC_TERMINUS: dict[str, tuple[str, str]] = {
    "ToNY": ("PWC", "World Trade Center"),
    "ToNJ": ("PNK", "Newark"),
}


# =============================================================================
# HELPER FUNCTIONS
# =============================================================================


def _get_destination_station_from_headsign(headsign: str) -> str | None:
    """Get destination station code from headsign using substring matching.

    Finds the keyword that appears EARLIEST in the headsign string.
    This correctly handles "Journal Square via Hoboken" → PJS (not PHO).

    Args:
        headsign: Train headsign (e.g., "Journal Square via Hoboken")

    Returns:
        Station code if matched, None otherwise
    """
    if not headsign:
        return None

    headsign_lower = headsign.lower().strip()

    # Find all matching keywords and their positions
    matches: list[tuple[int, str]] = []
    for keyword, station_code in HEADSIGN_TO_STATION_MAP.items():
        pos = headsign_lower.find(keyword)
        if pos >= 0:
            matches.append((pos, station_code))

    if not matches:
        return None

    # Return station code for the keyword that appears first in the headsign
    matches.sort(key=lambda x: x[0])
    return matches[0][1]


def _headsign_matches_station(headsign: str, station_code: str) -> bool:
    """Check if a headsign indicates the train's PRIMARY destination is this station.

    Used to detect trains that have ARRIVED at their destination (skip these).

    For headsigns like "33rd Street via Hoboken", only P33 (33rd Street) is the
    destination. PHO (Hoboken) is just an intermediate stop and should NOT match.

    Args:
        headsign: Train headsign (e.g., "33rd Street", "Journal Square via Hoboken")
        station_code: Internal station code (e.g., "P33", "PWC")

    Returns:
        True if the headsign's PRIMARY destination matches this station
    """
    primary_destination = _get_destination_station_from_headsign(headsign)
    return primary_destination == station_code


def _get_line_info_from_headsign(headsign: str) -> tuple[str, str, str]:
    """Get line code, name, and color from headsign.

    Args:
        headsign: Train headsign (e.g., "33rd Street", "Hoboken")

    Returns:
        Tuple of (line_code, line_name, line_color)
    """
    if not headsign:
        return ("PATH", "PATH", "#4d92fb")

    headsign_lower = headsign.lower().strip()

    for key, info in HEADSIGN_TO_LINE_INFO.items():
        if key in headsign_lower:
            return info

    # Default fallback
    return ("PATH", f"PATH to {headsign}", "#4d92fb")


def _generate_path_train_id(
    origin_station: str, headsign: str, departure_time: Any
) -> str:
    """Generate a stable train ID for PATH trains.

    Uses origin station, destination, and departure time to create a unique ID.
    The departure time is rounded to the nearest minute before generating the
    timestamp, because the RidePATH API only provides integer-minute countdown
    precision. Without rounding, the same physical train observed at different
    stations (or across collection cycles) produces slightly different
    back-calculated origin times due to sub-minute noise, creating duplicate
    journey records.

    Args:
        origin_station: Station code where train departs (e.g., 'PHO')
        headsign: Train destination (e.g., '33rd Street')
        departure_time: Scheduled departure datetime

    Returns:
        Generated train ID (e.g., 'PATH_PHO_33rd_1705500000')
    """
    dest_short = headsign[:10].replace(" ", "").lower() if headsign else "unk"
    if departure_time:
        # Round to nearest minute to eliminate false sub-minute precision
        rounded = departure_time.replace(second=0, microsecond=0)
        if departure_time.second >= 30:
            rounded += timedelta(minutes=1)
        ts = int(rounded.timestamp())
    else:
        ts = 0
    return f"PATH_{origin_station}_{dest_short}_{ts}"


def _normalize_headsign(headsign: str) -> str:
    """Normalize headsign for matching between journey and API data.

    Handles variations like:
    - "World Trade Center" vs "WTC"
    - "33rd Street" vs "33rd Street via Hoboken"

    Args:
        headsign: Raw headsign string

    Returns:
        Normalized headsign for comparison
    """
    if not headsign:
        return ""

    h = headsign.lower().strip()

    if "world trade" in h or h == "wtc":
        return "world_trade_center"
    if "33rd" in h or "33 st" in h or "33s" in h:
        return "33rd_street"
    if "journal" in h:
        return "journal_square"
    if "hoboken" in h:
        return "hoboken"
    if "newark" in h:
        return "newark"
    if "grove" in h:
        return "grove_street"
    if "harrison" in h:
        return "harrison"

    return h.replace(" ", "_")


def _normalize_line_color(color: str) -> str:
    """Normalize a line color for comparison.

    Handles API colors like "D93A30", "4D92FB,FF9900", "#ff9900".

    Args:
        color: Raw color string from API or config

    Returns:
        Lowercase hex color with # prefix (first color if comma-separated)
    """
    color = color.split(",")[0].strip().lower()
    if not color.startswith("#"):
        color = f"#{color}"
    return color


def _infer_origin_station(
    current_station: str,
    destination_station: str,
    line_color: str | None = None,
) -> str:
    """Infer the origin station for a train seen mid-route.

    Finds all routes containing both current_station and destination_station
    (in either direction), then picks the one where current_station is closest
    to the start (giving us the most complete journey).

    When line_color is provided (from the RidePATH API), uses it to disambiguate
    overlapping routes. For example, a train at PHO heading to P33 could be
    HOB-33 (blue #4d92fb) or JSQ-33H (orange #ff9900) — color resolves this.

    Args:
        current_station: Station code where the train was seen
        destination_station: Train's destination station code
        line_color: Optional line color from API for route disambiguation

    Returns:
        Origin station code (first stop of the best matching route),
        or current_station if no route found
    """
    matching_routes: list[tuple[str, list[str], int]] = []

    for route_id, stops in PATH_ROUTE_STOPS.items():
        if current_station not in stops or destination_station not in stops:
            continue

        current_idx = stops.index(current_station)
        dest_idx = stops.index(destination_station)

        if current_idx < dest_idx:
            # Forward direction
            matching_routes.append((route_id, stops, current_idx))
        elif current_idx > dest_idx:
            # Reverse direction - flip the stops so origin is first
            reversed_stops = list(reversed(stops))
            rev_current_idx = reversed_stops.index(current_station)
            matching_routes.append((route_id, reversed_stops, rev_current_idx))

    if not matching_routes:
        # No matching route - use current station as origin
        return current_station

    # Filter by line color when available to disambiguate overlapping routes.
    # e.g., at PHO heading to P33: HOB-33 (blue) vs JSQ-33H (orange).
    if line_color and len(matching_routes) > 1:
        normalized_color = _normalize_line_color(line_color)
        color_filtered = [
            r
            for r in matching_routes
            if PATH_ROUTES.get(r[0])
            and _normalize_line_color(PATH_ROUTES[r[0]][2]) == normalized_color
        ]
        if color_filtered:
            matching_routes = color_filtered

    # Filter out shuttle routes whose raw PATH_ROUTE_STOPS definition is a
    # contiguous prefix of a longer matching route.  e.g., NWK-HAR shuttle
    # [PNK, PHR] is a prefix of NWK-WTC [PNK, PHR, PJS, PGR, PEX, PWC].
    # Without this filter, the shuttle wins on position index despite giving
    # a less informative 2-stop journey instead of the full 6-stop route.
    if len(matching_routes) > 1:
        raw = {r[0]: PATH_ROUTE_STOPS[r[0]] for r in matching_routes}
        filtered = [
            r
            for r in matching_routes
            if not any(
                raw[r[0]] == raw[o[0]][: len(raw[r[0]])]
                and len(raw[r[0]]) < len(raw[o[0]])
                for o in matching_routes
                if o[0] != r[0]
            )
        ]
        if filtered:
            matching_routes = filtered

    if len(matching_routes) == 1:
        # Unambiguous - return first stop of this route
        return matching_routes[0][1][0]

    # Multiple routes possible - pick the one where current_station
    # is closest to the start (most complete journey to track)
    best_route = min(matching_routes, key=lambda r: r[2])
    return best_route[1][0]


@dataclass
class _TrainCandidate:
    """A RidePATH arrival resolved onto a PATH route, ready to become a journey."""

    arrival: PathArrival
    train_id: str
    journey_date: date
    line_code: str
    line_name: str
    line_color: str
    destination_headsign: str
    destination_station: str
    origin_station: str
    origin_departure: datetime
    route_id: str
    route_stops: list[str]
    minutes_from_origin: float

    @property
    def group_key(self) -> tuple[date, str, str, str]:
        """Key identifying the run of trains this sighting could belong to.

        Consecutive trains on a line share all four values, which is exactly why
        they need one-to-one matching against each other rather than an
        independent lookup per sighting.

        ``journey_date`` is origin-derived (see ``_build_train_candidate``), so
        two sightings of one train either side of midnight still land in the
        same group — when it was arrival-derived they did not, and the second
        sighting could not see the row the first had created (issue #1752).
        """
        return (
            self.journey_date,
            self.line_code,
            self.origin_station,
            _normalize_headsign(self.destination_headsign),
        )


def _build_train_candidate(
    arrival: PathArrival, segment_times: SegmentTimesMap
) -> _TrainCandidate | None:
    """Resolve an arrival into a route, origin station and origin departure.

    Handles both terminus sightings (train starting its journey) and mid-route
    sightings (train already in progress), for which the origin departure is
    back-calculated from GTFS segment times.

    Args:
        arrival: Arrival data from RidePATH
        segment_times: GTFS-based segment travel times

    Returns:
        Resolved candidate, or None if the arrival cannot be placed on a route
    """
    discovered_at_station = arrival.station_code
    destination_headsign = arrival.headsign
    discovered_arrival_time = arrival.arrival_time

    if not discovered_arrival_time:
        return None

    # Get destination station code from headsign
    destination_station = _get_destination_station_from_headsign(destination_headsign)
    if not destination_station:
        logger.debug(
            "path_skip_unknown_destination",
            station=discovered_at_station,
            headsign=destination_headsign,
        )
        return None

    # Override destination for NWK-WTC trains with misleading headsigns.
    # The RidePATH API shows intermediate stops (e.g., "Harrison" at NWK,
    # "Journal Square" at WTC) instead of the true final destination.
    if arrival.line_color:
        normalized_color = _normalize_line_color(arrival.line_color)
        terminus = NWK_WTC_TERMINUS.get(arrival.direction)
        if normalized_color == NWK_WTC_COLOR and terminus:
            correct_dest, correct_headsign = terminus
            if destination_station != correct_dest:
                logger.debug(
                    "path_nwk_wtc_headsign_override",
                    station=discovered_at_station,
                    original_headsign=destination_headsign,
                    corrected_destination=correct_dest,
                )
                destination_station = correct_dest
                destination_headsign = correct_headsign

    # Infer the true origin station (may be different if discovered mid-route)
    # Pass line_color to disambiguate overlapping routes (e.g., HOB-33 vs JSQ-33H)
    origin_station = _infer_origin_station(
        discovered_at_station, destination_station, line_color=arrival.line_color
    )

    # Get full route (with route_id) from origin to destination
    # Pass line_color to ensure consistent route selection
    route_result = get_path_route_and_stops(
        origin_station, destination_station, line_color=arrival.line_color
    )

    if not route_result or len(route_result[1]) < 2:
        logger.debug(
            "path_skip_no_route",
            origin=origin_station,
            destination=destination_station,
        )
        return None

    route_id, route_stops = route_result

    # Calculate origin departure time by working backwards from discovery station.
    # Without the discovery station on the route there is nothing to work back
    # from: the origin departure would be the raw prediction for a station the
    # train reaches minutes later, and that fabricated time feeds both the
    # train_id and every stop time. Drop the sighting instead.
    if discovered_at_station not in route_stops:
        logger.warning(
            "path_skip_station_not_on_route",
            station=discovered_at_station,
            route_id=route_id,
            origin=origin_station,
            destination=destination_station,
        )
        return None

    minutes_from_origin = get_cumulative_time(
        segment_times,
        route_stops,
        0,
        route_stops.index(discovered_at_station),
        route_id,
    )
    origin_departure_time = discovered_arrival_time - timedelta(
        minutes=minutes_from_origin
    )

    # Get line info from route_id (accurate) with headsign fallback
    route_info = PATH_ROUTES.get(route_id)
    if route_info:
        line_code, line_name, line_color = route_info
    else:
        line_code, line_name, line_color = _get_line_info_from_headsign(
            destination_headsign
        )

    # Use line color from API if available
    if arrival.line_color:
        color = arrival.line_color.split(",")[0]
        if not color.startswith("#"):
            color = f"#{color}"
        line_color = color

    return _TrainCandidate(
        arrival=arrival,
        # Generate train_id using ORIGIN station and origin departure time so
        # deduplication is consistent regardless of where the train was seen
        train_id=_generate_path_train_id(
            origin_station, destination_headsign, origin_departure_time
        ),
        # Dated by the ORIGIN DEPARTURE, not the arrival that discovered the
        # train (issue #1752). The discovering arrival is a *predicted* time at
        # whichever station happened to see the train, so dating by it gave one
        # physical trip a different journey_date depending on where it was
        # sighted — and flipped to tomorrow up to ~20 minutes before midnight,
        # since the prediction runs ahead of the clock.
        #
        # That was not only cosmetic. journey_date is in group_key, in
        # _find_active_journeys' filter, and in the unique constraint, so a
        # train sighted either side of the flip landed in a different group
        # *and* could not see the row already created for it: a guaranteed
        # duplicate journey every night. Deriving from the origin departure
        # gives a trip one stable date for its whole life, which is also what
        # lets _update_journeys reach it after midnight.
        journey_date=origin_departure_time.date(),
        line_code=line_code,
        line_name=line_name,
        line_color=line_color,
        destination_headsign=destination_headsign,
        destination_station=destination_station,
        origin_station=origin_station,
        origin_departure=origin_departure_time,
        route_id=route_id,
        route_stops=route_stops,
        minutes_from_origin=minutes_from_origin,
    )


def _cluster_sightings(candidates: list[_TrainCandidate]) -> list[_TrainCandidate]:
    """Collapse repeat sightings of one physical train into a single candidate.

    Candidates share line, origin and destination (see ``group_key``), so the
    only thing separating consecutive trains is the back-calculated origin
    departure. Two sightings are the same train when those estimates agree to
    strictly inside ``SAME_TRAIN_TOLERANCE_MINUTES`` *and* come from different
    stations — RidePATH never lists one train twice at the same station, so two
    arrivals there are two trains however close their estimates land.

    The surviving candidate is the one seen closest to the origin: back-
    calculation error grows with distance, so that sighting carries the most
    accurate origin departure and needs the least inferred history.

    Args:
        candidates: Sightings sharing a ``group_key``

    Returns:
        One candidate per distinct train, ordered by origin departure
    """
    clusters: list[list[_TrainCandidate]] = []

    for candidate in sorted(candidates, key=lambda c: c.origin_departure):
        for cluster in clusters:
            if any(
                c.arrival.station_code == candidate.arrival.station_code
                for c in cluster
            ):
                continue
            if (
                _minutes_apart(candidate.origin_departure, cluster[0].origin_departure)
                < SAME_TRAIN_TOLERANCE_MINUTES
            ):
                cluster.append(candidate)
                break
        else:
            clusters.append([candidate])

    survivors = [
        min(
            cluster,
            key=lambda c: (
                c.minutes_from_origin,
                c.origin_departure,
                c.arrival.station_code,
            ),
        )
        for cluster in clusters
    ]
    # The survivor's own estimate can sit anywhere inside its cluster's spread,
    # so re-sort: callers pair these against existing journeys in time order.
    survivors.sort(key=lambda c: c.origin_departure)
    return survivors


class _Listing(NamedTuple):
    """A train due at a station: either a journey's stop or a RidePATH arrival."""

    station_code: str
    headsign: str
    line_color: str
    time: datetime
    owner: int  # journey index for a stop, arrival index for an arrival


def _run_key(listing: _Listing, by_color: bool) -> tuple[str, ...]:
    """Key identifying the run of trains a listing belongs to."""
    if by_color:
        return (listing.station_code, listing.headsign, listing.line_color)
    return (listing.station_code, listing.headsign)


def _assign_arrivals_to_journeys(
    journeys: list[tuple[TrainJourney, list[JourneyStop]]],
    arrivals: list[PathArrival],
) -> dict[int, list[PathArrival]]:
    """Assign each arrival to at most one journey.

    Each (station, destination) is a run of trains: journeys ordered by when
    they are due there, arrivals ordered by when RidePATH says they turn up.
    Pairing a whole run at once is what stops one arrival being written onto the
    stops of several consecutive trains — the tolerance that absorbs RidePATH's
    integer-minute countdowns is wider than the headway, so matching each
    journey independently let them all claim it (#1723).

    Line color separates lines that share a destination, so color-matched runs
    are paired first; a second pass sweeps up whatever is left, for journeys
    whose color came from the route table rather than from the API.

    Args:
        journeys: Active journeys paired with their ordered stops
        arrivals: All arrivals from the API

    Returns:
        Mapping of index into ``journeys`` -> arrivals that belong to that
        journey (at most one per station, so each stop still has an
        unambiguous match)
    """
    stop_listings = [
        _Listing(
            station_code=stop.station_code,
            headsign=_normalize_headsign(journey.destination or ""),
            line_color=(journey.line_color or "").lstrip("#").lower(),
            time=expected_time,
            owner=journey_index,
        )
        for journey_index, (journey, stops) in enumerate(journeys)
        for stop in stops
        if stop.station_code
        and (expected_time := _expected_stop_time(stop)) is not None
    ]
    arrival_listings = [
        _Listing(
            station_code=arrival.station_code,
            headsign=_normalize_headsign(arrival.headsign),
            line_color=(arrival.line_color or "").split(",")[0].lstrip("#").lower(),
            time=arrival.arrival_time,
            owner=arrival_index,
        )
        for arrival_index, arrival in enumerate(arrivals)
    ]

    assigned: dict[int, list[PathArrival]] = defaultdict(list)

    for by_color in (True, False):
        runs: dict[tuple[str, ...], tuple[list[_Listing], list[_Listing]]] = (
            defaultdict(lambda: ([], []))
        )
        for listing in stop_listings:
            runs[_run_key(listing, by_color)][0].append(listing)
        for listing in arrival_listings:
            runs[_run_key(listing, by_color)][1].append(listing)

        paired_stops: set[tuple[int, str]] = set()
        paired_arrivals: set[int] = set()

        for run_stops, run_arrivals in runs.values():
            run_stops.sort(key=lambda listing: listing.time)
            run_arrivals.sort(key=lambda listing: listing.time)
            matches = _match_in_order(
                [listing.time for listing in run_stops],
                [listing.time for listing in run_arrivals],
                MATCH_TOLERANCE_MINUTES,
            )
            for stop_index, arrival_index in matches.items():
                stop_listing = run_stops[stop_index]
                arrival_listing = run_arrivals[arrival_index]
                assigned[stop_listing.owner].append(arrivals[arrival_listing.owner])
                paired_stops.add((stop_listing.owner, stop_listing.station_code))
                paired_arrivals.add(arrival_listing.owner)

        # Only unclaimed listings reach the color-blind pass.
        stop_listings = [
            listing
            for listing in stop_listings
            if (listing.owner, listing.station_code) not in paired_stops
        ]
        arrival_listings = [
            listing
            for listing in arrival_listings
            if listing.owner not in paired_arrivals
        ]

    return dict(assigned)


# =============================================================================
# UNIFIED PATH COLLECTOR
# =============================================================================


class PathCollector:
    """Unified PATH collector - discovers and updates in one pass."""

    def __init__(self, client: RidePathClient | None = None) -> None:
        """Initialize the PATH collector.

        Args:
            client: Optional RidePATH client (creates one if not provided)
        """
        self.client = client or RidePathClient()
        self._owns_client = client is None

    async def run(self) -> dict[str, Any]:
        """Main entry point with session management.

        Returns:
            Collection results summary
        """
        try:
            async with get_session() as session:
                return await self.collect(session)
        finally:
            if self._owns_client:
                await self.client.close()

    async def collect(self, session: AsyncSession) -> dict[str, Any]:
        """Run unified PATH collection.

        Single API call serves both discovery and updates.

        Args:
            session: Database session

        Returns:
            Collection results summary
        """
        logger.info("path_collection_started")

        # === SINGLE API CALL ===
        try:
            arrivals = await self.client.get_all_arrivals()
        except Exception as e:
            logger.error("path_api_failed", error=str(e), error_type=type(e).__name__)
            return {
                "data_source": "PATH",
                "error": str(e),
                "arrivals_fetched": 0,
                "new_journeys": 0,
                "updated": 0,
                "completed": 0,
            }

        # An empty-but-successful response is a no-data cycle, not a cycle in
        # which every train vanished. Falling through would run Phase 2 against
        # zero arrivals, striking every in-flight journey (there is nothing to
        # match them to) and expiring the whole fleet after three such cycles.
        # The strike counter must only count cycles in which we had data and
        # still did not see a given train, so the guard belongs here rather than
        # in _update_journeys: discovery has nothing to discover either.
        if not arrivals:
            logger.warning("path_collection_skipped_no_arrivals")
            return {
                "data_source": "PATH",
                "arrivals_fetched": 0,
                "new_journeys": 0,
                "updated": 0,
                "completed": 0,
            }

        # === LOAD GTFS SEGMENT TIMES ===
        segment_times = await get_segment_times(session)

        # === PHASE 1: DISCOVERY ===
        discovery_stats = await self._discover_trains(session, arrivals, segment_times)

        # === PHASE 2: UPDATES ===
        update_stats = await self._update_journeys(session, arrivals, segment_times)

        await session.commit()

        logger.info(
            "path_collection_completed",
            arrivals_fetched=len(arrivals),
            new_journeys=discovery_stats["new_journeys"],
            journeys_updated=update_stats["updated"],
            journeys_completed=update_stats["completed"],
        )

        return {
            "data_source": "PATH",
            "arrivals_fetched": len(arrivals),
            **discovery_stats,
            **update_stats,
        }

    # =========================================================================
    # PHASE 1: DISCOVERY
    # =========================================================================

    async def _discover_trains(
        self,
        session: AsyncSession,
        arrivals: list[PathArrival],
        segment_times: SegmentTimesMap,
    ) -> dict[str, Any]:
        """Discovery phase - create journeys for new trains.

        Processes arrivals at ALL stations, not just terminus stations.
        Skips trains that are arriving at their destination.

        Args:
            session: Database session
            arrivals: All arrivals from API
            segment_times: GTFS-based segment travel times

        Returns:
            Discovery statistics
        """
        total_arrivals = 0
        new_journeys = 0
        station_results: dict[str, dict[str, Any]] = defaultdict(
            lambda: {"arrivals_found": 0, "new_journeys": 0}
        )
        groups: dict[tuple[date, str, str, str], list[_TrainCandidate]] = defaultdict(
            list
        )

        for arrival in arrivals:
            station_results[arrival.station_code]["arrivals_found"] += 1
            total_arrivals += 1

            # Skip trains arriving at their destination
            if _headsign_matches_station(arrival.headsign, arrival.station_code):
                logger.debug(
                    "path_skip_arriving_train",
                    station=arrival.station_code,
                    headsign=arrival.headsign,
                )
                continue

            candidate = _build_train_candidate(arrival, segment_times)
            if candidate:
                groups[candidate.group_key].append(candidate)

        for candidates in groups.values():
            for created in await self._discover_group(
                session, candidates, segment_times
            ):
                station_results[created.arrival.station_code]["new_journeys"] += 1
                new_journeys += 1

        return {
            "discovery_arrivals": total_arrivals,
            "new_journeys": new_journeys,
            "station_results": station_results,
        }

    async def _discover_group(
        self,
        session: AsyncSession,
        candidates: list[_TrainCandidate],
        segment_times: SegmentTimesMap,
    ) -> list[_TrainCandidate]:
        """Create journeys for the trains in one ``group_key`` that are new.

        Every train in the group shares line, origin and destination, so the
        only thing telling them apart is the origin departure — and on a
        short-headway line the tolerance that has to absorb RidePATH's
        integer-minute countdowns is wider than the gap between trains. Matching
        each train independently therefore let consecutive trains all resolve to
        the oldest journey, which was then updated and never created (#1723).
        Pairing the whole run at once means N trains can never collapse onto
        fewer than N journeys.

        Args:
            session: Database session
            candidates: Sightings sharing a ``group_key``
            segment_times: GTFS-based segment travel times

        Returns:
            Candidates that became new journeys
        """
        trains = _cluster_sightings(candidates)
        window = timedelta(minutes=MATCH_TOLERANCE_MINUTES)
        origin_times = [train.origin_departure for train in trains]

        # Load active journeys with a wider lower bound on scheduled_departure so
        # a held or delayed train whose discovery anchor slipped behind the live
        # window is still found, then position each journey at its current
        # implied origin departure and filter to the match window (#2091).
        window_min = normalize_to_et(min(origin_times) - window)
        window_max = normalize_to_et(max(origin_times) + window)
        active_journeys = await self._find_active_journeys(
            session,
            journey_date=trains[0].journey_date,
            line_code=trains[0].line_code,
            origin_station=trains[0].origin_station,
            destination=trains[0].destination_headsign,
            time_min=min(origin_times) - window - timedelta(minutes=30),
            time_max=max(origin_times) + window,
        )
        existing: list[tuple[TrainJourney, datetime]] = []
        for journey in active_journeys:
            stops = sorted(journey.stops, key=lambda s: s.stop_sequence or 0)
            departure = _effective_origin_departure(journey, stops)
            if departure is None:
                continue
            dep_et = normalize_to_et(departure)
            if window_min <= dep_et <= window_max:
                existing.append((journey, departure))
        existing.sort(key=lambda item: normalize_to_et(item[1]))

        # A sighting at the train's own origin is its departure countdown —
        # nothing is back-calculated, and the 2026-11-30 capture (#2005) saw
        # one drift at most 1.76 minutes over the ~12 minutes a train is
        # listed there. Under the full window, maximizing pairs slid a 4-minute
        # run one train back instead: 08:22 and 08:26 at 33rd St paired with
        # the 08:18 and 08:22 journeys (the 08:18 train itself, seen
        # downstream, taking the in-flight 08:14), so the 08:26 train was
        # never created. Only downstream sightings, whose back-calculated
        # origins scatter, need the full window.
        tolerances = [
            (
                SAME_TRAIN_TOLERANCE_MINUTES
                if train.minutes_from_origin == 0
                else MATCH_TOLERANCE_MINUTES
            )
            for train in trains
        ]
        assignment = _match_in_order(
            origin_times, [departure for _, departure in existing], tolerances
        )

        created: list[_TrainCandidate] = []
        for train_index, train in enumerate(trains):
            matched_index = assignment.get(train_index)
            if matched_index is not None:
                existing[matched_index][0].last_updated_at = now_et()
                continue
            if await self._create_journey(session, train, segment_times):
                created.append(train)

        return created

    async def _create_journey(
        self,
        session: AsyncSession,
        candidate: _TrainCandidate,
        segment_times: SegmentTimesMap,
    ) -> bool:
        """Create the journey record and stops for a newly discovered train.

        Args:
            session: Database session
            candidate: Resolved sighting of a train with no existing journey
            segment_times: GTFS-based segment travel times

        Returns:
            True if a new journey was created, False if one already existed
        """
        # Guard the unique (train_id, journey_date, data_source) constraint.
        # Completed and expired journeys are deliberately excluded from the
        # time-based match above but still occupy their train_id.
        # FOR UPDATE SKIP LOCKED prevents duplicate creation during concurrent discovery.
        stmt = (
            select(TrainJourney)
            .where(
                TrainJourney.train_id == candidate.train_id,
                TrainJourney.journey_date == candidate.journey_date,
                TrainJourney.data_source == "PATH",
            )
            .with_for_update(skip_locked=True)
        )
        existing = await session.scalar(stmt)

        if existing:
            existing.last_updated_at = now_et()
            if (
                existing.is_expired
                and not existing.is_completed
                and not existing.is_cancelled
            ):
                # Reobserved after expiry — restore to active tracking (#1489, #2091)
                existing.is_expired = False
                existing.api_error_count = 0
                logger.info(
                    "path_journey_reactivated",
                    train_id=existing.train_id,
                )
            return False

        route_stops = candidate.route_stops

        # Calculate terminal arrival time using GTFS segment times
        total_travel_minutes = get_cumulative_time(
            segment_times, route_stops, 0, len(route_stops) - 1, candidate.route_id
        )
        terminal_arrival = candidate.origin_departure + timedelta(
            minutes=total_travel_minutes
        )

        journey = TrainJourney(
            train_id=candidate.train_id,
            journey_date=candidate.journey_date,
            line_code=candidate.line_code,
            line_name=candidate.line_name,
            line_color=candidate.line_color,
            destination=candidate.destination_headsign,
            origin_station_code=candidate.origin_station,
            terminal_station_code=route_stops[-1],
            scheduled_departure=candidate.origin_departure,
            scheduled_arrival=terminal_arrival,
            data_source="PATH",
            observation_type="OBSERVED",
            first_seen_at=now_et(),
            last_updated_at=now_et(),
            has_complete_journey=True,
            stops_count=len(route_stops),
            update_count=1,
        )

        session.add(journey)
        await session.flush()

        discovered_at_station = candidate.arrival.station_code

        # Create stops (marking earlier ones as departed if mid-route discovery)
        await self._create_journey_stops(
            session,
            journey,
            route_stops,
            candidate.origin_departure,
            candidate.destination_station,
            discovered_at_station=discovered_at_station,
            segment_times=segment_times,
            route_id=candidate.route_id,
        )

        logger.debug(
            "path_journey_created",
            train_id=candidate.train_id,
            line=candidate.line_code,
            origin=candidate.origin_station,
            destination=candidate.destination_headsign,
            stops=len(route_stops),
            discovered_at=discovered_at_station,
            mid_route=candidate.origin_station != discovered_at_station,
        )

        return True

    async def _create_journey_stops(
        self,
        session: AsyncSession,
        journey: TrainJourney,
        route_stops: list[str] | None,
        departure_time: Any,
        destination_station: str | None,
        discovered_at_station: str | None = None,
        segment_times: SegmentTimesMap | None = None,
        route_id: str | None = None,
    ) -> None:
        """Create journey stop records.

        For mid-route discoveries, marks stops before the discovery station
        as already departed with inferred times.

        Args:
            session: Database session
            journey: Parent journey
            route_stops: List of station codes in order, or None
            departure_time: Departure time from origin
            destination_station: Destination station code
            discovered_at_station: Station where train was discovered (for mid-route)
            segment_times: GTFS-based segment travel times
            route_id: GTFS route ID for segment time lookup
        """
        if segment_times is None:
            segment_times = {}

        if route_stops and len(route_stops) >= 2:
            now = now_et()
            # Find the index of the discovery station for mid-route handling
            discovered_idx = None
            if discovered_at_station and discovered_at_station in route_stops:
                discovered_idx = route_stops.index(discovered_at_station)

            for sequence, station_code in enumerate(route_stops, start=1):
                is_origin = sequence == 1
                is_terminus = sequence == len(route_stops)
                stop_idx = sequence - 1  # 0-based index
                minutes_from_origin = get_cumulative_time(
                    segment_times, route_stops, 0, stop_idx, route_id
                )
                stop_time = departure_time + timedelta(minutes=minutes_from_origin)

                # Determine if this stop is before the discovery station (already passed)
                is_before_discovery = (
                    discovered_idx is not None and stop_idx < discovered_idx
                )

                stop = JourneyStop(
                    journey_id=journey.id,
                    journey_date=journey.journey_date,
                    station_code=station_code,
                    station_name=get_station_name(station_code),
                    stop_sequence=sequence,
                    scheduled_arrival=stop_time if not is_origin else None,
                    scheduled_departure=stop_time if not is_terminus else None,
                    updated_arrival=stop_time if not is_origin else None,
                    updated_departure=stop_time if not is_terminus else None,
                )

                # Mark stops before discovery as already departed.
                #
                # `stop_time` descends from the RidePATH *prediction* for the
                # discovery station, which is routinely in the future, so a
                # pre-discovery stop can land in the future too. When it does,
                # the premise is contradicted — the train has not reached the
                # discovery station yet, so it cannot have passed this one —
                # and stamping it departed would serve it as a boardable
                # departure at a station the train has not reached (#1701).
                # Leave those stops as ordinary upcoming predictions.
                if is_before_discovery:
                    if departed_stop_time(stop_time, now) is not None:
                        stop.has_departed_station = True
                        stop.actual_arrival = stop.scheduled_arrival
                        stop.actual_departure = stop.scheduled_departure
                        stop.departure_source = "inferred_from_discovery"
                        stop.arrival_source = "scheduled_fallback"
                    else:
                        logger.debug(
                            "path_discovery_backfill_declined",
                            train_id=journey.train_id,
                            station_code=station_code,
                            stop_sequence=sequence,
                            stop_time=stop_time.isoformat(),
                        )

                session.add(stop)
        else:
            # Create minimal stops: origin and destination
            origin_code = journey.origin_station_code or ""
            origin_stop = JourneyStop(
                journey_id=journey.id,
                journey_date=journey.journey_date,
                station_code=origin_code,
                station_name=get_station_name(origin_code) if origin_code else "",
                stop_sequence=1,
                scheduled_departure=departure_time,
                updated_departure=departure_time,
            )
            session.add(origin_stop)

            if (
                destination_station
                and destination_station != journey.origin_station_code
            ):
                terminal_arrival = departure_time + timedelta(minutes=20)
                dest_stop = JourneyStop(
                    journey_id=journey.id,
                    journey_date=journey.journey_date,
                    station_code=destination_station,
                    station_name=get_station_name(destination_station),
                    stop_sequence=2,
                    scheduled_arrival=terminal_arrival,
                    updated_arrival=terminal_arrival,
                )
                session.add(dest_stop)

    async def _find_active_journeys(
        self,
        session: AsyncSession,
        journey_date: Any,
        line_code: str,
        origin_station: str,
        destination: str,
        time_min: datetime,
        time_max: datetime,
    ) -> list[TrainJourney]:
        """Load the in-flight journeys a group of sightings could match.

        Args:
            session: Database session
            journey_date: Date of the journey
            line_code: PATH line code
            origin_station: Origin station code
            destination: Destination headsign
            time_min: Earliest scheduled departure to consider
            time_max: Latest scheduled departure to consider

        Returns:
            Matching journeys, oldest scheduled departure first
        """
        # Either side of the group's own date, because the origin departure it
        # is derived from is itself a back-calculation with minutes of spread
        # (see MATCH_TOLERANCE_MINUTES). Two sightings of one train whose
        # implied origins straddle midnight get different `group_key`s, and
        # a date-exact lookup would then hide the row the first sighting
        # created from the second, minting a duplicate — the residue of the
        # nightly duplicate #1752 is mostly about, once the date is derived
        # from the origin rather than the discovering arrival.
        #
        # Nothing distant leaks in: `time_min`/`time_max` already bound
        # scheduled_departure to a ten-minute window around this group's
        # departures, so the extra days are only reachable within minutes of
        # the rollover.
        stmt = (
            select(TrainJourney)
            .options(selectinload(TrainJourney.stops))
            .where(
                and_(
                    TrainJourney.data_source == "PATH",
                    TrainJourney.journey_date >= journey_date - timedelta(days=1),
                    TrainJourney.journey_date <= journey_date + timedelta(days=1),
                    TrainJourney.line_code == line_code,
                    TrainJourney.origin_station_code == origin_station,
                    TrainJourney.scheduled_departure >= time_min,
                    TrainJourney.scheduled_departure <= time_max,
                    TrainJourney.is_completed == False,  # noqa: E712
                    TrainJourney.is_expired == False,  # noqa: E712
                )
            )
            .order_by(TrainJourney.scheduled_departure)
            .with_for_update(skip_locked=True)
        )

        candidates = (await session.scalars(stmt)).all()

        # Filter by normalized destination to handle headsign variants
        normalized_dest = _normalize_headsign(destination)
        return [
            candidate
            for candidate in candidates
            if _normalize_headsign(candidate.destination or "") == normalized_dest
        ]

    # =========================================================================
    # PHASE 2: UPDATES
    # =========================================================================

    async def _update_journeys(
        self,
        session: AsyncSession,
        arrivals: list[PathArrival],
        segment_times: SegmentTimesMap,
    ) -> dict[str, Any]:
        """Update phase - refresh active journeys with arrival data.

        Args:
            session: Database session
            arrivals: All arrivals from API
            segment_times: GTFS-based segment travel times

        Returns:
            Update statistics
        """
        journeys = await self._find_updatable_journeys(session)

        if not journeys:
            return {"updated": 0, "completed": 0, "errors": 0}

        # Claim arrivals across ALL journeys at once so consecutive trains on a
        # line cannot each write the same arrival onto their own stops (#1723).
        journeys_with_stops = [
            (journey, await self._get_journey_stops(session, journey))
            for journey in journeys
        ]
        assigned = _assign_arrivals_to_journeys(journeys_with_stops, arrivals)

        updated = 0
        completed = 0
        errors = 0

        for index, (journey, stops) in enumerate(journeys_with_stops):
            try:
                had_matching_arrivals = await self._update_stops_from_arrivals(
                    session, journey, stops, assigned.get(index, []), segment_times
                )

                journey.last_updated_at = now_et()
                journey.update_count = (journey.update_count or 0) + 1

                if had_matching_arrivals:
                    # Train is still visible in API - reset error count and clear expiry (#1489)
                    journey.api_error_count = 0
                    journey.is_expired = False
                else:
                    # No arrivals matched - but don't penalize trains that
                    # haven't departed yet. Trains with long ETAs (e.g. HOB-33
                    # at 8-18 min) or held at origin shouldn't accrue strikes
                    # before their expected departure.
                    now = now_et()
                    origin_departure = _effective_origin_departure(journey, stops)
                    origin_departed = origin_departure is not None and normalize_to_et(
                        origin_departure
                    ) <= normalize_to_et(now)
                    if origin_departed:
                        journey.api_error_count = (journey.api_error_count or 0) + 1
                        if journey.api_error_count >= 3:
                            journey.is_expired = True
                            logger.info(
                                "path_journey_expired_no_arrivals",
                                train_id=journey.train_id,
                                error_count=journey.api_error_count,
                            )

                if journey.is_completed:
                    completed += 1
                else:
                    updated += 1

            except Exception as e:
                logger.error(
                    "path_journey_update_failed",
                    train_id=journey.train_id,
                    error=str(e),
                )
                journey.api_error_count = (journey.api_error_count or 0) + 1
                errors += 1

        return {"updated": updated, "completed": completed, "errors": errors}

    async def _find_updatable_journeys(
        self, session: AsyncSession
    ) -> list[TrainJourney]:
        """Load every PATH journey the update pass refreshes.

        Args:
            session: Database session

        Returns:
            Active (not completed, expired or cancelled) PATH journeys dated
            yesterday through tomorrow
        """
        today = now_et().date()

        # Yesterday is in the window because a PATH trip that departs before
        # midnight is dated to the day it departed, so after the rollover it is
        # still in flight and still needs updating (issue #1752). Filtering to
        # `== today` orphaned those rows permanently: never updated, never
        # completed, never expired, because this is the *only* sweep that
        # touches a PATH journey — _expire_old_journeys and
        # schedule_periodic_updates are both NJT-only, and retention_cleanup
        # does not delete anything for 60 days. The Live Activity push job
        # already widens to [today-1, today] for the same reason
        # (services/scheduler.py), and kept pushing "EN ROUTE" for orphans that
        # had arrived hours earlier.
        #
        # Nothing PATH runs is long enough to need a wider window: the longest
        # route is well under an hour, so a journey dated before yesterday
        # cannot still be moving, and including it would only re-open rows that
        # the 3-dry-cycle expiry below has already finished with.
        #
        # Tomorrow is in the window for the mirror case: a train whose origin
        # departs just after midnight is dated tomorrow, and RidePATH lists it
        # ~40 minutes ahead, so it is discovered before midnight and would
        # otherwise get no arrival updates until the rollover (issue #1918).
        oldest_active_date = today - timedelta(days=1)
        newest_active_date = today + timedelta(days=1)

        result = await session.scalars(
            select(TrainJourney).where(
                TrainJourney.data_source == "PATH",
                TrainJourney.journey_date >= oldest_active_date,
                TrainJourney.journey_date <= newest_active_date,
                TrainJourney.is_completed == False,  # noqa: E712
                TrainJourney.is_expired == False,  # noqa: E712
                TrainJourney.is_cancelled == False,  # noqa: E712
            )
        )
        return list(result.all())

    async def _get_journey_stops(
        self, session: AsyncSession, journey: TrainJourney
    ) -> list[JourneyStop]:
        """Get all stops for a journey, ordered by sequence.

        Args:
            session: Database session
            journey: Journey to get stops for

        Returns:
            List of JourneyStop objects ordered by stop_sequence
        """
        result = await session.scalars(
            select(JourneyStop)
            .where(JourneyStop.journey_id == journey.id)
            .order_by(JourneyStop.stop_sequence)
        )
        return list(result.all())

    def _find_best_matching_arrival(
        self,
        stop: JourneyStop,
        station_arrivals: list[PathArrival],
        tolerance_minutes: int = MATCH_TOLERANCE_MINUTES,
    ) -> PathArrival | None:
        """Find the best matching arrival for a stop based on scheduled time.

        Shares ``MATCH_TOLERANCE_MINUTES`` with discovery. The window is wider
        than a peak PATH headway, so it is only safe because the arrivals
        reaching this method have already been claimed one-to-one across
        journeys by ``_assign_arrivals_to_journeys``.

        Args:
            stop: The journey stop to match
            station_arrivals: This journey's claimed arrivals at the stop's station
            tolerance_minutes: Max minutes difference to consider a "good" match

        Returns:
            Best matching PathArrival, or None if no arrivals
        """
        if not station_arrivals:
            return None

        expected_time = _expected_stop_time(stop)
        if expected_time:
            best_match: PathArrival | None = None
            best_diff: float = float("inf")

            for arrival in station_arrivals:
                diff = _minutes_apart(arrival.arrival_time, expected_time)

                if diff <= tolerance_minutes and diff < best_diff:
                    best_diff = diff
                    best_match = arrival

            # Only return if we found a match within tolerance
            # Don't fall back to soonest - that could be a different train
            return best_match

        # No expected time to match against - can't reliably match
        return None

    def _validate_and_fix_stop_times(
        self, stops: list[JourneyStop], train_id: str
    ) -> None:
        """Validate that stop times are sequential and fix any inconsistencies.

        After matching arrivals from API, times may be out of order due to:
        - API returning stale/incorrect data for some stations
        - Cross-train matching (despite our filters)
        - Timing inconsistencies in the PATH API

        This method ensures all departed stops have times in ascending order.
        If a stop has an arrival time LATER than a subsequent stop's arrival,
        it's corrected to its projected pass time — or, when that projection is
        itself in the future (#1701) or still later than the following stop,
        the following stop's time.

        Args:
            stops: List of journey stops (will be modified in place)
            train_id: Train ID for logging
        """
        if len(stops) < 2:
            return

        # Get departed stops with their times
        departed_stops = [s for s in stops if s.has_departed_station]
        if len(departed_stops) < 2:
            return

        # Sort by stop_sequence to ensure we process in order
        departed_stops.sort(key=lambda s: s.stop_sequence or 0)

        # Find the latest valid arrival time seen so far
        # (the "high water mark" for sequential validation)
        corrections_made = 0
        now = now_et()

        for i in range(len(departed_stops) - 1):
            current = departed_stops[i]
            next_stop = departed_stops[i + 1]

            current_time = current.actual_arrival or current.actual_departure
            next_time = next_stop.actual_arrival or next_stop.actual_departure

            # Normalize both times to ET before comparing to avoid timezone issues
            # (DB may return UTC, API returns ET)
            if (
                current_time
                and next_time
                and normalize_to_et(current_time) > normalize_to_et(next_time)
            ):
                # Current stop has a later time than next stop - impossible!
                # Fix by using the projected pass time for current stop. On
                # mid-route discoveries it is back-computed from a future
                # prediction, so it can itself be in the future (#1701), and a
                # past projection can still be later than the following stop;
                # either way fall back to the following stop's time, which is
                # both known to be past and the bound this fix exists to restore.
                projected = departed_stop_time(_projected_pass_time(current), now)
                corrected = (
                    projected
                    if projected
                    and normalize_to_et(projected) <= normalize_to_et(next_time)
                    else next_time
                )
                logger.warning(
                    "path_fixing_out_of_order_time",
                    train_id=train_id,
                    station_code=current.station_code,
                    stop_sequence=current.stop_sequence,
                    bad_time=current_time.isoformat() if current_time else None,
                    next_station=next_stop.station_code,
                    next_time=next_time.isoformat() if next_time else None,
                    corrected_to=corrected.isoformat(),
                )

                # Use the corrected time instead
                current.actual_arrival = corrected
                current.actual_departure = corrected
                current.arrival_source = "scheduled_fallback"
                if current.departure_source not in ("sequential_consistency",):
                    current.departure_source = "time_corrected"
                corrections_made += 1

        if corrections_made > 0:
            logger.info(
                "path_stop_times_corrected",
                train_id=train_id,
                corrections=corrections_made,
            )

    async def _update_stops_from_arrivals(
        self,
        session: AsyncSession,
        journey: TrainJourney,
        stops: list[JourneyStop],
        arrivals: list[PathArrival],
        segment_times: SegmentTimesMap | None = None,
    ) -> bool:
        """Match arrivals to stops and update actual times.

        After matching arrivals, computes a weighted-average implied origin
        departure from all observed stops (closer = higher weight) and
        recomputes updated_arrival/updated_departure for non-departed stops.

        Args:
            session: Database session
            journey: Journey being updated
            stops: List of journey stops
            arrivals: List of matching arrivals from API
            segment_times: GTFS-based segment travel times

        Returns:
            True if any arrivals matched stops, False otherwise.
            Used to determine if train is still visible in API.
        """
        if segment_times is None:
            segment_times = {}
        if not stops:
            return False

        now = now_et()
        now_et_normalized = normalize_to_et(now)

        # Group arrivals by station
        arrivals_by_station: dict[str, list[PathArrival]] = defaultdict(list)
        for arrival in arrivals:
            arrivals_by_station[arrival.station_code].append(arrival)

        # Pass 1: match live RidePATH arrivals to stops
        matched_stops: list[JourneyStop] = []

        for stop in stops:
            station_code = stop.station_code or ""
            station_arrivals = arrivals_by_station.get(station_code, [])
            matched_arrival = self._find_best_matching_arrival(stop, station_arrivals)

            if matched_arrival:
                matched_stops.append(stop)
                stop.actual_arrival = matched_arrival.arrival_time
                is_origin = (
                    stop.scheduled_arrival is None
                    and stop.scheduled_departure is not None
                )
                if is_origin:
                    stop.updated_departure = matched_arrival.arrival_time
                else:
                    stop.updated_arrival = matched_arrival.arrival_time
                    if stop.scheduled_departure is not None:
                        stop.updated_departure = matched_arrival.arrival_time
                stop.arrival_source = "api_observed"

                if normalize_to_et(matched_arrival.arrival_time) <= now_et_normalized:
                    stop.has_departed_station = True
                    stop.actual_departure = matched_arrival.arrival_time
                    stop.departure_source = "time_inference"
                else:
                    # Don't reset departure status if already departed
                    # (train may have passed even if API shows future arrival)
                    if not stop.has_departed_station:
                        stop.actual_departure = None
                        stop.departure_source = None

            stop.updated_at = now

        # Pass 2: multi-observation averaging from this cycle's matched stops,
        # then recompute updated times for all non-departed stops. Averaging
        # only this cycle's matches prevents an earlier departed observation
        # (especially the origin, which carries weight 10.0) from outvoting
        # live mid-route delays (#2091).
        if matched_stops:
            route_result = get_path_route_and_stops(
                journey.origin_station_code or "",
                journey.terminal_station_code or "",
                line_color=journey.line_color,
            )
            if route_result:
                avg_route_id, route_stops = route_result
                averaged_origin = self._compute_averaged_origin_departure(
                    matched_stops, route_stops, segment_times, avg_route_id
                )
                if averaged_origin:
                    self._recompute_stop_times(
                        stops, route_stops, averaged_origin, segment_times, avg_route_id
                    )

        # Pass 3: enforce sequential consistency for already-departed stops —
        # if a later stop is departed, all earlier stops must also be departed
        # (train can't skip stations). Runs before grace-period inference so
        # freshly recomputed origin estimates feed _projected_pass_time (#2043)
        # and out-of-order future glitches behind a departed stop are repaired.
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
                    # Use the projected pass time, not actual_arrival which may be
                    # wrong (API can return future times for stations already
                    # passed). The projection is itself back-computed from a future
                    # prediction on mid-route discoveries, so it can be future
                    # too — fall back to now rather than write a stamp the
                    # hide_departed upcoming branch would resurrect (#1701).
                    passed_at = (
                        departed_stop_time(_projected_pass_time(stop), now) or now
                    )
                    stop.actual_arrival = passed_at
                    stop.actual_departure = passed_at
                    stop.departure_source = "sequential_consistency"
                    stop.arrival_source = "scheduled_fallback"
                    logger.debug(
                        "path_sequential_consistency_fix",
                        station_code=stop.station_code,
                        stop_sequence=stop.stop_sequence,
                        max_departed_sequence=max_departed,
                    )

        # Pass 4: grace-period departure inference against each stop's live
        # expected time, halting at the first unreached stop so a held or
        # delayed train never completes prematurely off its stale schedule
        # (#2001 / #2091).
        grace_period = timedelta(minutes=2)
        matched_stop_ids = {id(s) for s in matched_stops}
        for stop in sorted(stops, key=lambda s: s.stop_sequence or 0):
            if stop.has_departed_station:
                continue
            if id(stop) in matched_stop_ids:
                # Matched a future arrival in this cycle — train has not
                # reached this stop yet, so later stops cannot be departed.
                break

            expected = _expected_stop_time(stop)
            if expected is None:
                continue

            if normalize_to_et(expected) + grace_period < now_et_normalized:
                stop.has_departed_station = True
                if stop.scheduled_arrival is not None:
                    stop.actual_arrival = expected
                stop.actual_departure = expected
                stop.departure_source = "time_inference"
                stop.arrival_source = "scheduled_fallback"
            else:
                break

        # Validate and fix out-of-order arrival times
        # This handles cases where API returned inconsistent times
        self._validate_and_fix_stop_times(stops, journey.train_id or "")

        # Check journey completion
        terminal_stop = stops[-1] if stops else None
        if terminal_stop and terminal_stop.has_departed_station:
            journey.is_completed = True
            journey.actual_arrival = (
                terminal_stop.actual_arrival or terminal_stop.scheduled_arrival
            )
            logger.info(
                "path_journey_completed",
                train_id=journey.train_id,
                actual_arrival=journey.actual_arrival,
            )

        # Update journey metadata
        journey.stops_count = len(stops)

        # Analyze segments for congestion data
        transit_analyzer = TransitAnalyzer()
        segments_created = await transit_analyzer.analyze_new_segments(session, journey)

        if segments_created > 0:
            logger.debug(
                "path_segments_created",
                train_id=journey.train_id,
                segments_count=segments_created,
            )

        if journey.is_completed:
            await transit_analyzer.analyze_journey(session, journey)

        # Return whether any arrivals matched - used to detect train disappearance
        return bool(matched_stops)

    def _compute_averaged_origin_departure(
        self,
        stops: list[JourneyStop],
        route_stops: list[str],
        segment_times: SegmentTimesMap,
        route_id: str,
    ) -> Any:
        """Compute weighted-average implied origin departure from observed stops.

        Each stop with an actual_arrival implies an origin departure time:
          implied_origin = actual_arrival - cumulative_time(origin, stop)

        Closer stops get higher weight (1/cumulative_minutes) since their
        countdown is shorter and thus more precise.

        Only stops whose time came from the API (``arrival_source ==
        "api_observed"``) count. Every other source is a value this collector
        synthesized — a back-computed schedule, a sequential-consistency
        fallback, an out-of-order correction — and feeding those back in lets
        the collector's own guesses masquerade as observations. That matters
        most at the origin, which carries weight 10 against ~0.1 for a stop
        nine minutes down the line: one synthetic origin stamp would otherwise
        outvote every genuine observation and drag all remaining ETAs with it.
        Safe against returning None: this is only called when at least one
        arrival matched, and matching is the sole writer of ``api_observed``.

        Args:
            stops: Journey stops with actual times
            route_stops: Ordered station codes for this route
            segment_times: GTFS segment time data
            route_id: GTFS route ID

        Returns:
            Averaged origin departure datetime, or None if no observations
        """
        weighted_sum = 0.0
        total_weight = 0.0

        for stop in stops:
            if stop.arrival_source != "api_observed":
                continue

            observed_time = stop.actual_arrival or stop.actual_departure
            if not observed_time:
                continue

            station_code = stop.station_code or ""
            if station_code not in route_stops:
                continue

            stop_idx = route_stops.index(station_code)
            if stop_idx == 0:
                # Origin stop — direct observation of departure
                cumulative_min = 0.0
                weight = 10.0  # Highest weight for direct origin observation
            else:
                cumulative_min = get_cumulative_time(
                    segment_times, route_stops, 0, stop_idx, route_id
                )
                weight = 1.0 / max(cumulative_min, 1.0)

            implied_origin = observed_time - timedelta(minutes=cumulative_min)
            weighted_sum += implied_origin.timestamp() * weight
            total_weight += weight

        if total_weight == 0:
            return None

        avg_timestamp = weighted_sum / total_weight
        # Reconstruct datetime with same tzinfo as the first observed time
        reference_time = None
        for stop in stops:
            reference_time = stop.actual_arrival or stop.actual_departure
            if reference_time:
                break

        if reference_time is None:
            return None

        return datetime.fromtimestamp(avg_timestamp, tz=reference_time.tzinfo)

    def _recompute_stop_times(
        self,
        stops: list[JourneyStop],
        route_stops: list[str],
        origin_departure: Any,
        segment_times: SegmentTimesMap,
        route_id: str,
    ) -> None:
        """Recompute updated_arrival/updated_departure for non-departed stops.

        Uses the averaged origin departure and GTFS segment times to set
        more precise predicted times for stops the train hasn't reached yet.

        Args:
            stops: Journey stops (modified in place)
            route_stops: Ordered station codes for this route
            origin_departure: Averaged origin departure time
            segment_times: GTFS segment time data
            route_id: GTFS route ID
        """
        for stop in stops:
            if stop.has_departed_station:
                continue

            station_code = stop.station_code or ""
            if station_code not in route_stops:
                continue

            stop_idx = route_stops.index(station_code)
            is_origin = stop_idx == 0
            is_terminus = stop_idx == len(route_stops) - 1

            cumulative_min = get_cumulative_time(
                segment_times, route_stops, 0, stop_idx, route_id
            )
            predicted_time = origin_departure + timedelta(minutes=cumulative_min)

            if not is_origin:
                stop.updated_arrival = predicted_time
            if not is_terminus:
                stop.updated_departure = predicted_time

    async def collect_journey_details(
        self, session: AsyncSession, journey: TrainJourney
    ) -> None:
        """Update a single journey with real-time arrival data.

        Used by the JIT service to refresh data for an existing journey.
        Uses train-level locking to prevent concurrent updates to the same journey.

        Args:
            session: Database session
            journey: Journey to update
        """
        if journey.is_completed or journey.is_cancelled or journey.is_expired:
            return

        # Use train-level locking to prevent deadlocks from concurrent updates
        train_id = journey.train_id or ""
        journey_date = (
            journey.journey_date.isoformat()
            if journey.journey_date
            else now_et().date().isoformat()
        )
        await with_train_lock(
            train_id,
            journey_date,
            self._collect_journey_details_impl,
            session,
            journey,
        )

    async def _collect_journey_details_impl(
        self, session: AsyncSession, journey: TrainJourney
    ) -> None:
        """Implementation of journey details collection (called under lock)."""
        try:
            # Fetch all arrivals
            all_arrivals = await self.client.get_all_arrivals()

            # The Live Activity job force-refreshes a followed train through
            # here about once a minute, so for a followed train this path, not
            # the 4-minute collector, decides what the rider sees. It has to
            # update the journey exactly as the collector's update pass would
            # (#1930). Hence the same guards:
            #
            # - An empty response is a no-data cycle (see ``collect``): running
            #   on it would mark every stop departed on the clock.
            if not all_arrivals:
                logger.warning(
                    "path_journey_refresh_skipped_no_arrivals",
                    train_id=journey.train_id,
                )
                return

            # - GTFS segment times. Without them every hop is the flat
            #   3-minute default, so each refresh re-derived the origin and
            #   every ETA from different travel times than the collector, and
            #   a followed train's predictions flipped between the two.
            segment_times = await get_segment_times(session)

            # - One-to-one claiming against every journey that could compete
            #   for the same arrivals. Only journeys sharing the normalized
            #   destination share a run key in ``_assign_arrivals_to_journeys``,
            #   so loading just those gives this journey the same claims the
            #   full update pass would. Matched alone, it took whichever train
            #   was closest — on a 4-minute headway, often the one ahead (#1723).
            stops = await self._get_journey_stops(session, journey)
            destination = _normalize_headsign(journey.destination or "")
            journeys_with_stops = [(journey, stops)] + [
                (rival, await self._get_journey_stops(session, rival))
                for rival in await self._find_updatable_journeys(session)
                if rival.id != journey.id
                and _normalize_headsign(rival.destination or "") == destination
            ]
            matching = _assign_arrivals_to_journeys(
                journeys_with_stops, all_arrivals
            ).get(0, [])

            had_matching_arrivals = await self._update_stops_from_arrivals(
                session, journey, stops, matching, segment_times
            )

            journey.last_updated_at = now_et()
            journey.update_count = (journey.update_count or 0) + 1
            # - Strikes. Only a sighting clears them; resetting on every
            #   refresh meant a followed train that left the feed never
            #   reached the collector's three-strike expiry and lingered as
            #   OBSERVED. Strikes are added only by the collector, whose
            #   4-minute cadence the three-strike threshold is sized for.
            if had_matching_arrivals:
                journey.api_error_count = 0

            logger.debug(
                "path_journey_updated",
                train_id=journey.train_id,
                matching_arrivals=len(matching),
                stops=len(stops),
            )

            await session.flush()

        except Exception as e:
            # Re-raise DB concurrency errors (deadlocks, serialization failures)
            # so retry_on_deadlock in the JIT flow can catch and retry them.
            if _is_postgresql_concurrency_error(e):
                raise
            logger.error(
                "path_journey_update_failed",
                train_id=journey.train_id,
                error=str(e),
            )
            try:
                await session.rollback()
                journey.api_error_count = (journey.api_error_count or 0) + 1
                journey.last_updated_at = now_et()
                if journey.api_error_count >= 3:
                    journey.is_expired = True
                await session.flush()
            except Exception:
                logger.error(
                    "path_journey_error_tracking_failed",
                    train_id=journey.train_id,
                )

    async def close(self) -> None:
        """Close the client if we own it."""
        if self._owns_client:
            await self.client.close()
