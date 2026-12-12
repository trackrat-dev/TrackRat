"""
Trip search service for finding direct and transfer-based trips.

When a direct service exists between two stations, returns single-leg trips.
When no direct service exists, finds 1-transfer connections by matching
real-time departures at transfer points between transit systems.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from trackrat.config.route_topology import is_directionally_reachable
from trackrat.config.stations import expand_station_codes, get_station_name
from trackrat.config.stations.common import (
    CROSS_MODAL_HUBS,
    SEPTA_METRO_STATION_COMPLEXES,
    STATION_EQUIVALENTS,
)
from trackrat.config.transfer_points import (
    TransferPoint,
    get_intra_system_transfers,
    get_station_lines,
    get_systems_serving_station,
    get_transfer_points,
)
from trackrat.db.engine import get_session
from trackrat.models.api import (
    DeparturesResponse,
    SimpleStationInfo,
    StationInfo,
    TrainDeparture,
    TransferInfo,
    TripLeg,
    TripOption,
    TripSearchResponse,
)
from trackrat.services.departure import DepartureService
from trackrat.utils.time import now_et

logger = get_logger(__name__)

# Maximum number of departure queries per transfer search to keep response fast
MAX_TRANSFER_QUERIES = 12

# Minimum number of minutes after arrival to allow for catching the next train
# (in addition to the transfer point's walk_minutes)
CONNECTION_BUFFER_MINUTES = 2

# Maximum connection wait time at the transfer station (minutes)
MAX_CONNECTION_WAIT_MINUTES = 60


def _build_station_complex_siblings() -> dict[str, tuple[frozenset[str], str]]:
    """Endpoint code -> (its other codes at the same station, their system).

    Both sources here are modeled as transfers rather than equivalences, so
    ``expand_station_codes`` never reaches the sibling and a search anchored on
    one code sees only its own platform. That is fine mid-trip — the transfer
    point carries it — but at an *endpoint* it leaves the transfer with a
    zero-length first leg, which yields no departures and drops the trip
    (#1587 for the mega-hubs, #1709 for SEPTA Metro).
    """
    siblings: dict[str, tuple[frozenset[str], str]] = {
        rail_code: (subway_codes, "SUBWAY")
        for rail_code, subway_codes in CROSS_MODAL_HUBS
    }
    for group in SEPTA_METRO_STATION_COMPLEXES:
        for code in group:
            siblings[code] = (frozenset(group - {code}), "SEPTA_METRO")
    return siblings


_STATION_COMPLEX_SIBLINGS: dict[str, tuple[frozenset[str], str]] = (
    _build_station_complex_siblings()
)

# Conservative transit-time estimate used when a subway departure's arrival
# prediction is missing. Subway GTFS-RT feeds only reliably publish next-stop
# arrivals, so intermediate-stop arrivals are frequently null; without a
# fallback, every candidate connection through such a stop is dropped (#1231
# Bug C). Other systems must not use this heuristic because their missing
# arrival times can represent much longer trips.
FALLBACK_TRANSIT_MINUTES = 15


def _get_best_time(info: StationInfo) -> datetime | None:
    """Get the best available time from a StationInfo (actual > updated > scheduled)."""
    return info.actual_time or info.updated_time or info.scheduled_time


def _resolve_arrival_time(dep: TrainDeparture) -> datetime | None:
    """Get a usable arrival time for a departure.

    Falls back to ``best(dep.departure) + FALLBACK_TRANSIT_MINUTES`` only for
    SUBWAY departures whose arrival prediction is missing. That keeps the
    workaround scoped to the GTFS-RT intermediate-stop shape from #1231 Bug C
    instead of inventing arrival times for commuter/regional trips.
    """
    if dep.arrival:
        arr = _get_best_time(dep.arrival)
        if arr:
            return arr
    if dep.data_source != "SUBWAY":
        return None
    dep_time = _get_best_time(dep.departure)
    if dep_time:
        return dep_time + timedelta(minutes=FALLBACK_TRANSIT_MINUTES)
    return None


def _synthesize_alighting(code: str, when: datetime) -> StationInfo:
    """Build a synthetic alighting StationInfo when the real arrival is missing.

    Used to keep ``TripLeg.alighting`` consistent with the trip-level
    ``arrival_time`` when ``_resolve_arrival_time`` had to fall back to
    ``departure + FALLBACK_TRANSIT_MINUTES`` (#1235 codex review).  Without
    this, ``_departure_to_leg``'s fallback would put the boarding station's
    timing on the leg's alighting field, so clients would render a final-leg
    time that disagrees with the trip's overall arrival.
    """
    return StationInfo(
        code=code,
        name=get_station_name(code),
        scheduled_time=when,
    )


def _departure_to_leg(
    dep: TrainDeparture,
    alighting_override: StationInfo | None = None,
) -> TripLeg:
    """Convert a TrainDeparture into a TripLeg.

    ``alighting_override`` supplies a synthetic alighting StationInfo when
    ``dep.arrival`` is missing (e.g. SUBWAY GTFS-RT intermediate stops).
    Without it, the alighting silently falls back to ``dep.departure``, which
    contradicts the trip's overall ``arrival_time`` when callers used a
    fallback transit-time estimate.
    """
    return TripLeg(
        train_id=dep.train_id,
        journey_date=dep.journey_date,
        line=dep.line,
        data_source=dep.data_source,
        destination=dep.destination,
        boarding=dep.departure,
        alighting=alighting_override or dep.arrival or dep.departure,
        observation_type=dep.observation_type,
        is_cancelled=dep.is_cancelled,
        train_position=dep.train_position,
        car_count=dep.car_count,
        crowding=dep.crowding,
    )


def _make_direct_trip(dep: TrainDeparture) -> TripOption | None:
    """Convert a direct TrainDeparture into a single-leg TripOption."""
    departure_time = _get_best_time(dep.departure)
    arrival_time = _get_best_time(dep.arrival) if dep.arrival else None
    if not departure_time:
        return None

    leg = _departure_to_leg(dep)

    duration = 0
    if arrival_time and departure_time:
        duration = max(0, int((arrival_time - departure_time).total_seconds() / 60))

    return TripOption(
        legs=[leg],
        transfers=[],
        departure_time=departure_time,
        arrival_time=arrival_time or departure_time,
        total_duration_minutes=duration,
        is_direct=True,
    )


def _filter_unreasonable_durations(trips: list[TripOption]) -> list[TripOption]:
    """Remove trips that are disproportionately longer than the fastest option.

    Keeps alternatives within 2x the fastest duration or +20 min, whichever is
    more generous.  The +20 min floor prevents over-aggressive filtering on short
    trips (e.g. a 12-min trip wouldn't exclude a 22-min alternative).
    """
    if not trips:
        return trips
    min_dur = min(t.total_duration_minutes for t in trips)
    max_reasonable = max(min_dur * 2.0, min_dur + 20)
    return [t for t in trips if t.total_duration_minutes <= max_reasonable]


def _filter_cross_system_direct_trips(
    trips: list[TripOption],
    from_systems: set[str],
    to_systems: set[str],
) -> list[TripOption]:
    """Filter direct trips to those whose data_source serves both endpoints.

    Station equivalence expansion in the departure service can match trains from
    systems that don't actually serve the requested station codes (e.g., a PATH
    train to PNK matching a query for NP, because NP and PNK are in the same
    equivalence group).  ``from_systems`` and ``to_systems`` reflect the systems
    each endpoint can actually use — see ``_systems_for_station``.
    """
    if not trips:
        return trips
    valid_systems = from_systems & to_systems
    if not valid_systems:
        return []
    return [t for t in trips if t.legs[0].data_source in valid_systems]


def _systems_for_station(code: str) -> set[str]:
    """Return the transit systems available to a passenger at this station.

    For non-subway station codes, includes sibling systems from the same
    equivalence group so e.g. NP (Newark Penn Station, NJT/Amtrak) also
    surfaces PATH via its equivalent PNK — both codes refer to the same
    physical building.  SUBWAY is excluded from the expansion of non-subway
    codes because subway-platform codes are physically separate from the rail
    concourses and would defeat the cross-system direct-trip filter (#1121).

    Subway-only codes stay strict (only SUBWAY) so subway-platform queries don't
    blanket-match rail trains.  Cross-modal rail<->subway connections at shared
    complexes (Penn, GCT, WTC) are modeled as transfers rather than direct
    service (see ``CROSS_MODAL_HUBS``), so no subway code carries a rail system
    here and the equivalence expansion never crosses modes.

    Alias-only codes (not in any route topology, e.g. TS for Secaucus Lower
    Level) fall back to full equivalence expansion so they resolve to the
    canonical station's systems.
    """
    direct = get_systems_serving_station(code)
    group = STATION_EQUIVALENTS.get(code)
    if not group:
        return direct
    expanded: set[str] = set()
    for equivalent in group:
        expanded |= get_systems_serving_station(equivalent)
    if not direct:
        return expanded
    if direct <= {"SUBWAY"}:
        return direct
    return expanded - {"SUBWAY"}


def _get_station_lines_expanded(station_code: str, system: str) -> frozenset[str]:
    """Get line codes for a station and its physical-equivalent codes."""
    lines: set[str] = set()
    for code in expand_station_codes(station_code):
        lines.update(get_station_lines(code, system))
    return frozenset(lines)


def _has_shared_line(
    from_station: str,
    to_station: str,
    from_systems: set[str],
    to_systems: set[str],
) -> bool:
    """Return True if origin and destination share at least one line on paper.

    Used to disambiguate the "no direct trains in window" failure from the
    "no transfer point exists" failure when reporting empty trip search
    results (#1231 Bug A/D).  When the two stations sit on a common line, an
    empty direct-search result really means "no trains right now," not
    "transfer search needed" — and transfer search would silently return
    ``no_transfer_points`` because intra-system junctions don't connect a
    line to itself.
    """
    common = from_systems & to_systems
    for system in common:
        origin_lines = _get_station_lines_expanded(from_station, system)
        dest_lines = _get_station_lines_expanded(to_station, system)
        if origin_lines & dest_lines:
            return True
    return False


def _junction_legs_run(
    system: str,
    origin: str,
    alight: str,
    board: str,
    dest: str,
) -> bool:
    """Whether both legs of an intra-system transfer are physically rideable.

    Sharing a line with the junction is not enough: a train has to actually run
    origin -> alight and board -> dest.  That is automatic where one station
    code serves both directions, but SEPTA Metro splits every trolley curb into
    an inbound and an outbound code, so most of its junctions can only ever
    fill one of the two legs.  Since same-station junctions all tie on the
    ranking keys and sort by station code, those one-legged junctions otherwise
    fill the MAX_TRANSFER_QUERIES budget and crowd out the codes that work —
    e.g. 63rd-Malvern (T1) -> Elmwood Av & 73rd St (T2) kept six dead tunnel
    platforms and dropped 13th St, the one junction both directions serve, so
    the search returned nothing (PR #1708 codex review).

    Still needed once SEPTA_METRO_STATION_COMPLEXES joins the directional codes
    (#1709): a complex transfer alights at one code and boards the other, so
    ``alight`` and ``board`` differ and each side has to be checked against the
    leg it actually serves.  ``_orient_transfer`` uses this for the same reason
    — line overlap alone cannot tell the two platforms of one station apart.
    """
    return is_directionally_reachable(system, origin, alight) and (
        is_directionally_reachable(system, board, dest)
    )


def _find_relevant_transfer_points(
    from_systems: set[str],
    to_systems: set[str],
    from_station: str = "",
    to_station: str = "",
) -> list[TransferPoint]:
    """Find transfer points connecting from-systems to to-systems.

    For cross-system pairs (e.g., NJT→PATH), returns all transfer points.
    For intra-subway (both SUBWAY), filters to complexes where one side
    shares lines with the origin and the other shares lines with the destination.
    """
    transfers: list[TransferPoint] = []
    seen: set[frozenset[tuple[str, str]]] = set()

    # Cross-system transfers (existing logic)
    for sys_from in from_systems:
        for sys_to in to_systems:
            if sys_from == sys_to:
                continue
            for tp in get_transfer_points(sys_from, sys_to):
                key = frozenset(
                    {(tp.station_a, tp.system_a), (tp.station_b, tp.system_b)}
                )
                if key not in seen:
                    seen.add(key)
                    transfers.append(tp)

    # Intra-system transfers: find junction points connecting origin's lines to
    # dest's lines within the same system. Works for SUBWAY (complexes),
    # PATH (junction at Journal Sq), BART (branching lines), etc.
    # We don't skip when lines overlap — even if origin and dest share a line,
    # direct service may not cover the segment, so a transfer via a different
    # line can still be the best (or only) option.
    if from_station and to_station:
        common_systems = from_systems & to_systems
        for system in common_systems:
            origin_lines = _get_station_lines_expanded(from_station, system)
            dest_lines = _get_station_lines_expanded(to_station, system)
            if origin_lines and dest_lines:
                for tp in get_intra_system_transfers(system):
                    # One side must share lines with origin, other with dest
                    a_has_origin = bool(tp.lines_a & origin_lines)
                    b_has_origin = bool(tp.lines_b & origin_lines)
                    a_has_dest = bool(tp.lines_a & dest_lines)
                    b_has_dest = bool(tp.lines_b & dest_lines)
                    usable = (
                        a_has_origin
                        and b_has_dest
                        and _junction_legs_run(
                            system,
                            from_station,
                            tp.station_a,
                            tp.station_b,
                            to_station,
                        )
                    ) or (
                        b_has_origin
                        and a_has_dest
                        and _junction_legs_run(
                            system,
                            from_station,
                            tp.station_b,
                            tp.station_a,
                            to_station,
                        )
                    )
                    if usable:
                        key = frozenset(
                            {
                                (tp.station_a, tp.system_a),
                                (tp.station_b, tp.system_b),
                            }
                        )
                        if key not in seen:
                            seen.add(key)
                            transfers.append(tp)

    return transfers


def _rank_transfer_points(
    transfers: list[TransferPoint],
    from_station: str,
    to_station: str,
    from_systems: set[str],
    to_systems: set[str],
) -> list[TransferPoint]:
    """Rank transfer points so truncation is deterministic and direction-symmetric.

    Sorting keys (ascending = better):
    1. intra-system transfers first. ``_find_relevant_transfer_points`` only
       adds an intra-system transfer after verifying its lines connect the
       origin to the destination, whereas cross-system transfers are added
       unconditionally for the system pair. Prioritizing the relevance-verified
       intra-system transfers keeps them inside the MAX_TRANSFER_QUERIES budget
       instead of being crowded out by speculative cross-system points (#1296).
    2. same_station transfers first (in-station is faster than walking)
    3. walk_minutes ascending (shorter walks preferred)
    4. stable tiebreaker on station/system codes (ensures identical ordering
       regardless of which direction the search runs)
    """

    def _sort_key(tp: TransferPoint) -> tuple[int, int, int, str, str, str, str]:
        # Canonical alphabetical order of the two sides for direction symmetry
        side_a = (tp.station_a, tp.system_a)
        side_b = (tp.station_b, tp.system_b)
        canonical = tuple(sorted([side_a, side_b]))
        return (
            0 if tp.system_a == tp.system_b else 1,
            0 if tp.same_station else 1,
            tp.walk_minutes,
            canonical[0][0],
            canonical[0][1],
            canonical[1][0],
            canonical[1][1],
        )

    return sorted(transfers, key=_sort_key)


def _orient_transfer(
    tp: TransferPoint,
    from_systems: set[str],
    to_systems: set[str],
    from_station: str = "",
    to_station: str = "",
) -> tuple[str, str, str, str]:
    """Orient a transfer point: returns (alight_station, alight_system, board_station, board_system).

    The alight station is on the from-side system (where you get off leg 1).
    The board station is on the to-side system (where you board leg 2).

    For intra-subway transfers (system_a == system_b), uses line overlap
    with origin/destination to determine orientation.
    """
    # Intra-system transfer: orient by line overlap with origin/destination
    if tp.system_a == tp.system_b and tp.lines_a and tp.lines_b and from_station:
        origin_lines = _get_station_lines_expanded(from_station, tp.system_a)
        a_first = bool(tp.lines_a & origin_lines)
        # Both sides carry the origin's lines at a same-station junction and at
        # a SEPTA Metro platform pair, so line overlap alone cannot say which
        # code the rider actually reaches. Fall back to which orientation runs;
        # for systems that reuse one code per direction this is always the
        # a-side, leaving them on the original behaviour (#1709).
        if a_first and tp.lines_b & origin_lines and to_station:
            a_first = _junction_legs_run(
                tp.system_a, from_station, tp.station_a, tp.station_b, to_station
            )
        if a_first:
            return tp.station_a, tp.system_a, tp.station_b, tp.system_b
        return tp.station_b, tp.system_b, tp.station_a, tp.system_a

    # Cross-system: orient by system membership (existing logic)
    if tp.system_a in from_systems and tp.system_b in to_systems:
        return tp.station_a, tp.system_a, tp.station_b, tp.system_b
    elif tp.system_b in from_systems and tp.system_a in to_systems:
        return tp.station_b, tp.system_b, tp.station_a, tp.system_a
    # Both sides could be from-side or to-side; pick the first valid orientation
    if tp.system_a in from_systems:
        return tp.station_a, tp.system_a, tp.station_b, tp.system_b
    return tp.station_b, tp.system_b, tp.station_a, tp.system_a


async def _station_complex_direct_trips(
    departure_service: DepartureService,
    from_station: str,
    to_station: str,
    search_date: date | None,
    time_from: datetime | None,
    time_to: datetime | None,
    hide_departed: bool,
    data_sources: list[str] | None,
    limit: int,
) -> list[TripOption]:
    """Resolve an endpoint's other platform as a single leg (#1587, #1709).

    Some codes at one physical station are modeled as transfers rather than
    equivalences, so they never expand into each other: the rail/PATH side of a
    ``CROSS_MODAL_HUBS`` mega-hub (``PWC`` resolves only to ``{"PATH"}``), and
    every ``SEPTA_METRO_STATION_COMPLEXES`` member.  Mid-trip the transfer point
    carries that walk, but when such a code is a trip *endpoint* direct search
    sees only its own platform (nothing) and transfer search anchors a
    degenerate ``X -> X`` leg with no departures — 0 trips in both directions.
    The real journey is a single ride between the other endpoint and one of the
    endpoint's sibling codes, with the in-station walk at the near end: ``PWC``
    to a subway stop, or 15th St/City Hall's Broad St platform to a
    Market-Frankford stop.  Query those pairs directly.

    Fires only when at least one endpoint has siblings.  Pairs with no service
    between them simply return no departures, so this can never fabricate a
    connection — a genuinely non-adjacent pair (e.g. ``PWC`` to a far subway
    stop needing its own transfer) yields nothing and the caller falls through to
    transfer search.
    """
    from_entry = _STATION_COMPLEX_SIBLINGS.get(from_station)
    to_entry = _STATION_COMPLEX_SIBLINGS.get(to_station)
    if not from_entry and not to_entry:
        return []

    # A single leg only exists if both endpoints resolve into the same system;
    # a mega-hub on one side and a SEPTA complex on the other is a genuine
    # multi-system trip for transfer search to handle.
    systems = {entry[1] for entry in (from_entry, to_entry) if entry}
    if len(systems) > 1:
        return []
    system = systems.pop()
    if data_sources is not None and system not in data_sources:
        return []

    leg_from_codes = sorted(from_entry[0]) if from_entry else [from_station]
    leg_to_codes = sorted(to_entry[0]) if to_entry else [to_station]

    # One direct query per (from, to) code pair, capped so a complex<->complex
    # search can't fan out unbounded. Separate DB sessions because the queries
    # run concurrently and AsyncSession is not concurrency-safe.
    pairs = [(f, t) for f in leg_from_codes for t in leg_to_codes if f != t][
        :MAX_TRANSFER_QUERIES
    ]

    async def _query(leg_from: str, leg_to: str) -> DeparturesResponse:
        async with get_session() as leg_db:
            return await departure_service.get_departures(
                db=leg_db,
                from_station=leg_from,
                to_station=leg_to,
                date=search_date,
                time_from=time_from,
                time_to=time_to,
                limit=limit,
                hide_departed=hide_departed,
                data_sources=[system],
                skip_individual_refresh=True,
                # One search issues many boards, so the up-to-10s inline NJT
                # refresh would stack across them (issue #1793).
                skip_inline_refresh=True,
                # Every hub subway code expands to the whole in-building
                # complex, so a query for one platform code (e.g. S138) can
                # match a train that actually boards at an equivalent platform
                # (e.g. SR25). Label with the matched stop so the dedupe below
                # keeps the real platform rather than the sorted-first
                # substituted code (PR #1593 review).
                label_matched_stop=True,
            )

    results = await asyncio.gather(
        *[_query(f, t) for f, t in pairs], return_exceptions=True
    )

    trips: list[TripOption] = []
    seen: set[tuple[str, date | None]] = set()
    for result in results:
        if isinstance(result, BaseException):
            logger.warning(
                "station_complex_leg_failed", system=system, error=str(result)
            )
            continue
        for dep in result.departures:
            if dep.data_source != system:
                continue
            key = (dep.train_id, dep.journey_date)
            if key in seen:
                continue
            trip = _make_direct_trip(dep)
            if trip:
                seen.add(key)
                trips.append(trip)

    trips.sort(key=lambda t: (t.departure_time, t.total_duration_minutes))
    return trips[:limit]


async def search_trips(
    db: AsyncSession,
    from_station: str,
    to_station: str,
    search_date: date | None = None,
    time_from: datetime | None = None,
    time_to: datetime | None = None,
    hide_departed: bool = False,
    data_sources: list[str] | None = None,
    limit: int = 10,
) -> TripSearchResponse:
    """Search for trips between two stations, including transfers.

    1. Try direct service first (reuses DepartureService)
    2. If no direct results, find transfer connections
    """
    departure_service = DepartureService()

    logger.info(
        "trip_search_started",
        from_station=from_station,
        to_station=to_station,
        hide_departed=hide_departed,
        data_sources=data_sources,
    )

    # Systems serving each endpoint (with same-station equivalence expansion,
    # e.g. NP surfacing PATH via PNK). Cross-modal rail<->subway hubs are not
    # expanded here — they route as transfers (see CROSS_MODAL_HUBS), so a
    # cross-modal pair like TR<->S127 yields an empty direct intersection and
    # falls through to transfer search below.
    from_systems = _systems_for_station(from_station)
    to_systems = _systems_for_station(to_station)

    # --- Step 1: Try direct service ---
    direct_response = await departure_service.get_departures(
        db=db,
        from_station=from_station,
        to_station=to_station,
        date=search_date,
        time_from=time_from,
        time_to=time_to,
        limit=limit,
        hide_departed=hide_departed,
        data_sources=data_sources,
        skip_individual_refresh=False,
        # A trip search is a fan-out of boards, not a board: the direct query's
        # inline NJT refresh stacks with one per transfer leg below, which is
        # where the ~20s p95 came from (issue #1793). The background refresh
        # still fires, so the next search sees the promoted trains.
        skip_inline_refresh=True,
    )

    # Build direct trips from departures (may produce fewer trips than departures
    # if some have missing times — see _make_direct_trip returning None)
    direct_trips = []
    for dep in direct_response.departures:
        trip = _make_direct_trip(dep)
        if trip:
            direct_trips.append(trip)

    # Filter out cross-system matches that only connected via station equivalence
    # expansion of a non-shared system (keeps genuine same-station cross-system
    # service like NP<->PWC while dropping accidental matches).
    direct_trips = _filter_cross_system_direct_trips(
        direct_trips, from_systems, to_systems
    )

    if direct_trips:
        logger.info("trip_search_direct", count=len(direct_trips))
        return TripSearchResponse(
            trips=direct_trips,
            metadata={
                "from_station": {
                    "code": from_station,
                    "name": get_station_name(from_station),
                },
                "to_station": {
                    "code": to_station,
                    "name": get_station_name(to_station),
                },
                "count": len(direct_trips),
                "search_type": "direct",
                "generated_at": now_et().isoformat(),
            },
        )

    # --- Step 1b: Station-complex endpoint (#1587, #1709) ---
    # When PWC/NY/GCT or a SEPTA Metro complex code is an endpoint, direct
    # search only saw that one platform (nothing) and transfer search would
    # anchor a degenerate X->X leg with no departures. Resolve the ride as a
    # single direct leg between the other endpoint and the endpoint's sibling
    # codes at the same physical station.
    complex_trips = await _station_complex_direct_trips(
        departure_service,
        from_station,
        to_station,
        search_date,
        time_from,
        time_to,
        hide_departed,
        data_sources,
        limit,
    )
    if complex_trips:
        logger.info("trip_search_station_complex", count=len(complex_trips))
        return TripSearchResponse(
            trips=complex_trips,
            metadata={
                "from_station": {
                    "code": from_station,
                    "name": get_station_name(from_station),
                },
                "to_station": {
                    "code": to_station,
                    "name": get_station_name(to_station),
                },
                "count": len(complex_trips),
                "search_type": "station_complex",
                "generated_at": now_et().isoformat(),
            },
        )

    # --- Step 2: No direct service — find transfers ---

    # Restrict to user-enabled systems so neither the shared-line shortcut
    # nor the transfer search consider systems the user hasn't selected.
    # The filter must come before the shared-line check: otherwise a pair
    # that shares a line in an *excluded* system would short-circuit to
    # ``no_direct_trains`` even when a transfer path through an enabled
    # system is still possible (PR #1235 codex review).
    if data_sources:
        allowed = set(data_sources)
        from_systems = from_systems & allowed
        to_systems = to_systems & allowed

    if not from_systems or not to_systems:
        return _empty_response(from_station, to_station, "no_systems")

    # If origin and destination already share a line on paper (within the
    # user's enabled systems), transfer search is the wrong tool — intra-
    # system junctions don't connect a line to itself, so the search would
    # either return nothing or propose absurd transfers.  Surface the real
    # failure: no direct trains in the window. (#1231 Bug A/D)
    if _has_shared_line(from_station, to_station, from_systems, to_systems):
        return _empty_response(from_station, to_station, "no_direct_trains")

    # Find transfer points between systems (cross-system and intra-subway).
    transfer_points = _find_relevant_transfer_points(
        from_systems, to_systems, from_station, to_station
    )
    if not transfer_points:
        return _empty_response(from_station, to_station, "no_transfer_points")

    # Rank transfer points deterministically so that truncation produces the
    # same result regardless of search direction (A→B vs B→A).
    transfer_points = _rank_transfer_points(
        transfer_points, from_station, to_station, from_systems, to_systems
    )

    # Prepare transfer point queries — orient each transfer point up front
    # Limit to MAX_TRANSFER_QUERIES / 2 transfer points (each needs 2 queries)
    max_transfer_points = MAX_TRANSFER_QUERIES // 2
    oriented_transfers: list[tuple[TransferPoint, str, str, str, str]] = []
    for tp in transfer_points:
        if len(oriented_transfers) >= max_transfer_points:
            break
        alight_station, alight_system, board_station, board_system = _orient_transfer(
            tp, from_systems, to_systems, from_station, to_station
        )
        oriented_transfers.append(
            (tp, alight_station, alight_system, board_station, board_system)
        )

    transfer_points_checked = len(oriented_transfers)

    # Fire all leg queries in parallel using separate DB sessions.
    # Each transfer point needs leg1 (origin -> transfer) and leg2 (transfer -> dest).
    # Using separate sessions is required because AsyncSession is not concurrency-safe.
    #
    async def _query_leg(
        leg_from: str,
        leg_to: str,
        leg_date: date | None,
        leg_time_from: datetime | None,
        leg_time_to: datetime | None,
        leg_hide_departed: bool,
        leg_data_sources: list[str],
    ) -> DeparturesResponse:
        async with get_session() as leg_db:
            return await departure_service.get_departures(
                db=leg_db,
                from_station=leg_from,
                to_station=leg_to,
                date=leg_date,
                time_from=leg_time_from,
                time_to=leg_time_to,
                limit=20,
                hide_departed=leg_hide_departed,
                data_sources=leg_data_sources,
                skip_individual_refresh=True,
                # Up to 6 transfer points x 2 legs run here. Each NJT leg could
                # block 10s inline, and because the wait starts at task creation
                # while _background_refresh_semaphore admits only 4 at a time,
                # the later legs burned the whole budget queued (issue #1793).
                skip_inline_refresh=True,
            )

    # Two-phase query: leg 1 first, then leg 2 with time windows derived from
    # leg 1 arrival times.  This prevents the bug where leg 2 returns only
    # near-future departures that are too early to connect with a long leg 1.

    # --- Phase 1: Query all leg 1s in parallel ---
    leg1_coros = []
    for _i, (
        _tp,
        alight_station,
        alight_system,
        _board_station,
        _board_system,
    ) in enumerate(oriented_transfers):
        leg1_coros.append(
            _query_leg(
                from_station,
                alight_station,
                search_date,
                time_from,
                time_to,
                hide_departed,
                [alight_system],
            )
        )

    leg1_results = await asyncio.gather(*leg1_coros, return_exceptions=True)

    # --- Phase 2: Query leg 2s with time_from based on leg 1 arrivals ---
    leg2_coros = []
    leg2_transfer_indices: list[int] = []

    leg_responses: dict[int, dict[str, DeparturesResponse]] = {}
    queries_made = 0

    for i, (
        tp,
        _alight_station,
        _alight_system,
        board_station,
        board_system,
    ) in enumerate(oriented_transfers):
        leg1_result = leg1_results[i]
        if isinstance(leg1_result, BaseException):
            logger.warning(
                "transfer_leg_query_failed",
                transfer_idx=i,
                leg="leg1",
                error=str(leg1_result),
            )
            continue
        queries_made += 1
        leg_responses[i] = {"leg1": leg1_result}

        if not leg1_result.departures:
            continue

        # Find earliest valid leg 1 arrival at the transfer station.
        # Uses fallback resolution so subway-intermediate stops without
        # GTFS-RT arrival predictions still get an estimated time (#1231 Bug C).
        earliest_arrival: datetime | None = None
        for dep in leg1_result.departures:
            if dep.is_cancelled:
                continue
            arr_time = _resolve_arrival_time(dep)
            if arr_time and (earliest_arrival is None or arr_time < earliest_arrival):
                earliest_arrival = arr_time

        if not earliest_arrival:
            continue

        # Set leg 2 time_from so the departure service returns trains
        # starting from the earliest possible connection time.
        transfer_minutes = tp.walk_minutes + CONNECTION_BUFFER_MINUTES
        leg2_time_from = earliest_arrival + timedelta(minutes=transfer_minutes)

        leg2_coros.append(
            _query_leg(
                board_station,
                to_station,
                search_date,
                leg2_time_from,
                None,
                True,
                [board_system],
            )
        )
        leg2_transfer_indices.append(i)

    if leg2_coros:
        leg2_results = await asyncio.gather(*leg2_coros, return_exceptions=True)

        for idx, result in zip(leg2_transfer_indices, leg2_results, strict=False):
            if isinstance(result, BaseException):
                logger.warning(
                    "transfer_leg_query_failed",
                    transfer_idx=idx,
                    leg="leg2",
                    error=str(result),
                )
                continue
            queries_made += 1
            leg_responses[idx]["leg2"] = result

    # Match connections from parallel results
    transfer_trips: list[TripOption] = []
    for i, (
        tp,
        alight_station,
        _alight_system,
        board_station,
        _board_system,
    ) in enumerate(oriented_transfers):
        responses = leg_responses.get(i, {})
        leg1_response = responses.get("leg1")
        leg2_response = responses.get("leg2")
        if not leg1_response or not leg1_response.departures:
            continue
        if not leg2_response or not leg2_response.departures:
            continue

        # Match connections: leg1 arrival + transfer time <= leg2 departure
        transfer_minutes = tp.walk_minutes + CONNECTION_BUFFER_MINUTES

        # DepartureService sorts by scheduled_time, not effective departure time
        # (_get_best_time). Pre-sort usable leg2 candidates by effective
        # departure time so a heavily delayed earlier-scheduled train cannot
        # trigger the latest_leg2 early break and drop on-time trains behind it,
        # and an earlier-departing on-time train wins over a delayed
        # earlier-scheduled one (#2092).
        leg2_candidates: list[tuple[datetime, datetime, TrainDeparture]] = []
        for dep2 in leg2_response.departures:
            if dep2.is_cancelled:
                continue
            leg2_departure = _get_best_time(dep2.departure)
            if not leg2_departure:
                continue
            leg2_arrival = _resolve_arrival_time(dep2)
            if not leg2_arrival:
                continue
            leg2_candidates.append((leg2_departure, leg2_arrival, dep2))
        leg2_candidates.sort(key=lambda c: (c[0], c[1]))

        if not leg2_candidates:
            continue

        for dep1 in leg1_response.departures:
            if dep1.is_cancelled:
                continue
            leg1_departure = _get_best_time(dep1.departure)
            if not leg1_departure:
                continue
            leg1_arrival = _resolve_arrival_time(dep1)
            if not leg1_arrival:
                continue

            earliest_leg2 = leg1_arrival + timedelta(minutes=transfer_minutes)
            latest_leg2 = leg1_arrival + timedelta(minutes=MAX_CONNECTION_WAIT_MINUTES)

            for leg2_departure, leg2_arrival, dep2 in leg2_candidates:
                if leg2_departure < earliest_leg2:
                    continue
                if leg2_departure > latest_leg2:
                    break  # Candidates are sorted by effective departure time

                total_duration = max(
                    0, int((leg2_arrival - leg1_departure).total_seconds() / 60)
                )

                # When dep.arrival is missing we used a synthesized fallback
                # for leg{1,2}_arrival; mirror that into the leg's alighting
                # field so per-leg times agree with trip-level arrival_time.
                leg1_alighting_override = (
                    None
                    if dep1.arrival
                    else _synthesize_alighting(alight_station, leg1_arrival)
                )
                leg2_alighting_override = (
                    None
                    if dep2.arrival
                    else _synthesize_alighting(to_station, leg2_arrival)
                )

                trip = TripOption(
                    legs=[
                        _departure_to_leg(
                            dep1, alighting_override=leg1_alighting_override
                        ),
                        _departure_to_leg(
                            dep2, alighting_override=leg2_alighting_override
                        ),
                    ],
                    transfers=[
                        TransferInfo(
                            from_station=SimpleStationInfo(
                                code=alight_station,
                                name=get_station_name(alight_station),
                            ),
                            to_station=SimpleStationInfo(
                                code=board_station,
                                name=get_station_name(board_station),
                            ),
                            walk_minutes=tp.walk_minutes,
                            same_station=tp.same_station,
                        ),
                    ],
                    departure_time=leg1_departure,
                    arrival_time=leg2_arrival,
                    total_duration_minutes=total_duration,
                    is_direct=False,
                )
                transfer_trips.append(trip)
                break  # Only take the earliest valid leg2 for this leg1

    transfer_trips = _filter_unreasonable_durations(transfer_trips)

    # Sort by departure time, then total duration
    transfer_trips.sort(key=lambda t: (t.departure_time, t.total_duration_minutes))
    transfer_trips = transfer_trips[:limit]

    logger.info(
        "trip_search_transfer",
        count=len(transfer_trips),
        transfer_points_checked=transfer_points_checked,
        queries_made=queries_made,
    )

    return TripSearchResponse(
        trips=transfer_trips,
        metadata={
            "from_station": {
                "code": from_station,
                "name": get_station_name(from_station),
            },
            "to_station": {"code": to_station, "name": get_station_name(to_station)},
            "count": len(transfer_trips),
            "search_type": "transfer",
            "transfer_points_checked": transfer_points_checked,
            "generated_at": now_et().isoformat(),
        },
    )


def _empty_response(
    from_station: str, to_station: str, reason: str
) -> TripSearchResponse:
    """Build an empty TripSearchResponse with metadata."""
    return TripSearchResponse(
        trips=[],
        metadata={
            "from_station": {
                "code": from_station,
                "name": get_station_name(from_station),
            },
            "to_station": {"code": to_station, "name": get_station_name(to_station)},
            "count": 0,
            "search_type": reason,
            "generated_at": now_et().isoformat(),
        },
    )
