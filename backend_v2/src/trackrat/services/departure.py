"""
Departure service for handling train departure queries.
"""

import asyncio
import re
import time
from collections.abc import Collection
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import and_, case, func, inspect, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from structlog import get_logger

from trackrat.collectors.njt.capacity import apply_njt_capacity
from trackrat.collectors.njt.client import (
    NJTransitClient,
    TrainNotFoundError,
    is_njt_quota_exhausted,
)
from trackrat.collectors.njt.journey import JourneyCollector as NJTJourneyCollector
from trackrat.collectors.njt.journey import (
    njt_row_for_board_item,
    normalize_njt_stop_times,
)
from trackrat.collectors.njt.refresh_outcome import mark_refresh_attempted
from trackrat.collectors.subway.collector import _generate_train_id
from trackrat.config.route_topology import find_route_for_segment
from trackrat.config.stations import (
    NJT_STATION_NAMES,
    SEPTA_METRO_SCHEDULE_ONLY_LINE_CODES,
    expand_station_codes,
    get_station_name,
    get_subway_route_info,
    map_subway_gtfs_stop,
)
from trackrat.db.engine import get_session, retry_on_deadlock
from trackrat.models.api import (
    DataFreshness,
    DeparturesResponse,
    LineInfo,
    StationInfo,
    TrainDeparture,
    TrainPosition,
)
from trackrat.models.database import (
    GTFSStopTime,
    GTFSTrip,
    JourneyStop,
    ServiceAlert,
    TrainJourney,
    load_journey_stops,
)
from trackrat.services.crowding import crowding_cue
from trackrat.services.gtfs import _subway_realtime_trip_id
from trackrat.settings import get_settings
from trackrat.utils.locks import acquire_njt_journey_lock
from trackrat.utils.sanitize import sanitize_track
from trackrat.utils.time import (
    DATETIME_MAX_ET,
    ET,
    normalize_to_et,
    now_et,
    parse_njt_time,
    safe_datetime_subtract,
)
from trackrat.utils.train import (
    NJT_LINECODE_ALIASES,
    effective_njt_updated_times,
    get_effective_observation_type,
    is_amtrak_train,
    is_njt_stop_cancelled,
    journey_terminates_at_station,
    njt_cancellation_reason,
    normalize_njt_destination,
    parse_njt_line_code,
    resolve_actual_departure,
    stop_sequence_sort_key,
    terminal_stop_index,
)

logger = get_logger(__name__)

_NJT_REFRESH_OTHER_LOAD_OPTIONS = (
    selectinload(TrainJourney.segment_times),
    selectinload(TrainJourney.dwell_times),
    selectinload(TrainJourney.progress),
    selectinload(TrainJourney.progress_snapshots),
)

_NJT_REFRESH_LOAD_OPTIONS = (
    selectinload(TrainJourney.stops),
    *_NJT_REFRESH_OTHER_LOAD_OPTIONS,
)


def _njt_refresh_load_options(
    start_date: date, end_date: date | None = None
) -> tuple[Any, ...]:
    """Eager-load options for NJT refresh queries with pruned journey_stops."""
    return (
        load_journey_stops(start_date, end_date),
        *_NJT_REFRESH_OTHER_LOAD_OPTIONS,
    )


def _stale_njt_station_conditions(
    station_code: str, target_date: date, cutoff_time: datetime
) -> list[Any]:
    """Filter for active stale NJT journeys stopping at ``station_code``.

    Includes ``target_date - 1`` alongside ``target_date`` because
    cross-midnight runs carry their origin's service date and are still in
    progress after midnight (issue #2066, docs/journey-lifecycle.md §3).
    Prior-day rows are bounded to stops scheduled at or after
    ``start_of_target_date - 3h`` (21:00 ET the previous evening) so
    yesterday's daytime uncompleted rows don't stay perpetually stale all day
    or starve today's runs in the per-train refresh pass. Repeating the date
    window on ``JourneyStop.journey_date`` keeps Postgres partition pruning
    active.
    """
    previous_date = target_date - timedelta(days=1)
    prior_day_stop_cutoff = ET.localize(
        datetime.combine(target_date, datetime.min.time())
    ) - timedelta(hours=3)
    return [
        JourneyStop.station_code.in_(expand_station_codes(station_code)),
        JourneyStop.journey_date >= previous_date,
        JourneyStop.journey_date <= target_date,
        JourneyStop.journey_date == TrainJourney.journey_date,
        TrainJourney.data_source == "NJT",
        TrainJourney.journey_date >= previous_date,
        TrainJourney.journey_date <= target_date,
        or_(
            TrainJourney.journey_date == target_date,
            and_(
                TrainJourney.journey_date == previous_date,
                func.coalesce(
                    JourneyStop.scheduled_departure, JourneyStop.scheduled_arrival
                )
                >= prior_day_stop_cutoff,
            ),
        ),
        TrainJourney.last_updated_at < cutoff_time,
        TrainJourney.is_expired.is_not(True),
        TrainJourney.is_completed.is_not(True),
        TrainJourney.is_cancelled.is_not(True),
    ]


# How far past the last real-time PATH departure GTFS rows stay suppressed.
# Absorbs the origin back-calculation jitter in PATH train IDs (the origin
# departure is derived from an integer-minute RidePATH arrival minus GTFS
# segment time), so a timetable row for a train real-time already covers is
# not double-listed alongside it.
PATH_OBSERVED_CUTOFF_BUFFER = timedelta(minutes=2)

# How stale the newest PATH collection at a station may be before its rows stop
# suppressing the timetable. The PATH collector runs every 4 minutes, so this
# allows roughly two and a half missed cycles before the feed is treated as
# stalled and the board degrades to schedule-only.
PATH_REALTIME_STALE_AFTER = timedelta(minutes=10)

# How stale a subway line's newest collection may be before the line stops
# counting as live for ``_drop_subway_phantoms``. Same 4-minute collector
# cadence, and so the same margin, as PATH_REALTIME_STALE_AFTER.
SUBWAY_REALTIME_STALE_AFTER = timedelta(minutes=10)

# How far past midnight today's board also reads the *next* GTFS service day
# (issue #1997). Some agencies file tonight's after-midnight trips under the
# next date as 00:xx rather than under today as 24:xx — LIRR's eastbound Penn
# trips do — so a query of today's services alone ends the board at the last
# pre-midnight train. Two hours matches the end of the default 26-hour window
# (02:00 tomorrow); stopping there keeps tomorrow's morning service off
# tonight's board.
NEXT_SERVICE_DAY_OVERLAP = timedelta(hours=2)

# Splits a planned-work headline into independent clauses so a trailing
# alternative ("...; free shuttle buses run between X and Y") does not taint
# an earlier whole-line suspension clause. Avoids splitting "St." / "Av.".
_SUBWAY_CLAUSE_SPLIT_RE = re.compile(
    r"[;\n]+|\s+[–—-]\s+|(?<!\bSt)(?<!\bAv)\.(?:\s+|$)"
)

# One or more bracketed subway route tokens forming a single subject, e.g.
# "[M]", "[A] or [C]", "[4][5][6]", "[4], [5], and [6]".
_SUBWAY_ROUTE_GROUP = r"(\[\w+\](?:(?:\s*[,/]\s*|\s+(?:and|or)\s+|\s*)\[\w+\])*)"
_SUBWAY_ROUTE_TOKEN_RE = re.compile(r"\[(\w+)\]")

# A planned-work clause taking a whole subway line out of service: "[M] is
# suspended", "[H] Rockaway Park Shuttle is replaced by free shuttle buses",
# or "No [C] trains" / "No [W] service".
_SUBWAY_LINE_OUT_OF_SERVICE_RE = re.compile(
    rf"{_SUBWAY_ROUTE_GROUP}[^\[]*?\b(?:is|are)\s+"
    r"(?:suspended|replaced by [^\[]*?shuttle buses)\b",
    re.IGNORECASE,
)
_SUBWAY_NO_SERVICE_RE = re.compile(
    rf"\bNo\s+{_SUBWAY_ROUTE_GROUP}\s+(?:trains?|service)\b",
    re.IGNORECASE,
)

# Segment / location qualifiers that narrow a suspension to part of a line.
_SUBWAY_PARTIAL_SCOPE_RE = re.compile(
    r"\b(?:between|north of|south of|east of|west of)\b",
    re.IGNORECASE,
)
_SUBWAY_NO_SERVICE_SCOPE_RE = re.compile(
    r"\b(?:between|at|in|to|from|north of|south of|east of|west of)\b",
    re.IGNORECASE,
)

# A direction qualifying a line ("Southbound [Q]", "Manhattan-bound [J]",
# "Downtown [1]"): the other direction still runs.
_SUBWAY_DIRECTION_RE = re.compile(r"bound\b|\b(?:up|down)town\b", re.IGNORECASE)

# An alternative-service prompt ("Take [A]...", "take the [J]...") that must
# not be misread as the disrupted line.
_SUBWAY_TAKE_PREFIX_RE = re.compile(r"\btake(?:\s+the)?\s*$", re.IGNORECASE)

# A planned-work clause that removes service from stops listed in
# ``ServiceAlert.affected_stop_ids``: closures, suspensions, skips, reroutes.
_SUBWAY_STOP_CLOSURE_RE = re.compile(
    rf"(?:\bNo\s+{_SUBWAY_ROUTE_GROUP}\s+(?:(?:trains?|service)\b|between\b|at\b)"
    rf"|{_SUBWAY_ROUTE_GROUP}[^\[]*?(?:\b(?:"
    r"(?:is|are)\s+(?:suspended|replaced by [^\[]*?shuttle buses|rerouted)"
    r"|skips?|bypass(?:es|ing)?|(?:does|do)\s+not\s+stop"
    r"|(?:runs?|running)\s+via"
    r")\b|\bvia\s+\[\w+\]))",
    re.IGNORECASE,
)


def _extract_tagged_subway_lines(route_group: str, tagged: set[str]) -> set[str]:
    """Return normalized TrackRat line codes from a matched route group that are tagged."""
    return {
        (get_subway_route_info(route) or (route,))[0]
        for route in _SUBWAY_ROUTE_TOKEN_RE.findall(route_group)
        if route in tagged
    }


def subway_trip_origin_time(train_id: str, journey_date: date) -> datetime | None:
    """Scheduled origin departure of a GTFS subway row, read from its train_id.

    NYCT trip ids lead with the origin time in hundredths of a minute past the
    service day's midnight (``..._077500_1..N03X053`` leaves at 12:55). In the
    supplemented bundle this matches each trip's first stop_time to the second,
    except the H, whose first stop is 90s later. GTFS rows carry the trip id
    behind an ``S{route}-`` prefix. None when the id has no such key.
    """
    key = _subway_realtime_trip_id(train_id.split("-", 1)[-1])
    if key is None:
        return None
    offset = timedelta(minutes=int(key.split("_")[0]) / 100)
    return ET.localize(datetime.combine(journey_date, datetime.min.time()) + offset)


# The path suffix after a NYCT trip key's direction ("..N35R" -> "..N"). The
# feed drops it on some lines and planned-work days while keeping the trip's
# origin time, route and direction (#2000).
_NYCT_PATH_SUFFIX_RE = re.compile(r"^(-?\d+_\w+?\.\.[NS])\w+$")

# A live journey and a GTFS row with the same trip key are the same trip only
# if their origin times are this close; the same key recurs every service day.
SUBWAY_SAME_TRIP_MAX_DRIFT = timedelta(hours=12)


def subway_feed_train_ids(
    train_id: str, line_code: str
) -> tuple[str | None, str | None]:
    """Collector train_ids the feed may list a GTFS subway row's trip under.

    The first is for the full NYCT key, the second for the key without its
    path suffix (None when it has none). Only the full key names one trip: two
    of a day's trips can share an origin time, route and direction from
    different terminals, so a short-key match also needs the origin to agree.
    """
    key = _subway_realtime_trip_id(train_id.split("-", 1)[-1])
    if key is None:
        return None, None
    short = _NYCT_PATH_SUFFIX_RE.match(key)
    return (
        _generate_train_id(key, line_code),
        _generate_train_id(short.group(1), line_code) if short else None,
    )


def subway_lines_out_of_service(alert: Any) -> set[str]:
    """Line codes a planned-work headline takes wholly out of service.

    Accepts either a ``ServiceAlert`` ORM instance or a projected row carrying
    ``header_text`` and ``affected_route_ids``. A line counts only if the alert
    also tags it. Checks are scoped to each independent clause so a trailing
    shuttle/alternative clause mentioning "between X and Y" does not mask a
    whole-line suspension (#2096). A clause naming a segment ("... between X
    and Y") or a direction ("Southbound [Q] is suspended") never counts as
    whole-line.
    """
    header = alert.header_text or ""
    tagged = set(alert.affected_route_ids or [])
    if not header or not tagged:
        return set()

    lines: set[str] = set()
    for clause in _SUBWAY_CLAUSE_SPLIT_RE.split(header):
        if not _SUBWAY_PARTIAL_SCOPE_RE.search(clause):
            for match in _SUBWAY_LINE_OUT_OF_SERVICE_RE.finditer(clause):
                if not _SUBWAY_DIRECTION_RE.search(clause[: match.start()]):
                    lines.update(_extract_tagged_subway_lines(match.group(1), tagged))
        if not _SUBWAY_NO_SERVICE_SCOPE_RE.search(clause):
            for match in _SUBWAY_NO_SERVICE_RE.finditer(clause):
                if not _SUBWAY_DIRECTION_RE.search(clause[: match.start()]):
                    lines.update(_extract_tagged_subway_lines(match.group(1), tagged))
    return lines


def subway_lines_closing_stops(alert: Any) -> tuple[set[str], set[str]]:
    """Line codes and TrackRat station codes closed/skipped/rerouted by an alert.

    Accepts either a ``ServiceAlert`` ORM instance or a projected row carrying
    ``header_text``, ``affected_route_ids``, and ``affected_stop_ids``. Uses
    ``ServiceAlert.affected_stop_ids`` paired with a closure, suspension,
    skip-stop, or reroute headline for tagged routes (#2096). Callers must
    still verify against the live feed that no live train on the line is
    calling at the board's stops, because ``affected_stop_ids`` are undirected
    parent stop IDs and can include turnaround boundary stations.
    """
    header = alert.header_text or ""
    tagged = set(alert.affected_route_ids or [])
    if not header or not tagged or not alert.affected_stop_ids:
        return set(), set()

    stops = {
        code
        for stop_id in alert.affected_stop_ids
        if (code := map_subway_gtfs_stop(stop_id)) is not None
    }
    if not stops:
        return set(), set()

    lines: set[str] = set()
    for clause in _SUBWAY_CLAUSE_SPLIT_RE.split(header):
        for match in _SUBWAY_STOP_CLOSURE_RE.finditer(clause):
            if _SUBWAY_TAKE_PREFIX_RE.search(clause[: match.start()]):
                continue
            route_group = match.group(1) or match.group(2)
            lines.update(_extract_tagged_subway_lines(route_group, tagged))
    return (lines, stops) if lines else (set(), set())


def _destination_prefix(destination: str | None) -> str:
    """Normalize a destination string for similarity comparison.

    NJT's schedule API and real-time API sometimes return the same terminus
    with different suffixes ("Suffern" vs "Suffern via Hoboken", "Trenton"
    vs "TRENTON TRANSIT CENTER"). Lowercase the string, trim whitespace,
    strip any " via ..." suffix, and strip the generic NJT schedule-API
    " TRANSIT CENTER" suffix (see ``normalize_njt_destination``) so the two
    forms compare equal — but preserve the rest of the destination so that
    distinct termini sharing a leading word ("Long Branch" vs "Long Island",
    "Atlantic City" vs "Atlantic Highlands") still compare unequal. Empty
    string for missing destinations so they never accidentally match.
    """
    if not destination:
        return ""
    normalized = destination.strip().lower()
    via_idx = normalized.find(" via ")
    if via_idx > 0:
        normalized = normalized[:via_idx].rstrip()
    return normalize_njt_destination(normalized)


# Tracks station codes currently being refreshed in background tasks.
# Prevents duplicate concurrent JIT refreshes for the same station. Keyed on
# the NJT board code (``njt_board_station_code``), so PHO and HB share a slot.
_refreshing_stations: set[str] = set()

# Minimum seconds between two getTrainSchedule calls for one NJT board in this
# process (issue #2197). The DB staleness check that gates the refresh cannot
# provide this: the bulk pass stamps only the trains on NJT's board, and rows it
# never stamps (later in the day, empty STOPS, trains no longer listed) keep
# that check true all day, so every board view and precompute route re-called
# getTrainSchedule for the same station.
NJT_BOARD_REFRESH_COOLDOWN_SECONDS = 60.0

# time.monotonic() of each NJT board's last successful getTrainSchedule call.
_njt_board_refreshed_at: dict[str, float] = {}


def njt_board_station_code(station_code: str) -> str | None:
    """The NJT code whose getTrainSchedule board serves ``station_code``.

    PATH's Hoboken (PHO) and Newark (PNK) share an equivalence group with one
    NJT station, whose board they read; asking NJT for "PHO" spends a call on a
    code NJT does not know. Returns None when no equivalent code is an NJT
    station, so callers skip the NJT refresh. An NJT code maps to itself:
    Secaucus's SE, TS and SC are separate NJT boards and stay distinct.
    """
    for code in expand_station_codes(station_code):
        if code in NJT_STATION_NAMES:
            return code
    return None


# Strong references to background tasks to prevent GC before completion.
# asyncio.create_task only holds a weak reference; without this set, tasks
# can be silently garbage collected. See: https://docs.python.org/3/library/asyncio-task.html#creating-tasks
_background_tasks: set[asyncio.Task[None]] = set()

# Cap concurrent JIT refresh tasks. Each refresh holds a DB session for the
# duration of an upstream HTTP call; without a ceiling, an NJT slowdown can
# spawn one task per discoverable station (~21) and exhaust the connection
# pool, cascading into 503s on unrelated endpoints. Sized to leave headroom
# for collectors and API handlers in the 30-connection pool.
_BACKGROUND_REFRESH_CONCURRENCY = 4
_background_refresh_semaphore = asyncio.Semaphore(_BACKGROUND_REFRESH_CONCURRENCY)

# NJT line code normalization for deduplication.
# Canonical codes are uppercase (NE, NC, GL, MO, MA, etc.) matching route_topology.py.
# This map handles old mixed-case codes from pre-2026-03 collectors and DB records.
NJT_LINE_CANONICALIZATION: dict[str, str] = {
    "Ra": "RV",
    "Gl": "GL",
    "Mo": "MO",
    "Ma": "MA",
    "Be": "BE",
    "Pa": "PV",
    "At": "AC",
    "Pr": "PR",
    # Truncated real-time "No Jersey Coast" — NJCL, not NEC (issue #1839)
    "No": "NC",
    # NJT's own codes written raw by journey collection before #1839
    **NJT_LINECODE_ALIASES,
}

# Other real-time lines an NJT GTFS line code can stand for. NJT's GTFS
# publishes Main and Bergen County as a single route (MNBN -> "MA"; see
# NJT_LINE_CODE_MAPPING in services/gtfs.py), so a GTFS "MA" departure may be
# either line's real-time train. NJT GTFS also uses different train numbers
# from the real-time API, so the line + time fallback key is the only way to
# pair them; without the alternates every Bergen train showed twice, once as a
# "Train TBD" GTFS row (issue #1839).
NJT_GTFS_ALTERNATE_LINE_CODES: dict[str, tuple[str, ...]] = {"MA": ("BE",)}

# Data sources that have real-time discovery systems.
# SCHEDULED trains from these sources should be hidden when close to departure
# if they haven't been upgraded to OBSERVED by discovery.
# SEPTA_METRO is intentionally absent: it is served schedule-first (like PATCO),
# with a collector that upgrades to OBSERVED only the lines SEPTA feeds in real
# time. Listing it here would hide the schedule-only lines (Broad St / MFL) near
# departure. SEPTA_RR is a normal real-time commuter source.
REAL_TIME_DATA_SOURCES: frozenset[str] = frozenset(
    {
        "NJT",
        "AMTRAK",
        "PATH",
        "LIRR",
        "MNR",
        "SUBWAY",
        "METRA",
        "WMATA",
        "BART",
        "MBTA",
        "SEPTA_RR",
    }
)


def expects_real_time_departures(
    data_source: str, line_codes: Collection[str] = ()
) -> bool:
    """Whether departures on this line should reach OBSERVED, not stay SCHEDULED.

    ``REAL_TIME_DATA_SOURCES`` answers this for every source whose lines are
    uniform, but it cannot answer it for SEPTA Metro, which is deliberately
    absent from that set while still being fed in real time on *some* of its
    lines. Reading source membership alone therefore gets Metro exactly
    backwards: it concludes nothing on the system is expected to be live, when
    in fact NHSL and the trolleys are, and only Broad St / Market-Frankford are
    not (``SEPTA_METRO_SCHEDULE_ONLY_ROUTES``).

    That distinction is the one thing that tells "Metro's real-time ingest
    works" apart from "Metro is serving its timetable and the collector is
    upgrading nothing" — the two look identical from a departure board, since
    both produce a full set of plausible times (issue #1634).

    An empty ``line_codes`` returns False rather than guessing: a route with no
    line tags (LIRR terminal variants are resolved geometrically) carries no
    evidence either way, and a false expectation is worse than none.
    """
    if data_source == "SEPTA_METRO":
        return any(
            code not in SEPTA_METRO_SCHEDULE_ONLY_LINE_CODES for code in line_codes
        )
    return data_source in REAL_TIME_DATA_SOURCES


# Per-source minutes before departure to hide SCHEDULED trains that weren't discovered.
# Sized to each provider's discovery cadence with a small buffer, so SCHEDULED trains
# remain visible through at least one missed discovery cycle before being filtered out.
SCHEDULED_VISIBILITY_THRESHOLDS: dict[str, int] = {
    "NJT": 15,  # 30-min discovery
    "AMTRAK": 15,  # 30-min discovery
    "PATH": 5,  # 4-min discovery
    "LIRR": 5,  # 4-min discovery
    "MNR": 5,  # 4-min discovery
    "SUBWAY": 5,  # 4-min discovery
    "BART": 5,  # 4-min discovery
    "MBTA": 5,  # 4-min discovery
    "METRA": 5,  # 4-min discovery
    "WMATA": 4,  # 3-min discovery
    "SEPTA_RR": 5,  # 4-min collection
}
DEFAULT_SCHEDULED_VISIBILITY_THRESHOLD_MINUTES: int = 15

# All supported data sources for departure queries.
ALL_DATA_SOURCES: list[str] = [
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
]


def active_data_sources(requested: list[str] | None) -> list[str]:
    """Resolve the effective data_source list, dropping any globally disabled sources.

    Applies to both an explicit ``requested`` list and the ``ALL_DATA_SOURCES``
    default, so disabled systems are never queried or served to any client.
    """
    settings = get_settings()
    sources = requested if requested else ALL_DATA_SOURCES
    return [s for s in sources if not settings.is_data_source_disabled(s)]


def _has_direct_route(
    from_station: str,
    to_station: str,
    data_sources: list[str],
) -> bool:
    """Check if any data source has a direct route between two stations.

    Also checks expanded station codes (equivalences) so that e.g. Amtrak's NRO
    and Metro-North's MNRC for New Rochelle are both considered.
    """
    from_codes = expand_station_codes(from_station)
    to_codes = expand_station_codes(to_station)
    for source in data_sources:
        for fc in from_codes:
            for tc in to_codes:
                if find_route_for_segment(source, fc, tc) is not None:
                    return True
    return False


def _detect_at_station(journey: TrainJourney) -> str | None:
    """
    Detect if a train is currently at a station based on provider-specific signals.

    For NJT: a track assignment on an undeparted stop means the train is at that station.
    For Amtrak: raw_amtrak_status == "Station" means the train is at that station.
    For completed journeys: the train is at its final stop.

    Returns the station code if the train is at a station, else None.
    """
    if not journey.stops:
        return None

    # Deliberately NOT stop_sequence_sort_key (nulls-last) here. This detection
    # keys off the FIRST undeparted stop and breaks immediately. A discovery-
    # created stop with a track but no assigned stop_sequence yet (NULL) is the
    # strongest "train is at this station right now" signal; nulls-last would
    # sort it behind the sequenced stops, so the break would return before ever
    # reaching it and at_station_code would be lost until the next collection
    # resequences. The `or 0` front-floating is correct for this one function.
    sorted_stops = sorted(journey.stops, key=lambda s: s.stop_sequence or 0)

    next_station_found = False
    for stop in sorted_stops:
        if stop.has_departed_station:
            continue

        # This is the first undeparted stop (next station)
        next_station_found = True

        if journey.data_source == "AMTRAK":
            if stop.raw_amtrak_status == "Station":
                return stop.station_code
        elif journey.data_source == "NJT":
            if stop.track and not stop.has_departed_station:
                return stop.station_code
        # PATH/LIRR/MNR/Subway/BART/MBTA/Metra/WMATA: no at-station signal
        break

    # If no undeparted stops, train may have completed its journey
    if not next_station_found and sorted_stops:
        last_stop = sorted_stops[-1]
        if last_stop.has_departed_station:
            return last_stop.station_code

    return None


async def _stamp_refresh_after_rollback(
    db: AsyncSession, journey_id: int, train_id: str | None
) -> None:
    """Advance a journey's freshness clock in a fresh transaction after a rollback.

    The JIT second pass selects on ``last_updated_at < now - 60s``, and
    ``collect_journey_details`` stamps the journey for every outcome it handles
    — including the ones where NJT gave it nothing. Rolling back on a failure
    therefore *undoes* the record that we asked, so the same journey is
    re-selected by the next station-board view and asked again, driven by user
    traffic with no ceiling: every page load and every 30-second web poll
    re-attempts the same doomed refresh against NJT's 40,000/day quota
    (issue #1827).

    Stamping here records only "we asked", never a strike — an exception
    reaching this point may be a local fault (deadlock, bad row) rather than
    anything NJT said, and the NJT-attributable strikes have already been
    applied inside ``collect_journey_details`` before it raised. Failures are
    swallowed: one journey we could not stamp must not abort the refresh of the
    rest of the board.
    """
    try:
        journey = await db.get(TrainJourney, journey_id)
        if journey is not None:
            mark_refresh_attempted(journey)
            await db.commit()
    except Exception as e:  # pragma: no cover - defensive
        await db.rollback()
        logger.warning(
            "stale_train_stamp_failed",
            train_id=train_id,
            journey_id=journey_id,
            error=str(e) or repr(e),
            error_type=type(e).__name__,
        )


def apply_njt_board_endpoints(
    journey: TrainJourney, stops_data: list[dict[str, Any]]
) -> None:
    """Set origin, terminal and their scheduled times from a board's STOPS.

    Uses the immutable SCHED_*_DATE fields over TIME/DEP_TIME, which have
    inverted semantics and live-updating behavior at intermediate stops.

    The origin's TIME is not its schedule either (issue #2041): for some trains
    it runs a fixed 11-26 minutes early. The collector resolves the origin from
    GTFS, so writing TIME here on every refresh would fight it — each reversal
    resets has_complete_journey. TIME is used only when the board moves the
    origin, i.e. when the stored departure belongs to a placeholder station
    (discovery's), so it is no worse than what it replaces.
    """
    first_stop = stops_data[0]
    last_stop = stops_data[-1]

    first_station = first_stop.get("STATION_2CHAR")
    origin_moved = bool(first_station) and first_station != journey.origin_station_code
    if first_station:
        journey.origin_station_code = first_station
    if last_station := last_stop.get("STATION_2CHAR"):
        journey.terminal_station_code = last_station

    sched_dep = first_stop.get("SCHED_DEP_DATE") or (
        first_stop.get("TIME") if origin_moved else None
    )
    if sched_dep:
        journey.scheduled_departure = parse_njt_time(sched_dep)

    # At terminal: SCHED_DEP_DATE (immutable), only if not already set
    if journey.scheduled_arrival is None:
        sched_arr = last_stop.get("SCHED_DEP_DATE") or last_stop.get("SCHED_ARR_DATE")
        if sched_arr:
            journey.scheduled_arrival = parse_njt_time(sched_arr)


class DepartureService:
    """Service for handling departure queries and processing."""

    @staticmethod
    def _effective_updated_time(
        journey: TrainJourney, from_stop: JourneyStop
    ) -> datetime | None:
        """Live time to display for a from-stop on a departure board.

        Routes through the canonical effective_njt_updated_times helper
        (issue #1505) so the NJT TIME/DEP_TIME inversion correction lives in
        exactly one place: at intermediate stops the max() surfaces the live
        delayed estimate. A from-stop is never a proven terminal — the boards
        skip journeys that terminate at the board station (issue #1882) — so
        the #1492 terminal exemption never applies here; a partially collected
        journey's last-sorted stop conservatively keeps the max().
        """
        eff_arrival, eff_departure = effective_njt_updated_times(
            from_stop, journey.data_source
        )
        return eff_departure or eff_arrival

    @staticmethod
    def _effective_updated_arrival(
        journey: TrainJourney,
        to_stop: JourneyStop,
        sorted_stops: list[JourneyStop],
    ) -> datetime | None:
        """Live time to display for a to-stop's arrival on a departure board.

        Arrival twin of _effective_updated_time: the departure boards built
        the arrival block from the raw updated_arrival/updated_departure pair
        (the last raw NJT read on this path, issue #1527), so an NJT
        intermediate destination bypassed the canonical inversion correction.
        Routing through effective_njt_updated_times keeps the semantics
        single-sourced: at intermediate stops the max() surfaces the live
        estimate (clamping a nominally-early TIME to the schedule, matching
        the SQL twin); at a genuine terminal the raw fields pass through so
        the turnaround DEP_TIME can never be shown as the arrival (#1492).
        """
        terminal_idx = terminal_stop_index(sorted_stops, journey.terminal_station_code)
        is_terminal = terminal_idx is not None and sorted_stops[terminal_idx] is to_stop
        eff_arrival, eff_departure = effective_njt_updated_times(
            to_stop, journey.data_source, is_terminal=is_terminal
        )
        return eff_arrival or eff_departure

    async def get_departures(
        self,
        db: AsyncSession,
        from_station: str,
        to_station: str | None = None,
        date: date | None = None,
        time_from: datetime | None = None,
        time_to: datetime | None = None,
        limit: int = 50,
        hide_departed: bool = False,
        data_sources: list[str] | None = None,
        skip_individual_refresh: bool = False,
        skip_gtfs_merge: bool = False,
        line_codes: list[str] | None = None,
        label_matched_stop: bool = False,
        skip_inline_refresh: bool = False,
        schedule_only: bool = False,
    ) -> DeparturesResponse:
        """Get train departures between stations.

        For future dates (> today), queries GTFS static schedule data.
        For today or past dates, uses real-time TrainJourney data.
        ``schedule_only`` forces the GTFS path for any date, so callers can ask
        what the timetable runs today, departed trains included (issue #2017).

        ``line_codes`` optionally scopes results to specific lines (raw match
        against ``TrainDeparture.line.code``, same semantics as the
        /routes/history ``lines`` filter) so lines sharing terminal stations
        (e.g. NJT Main/Bergen HB-SF) get distinct boards. On the today/past
        path it is applied to the merged real-time + GTFS list *before* the
        limit, so a shared-terminal sibling can't consume the limit and hide
        this line's next train (issue #1567 / PR #1585 review). The
        future-date path does **not** carry this guarantee:
        ``GTFSService.get_scheduled_departures`` takes no line filter, so it
        truncates to ``limit`` across all lines and the filter below only
        narrows what survives.

        ``label_matched_stop`` labels each departure's boarding/alighting
        ``StationInfo.code`` with the *actual* stop the journey was matched on
        (``from_stop``/``to_stop``) instead of echoing the requested
        ``from_station``/``to_station``. Because ``from_station`` is expanded to
        its whole equivalence group before matching, the requested code and the
        matched platform can differ (e.g. querying WTC code ``S138`` matches an
        R/W train that actually boards at the equivalent ``SR25``). The default
        echoes the requested code so the board reflects what the caller asked
        for; cross-modal-hub trip search (#1587 / PR #1593 review) opts in so a
        substituted hub code can't surface the wrong physical platform.

        ``skip_inline_refresh`` gives up the blocking NJT refresh below — up to
        10 seconds per call — keeping only the non-blocking background trigger.
        It exists for callers that issue *many* boards to answer one request:
        trip search fires one query for the direct leg plus up to two per
        transfer point, so the same 10s wait stacks (issue #1793). This is
        distinct from ``skip_individual_refresh``, which only drops the second
        (per-train) pass and never affected the inline wait — the inline path
        hardcodes that skip internally.

        The cost is real and worth stating: the inline refresh exists so a
        SCHEDULED NJT train departing within
        ``SCHEDULED_VISIBILITY_THRESHOLDS["NJT"]`` minutes is promoted to
        OBSERVED before ``_filter_stale_scheduled_trains`` hides it. Opting out
        can therefore omit an imminent, not-yet-discovered NJT train from that
        board. For a single station board that would be the wrong trade; for
        trip search it is the right one, because the background refresh still
        fires on the same request (so the next poll sees the train) and a
        20-30s response is a worse failure than a missing near-term option.
        """
        today = now_et().date()
        target_date = date or today

        # For future dates (or on request), use GTFS static schedule data
        if target_date > today or schedule_only:
            from trackrat.services.gtfs import GTFSService
            from trackrat.utils.time import ensure_timezone_aware

            gtfs_service = GTFSService()
            logger.info(
                "Using GTFS for future date",
                target_date=str(target_date),
                from_station=from_station,
                to_station=to_station,
            )
            # Normalize time_from/time_to to ET-aware so comparisons with parsed
            # GTFS times (always ET-aware) don't raise TypeError.
            aware_time_from = (
                ensure_timezone_aware(time_from) if time_from is not None else None
            )
            aware_time_to = (
                ensure_timezone_aware(time_to) if time_to is not None else None
            )
            # Resolve globally-disabled sources out once, then use the same list
            # for the GTFS query, the response filter, and the direct-route check
            # so a disabled feed's static schedule can't leak on future-date
            # requests (whether via the ALL_DATA_SOURCES default or an explicit
            # &data_sources=<disabled>).
            allowed_sources = active_data_sources(data_sources)
            response = await gtfs_service.get_scheduled_departures(
                db=db,
                from_station=from_station,
                to_station=to_station,
                target_date=target_date,
                limit=limit,
                data_sources=allowed_sources,
                time_from=aware_time_from,
                time_to=aware_time_to,
                line_codes=line_codes,
                label_matched_stop=label_matched_stop,
            )
            response.departures = [
                d
                for d in response.departures
                if d.data_source in allowed_sources
                and (not line_codes or d.line.code in line_codes)
            ]
            response.metadata["count"] = len(response.departures)
            if to_station:
                response.has_direct_route = _has_direct_route(
                    from_station, to_station, allowed_sources
                )
            return response

        # For today or past dates, use real-time data
        # Set default time range
        if time_from is None:
            query_date = date or now_et().date()
            # Fix timezone bug: ensure time_from is timezone-aware in ET
            time_from = ET.localize(datetime.combine(query_date, datetime.min.time()))
        else:
            # Ensure provided time_from is timezone-aware
            from trackrat.utils.time import ensure_timezone_aware

            time_from = ensure_timezone_aware(time_from)

        if time_to is None:
            # Extend window to 26 hours to handle edge cases:
            # - Tests that create data up to 2 hours in the future
            # - Overnight journeys that cross date boundaries
            time_to = time_from + timedelta(hours=26)
        else:
            # Ensure provided time_to is timezone-aware
            from trackrat.utils.time import ensure_timezone_aware

            time_to = ensure_timezone_aware(time_to)

        # Default to all data sources if not specified
        allowed_sources = active_data_sources(data_sources)

        # Query journeys from both NJT and Amtrak data sources
        # Determine journey_date filter based on whether a specific date was provided
        if date:
            # Yesterday is included because journey_date is the trip's service
            # date, not the date its stops fall on: a PATH trip that departs
            # before midnight keeps yesterday's date for its whole life
            # (issue #1752), and clients ask for the calendar day they are
            # looking at — iOS always sends its selected Date, defaulting to
            # today. Matching the date exactly dropped exactly those trains
            # just after the rollover, while _get_path_cutoff_time (which does
            # see them) suppressed their timetable rows, leaving neither on the
            # board.
            #
            # This only widens a partition-pruning filter. The real constraint
            # is the JourneyStop.scheduled_departure window below, so the extra
            # day can only admit journeys whose stops already fall inside the
            # requested range — which is the same reasoning the no-explicit-date
            # branch has always relied on, with a wider window still.
            #
            # PATH also admits tomorrow: its journey_date is the origin
            # departure's, and RidePATH lists trains ~40 minutes ahead, so a
            # train departing just after midnight is stored under tomorrow
            # while it is still on tonight's board (issue #1918). PATH ids
            # embed the origin epoch, so this cannot surface a different trip.
            min_journey_date = date - timedelta(days=1)
            max_journey_date = (
                date + timedelta(days=1) if "PATH" in allowed_sources else date
            )
            journey_date_filter = or_(
                and_(
                    TrainJourney.journey_date >= min_journey_date,
                    TrainJourney.journey_date <= date,
                ),
                and_(
                    TrainJourney.data_source == "PATH",
                    TrainJourney.journey_date == date + timedelta(days=1),
                ),
            )
        else:
            # For time-based queries, include a range to handle:
            # - Overnight journeys that cross date boundaries
            # - Multi-day Amtrak journeys
            # - Tests that create data slightly in the future
            min_journey_date = time_from.date() - timedelta(days=2)
            max_journey_date = time_to.date() + timedelta(days=1)
            journey_date_filter = and_(
                TrainJourney.journey_date >= min_journey_date,
                TrainJourney.journey_date <= max_journey_date,
            )

        # Determine the target date for prioritization
        target_date = date if date else now_et().date()

        # Build additional filters for hide_departed and data_sources
        departure_filters = [
            JourneyStop.scheduled_departure >= time_from,
            JourneyStop.scheduled_departure <= time_to,
            JourneyStop.journey_date >= min_journey_date,
            JourneyStop.journey_date <= max_journey_date,
            journey_date_filter,
            # Filter by selected data sources
            TrainJourney.data_source.in_(allowed_sources),
            # Filter out expired trains (no longer in real-time feed),
            # but keep cancelled trains even if expired — they must remain
            # visible to match what the congestion endpoint counts.
            or_(
                TrainJourney.is_expired.is_not(True),
                TrainJourney.is_cancelled.is_(True),
            ),
            # Filter out completed trains (journey finished)
            TrainJourney.is_completed.is_not(True),
            # Filter out stale cancelled trains regardless of hide_departed.
            # Users need to see recent cancellations but not ones from hours ago.
            or_(
                TrainJourney.is_cancelled.is_not(True),
                JourneyStop.scheduled_departure >= now_et() - timedelta(hours=2),
            ),
        ]

        # PERFORMANCE: Filter out trains that have already departed from origin station
        # This reduces payload size significantly when using hide_departed=true.
        # Uses two strategies:
        # 1. has_departed_station flag (set by collectors via API/sequential/time inference)
        # 2. Time-based fallback: scheduled departure > 5 minutes ago
        #    This catches trains where has_departed_station wasn't updated (e.g.,
        #    JIT refresh skips the second pass, or collector hasn't run yet).
        # Cancelled trains are shown only if their scheduled time is still upcoming,
        # to avoid duplication with the recent-departures endpoint.
        if hide_departed:
            now = now_et()
            past_cutoff = now - timedelta(minutes=5)
            departure_filters.append(
                or_(
                    # Train hasn't departed (normal case)
                    and_(
                        JourneyStop.has_departed_station.is_(False),
                        # Time-based fallback: even if flag isn't set, exclude
                        # trains whose scheduled departure is well past
                        or_(
                            JourneyStop.scheduled_departure.is_(None),
                            JourneyStop.scheduled_departure > past_cutoff,
                        ),
                    ),
                    # Departure still upcoming: keep even if has_departed_station
                    # was latched True. The flag is set monotonically (never reset),
                    # so a train dwelling at its origin terminal can carry it while
                    # its real departure is still in the future; without this branch
                    # hide_departed would wrongly hide it (issue #1422). actual_departure
                    # takes precedence so a train that left early stays hidden.
                    func.coalesce(
                        JourneyStop.actual_departure,
                        JourneyStop.scheduled_departure,
                    )
                    > now,
                    # Cancelled trains only if scheduled departure is still upcoming
                    and_(
                        TrainJourney.is_cancelled.is_(True),
                        or_(
                            JourneyStop.scheduled_departure.is_(None),
                            JourneyStop.scheduled_departure > past_cutoff,
                        ),
                    ),
                )
            )

        # PERFORMANCE: Track timing for observability
        perf_start = time.perf_counter()

        # JIT refresh for NJT trains.  Normally non-blocking (background task),
        # but when SCHEDULED NJT trains are about to be hidden by the stale
        # filter, we run the refresh inline so the user sees them immediately.
        jit_start = time.perf_counter()
        jit_ran_inline = False
        njt_board_code = (
            njt_board_station_code(from_station) if "NJT" in allowed_sources else None
        )
        if njt_board_code is not None:
            # skip_inline_refresh is tested first so an opting-out caller also
            # avoids the _has_imminent_scheduled_njt probe — one query per board,
            # and trip search issues up to 13 of them (issue #1793).
            if (
                not skip_inline_refresh
                and target_date == today
                and njt_board_code not in _refreshing_stations
                and await self._has_imminent_scheduled_njt(
                    db, from_station, target_date
                )
            ):
                jit_ran_inline = await self._run_inline_jit_refresh(
                    njt_board_code,
                    target_date,
                    hide_departed,
                )
            if not jit_ran_inline:
                await self._maybe_trigger_background_refresh(
                    db,
                    njt_board_code,
                    target_date,
                    skip_individual_refresh,
                    hide_departed,
                )
        jit_duration_ms = (time.perf_counter() - jit_start) * 1000

        query_start = time.perf_counter()
        from_codes = expand_station_codes(from_station)
        to_codes = expand_station_codes(to_station) if to_station else []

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
            .where(and_(*departure_filters))
            .options(load_journey_stops(min_journey_date, max_journey_date))
            .order_by(
                # Prioritize trains with the target journey_date
                case((TrainJourney.journey_date == target_date, 0), else_=1),
                # Then order by scheduled departure time
                JourneyStop.scheduled_departure,
            )
            # Don't limit the SQL query - we need all trains to filter properly
            # We'll apply the limit after filtering for valid routes
        )

        result = await db.execute(stmt)
        journeys = list(result.scalars().unique().all())
        query_duration_ms = (time.perf_counter() - query_start) * 1000
        journeys_loaded = len(journeys)

        # Deduplicate by (data_source, train_id) to handle cases where the same
        # train appears with different journey_dates (e.g., stale records from
        # previous days) without dropping another system's train that shares
        # the same numeric ID on a multi-agency hub board (e.g. TR, BOS).
        # The SQL query already orders by target_date priority, so keeping the
        # first occurrence of each key gives us the most relevant record.
        seen_train_ids: set[tuple[str | None, str]] = set()
        unique_journeys = []
        for journey in journeys:
            train_id = journey.train_id
            if not train_id:
                continue
            key = (journey.data_source, train_id)
            if key not in seen_train_ids:
                seen_train_ids.add(key)
                unique_journeys.append(journey)
        journeys = unique_journeys

        # Build departures list
        departures = []
        # Primary dedup keys of journeys skipped as ending at this station.
        # Their GTFS twin can still list onward stops (a short-turned run, or
        # trailing stops GTFS maps that real time doesn't), and without its
        # real-time row the merge would add it as a SCHEDULED departure.
        terminating_here: set[str] = set()
        for journey in journeys:
            # Find from and to stops
            from_stop = None
            to_stop = None
            sorted_stops = sorted(journey.stops, key=stop_sequence_sort_key)
            for stop in sorted_stops:
                if stop.station_code in from_codes and not from_stop:
                    from_stop = stop
                elif to_station and stop.station_code in to_codes and from_stop:
                    # Ensure to_stop comes AFTER from_stop in the journey sequence
                    if stop_sequence_sort_key(stop) > stop_sequence_sort_key(from_stop):
                        to_stop = stop
                        break

            # Skip if stops not found
            if not from_stop or (to_station and not to_stop):
                continue

            # A journey that ends here arrives rather than departs: a from-only
            # board listed it with the board station as its destination, and a
            # SEPTA through-train twice at its handover station (issue #1882).
            # A to-stop already implies a later stop, so this only changes
            # from-only boards. Unsequenced (partially collected) journeys
            # can't prove their terminal and are kept.
            if journey_terminates_at_station(
                sorted_stops, journey.terminal_station_code, from_codes
            ):
                if journey.journey_date and journey.data_source:
                    terminating_key = self._primary_dedup_key(
                        journey.train_id, journey.journey_date, journey.data_source
                    )
                    if terminating_key:
                        terminating_here.add(terminating_key)
                continue

            # Calculate train position
            train_position = self._calculate_train_position(journey)

            # Label the board with the requested code by default; when
            # label_matched_stop is set, use the actual matched stop code so an
            # expanded/substituted equivalent can't mislabel the platform. The
            # alighting substitution is inlined below to keep mypy's
            # to_stop/to_station narrowing on the arrival branch.
            board_code = (
                from_stop.station_code if label_matched_stop else from_station
            ) or from_station

            # Build departure
            departure = TrainDeparture(
                train_id=journey.train_id,
                journey_date=journey.journey_date,
                line=LineInfo(
                    code=journey.line_code or "UNK",
                    name=journey.line_name or journey.line_code or "Unknown",
                    color=(journey.line_color or "#000000").strip(),
                ),
                destination=journey.destination,
                departure=StationInfo(
                    code=board_code,
                    name=get_station_name(board_code),
                    scheduled_time=from_stop.scheduled_departure
                    or from_stop.scheduled_arrival,
                    # NJT inversion correction — see _effective_updated_time.
                    updated_time=self._effective_updated_time(journey, from_stop),
                    actual_time=from_stop.actual_departure or from_stop.actual_arrival,
                    track=from_stop.track,
                ),
                arrival=(
                    StationInfo(
                        code=(
                            (to_stop.station_code if label_matched_stop else to_station)
                            or to_station
                        ),
                        name=get_station_name(
                            (to_stop.station_code if label_matched_stop else to_station)
                            or to_station
                        ),
                        scheduled_time=to_stop.scheduled_arrival
                        or to_stop.scheduled_departure,
                        # NJT inversion correction for the destination stop —
                        # see _effective_updated_arrival (issue #1527).
                        updated_time=self._effective_updated_arrival(
                            journey, to_stop, sorted_stops
                        ),
                        actual_time=to_stop.actual_arrival or to_stop.actual_departure,
                        track=to_stop.track,
                    )
                    if to_stop and to_station
                    else None
                ),
                train_position=train_position,
                data_freshness=DataFreshness(
                    last_updated=journey.last_updated_at or journey.first_seen_at,
                    age_seconds=int(
                        safe_datetime_subtract(
                            now_et(),
                            journey.last_updated_at
                            or journey.first_seen_at
                            or now_et(),
                        ).total_seconds()
                    ),
                    update_count=journey.update_count,
                ),
                data_source=journey.data_source,
                observation_type=get_effective_observation_type(journey),
                is_cancelled=journey.is_cancelled,
                cancellation_reason=journey.cancellation_reason,
                is_expired=journey.is_expired or False,
                car_count=journey.car_count,
                crowding=crowding_cue(journey, from_stop, now_et()),
            )
            departures.append(departure)

        # Collapse SCHEDULED/OBSERVED pairs for the same physical train that
        # the upstream collectors failed to merge (most common with NJT —
        # see _dedupe_scheduled_observed_collisions for details). Runs on
        # the realtime list only; GTFS-sourced rows below have their own
        # merge logic.
        departures = self._dedupe_scheduled_observed_collisions(departures)

        # For TODAY: merge real-time departures with GTFS schedule for rest of day
        # This shows trains that haven't entered the real-time feed yet.
        # Trip-search transfer legs rely on this merge too — a leg-2 window
        # beyond the short real-time horizon (e.g. subway's ~30 min) is served
        # entirely by GTFS (issue #1588). Only hermetic tests pass
        # skip_gtfs_merge=True.
        gtfs_merge_ms = 0.0
        gtfs_next_day_ms = 0.0
        if target_date == today and not skip_gtfs_merge:
            current_time = now_et()
            # SQL floor for the GTFS query. Must be the *effective* lower bound
            # (max of now and the requested time_from), not the raw time_from:
            # for a plain same-day board time_from defaults to today's midnight,
            # which _gtfs_time_cutoff treats as "no cutoff", so the query's
            # 250-row ascending cap returns only the earliest trips of the day.
            # For a high-frequency, schedule-only line — SEPTA Broad St /
            # Market-Frankford, which have no OBSERVED rows to backfill the
            # board — those are all morning trips, and the `> gtfs_lower_bound`
            # filter below then drops every one, leaving an empty board by
            # midday. Passing the effective lower bound lets the SQL pre-filter
            # prune pre-now trips so the cap lands on trips around/after "now"
            # (this also prunes for trip_search leg-2, whose time_from is a
            # future connection window). Same failure class as the SUBWAY Union
            # Sq truncation (issue #1140).
            gtfs_lower_bound = max(current_time, time_from)
            gtfs_merge_start = time.perf_counter()
            try:
                from trackrat.services.gtfs import GTFSService

                gtfs_service = GTFSService()
                realtime_departures = departures
                path_cutoff_time: datetime | None = None

                async def _filter_gtfs_candidates(
                    candidates: list[TrainDeparture],
                ) -> list[TrainDeparture]:
                    nonlocal path_cutoff_time
                    # Filter GTFS departures:
                    # 1. Must be after the explicit time_from window (or current
                    #    time when time_from is in the past). Without this,
                    #    leg-2 queries in trip_search — which set time_from to a
                    #    future leg-1 arrival time — would receive GTFS
                    #    departures starting from "now", filling the limit with
                    #    departures that are too early to connect (#1138/#1139/#1140).
                    # 2. PATH trains: Only include if beyond dynamic cutoff window
                    #    (#1724). Only query the cutoff when PATH candidates
                    #    actually exist (#2084).
                    if path_cutoff_time is None and any(
                        d.data_source == "PATH" for d in candidates
                    ):
                        path_cutoff_time = await self._get_path_cutoff_time(
                            db, from_station, current_time, target_date
                        )
                    filtered = [
                        dep
                        for dep in candidates
                        if dep.departure.scheduled_time
                        and dep.departure.scheduled_time > gtfs_lower_bound
                        and dep.data_source in allowed_sources
                        and (
                            dep.data_source != "PATH"
                            or (
                                path_cutoff_time is not None
                                and dep.departure.scheduled_time > path_cutoff_time
                            )
                        )
                    ]
                    return await self._drop_subway_phantoms(
                        db,
                        filtered,
                        current_time,
                        from_codes=from_codes,
                        to_codes=to_codes,
                        realtime=realtime_departures,
                    )

                gtfs_response = await gtfs_service.get_scheduled_departures(
                    db=db,
                    from_station=from_station,
                    to_station=to_station,
                    target_date=target_date,
                    limit=200,  # Fetch more, we'll filter after merge
                    data_sources=allowed_sources,
                    time_from=gtfs_lower_bound,
                    line_codes=line_codes,
                    label_matched_stop=label_matched_stop,
                )
                gtfs_future = await _filter_gtfs_candidates(
                    list(gtfs_response.departures)
                )
                departures = self._merge_departures(
                    realtime=realtime_departures,
                    gtfs=gtfs_future,
                    suppressed_primary_keys=terminating_here,
                )

                # Tonight's trips filed under tomorrow's service (issue #1997).
                # Every next_service_day departure starts at/after next_day_start,
                # so skip the second GTFS query whenever today's surviving
                # pre-midnight departures already fill `limit` (issue #2084).
                next_service_day = target_date + timedelta(days=1)
                next_day_start = ET.localize(
                    datetime.combine(next_service_day, datetime.min.time())
                )
                next_day_end = min(time_to, next_day_start + NEXT_SERVICE_DAY_OVERLAP)
                if gtfs_lower_bound < next_day_end:
                    pre_midnight_count = sum(
                        1
                        for dep in departures
                        if dep.departure.scheduled_time is not None
                        and dep.departure.scheduled_time < next_day_start
                        and (not line_codes or dep.line.code in line_codes)
                        and self._stale_scheduled_cutoff(dep, current_time) is None
                    )
                    if pre_midnight_count < limit:
                        next_day_perf_start = time.perf_counter()
                        next_day_response = await gtfs_service.get_scheduled_departures(
                            db=db,
                            from_station=from_station,
                            to_station=to_station,
                            target_date=next_service_day,
                            limit=200,
                            data_sources=allowed_sources,
                            time_from=gtfs_lower_bound,
                            line_codes=line_codes,
                            label_matched_stop=label_matched_stop,
                            # Bounded in SQL: unbounded, this read tomorrow's
                            # first 200 trips on every board all day only to
                            # keep the few before 02:00 (issue #2070).
                            time_to=next_day_end,
                        )
                        next_day_candidates = list(next_day_response.departures)
                        if next_day_candidates:
                            next_day_future = await _filter_gtfs_candidates(
                                next_day_candidates
                            )
                            if next_day_future:
                                departures = self._merge_departures(
                                    realtime=realtime_departures,
                                    gtfs=gtfs_future + next_day_future,
                                    suppressed_primary_keys=terminating_here,
                                )
                        gtfs_next_day_ms = (
                            time.perf_counter() - next_day_perf_start
                        ) * 1000
            except Exception as e:
                # GTFS merge failed - log warning but return real-time results
                logger.warning(
                    "gtfs_merge_failed",
                    from_station=from_station,
                    to_station=to_station,
                    error=str(e) or repr(e),
                    error_type=type(e).__name__,
                )
            finally:
                gtfs_merge_ms = (time.perf_counter() - gtfs_merge_start) * 1000

            # Filter out SCHEDULED trains that are close to departure but weren't
            # discovered by the real-time system. Only applies to systems with
            # real-time data (NJT, Amtrak, PATH) - not PATCO which is schedule-only.
            departures = self._filter_stale_scheduled_trains(departures, current_time)

        # Line-scope the merged (real-time + GTFS) list BEFORE the limit so a
        # shared-terminal sibling line's departures can't consume the limit and
        # hide this line's next train (issue #1567 / PR #1585 review). Raw
        # line_code match, same convention as /routes/history — clients send
        # every stored case variant (e.g. "MA","Ma").
        if line_codes:
            departures = [d for d in departures if d.line.code in line_codes]

        # Apply limit to departures
        limited_departures = departures[:limit]

        # PERFORMANCE: Log timing and result set metrics after the GTFS merge so
        # total_ms and gtfs_merge_ms capture the full board request (issue #2084).
        total_duration_ms = (time.perf_counter() - perf_start) * 1000
        logger.info(
            "departures_query_complete",
            from_station=from_station,
            to_station=to_station,
            hide_departed=hide_departed,
            jit_refresh_ms=round(jit_duration_ms, 1),
            query_ms=round(query_duration_ms, 1),
            gtfs_merge_ms=round(gtfs_merge_ms, 1),
            gtfs_next_day_ms=round(gtfs_next_day_ms, 1),
            total_ms=round(total_duration_ms, 1),
            journeys_loaded=journeys_loaded,
            journeys_returned=len(limited_departures),
            skip_individual_refresh=skip_individual_refresh,
        )

        # Check if a direct route exists between the two stations
        has_direct_route = True
        if to_station:
            has_direct_route = _has_direct_route(
                from_station, to_station, allowed_sources
            )

        return DeparturesResponse(
            departures=limited_departures,
            has_direct_route=has_direct_route,
            metadata={
                "from_station": {
                    "code": from_station,
                    "name": get_station_name(from_station),
                },
                "to_station": (
                    {"code": to_station, "name": get_station_name(to_station)}
                    if to_station
                    else None
                ),
                "count": len(limited_departures),
                "generated_at": now_et().isoformat(),
            },
        )

    async def get_recent_departures(
        self,
        db: AsyncSession,
        from_station: str,
        to_station: str | None = None,
        window_minutes: int = 120,
        limit: int = 50,
        data_sources: list[str] | None = None,
        line_codes: list[str] | None = None,
    ) -> DeparturesResponse:
        """Get recently-departed trains from a station.

        Returns trains whose scheduled departure from the origin station was
        within the last ``window_minutes``, including cancellations and
        completed journeys. Sorted by scheduled departure, most recent first.

        ``line_codes`` optionally scopes results to specific lines (raw match
        against ``TrainJourney.line_code``, same semantics as the
        /routes/history ``lines`` filter) so lines sharing terminal stations
        (e.g. NJT Main/Bergen HB-SF) get distinct boards.

        Unlike ``get_departures``, this intentionally bypasses the
        ``is_expired`` / ``is_completed`` / ``hide_departed`` filters so that
        finished trips remain visible. No JIT refresh or GTFS merge — the
        data is historical.
        """
        now = now_et()
        window_start = now - timedelta(minutes=window_minutes)

        # journey_date range spans yesterday→today to handle overnight journeys
        # scheduled before midnight for trains observed past midnight.
        min_journey_date = window_start.date() - timedelta(days=1)
        max_journey_date = now.date()
        journey_date_filter = and_(
            TrainJourney.journey_date >= min_journey_date,
            TrainJourney.journey_date <= max_journey_date,
        )

        allowed_sources = active_data_sources(data_sources)
        from_codes = expand_station_codes(from_station)
        to_codes = expand_station_codes(to_station) if to_station else []

        recent_filters = [
            JourneyStop.scheduled_departure >= window_start,
            JourneyStop.scheduled_departure < now,
            JourneyStop.journey_date >= min_journey_date,
            JourneyStop.journey_date <= max_journey_date,
            journey_date_filter,
            TrainJourney.data_source.in_(allowed_sources),
            # A train counts as "recent" if it actually left the origin or
            # was cancelled. Excludes SCHEDULED trains that never ran and
            # weren't marked as cancelled (no useful signal for the user).
            or_(
                JourneyStop.has_departed_station.is_(True),
                TrainJourney.is_cancelled.is_(True),
            ),
        ]
        if line_codes:
            recent_filters.append(TrainJourney.line_code.in_(line_codes))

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
            .where(and_(*recent_filters))
            .options(load_journey_stops(min_journey_date, max_journey_date))
            .order_by(JourneyStop.scheduled_departure.desc())
        )

        result = await db.execute(stmt)
        journeys = list(result.scalars().unique().all())

        # Deduplicate by (data_source, train_id) (same logic as get_departures):
        # keeps the first (most-recent) occurrence per source + train_id.
        seen_train_ids: set[tuple[str | None, str]] = set()
        unique_journeys: list[TrainJourney] = []
        for journey in journeys:
            train_id = journey.train_id
            if not train_id:
                continue
            key = (journey.data_source, train_id)
            if key not in seen_train_ids:
                seen_train_ids.add(key)
                unique_journeys.append(journey)

        departures: list[TrainDeparture] = []
        for journey in unique_journeys:
            from_stop = None
            to_stop = None
            sorted_stops = sorted(journey.stops, key=stop_sequence_sort_key)
            for stop in sorted_stops:
                if stop.station_code in from_codes and not from_stop:
                    from_stop = stop
                elif to_station and stop.station_code in to_codes and from_stop:
                    if stop_sequence_sort_key(stop) > stop_sequence_sort_key(from_stop):
                        to_stop = stop
                        break

            if not from_stop or (to_station and not to_stop):
                continue

            # Terminating journeys arrive here, not depart (issue #1882) —
            # same rule as get_departures.
            if journey_terminates_at_station(
                sorted_stops, journey.terminal_station_code, from_codes
            ):
                continue

            train_position = self._calculate_train_position(journey)
            departure = TrainDeparture(
                train_id=journey.train_id,
                journey_date=journey.journey_date,
                line=LineInfo(
                    code=journey.line_code or "UNK",
                    name=journey.line_name or journey.line_code or "Unknown",
                    color=(journey.line_color or "#000000").strip(),
                ),
                destination=journey.destination,
                departure=StationInfo(
                    code=from_station,
                    name=get_station_name(from_station),
                    scheduled_time=from_stop.scheduled_departure
                    or from_stop.scheduled_arrival,
                    # NJT inversion correction — see _effective_updated_time.
                    updated_time=self._effective_updated_time(journey, from_stop),
                    actual_time=from_stop.actual_departure or from_stop.actual_arrival,
                    track=from_stop.track,
                ),
                arrival=(
                    StationInfo(
                        code=to_station,
                        name=get_station_name(to_station),
                        scheduled_time=to_stop.scheduled_arrival
                        or to_stop.scheduled_departure,
                        # NJT inversion correction for the destination stop —
                        # see _effective_updated_arrival (issue #1527).
                        updated_time=self._effective_updated_arrival(
                            journey, to_stop, sorted_stops
                        ),
                        actual_time=to_stop.actual_arrival or to_stop.actual_departure,
                        track=to_stop.track,
                    )
                    if to_stop and to_station
                    else None
                ),
                train_position=train_position,
                data_freshness=DataFreshness(
                    last_updated=journey.last_updated_at or journey.first_seen_at,
                    age_seconds=int(
                        safe_datetime_subtract(
                            now_et(),
                            journey.last_updated_at
                            or journey.first_seen_at
                            or now_et(),
                        ).total_seconds()
                    ),
                    update_count=journey.update_count,
                ),
                data_source=journey.data_source,
                observation_type=get_effective_observation_type(journey),
                is_cancelled=journey.is_cancelled,
                cancellation_reason=journey.cancellation_reason,
                is_expired=journey.is_expired or False,
            )
            departures.append(departure)

        limited_departures = departures[:limit]

        has_direct_route = True
        if to_station:
            has_direct_route = _has_direct_route(
                from_station, to_station, allowed_sources
            )

        return DeparturesResponse(
            departures=limited_departures,
            has_direct_route=has_direct_route,
            metadata={
                "from_station": {
                    "code": from_station,
                    "name": get_station_name(from_station),
                },
                "to_station": (
                    {"code": to_station, "name": get_station_name(to_station)}
                    if to_station
                    else None
                ),
                "count": len(limited_departures),
                "window_minutes": window_minutes,
                "generated_at": now.isoformat(),
            },
        )

    def _calculate_train_position(self, journey: TrainJourney) -> TrainPosition:
        """
        Calculate current train position.

        Always computes at_station_code from stops via _detect_at_station
        (provider-specific signals: NJT track, Amtrak status, completed journey).

        OPTIMIZATION: Uses journey_progress table when available for
        last_departed / next_station to avoid iterating through stops.
        Falls back to stops-based calculation when progress is not available.
        """
        from sqlalchemy import inspect
        from sqlalchemy.orm.base import NO_VALUE

        from trackrat.models.database import JourneyProgress

        # Use inspect to check if relationships are loaded without triggering lazy load
        state = inspect(journey)

        # Guard against lazy-load in sync context — if stops weren't eagerly
        # loaded, return empty position rather than triggering MissingGreenlet.
        stops_value = state.attrs.stops.loaded_value if state else NO_VALUE
        stops_available = stops_value is not NO_VALUE and bool(journey.stops)

        # Always compute at_station_code from stops (provider-specific signals)
        at_station_code = _detect_at_station(journey) if stops_available else None

        # Check if progress relationship is loaded and get its value
        progress_value = state.attrs.progress.loaded_value if state else NO_VALUE

        # OPTIMIZATION: Use pre-computed journey_progress if available
        if (
            progress_value is not NO_VALUE
            and progress_value is not None
            and isinstance(progress_value, JourneyProgress)
        ):
            if at_station_code:
                logger.debug(
                    "at_station_detected_via_progress_path",
                    train_id=journey.train_id,
                    at_station_code=at_station_code,
                    data_source=journey.data_source,
                )
            return TrainPosition(
                last_departed_station_code=progress_value.last_departed_station,
                at_station_code=at_station_code,
                next_station_code=progress_value.next_station,
                between_stations=(
                    progress_value.last_departed_station is not None
                    and progress_value.next_station is not None
                    and at_station_code is None
                ),
            )

        # Fallback: Calculate from stops if progress not available.
        if not stops_available:
            return TrainPosition()

        sorted_stops = sorted(journey.stops, key=stop_sequence_sort_key)

        last_departed_station_code = None
        next_station_code = None

        for stop in sorted_stops:
            if stop.has_departed_station:
                last_departed_station_code = stop.station_code
            else:
                next_station_code = stop.station_code
                break

        if at_station_code:
            logger.debug(
                "at_station_detected_via_stops_path",
                train_id=journey.train_id,
                at_station_code=at_station_code,
                data_source=journey.data_source,
            )

        return TrainPosition(
            last_departed_station_code=last_departed_station_code,
            at_station_code=at_station_code,
            next_station_code=next_station_code,
            between_stations=(
                last_departed_station_code is not None
                and at_station_code is None
                and next_station_code is not None
            ),
        )

    async def _get_path_cutoff_time(
        self,
        db: AsyncSession,
        station_code: str,
        current_time: datetime,
        journey_date: date,
    ) -> datetime:
        """Calculate dynamic cutoff for PATH scheduled trains.

        GTFS scheduled departures at or below the returned cutoff are
        suppressed so they don't double-list trains real-time already covers.

        The boundary is where real-time coverage actually ends —
        ``last_observed_departure + PATH_OBSERVED_CUTOFF_BUFFER``. A fixed
        ``now + 20min`` floor used to be applied on top of that, which assumed
        real-time always covers the next 20 minutes. When it doesn't — a
        discovery gap (#1723), or a stalled collector — the assumption turned a
        thin feed into a blackout: GTFS was suppressed out to +20min while
        real-time ended a few minutes out, leaving the window between them
        served by neither source (#1724).

        When there is no forward real-time coverage at this station, or the
        newest collection is older than ``PATH_REALTIME_STALE_AFTER``,
        ``current_time`` is returned so the board degrades to the full
        timetable rather than to an empty list.
        """
        # Latest scheduled departure among observed PATH trains at this
        # station whose own collection is still fresh. Freshness is applied
        # per row rather than to the station as a whole: a stale ghost row
        # must not get to set the horizon just because some *other* row here
        # was collected recently — that would re-create this very bug in
        # miniature, suppressing the timetable behind a row nothing is
        # updating.
        stale_before = current_time - PATH_REALTIME_STALE_AFTER
        min_journey_date = journey_date - timedelta(days=1)
        max_journey_date = journey_date + timedelta(days=1)
        result = await db.execute(
            select(func.max(JourneyStop.scheduled_departure))
            .select_from(JourneyStop)
            .join(
                TrainJourney,
                and_(
                    JourneyStop.journey_id == TrainJourney.id,
                    JourneyStop.journey_date == TrainJourney.journey_date,
                ),
            )
            .where(
                TrainJourney.data_source == "PATH",
                TrainJourney.observation_type == "OBSERVED",
                # Yesterday counts because a PATH trip is dated by its origin
                # departure (issue #1752), so just after midnight the trains
                # still running are filed under yesterday. Pinning this to the
                # target date alone would report "no forward real-time
                # coverage" for those minutes and stop suppressing the
                # timetable behind trains real-time is actively tracking.
                # Nothing stale slips in: the row still has to be fresher than
                # PATH_REALTIME_STALE_AFTER and still has to have a stop
                # departing after `current_time`. Tomorrow counts for the
                # mirror case: a train departing just after midnight is dated
                # tomorrow but already on tonight's board (issue #1918), so it
                # must also suppress its own timetable row.
                TrainJourney.journey_date >= min_journey_date,
                TrainJourney.journey_date <= max_journey_date,
                JourneyStop.journey_date >= min_journey_date,
                JourneyStop.journey_date <= max_journey_date,
                TrainJourney.last_updated_at >= stale_before,
                JourneyStop.station_code.in_(expand_station_codes(station_code)),
                JourneyStop.scheduled_departure > current_time,
            )
        )
        last_observed = result.scalar()

        # No fresh forward coverage here — either the collector has stalled or
        # it simply has nothing beyond now. Either way the timetable is all
        # that is left, so suppress nothing.
        if last_observed is None:
            return current_time

        return last_observed + PATH_OBSERVED_CUTOFF_BUFFER

    async def _drop_subway_phantoms(
        self,
        db: AsyncSession,
        gtfs: list[TrainDeparture],
        current_time: datetime,
        from_codes: Collection[str] | None = None,
        to_codes: Collection[str] | None = None,
        realtime: Collection[TrainDeparture] | None = None,
    ) -> list[TrainDeparture]:
        """Drop subway timetable rows for trips that are not running (#2000, #2096).

        During planned work MTA runs service either as replacement trips under
        ids absent from the static bundle, or as the static trips themselves
        listed without the stops they skip (under the key minus its path
        suffix). The timetable keeps rows for both. So:

        - On a live line (a fresh OBSERVED journey on it):
          - a row whose trip the feed is tracking is dropped. That journey is
            the train: on this board as its own OBSERVED row if it stops here,
            absent if it does not. This acts only on trips the feed lists, so
            it needs no lead time; a trip not listed yet keeps its row.
          - a row whose trip has already left its origin is dropped. The feed
            lists trips 20-60 min before they start, so a running trip is in it.
          - a row inside a planned-work alert currently in force whose headline
            closes/skips/reroutes this line and whose ``affected_stop_ids``
            includes ``from_codes`` or ``to_codes`` is dropped when zero fresh
            live journeys on that line currently serve this board (catching
            terminal closures, reroutes, and ``trip_search`` leg-2 beyond the
            feed's listing horizon).
        - On a line with no live journey, a row inside an active planned-work
          alert whose headline takes the whole line out of service is dropped
          (see ``subway_lines_out_of_service``). Both are required: the
          headline alone can be wrong about extent, and an empty feed alone
          can be an outage.

        Everything else is kept, so a dark feed still degrades to the timetable.
        """
        candidate_lines = {dep.line.code for dep in gtfs if dep.data_source == "SUBWAY"}
        if not candidate_lines:
            return gtfs

        live = await db.execute(
            select(
                TrainJourney.id,
                TrainJourney.line_code,
                TrainJourney.train_id,
                TrainJourney.origin_station_code,
                TrainJourney.terminal_station_code,
                TrainJourney.scheduled_departure,
            ).where(
                TrainJourney.data_source == "SUBWAY",
                TrainJourney.line_code.in_(candidate_lines),
                TrainJourney.observation_type == "OBSERVED",
                # A completed trip keeps its last stamp, so without this a
                # line's final train would keep it "live" for the stale window.
                TrainJourney.is_completed.is_not(True),
                # Expiry likewise keeps the stamp, but means the latest
                # snapshot no longer lists the trip, so it tracks nothing.
                TrainJourney.is_expired.is_not(True),
                TrainJourney.journey_date >= current_time.date() - timedelta(days=1),
                TrainJourney.last_updated_at
                >= current_time - SUBWAY_REALTIME_STALE_AFTER,
            )
        )
        live_rows = live.all()
        live_trips: dict[str, list[Any]] = {}
        live_lines: set[str] = set()
        for row in live_rows:
            live_trips.setdefault(row.train_id, []).append(row)
            if row.line_code:
                live_lines.add(row.line_code)

        def same_trip(journey: Any, dep: TrainDeparture) -> bool:
            origin = subway_trip_origin_time(dep.train_id, dep.journey_date)
            return (
                origin is not None
                and journey.scheduled_departure is not None
                and abs(journey.scheduled_departure - origin)
                < SUBWAY_SAME_TRIP_MAX_DRIFT
            )

        tracked: set[str] = set()
        # GTFS row train_id -> origins of live journeys sharing its short key
        short_key_origins: dict[str, set[str]] = {}
        for dep in gtfs:
            if dep.data_source != "SUBWAY" or dep.line.code not in live_lines:
                continue
            full_id, short_id = subway_feed_train_ids(dep.train_id, dep.line.code)
            if full_id and any(
                same_trip(journey, dep) for journey in live_trips.get(full_id, ())
            ):
                tracked.add(dep.train_id)
                continue
            if short_id:
                matching_origins = {
                    journey.origin_station_code
                    for journey in live_trips.get(short_id, ())
                    if journey.origin_station_code and same_trip(journey, dep)
                }
                if matching_origins:
                    short_key_origins.setdefault(dep.train_id, set()).update(
                        matching_origins
                    )
        if short_key_origins:
            # GTFS rows carry the static trip id behind an "S{route}-" prefix
            # unless the id itself starts with "S".
            static_ids = {tid: tid for tid in short_key_origins} | {
                tid.split("-", 1)[-1]: tid for tid in short_key_origins
            }
            stops = await db.execute(
                select(GTFSTrip.trip_id, GTFSStopTime.station_code)
                .distinct(GTFSTrip.trip_id)
                .join(GTFSStopTime, GTFSStopTime.trip_id == GTFSTrip.id)
                .where(
                    GTFSTrip.data_source == "SUBWAY",
                    GTFSTrip.trip_id.in_(static_ids),
                    GTFSStopTime.station_code.is_not(None),
                )
                .order_by(GTFSTrip.trip_id, GTFSStopTime.stop_sequence)
            )
            static_origins = {
                static_ids[static_id]: station_code for static_id, station_code in stops
            }
            tracked.update(
                tid
                for tid, origins in short_key_origins.items()
                if static_origins.get(tid) in origins
            )

        from_set = set(from_codes or ())
        to_set = set(to_codes or ())
        board_stations = from_set | to_set
        dark_gtfs_lines = candidate_lines - live_lines
        live_gtfs_lines = candidate_lines & live_lines

        out_of_service: dict[str, list[list[dict[str, Any]] | None]] = {}
        candidate_stop_closures: dict[str, list[list[dict[str, Any]] | None]] = {}
        if dark_gtfs_lines or (live_gtfs_lines and board_stations):
            now_epoch = current_time.timestamp()
            alerts = await db.execute(
                select(
                    ServiceAlert.affected_route_ids,
                    ServiceAlert.affected_stop_ids,
                    ServiceAlert.header_text,
                    ServiceAlert.active_periods,
                ).where(
                    ServiceAlert.data_source == "SUBWAY",
                    ServiceAlert.alert_type == "planned_work",
                    ServiceAlert.is_active.is_(True),
                )
            )
            for row in alerts:
                if dark_gtfs_lines:
                    for line in subway_lines_out_of_service(row):
                        if line in dark_gtfs_lines:
                            out_of_service.setdefault(line, []).append(
                                row.active_periods
                            )
                if (
                    live_gtfs_lines
                    and board_stations
                    and ServiceAlert.periods_active_at(row.active_periods, now_epoch)
                ):
                    closing_lines, closed_stops = subway_lines_closing_stops(row)
                    if closed_stops & board_stations:
                        for line in closing_lines & live_gtfs_lines:
                            candidate_stop_closures.setdefault(line, []).append(
                                row.active_periods
                            )

        stop_closed: dict[str, list[list[dict[str, Any]] | None]] = {}
        if candidate_stop_closures:
            serving_board: set[str] = set()
            for dep in realtime or ():
                if (
                    dep.data_source == "SUBWAY"
                    and dep.observation_type == "OBSERVED"
                    and not dep.is_cancelled
                    and dep.line.code in candidate_stop_closures
                    and dep.train_id in live_trips
                ):
                    best_time = (
                        dep.departure.actual_time
                        or dep.departure.updated_time
                        or dep.departure.scheduled_time
                    )
                    if best_time is not None and best_time > current_time:
                        serving_board.add(dep.line.code)
            unverified = set(candidate_stop_closures) - serving_board
            if unverified:
                candidate_journeys = {
                    row.id: row for row in live_rows if row.line_code in unverified
                }
                serving_board.update(
                    await self._lines_serving_board(
                        db, candidate_journeys, from_set, to_set, current_time
                    )
                )
            stop_closed = {
                line: periods_list
                for line, periods_list in candidate_stop_closures.items()
                if line not in serving_board
            }

        def is_phantom(dep: TrainDeparture) -> bool:
            if dep.data_source != "SUBWAY":
                return False
            scheduled = dep.departure.scheduled_time
            if dep.line.code in live_lines:
                if dep.train_id in tracked:
                    return True
                origin = subway_trip_origin_time(dep.train_id, dep.journey_date)
                if origin is not None and origin <= current_time:
                    return True
                return scheduled is not None and any(
                    ServiceAlert.periods_active_at(periods, scheduled.timestamp())
                    for periods in stop_closed.get(dep.line.code, ())
                )
            return scheduled is not None and any(
                ServiceAlert.periods_active_at(periods, scheduled.timestamp())
                for periods in out_of_service.get(dep.line.code, ())
            )

        kept = [dep for dep in gtfs if not is_phantom(dep)]
        if len(kept) < len(gtfs):
            logger.info(
                "subway_phantoms_dropped",
                dropped=len(gtfs) - len(kept),
                tracked=len(tracked),
                live_lines=sorted(live_lines),
                out_of_service_lines=sorted(out_of_service),
                stop_closed_lines=sorted(stop_closed),
            )
        return kept

    async def _lines_serving_board(
        self,
        db: AsyncSession,
        candidate_journeys: dict[int, Any],
        from_set: set[str],
        to_set: set[str],
        current_time: datetime,
    ) -> set[str]:
        """Return line codes with an upcoming fresh live journey serving this board.

        Ignores any future ``time_from`` window (e.g. ``trip_search`` leg-2) so
        a line actively serving this board right now is never mistaken for a
        closed segment just because its live trips do not reach ``time_from``.
        """
        if not candidate_journeys or not from_set:
            return set()
        board_stations = from_set | to_set
        past_cutoff = current_time - timedelta(minutes=5)
        rows = await db.execute(
            select(
                JourneyStop.journey_id,
                JourneyStop.station_code,
                JourneyStop.stop_sequence,
                JourneyStop.has_departed_station,
                JourneyStop.actual_departure,
                JourneyStop.scheduled_departure,
            ).where(
                JourneyStop.journey_id.in_(candidate_journeys),
                JourneyStop.journey_date >= current_time.date() - timedelta(days=1),
                JourneyStop.station_code.in_(board_stations),
            )
        )
        upcoming_from_seqs: dict[int, list[int | None]] = {}
        to_seqs: dict[int, list[int]] = {}
        for jid, code, seq, has_departed, actual_dep, sched_dep in rows:
            if code in from_set:
                dep_time = actual_dep or sched_dep
                is_upcoming = (
                    not has_departed and (dep_time is None or dep_time > past_cutoff)
                ) or (dep_time is not None and dep_time > current_time)
                if is_upcoming:
                    upcoming_from_seqs.setdefault(jid, []).append(seq)
            if to_set and code in to_set and seq is not None:
                to_seqs.setdefault(jid, []).append(seq)

        serving: set[str] = set()
        for jid, from_seqs in upcoming_from_seqs.items():
            journey = candidate_journeys[jid]
            if to_set:
                dest_seqs = to_seqs.get(jid)
                if dest_seqs and any(
                    f_seq is not None and any(t_seq > f_seq for t_seq in dest_seqs)
                    for f_seq in from_seqs
                ):
                    serving.add(journey.line_code)
            elif journey.terminal_station_code not in from_set:
                serving.add(journey.line_code)
        return serving

    async def _has_imminent_scheduled_njt(
        self,
        db: AsyncSession,
        from_station: str,
        target_date: date,
    ) -> bool:
        """Check if stale SCHEDULED NJT trains exist that the stale filter would hide.

        Returns True when an inline JIT refresh is worthwhile: there is at
        least one SCHEDULED NJT train within the stale-filter threshold whose
        data hasn't been refreshed in the last 60 seconds.
        """
        current_time = now_et()
        threshold = current_time + timedelta(
            minutes=SCHEDULED_VISIBILITY_THRESHOLDS.get(
                "NJT", DEFAULT_SCHEDULED_VISIBILITY_THRESHOLD_MINUTES
            )
        )
        cutoff_time = current_time - timedelta(seconds=60)
        from_codes = expand_station_codes(from_station)
        previous_date = target_date - timedelta(days=1)

        result = await db.scalar(
            select(TrainJourney.id)
            .join(JourneyStop, JourneyStop.journey_id == TrainJourney.id)
            .where(
                and_(
                    JourneyStop.station_code.in_(from_codes),
                    JourneyStop.journey_date >= previous_date,
                    JourneyStop.journey_date <= target_date,
                    JourneyStop.journey_date == TrainJourney.journey_date,
                    TrainJourney.data_source == "NJT",
                    TrainJourney.journey_date.in_([previous_date, target_date]),
                    TrainJourney.observation_type == "SCHEDULED",
                    TrainJourney.last_updated_at < cutoff_time,
                    TrainJourney.is_expired.is_not(True),
                    TrainJourney.is_completed.is_not(True),
                    TrainJourney.is_cancelled.is_not(True),
                    JourneyStop.scheduled_departure.isnot(None),
                    JourneyStop.scheduled_departure < threshold,
                    JourneyStop.scheduled_departure > current_time,
                )
            )
            .limit(1)
        )
        return result is not None

    async def _run_inline_jit_refresh(
        self,
        from_station: str,
        target_date: date,
        hide_departed: bool,
    ) -> bool:
        """Run JIT station refresh inline, waiting up to 10 seconds.

        Unlike the background path, this blocks the request so the subsequent
        query sees promoted trains.  If the refresh doesn't finish in time the
        task keeps running in the background and the request proceeds with
        whatever data is in the DB.

        The second pass (per-train getTrainStopList refresh of trains past
        their scheduled time) is always skipped on the inline path: it adds
        up to 50 sequential NJT API calls, which blows the 10s inline budget,
        and the user-visible upcoming trains have already been refreshed
        by the bulk getTrainSchedule call in the first pass.

        Returns True if the refresh completed (caller can skip the background
        trigger), False otherwise.
        """
        _refreshing_stations.add(from_station)
        task = asyncio.create_task(
            _background_refresh_station(
                self,
                from_station,
                target_date,
                skip_individual_refresh=True,
                hide_departed=hide_departed,
            ),
            name=f"inline_jit_{from_station}",
        )
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
        task.add_done_callback(lambda _t: _refreshing_stations.discard(from_station))

        done, _ = await asyncio.wait({task}, timeout=10.0)
        if done:
            logger.info("inline_jit_refresh_complete", station_code=from_station)
            return True

        logger.warning("inline_jit_refresh_timed_out", station_code=from_station)
        return False

    async def _maybe_trigger_background_refresh(
        self,
        db: AsyncSession,
        station_code: str,
        target_date: date,
        skip_individual_refresh: bool,
        hide_departed: bool,
    ) -> None:
        """Check staleness and fire a background JIT refresh if needed.

        Uses an in-memory set to debounce: if a refresh is already in-flight
        for this station, we skip. The staleness check runs on the caller's
        DB session (cheap read-only query); only the background refresh task
        creates its own session.
        """
        if station_code in _refreshing_stations:
            logger.debug("jit_refresh_already_in_flight", station_code=station_code)
            return

        # Quick staleness check on the caller's session (read-only, no commit needed)
        cutoff_time = now_et() - timedelta(seconds=60)
        needs_refresh = await db.scalar(
            select(TrainJourney.id)
            .join(JourneyStop, JourneyStop.journey_id == TrainJourney.id)
            .where(
                and_(
                    *_stale_njt_station_conditions(
                        station_code, target_date, cutoff_time
                    )
                )
            )
            .limit(1)
        )

        if not needs_refresh:
            return

        _refreshing_stations.add(station_code)
        task = asyncio.create_task(
            _background_refresh_station(
                self,
                station_code,
                target_date,
                skip_individual_refresh,
                hide_departed,
            ),
            name=f"jit_refresh_{station_code}",
        )
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
        task.add_done_callback(lambda _t: _refreshing_stations.discard(station_code))

    async def _ensure_fresh_station_data(
        self,
        db: AsyncSession,
        station_code: str,
        target_date: date,
        skip_individual_refresh: bool = False,
        hide_departed: bool = False,
    ) -> None:
        """Ensure station departure data is fresh using getTrainSchedule with embedded stops.

        Args:
            db: Database session
            station_code: Station to refresh
            target_date: Date to filter journeys
            skip_individual_refresh: If True, skip the second pass that individually
                refreshes stale trains. Used during cache precomputation to avoid
                excessive API calls.
            hide_departed: If True, skip refreshing past trains since they won't be
                shown in the response anyway.
        """
        # The bulk pass runs at most once per NJT_BOARD_REFRESH_COOLDOWN_SECONDS
        # per board (issue #2197). Inside the cooldown only the second pass can
        # still be due, so a caller that skips it has nothing left to do.
        last_board_refresh = _njt_board_refreshed_at.get(station_code)
        board_due = (
            last_board_refresh is None
            or time.monotonic() - last_board_refresh
            >= NJT_BOARD_REFRESH_COOLDOWN_SECONDS
        )
        if not board_due and (skip_individual_refresh or hide_departed):
            logger.debug("station_board_refresh_cooldown", station_code=station_code)
            return

        # Check if station data needs refresh (60 second staleness)
        cutoff_time = now_et() - timedelta(seconds=60)

        needs_refresh = await db.scalar(
            select(TrainJourney.id)
            .join(JourneyStop, JourneyStop.journey_id == TrainJourney.id)
            .where(
                and_(
                    *_stale_njt_station_conditions(
                        station_code, target_date, cutoff_time
                    )
                )
            )
            .limit(1)
        )

        if not needs_refresh:
            logger.debug("station_data_fresh", station_code=station_code)
            return

        logger.info("refreshing_station_data", station_code=station_code)

        # Refresh entire station using getTrainSchedule (with embedded STOPS)
        njt_client = NJTransitClient()
        try:
            train_items: list[dict[str, Any]] = []
            if board_due:
                schedule_data = await njt_client.get_train_schedule_with_stops(
                    station_code
                )
                _njt_board_refreshed_at[station_code] = time.monotonic()
                train_items = schedule_data.get("ITEMS") or []
                logger.info(
                    "station_refresh_retrieved",
                    station_code=station_code,
                    train_count=len(train_items),
                )
            else:
                logger.debug(
                    "station_board_refresh_cooldown", station_code=station_code
                )

            # Extract all train IDs for bulk loading
            train_ids = []
            empty_stops_train_ids: set[str] = set()
            for train_data in train_items:
                if train_id := train_data.get("TRAIN_ID"):
                    train_ids.append(train_id)
                    if not (train_data.get("STOPS") or []):
                        empty_stops_train_ids.add(train_id)

            if not train_ids:
                if board_due:
                    logger.info(
                        "station_refresh_complete",
                        station_code=station_code,
                        updated_trains=0,
                    )
                # Don't return early - still need to check for stale journeys
                # that weren't in the bulk refresh (second pass)
            else:

                async def _do_bulk_refresh() -> int:
                    """Bulk refresh journeys, retryable on deadlock.

                    Re-queries fresh state on each attempt since rollback
                    clears the session.
                    """
                    # Yesterday and tomorrow too: around midnight the board
                    # lists runs dated by their origin on either side of
                    # today, and the run's own row is picked per item below
                    # (issue #2066).
                    today = now_et().date()
                    min_refresh_date = today - timedelta(days=1)
                    max_refresh_date = today + timedelta(days=1)
                    stmt = (
                        select(TrainJourney)
                        .where(
                            and_(
                                TrainJourney.train_id.in_(train_ids),
                                TrainJourney.journey_date >= min_refresh_date,
                                TrainJourney.journey_date <= max_refresh_date,
                                TrainJourney.data_source == "NJT",
                            )
                        )
                        .options(
                            *_njt_refresh_load_options(
                                min_refresh_date, max_refresh_date
                            )
                        )
                        .order_by(TrainJourney.id)
                    )
                    result = await db.execute(stmt)
                    journeys_by_id: dict[str | None, list[TrainJourney]] = {}
                    for candidate in result.scalars().all():
                        journeys_by_id.setdefault(candidate.train_id, []).append(
                            candidate
                        )

                    count = 0
                    empty_stops_count = 0
                    promoted_count = 0
                    for train_data in train_items:
                        train_id = train_data.get("TRAIN_ID")
                        if not train_id:
                            continue

                        journey = njt_row_for_board_item(
                            journeys_by_id.get(train_id, []),
                            train_data,
                            today,
                            station_code=station_code,
                        )
                        if not journey:
                            if not is_amtrak_train(train_id):
                                logger.debug(
                                    "journey_not_found_during_station_refresh",
                                    train_id=train_id,
                                    station_code=station_code,
                                )
                            continue

                        # Update journey metadata
                        journey.destination = train_data.get(
                            "DESTINATION", journey.destination
                        )

                        # Clean color value (remove trailing spaces)
                        if backcolor := train_data.get("BACKCOLOR"):
                            journey.line_color = backcolor.strip()
                        # Update stops from embedded STOPS data.
                        # Only mark fresh (last_updated_at) when STOPS are
                        # actually populated — otherwise the second-pass
                        # individual refresh (getTrainStopList) is suppressed
                        # and the train permanently shows null real-time times.
                        stops_data = train_data.get("STOPS") or []
                        if stops_data:
                            # Counted only when the board carried stop data: an
                            # item with empty STOPS updates no times (#2197).
                            journey.update_count = (journey.update_count or 0) + 1
                            await self._update_stops_from_embedded_data(
                                db,
                                journey,
                                stops_data,
                                board_station_code=station_code,
                                board_track=train_data.get("TRACK"),
                            )
                            journey_state = inspect(journey, raiseerr=False)
                            await apply_njt_capacity(
                                db,
                                journey,
                                train_data.get("CAPACITY") or [],
                                stops=(
                                    journey.stops
                                    if journey_state is not None
                                    and "stops" not in journey_state.unloaded
                                    else None
                                ),
                            )
                            journey.has_complete_journey = True
                            journey.stops_count = len(stops_data)
                            journey.last_updated_at = now_et()

                            # Promote SCHEDULED → OBSERVED: the NJT station
                            # board API returned this train with stop data,
                            # confirming it is running. Same signal discovery
                            # uses at discovery.py:526.
                            if journey.observation_type == "SCHEDULED":
                                journey.observation_type = "OBSERVED"
                                rt_line = train_data.get("LINE", "").strip()
                                if rt_line:
                                    journey.line_code = parse_njt_line_code(rt_line)
                                    journey.line_name = (
                                        train_data.get("LINE_NAME", "")
                                        or journey.line_name
                                    )
                                promoted_count += 1

                            apply_njt_board_endpoints(journey, stops_data)

                        if not stops_data:
                            empty_stops_count += 1
                            await self._apply_board_track_without_embedded_stops(
                                db,
                                journey,
                                station_code=station_code,
                                board_track=train_data.get("TRACK"),
                            )

                        logger.debug(
                            "journey_updated_from_schedule",
                            train_id=train_id,
                            stops_count=len(stops_data),
                        )
                        count += 1

                    if empty_stops_count:
                        logger.info(
                            "bulk_refresh_empty_stops",
                            station_code=station_code,
                            empty_stops_trains=empty_stops_count,
                            total_trains=count,
                        )

                    if promoted_count:
                        logger.info(
                            "jit_promoted_scheduled_to_observed",
                            station_code=station_code,
                            promoted_count=promoted_count,
                            total_trains=count,
                        )

                    await db.commit()
                    return count

                updated_count = await retry_on_deadlock(db, _do_bulk_refresh)
                logger.info(
                    "station_refresh_complete",
                    station_code=station_code,
                    updated_trains=updated_count,
                )

            # Skip second pass if requested (e.g., during cache precomputation)
            # or if hiding departed trains (past trains won't be shown anyway)
            # This prevents excessive API calls when bulk refresh is sufficient
            if skip_individual_refresh or hide_departed:
                logger.debug(
                    "skipping_individual_refresh",
                    station_code=station_code,
                    reason=(
                        "skip_individual_refresh=True"
                        if skip_individual_refresh
                        else "hide_departed=True"
                    ),
                )
                return

            if is_njt_quota_exhausted("TrainData/getTrainStopList"):
                logger.debug(
                    "skipping_individual_refresh_quota_exhausted",
                    station_code=station_code,
                )
                return

            # Second pass: Refresh any remaining stale journeys individually.
            # getTrainSchedule only returns upcoming trains, so trains past their
            # scheduled departure time won't be refreshed by the bulk update above.
            # For these, we use getTrainStopList which works for any train.
            #
            # CRITICAL: Bound to {target_date - 1, target_date} via
            # _stale_njt_station_conditions so yesterday-dated cross-midnight
            # runs still in progress after midnight are refreshed without
            # scanning historical weeks (issue #2066).
            #
            # Staleness here is the periodic sweep's interval, not the 60s
            # board cutoff, and far-future SCHEDULED rows created by the 00:30
            # schedule sweep are excluded unless Pass 1 saw empty STOPS for
            # them: each pass spends up to 50 getTrainStopList calls against
            # NJT's 40,000/day quota, so polling hub boards previously drained
            # the quota before 08:00 ET daily (issue #2192).
            previous_date = target_date - timedelta(days=1)
            second_pass_now = now_et()
            stale_past_cutoff = second_pass_now - timedelta(
                minutes=get_settings().journey_update_interval_minutes
            )
            stale_past_horizon = second_pass_now + timedelta(minutes=30)
            stop_scheduled_time = func.coalesce(
                JourneyStop.scheduled_departure,
                JourneyStop.scheduled_arrival,
                TrainJourney.scheduled_departure,
            )
            in_second_pass_window = (
                or_(
                    stop_scheduled_time <= stale_past_horizon,
                    TrainJourney.train_id.in_(empty_stops_train_ids),
                )
                if empty_stops_train_ids
                else (stop_scheduled_time <= stale_past_horizon)
            )
            remaining_stale_result = await db.execute(
                select(TrainJourney)
                .join(JourneyStop, JourneyStop.journey_id == TrainJourney.id)
                .where(
                    and_(
                        *_stale_njt_station_conditions(
                            station_code, target_date, stale_past_cutoff
                        ),
                        in_second_pass_window,
                    )
                )
                .options(*_njt_refresh_load_options(previous_date, target_date))
                .order_by(TrainJourney.last_updated_at.asc())
                .limit(50)
            )
            remaining_stale = list(remaining_stale_result.scalars().unique().all())

            if remaining_stale:
                logger.info(
                    "refreshing_stale_past_trains",
                    station_code=station_code,
                    count=len(remaining_stale),
                    train_ids=[j.train_id for j in remaining_stale],
                )

                # Use the journey collector for individual train refresh
                njt_collector = NJTJourneyCollector(njt_client)
                individual_updated = 0

                # Snapshot (journey_id, train_id, journey_date) for every stale
                # journey before the loop starts. `db.commit()` and
                # `db.rollback()` below expire all session attributes, so
                # reading `journey.train_id` from a later iteration would
                # trigger a sync lazy-load that fails with MissingGreenlet in
                # the async session.
                stale_ids: list[tuple[int, str | None, date]] = [
                    (j.id, j.train_id, j.journey_date)
                    for j in remaining_stale
                    if j.id is not None and j.journey_date is not None
                ]

                for journey_id, train_id, journey_date in stale_ids:

                    async def refresh_journey(
                        jid: int = journey_id, jdate: date = journey_date
                    ) -> None:
                        # Re-query to get fresh state after potential rollback.
                        # Default param captures journey_id at definition time.
                        # Use explicit query instead of db.get() because get()
                        # returns from identity map without applying selectinload
                        # when the object was already loaded by the query above.
                        result = await db.execute(
                            select(TrainJourney)
                            .where(TrainJourney.id == jid)
                            .options(*_njt_refresh_load_options(jdate))
                            .execution_options(populate_existing=True)
                        )
                        fresh = result.scalar_one_or_none()
                        if fresh:
                            await njt_collector.collect_journey_details(db, fresh)

                    # Per-journey commit/rollback isolates each refresh so a
                    # single failure does not erase prior successful work.
                    # NOTE: do NOT wrap this in `async with db.begin_nested()`.
                    # `retry_on_deadlock` calls `await session.rollback()` on
                    # retry, which rolls back the entire outer transaction
                    # (not the savepoint), leaving the SAVEPOINT state
                    # inconsistent and triggering `greenlet_spawn has not
                    # been called` on subsequent flushes/commits.
                    try:
                        await retry_on_deadlock(db, refresh_journey)
                        await db.commit()
                        individual_updated += 1
                        logger.debug(
                            "stale_train_refreshed",
                            train_id=train_id,
                        )
                    except TrainNotFoundError:
                        # Train no longer in NJT system - this is expected for
                        # trains that completed their journey
                        await db.rollback()
                        await _stamp_refresh_after_rollback(db, journey_id, train_id)
                        logger.debug(
                            "stale_train_not_found",
                            train_id=train_id,
                        )
                    except Exception as e:
                        await db.rollback()
                        await _stamp_refresh_after_rollback(db, journey_id, train_id)
                        logger.warning(
                            "stale_train_refresh_failed",
                            train_id=train_id,
                            error=str(e) or repr(e),
                            error_type=type(e).__name__,
                        )

                    if is_njt_quota_exhausted("TrainData/getTrainStopList"):
                        break

                logger.info(
                    "stale_past_trains_refresh_complete",
                    station_code=station_code,
                    updated=individual_updated,
                    total=len(remaining_stale),
                )

        except Exception as e:
            logger.error(
                "station_refresh_failed",
                station_code=station_code,
                error=str(e) or repr(e),
                error_type=type(e).__name__,
            )
            try:
                await db.rollback()
            except Exception:
                pass
            raise
        finally:
            await njt_client.close()

    async def _apply_board_track_without_embedded_stops(
        self,
        session: AsyncSession,
        journey: TrainJourney,
        *,
        station_code: str,
        board_track: str | None,
    ) -> None:
        """Record top-level board TRACK even when NJT returns empty STOPS=[].

        Leaves ``journey.last_updated_at`` and ``has_complete_journey`` untouched
        so the second-pass ``getTrainStopList`` backfill still runs.
        """
        sanitized_track = sanitize_track(board_track) if board_track else None
        if not sanitized_track:
            return

        await acquire_njt_journey_lock(session, journey.train_id, journey.journey_date)
        board_station_codes = set(expand_station_codes(station_code))
        stop = next(
            (s for s in journey.stops if s.station_code in board_station_codes),
            None,
        )
        if stop is None:
            if station_code not in NJT_STATION_NAMES:
                return
            await session.execute(
                pg_insert(JourneyStop)
                .values(
                    journey_id=journey.id,
                    journey_date=journey.journey_date,
                    station_code=station_code,
                    station_name=get_station_name(station_code),
                    stop_sequence=None,
                )
                .on_conflict_do_nothing(constraint="unique_journey_stop")
            )
            result = await session.execute(
                select(JourneyStop).where(
                    JourneyStop.journey_id == journey.id,
                    JourneyStop.journey_date == journey.journey_date,
                    JourneyStop.station_code == station_code,
                )
            )
            stop = result.scalar_one()
            journey.stops.append(stop)

        if sanitized_track != stop.track:
            old_track = stop.track
            stop.track = sanitized_track
            if not stop.track_assigned_at:
                stop.track_assigned_at = now_et()
            logger.debug(
                "station_refresh_track_update",
                train_id=journey.train_id,
                station_code=stop.station_code,
                old_track=old_track,
                new_track=sanitized_track,
            )

    async def _update_stops_from_embedded_data(
        self,
        session: AsyncSession,
        journey: TrainJourney,
        stops_data: list[dict[str, Any]],
        *,
        board_station_code: str | None = None,
        board_track: str | None = None,
    ) -> None:
        """Update journey stops from embedded STOPS data in getTrainSchedule response.

        Uses PostgreSQL ON CONFLICT to safely handle concurrent updates from
        multiple sessions (e.g., cache precomputation vs user request).

        Also applies NJT's train-level cancellation rule to the payload's
        STOP_STATUS values — see the comment on that block below.
        """
        # Serialize this journey's writers across replicas (issue #1369):
        # this bulk station-board refresh mutates the same journey_stops
        # rows as collect_journey_details and _update_journey_with_stops.
        await acquire_njt_journey_lock(session, journey.train_id, journey.journey_date)

        # The station board carries the same STOP_STATUS values that
        # collect_journey_details acts on, and the caller stamps
        # last_updated_at once this returns. Skipping the cancellation rule
        # here therefore leaves the row looking fresh *and* not-cancelled to
        # every other path (periodic sweep, JIT staleness check) while NJT is
        # annulling the train, delaying detection until the row goes stale
        # enough to earn a full getTrainStopList collection — 65 minutes for
        # train 3918 on 2026-07-28 (issue #1670). The caller treats stops_data
        # as the complete stop list (it takes origin, terminal and stops_count
        # from it), which is what the rule's terminal check needs.
        #
        # Only ever *sets* the flag: clearing a stale cancellation is
        # discovery's job, which has the extra context to do it safely
        # (issue #1498).
        if not journey.is_cancelled:
            board_cancellation = njt_cancellation_reason(
                [s.get("STOP_STATUS") for s in stops_data]
            )
            if board_cancellation:
                journey.is_cancelled = True
                journey.cancellation_reason = board_cancellation
                logger.info(
                    "journey_cancelled_from_station_board",
                    train_id=journey.train_id,
                    reason=board_cancellation,
                )

        # Build lookup from eagerly-loaded stops to avoid N+1 queries and
        # prevent greenlet_spawn errors from fetching stops outside the ORM
        # collection (session.get() after pg_insert creates objects not tracked
        # in journey.stops, causing orphan-check lazy loads during flush).
        stops_by_code: dict[str, JourneyStop] = {
            s.station_code: s for s in journey.stops if s.station_code is not None
        }

        # First pass: find the furthest departed stop for sequential inference.
        # NJT's DEPARTED flag is inconsistent across API calls — a later stop
        # can show DEPARTED=YES while an earlier one shows NO, even though the
        # train must have passed the earlier stop.
        max_departed_idx = -1
        for idx, sd in enumerate(stops_data):
            if (sd.get("DEPARTED") or "").upper() == "YES":
                max_departed_idx = max(max_departed_idx, idx)

        # Snapshot "now" once for the whole pass so every stop's past/future
        # comparisons share one reference point (matches collect_journey_details).
        now = now_et()

        # Board order can renumber stored stops only when the board lists every
        # one of them (issue #2006). This path never deletes stops, so a stored
        # stop the board omits would keep its old number and could tie a
        # renumbered stop.
        board_codes = {sd.get("STATION_2CHAR") for sd in stops_data}
        renumber_by_board = stops_by_code.keys() <= board_codes
        board_station_codes = (
            set(expand_station_codes(board_station_code))
            if board_station_code
            else set()
        )
        sanitized_board_track = sanitize_track(board_track) if board_track else None

        for i, stop_data in enumerate(stops_data):
            station_code = stop_data.get("STATION_2CHAR")
            if not station_code:
                continue

            stop = stops_by_code.get(station_code)
            if stop is None:
                # Not in eagerly-loaded collection — insert via raw SQL for
                # concurrent-update safety, then re-fetch.
                stmt = (
                    pg_insert(JourneyStop)
                    .values(
                        journey_id=journey.id,
                        journey_date=journey.journey_date,
                        station_code=station_code,
                        station_name=stop_data.get("STATIONNAME", ""),
                        stop_sequence=i,
                    )
                    .on_conflict_do_nothing(constraint="unique_journey_stop")
                )
                await session.execute(stmt)

                result = await session.execute(
                    select(JourneyStop).where(
                        JourneyStop.journey_id == journey.id,
                        JourneyStop.journey_date == journey.journey_date,
                        JourneyStop.station_code == station_code,
                    )
                )
                stop = result.scalar_one()
                journey.stops.append(stop)
                stops_by_code[station_code] = stop

            assert stop is not None

            # Number every stop by its position in the board's STOPS list, not
            # just the ones inserted above (issue #2006). The board is NJT's
            # complete, ordered stop list (the caller takes origin, terminal and
            # stops_count from it). Numbering only the inserted stops mixed board
            # positions with an older, shorter getTrainStopList's numbering, so
            # each inserted stop tied an existing one and sorted after it.
            # Board order rather than _resequence_stops: inserted stops can lack
            # scheduled times, and a time sort keys those on live estimates,
            # which misplaces them later on a delayed train.
            if renumber_by_board:
                stop.stop_sequence = i

            # Update scheduled times from immutable SCHED_*_DATE fields.
            # Only set if not already populated (preserves schedule-collector values).
            # TIME/DEP_TIME have inverted semantics at origin vs intermediate and
            # TIME is a live estimate at intermediate stops — not suitable for scheduled.
            if stop.scheduled_arrival is None:
                sched_arr_str = stop_data.get("SCHED_ARR_DATE")
                sched_dep_str = stop_data.get("SCHED_DEP_DATE")
                sched_arr = parse_njt_time(sched_arr_str) if sched_arr_str else None
                sched_dep = parse_njt_time(sched_dep_str) if sched_dep_str else None
                # Validate: arrival must be <= departure (reject NJT delay corruption)
                if sched_arr and sched_dep and sched_arr > sched_dep:
                    sched_arr = None
                if sched_arr:
                    stop.scheduled_arrival = sched_arr

            if stop.scheduled_departure is None:
                sched_dep_str = stop_data.get("SCHED_DEP_DATE")
                if sched_dep_str:
                    stop.scheduled_departure = parse_njt_time(sched_dep_str)
                elif dep_time_str := stop_data.get("DEP_TIME"):
                    stop.scheduled_departure = parse_njt_time(dep_time_str)

            # Populate real-time estimates from TIME/DEP_TIME fields.
            # These have inverted semantics by stop type (see journey.py:1320-1332),
            # but consumers use max(updated_departure, updated_arrival) which handles it.
            time_str = stop_data.get("TIME")
            parsed_time = parse_njt_time(time_str) if time_str else None
            if parsed_time:
                stop.updated_arrival = parsed_time
            dep_time_rt_str = stop_data.get("DEP_TIME")
            parsed_dep = parse_njt_time(dep_time_rt_str) if dep_time_rt_str else None
            if parsed_dep:
                stop.updated_departure = parsed_dep

            # The board's live departure reading for this stop, in NJT's
            # position-dependent semantics. Routed through the collector's
            # normalizer so the TIME/DEP_TIME inversion is resolved in exactly
            # one place rather than re-derived here (DEP_TIME is the live
            # departure at the origin; TIME is the live estimate everywhere
            # else, including the terminal, where DEP_TIME can be a later
            # turnaround that is not this train's departure at all, #1492).
            # has_departed is passed True to ask for the reading itself; whether
            # this stop actually departed is decided by the branches below, which
            # include sequential inference for stops NJT has not yet flagged.
            observed_departure = normalize_njt_stop_times(
                parsed_time,
                parsed_dep,
                is_origin_station=station_code == journey.origin_station_code,
                has_departed=True,
            )["actual_departure"]

            # Update departure status with time validation
            departed = (stop_data.get("DEPARTED") or "").upper() or None
            stop.raw_njt_departed_flag = departed

            # Cancelled stops never physically departed
            is_stop_cancelled = is_njt_stop_cancelled(stop_data.get("STOP_STATUS"))

            if is_stop_cancelled:
                if not stop.has_departed_station:
                    stop.has_departed_station = False
            # Never mark as departed if scheduled departure is in the future
            # This prevents stale NJT data from incorrectly marking future trains as departed
            elif stop.scheduled_departure and stop.scheduled_departure > now:
                stop.has_departed_station = False
                if departed == "YES":
                    logger.debug(
                        "overriding_future_departure_flag",
                        station_code=station_code,
                        train_id=journey.train_id,
                        scheduled_departure=stop.scheduled_departure.isoformat(),
                        njt_flag=departed,
                    )
            elif departed == "YES":
                stop.has_departed_station = True
                # Record the board's live reading, never the timetable. This
                # previously read `stop.scheduled_arrival or
                # stop.scheduled_departure` — the comment intended the live TIME
                # estimate, but `scheduled_arrival` is a different column and is
                # almost always NULL for NJT, so every departed stop was stamped
                # with its scheduled departure and rendered as an on-time
                # departure for a late train (issue #1768).
                stop.actual_departure = resolve_actual_departure(
                    stop.actual_departure, observed_departure, stop.actual_arrival, now
                )
            elif i < max_departed_idx:
                # Sequential inference: a later stop has DEPARTED=YES,
                # so this earlier stop must have departed too.
                stop.has_departed_station = True
                stop.actual_departure = resolve_actual_departure(
                    stop.actual_departure, observed_departure, stop.actual_arrival, now
                )
            else:
                # Not departed — but never revert a stop previously marked
                # as departed (NJT API DEPARTED flag is inconsistent)
                if not stop.has_departed_station:
                    stop.has_departed_station = False

            # Update stop sequence if not set
            if stop.stop_sequence is None:
                stop.stop_sequence = i

            # Update track from embedded data, preferring the departure board's
            # top-level TRACK at the queried station (issue #2190): Penn
            # Station Control posts pre-departure NY Penn tracks on the
            # top-level getTrainSchedule item ~10-15 min before departure while
            # STOPS[0]["TRACK"] is still blank, and discovery polls only every
            # 30 minutes.
            raw_stop_track = stop_data.get("TRACK")
            sanitized_track = (
                sanitized_board_track
                if sanitized_board_track and station_code in board_station_codes
                else (sanitize_track(raw_stop_track) if raw_stop_track else None)
            )
            if sanitized_track and sanitized_track != stop.track:
                old_track = stop.track
                stop.track = sanitized_track
                if not stop.track_assigned_at:
                    stop.track_assigned_at = now_et()
                logger.debug(
                    "station_refresh_track_update",
                    train_id=journey.train_id,
                    station_code=station_code,
                    old_track=old_track,
                    new_track=sanitized_track,
                )

    def _normalize_line_code(self, line_code: str, data_source: str) -> str:
        """Normalize line code to canonical form for deduplication.

        NJT line codes can vary between real-time API and GTFS:
        - Real-time "No Jersey Coast" truncated to "No" (fixed at source, safety net here)
        - API "Raritan Valley" -> "RV", but GTFS maps RARV -> "Ra"
        """
        if data_source == "NJT":
            return NJT_LINE_CANONICALIZATION.get(line_code, line_code)
        return line_code

    @staticmethod
    def _primary_dedup_key(
        train_id: str | None, journey_date: date, data_source: str
    ) -> str | None:
        """Normalized train_id merge key, or None if the id is missing/unreliable."""
        if not train_id or train_id == "Unknown":
            return None
        # Normalize Amtrak IDs: "A2205" → "2205" for matching with GTFS
        if data_source == "AMTRAK":
            train_id = train_id.lstrip("A")
        return f"{train_id}:{journey_date}:{data_source}"

    def _make_dedup_keys(
        self,
        dep: TrainDeparture,
        tolerance_minutes: int = 1,
    ) -> tuple[str | None, list[str]]:
        """Create primary (train_id) and fallback (line+time) dedup keys.

        Args:
            dep: Departure to key.
            tolerance_minutes: Half-width of the fallback-key time bucket.
                Default ±1 min suits realtime/GTFS merging where times are
                expected to agree to the minute. The SCHEDULED-vs-OBSERVED
                safety net (``_dedupe_scheduled_observed_collisions``) uses
                a wider window because NJT republishes scheduled times when
                operations slip, leaving a SCHEDULED row a few minutes off
                its matching OBSERVED row.

        Returns:
            Tuple of (primary_key, fallback_keys) where:
            - primary_key may be None if train_id is missing or unreliable
            - fallback_keys is a list of date + HH:MM-bucketed keys spanning
              the tolerance window in both directions
        """
        primary_key = self._primary_dedup_key(
            dep.train_id, dep.journey_date, dep.data_source
        )

        # Fallback: line + scheduled time with tolerance
        # - Normalize line codes to handle NJT API inconsistencies
        # - Generate keys for the tolerance window to handle schedule drift
        # - Normalize to ET to handle timezone differences between data sources
        # - Include the ET calendar date: the board spans ~26 hours, so a
        #   00:24 train today must not swallow a distinct 00:24 train tomorrow
        line_code = self._normalize_line_code(dep.line.code, dep.data_source)
        scheduled = dep.departure.scheduled_time

        if scheduled:
            scheduled_et = normalize_to_et(scheduled)
            fallback_keys = []
            for minute_offset in range(-tolerance_minutes, tolerance_minutes + 1):
                adj_time = scheduled_et + timedelta(minutes=minute_offset)
                time_str = adj_time.strftime("%Y-%m-%d:%H:%M")
                fallback_keys.append(f"{line_code}:{dep.data_source}:{time_str}")
        else:
            fallback_keys = [f"{line_code}:{dep.data_source}:unknown"]

        return primary_key, fallback_keys

    def _dedupe_scheduled_observed_collisions(
        self,
        departures: list[TrainDeparture],
    ) -> list[TrainDeparture]:
        """Drop SCHEDULED departures that collide with an OBSERVED departure.

        The same physical train can end up with two ``TrainJourney`` rows when
        an upstream collector fails to merge a daily SCHEDULED row into the
        OBSERVED row at discovery time. The known case is NJT publishing a
        different train number (or slightly different destination text) in
        ``getTrainSchedule`` vs the real-time feed, which causes
        ``_find_matching_scheduled_train`` to miss the merge. The two rows
        then have different ``train_id`` values and scheduled times that may
        differ by a few minutes (NJT republishes scheduled times when
        operations slip), so the exact-``train_id`` dedup above doesn't
        catch them and clients render the same train twice (once labeled
        "Train TBD" from the SCHEDULED row, once with the real number).

        Collapse logic: within a ``(journey_date, data_source, line_code)``
        group, if a SCHEDULED row's exact HH:MM falls within ±3 min of any
        OBSERVED row's HH:MM and shares the normalized destination, drop
        it. This is implemented by widening only the OBSERVED-side key set
        (the SCHEDULED side keys on its exact minute) so the effective
        window is exactly ±3 min — symmetric widening would double it. The
        window is wider than the realtime/GTFS merge (±1 min) to catch
        realistic NJT schedule republishes while staying well below
        typical same-line headway, so same-line + same-destination
        collisions are virtually always the same physical train. Pairs of
        two OBSERVED rows are NOT collapsed — they are presumed to be
        genuinely different trains. The destination check guards against
        the rare case where two legitimate trains run on the same line
        within ±3 min to different termini. The ``journey_date`` scope
        keeps an OBSERVED train from suppressing a SCHEDULED train of a
        different service day: ``_make_dedup_keys`` fallback keys carry the
        departure's calendar date, but an after-midnight train filed under
        yesterday's service shares that date with today's trains.
        """
        if len(departures) < 2:
            return departures

        # Widen ONLY the OBSERVED side. The SCHEDULED side uses an exact
        # HH:MM key so the effective collapse window is exactly
        # ±safety_net_tolerance minutes — widening both sides would double
        # it (e.g. OBSERVED ±3 keys [12:27..12:33] would intersect
        # SCHEDULED ±3 keys [12:33..12:39] at 12:33, collapsing trains a
        # full 6 min apart). The wider tolerance vs realtime/GTFS merge
        # (±1 min) accommodates NJT republishing scheduled times when
        # operations slip.
        safety_net_tolerance = 3

        # Build map from (journey_date, fallback key) -> set of normalized
        # OBSERVED destinations claiming that bucket. Date scope keeps an
        # overnight OBSERVED train from colliding with the next day's
        # SCHEDULED slot.
        observed_keys: dict[tuple[date, str], set[str]] = {}
        for dep in departures:
            if dep.observation_type != "OBSERVED":
                continue
            _, fallbacks = self._make_dedup_keys(
                dep, tolerance_minutes=safety_net_tolerance
            )
            dest_token = _destination_prefix(dep.destination)
            for fb in fallbacks:
                observed_keys.setdefault((dep.journey_date, fb), set()).add(dest_token)

        if not observed_keys:
            return departures

        result: list[TrainDeparture] = []
        dropped_train_ids: list[str | None] = []
        for dep in departures:
            if dep.observation_type == "SCHEDULED":
                _, fallbacks = self._make_dedup_keys(dep, tolerance_minutes=0)
                dest_token = _destination_prefix(dep.destination)
                if any(
                    dest_token in observed_keys[(dep.journey_date, fb)]
                    for fb in fallbacks
                    if (dep.journey_date, fb) in observed_keys
                ):
                    dropped_train_ids.append(dep.train_id)
                    continue
            result.append(dep)

        if dropped_train_ids:
            logger.info(
                "scheduled_observed_collision_deduped",
                dropped_count=len(dropped_train_ids),
                dropped_train_ids=dropped_train_ids,
                kept_count=len(result),
            )
        return result

    # Maximum scheduled-departure spread for a real-time row's primary key
    # (train_id + journey_date + data_source) to suppress a static GTFS row.
    # Wide enough for realistic GTFS-vs-API schedule republishes (e.g. NJT's
    # 3-min shift in #1921) while keeping colliding same-day runs under the
    # same train number (e.g. SEPTA 5309P at 08:51 vs 5309 at 09:38, #2087)
    # from suppressing each other.
    PRIMARY_KEY_TIME_TOLERANCE = timedelta(minutes=15)

    def _merge_departures(
        self,
        realtime: list[TrainDeparture],
        gtfs: list[TrainDeparture],
        suppressed_primary_keys: set[str] | None = None,
    ) -> list[TrainDeparture]:
        """Merge real-time and GTFS departures, preferring real-time.

        Deduplication uses two keys:
        1. Primary: normalized train_id + scheduled-time proximity
           (``PRIMARY_KEY_TIME_TOLERANCE``; handles Amtrak A-prefix mismatch
           without letting an earlier colliding same-day run hide a later one)
        2. Fallback: normalized line + time with ±1 minute tolerance

        Cancelled real-time trains suppress their GTFS counterparts, and so
        does any primary key in ``suppressed_primary_keys``: real-time rows the
        caller dropped (a train ending at the board station, issue #1882).
        Only the train_id key is used for those, never line+time: at a
        terminal that would also hide the departing train of the same line
        at the same minute.
        """
        suppressed = suppressed_primary_keys or set()
        # Build indexes from real-time departures (both active and cancelled).
        primary_times: dict[str, list[datetime | None]] = {}
        fallback_keys: set[str] = set()

        for dep in realtime:
            # Widen ONLY the realtime side (±1 min). The GTFS side uses an
            # exact HH:MM key (tolerance_minutes=0) so the effective collision
            # window is ±1 min — widening both sides would double it to ±2 min
            # and suppress distinct trains on 2-min rush-hour headways (#2132).
            primary, fallbacks = self._make_dedup_keys(dep, tolerance_minutes=1)
            if primary:
                primary_times.setdefault(primary, []).append(
                    dep.departure.scheduled_time
                )
            # Add all fallback keys (includes ±1 minute tolerance)
            fallback_keys.update(fallbacks)

        # Start with all real-time trains
        merged = list(realtime)
        gtfs_added = 0

        # Add GTFS trains not matched in real-time
        for gtfs_dep in gtfs:
            primary, fallbacks = self._make_dedup_keys(gtfs_dep, tolerance_minutes=0)
            if gtfs_dep.data_source == "NJT":
                for line_code in NJT_GTFS_ALTERNATE_LINE_CODES.get(
                    gtfs_dep.line.code, ()
                ):
                    alternate = gtfs_dep.model_copy(
                        update={
                            "line": gtfs_dep.line.model_copy(update={"code": line_code})
                        }
                    )
                    _, alt_fallbacks = self._make_dedup_keys(
                        alternate, tolerance_minutes=0
                    )
                    fallbacks += alt_fallbacks

            # Check primary key match (terminating-here suppression is
            # unconditional; real-time matches require scheduled-time proximity
            # so a same-day train_id collision cannot hide a later run, #2087).
            if primary and primary in suppressed:
                continue
            if primary and primary in primary_times:
                gtfs_sched = gtfs_dep.departure.scheduled_time
                if any(
                    rt_sched is None
                    or gtfs_sched is None
                    or abs(safe_datetime_subtract(rt_sched, gtfs_sched))
                    <= self.PRIMARY_KEY_TIME_TOLERANCE
                    for rt_sched in primary_times[primary]
                ):
                    continue

            # Check fallback key match - any of the fallback keys matching is sufficient
            if any(fb in fallback_keys for fb in fallbacks):
                continue

            # No match found - add GTFS train
            merged.append(gtfs_dep)
            gtfs_added += 1

        # Sort by scheduled departure time
        # Use timezone-aware constant for safe comparison with ET-localized times
        merged.sort(key=lambda d: d.departure.scheduled_time or DATETIME_MAX_ET)

        logger.info(
            "departures_merged",
            realtime_count=len(realtime),
            gtfs_added=gtfs_added,
            total=len(merged),
        )

        return merged

    @staticmethod
    def _stale_scheduled_cutoff(
        dep: TrainDeparture,
        current_time: datetime,
    ) -> tuple[datetime, int] | None:
        """Return ``(threshold, threshold_minutes)`` if ``dep`` is a stale
        SCHEDULED train that should be hidden, else ``None``.

        Always preserves:
        - OBSERVED trains (we have real-time data)
        - Cancelled trains (cancellations created from a SCHEDULED row must
          stay visible in the upcoming list until their scheduled time passes)
        - Systems without real-time data (e.g. PATCO)
        """
        if dep.observation_type == "OBSERVED":
            return None
        if dep.is_cancelled:
            return None
        if dep.data_source not in REAL_TIME_DATA_SOURCES:
            return None

        threshold_minutes = SCHEDULED_VISIBILITY_THRESHOLDS.get(
            dep.data_source, DEFAULT_SCHEDULED_VISIBILITY_THRESHOLD_MINUTES
        )
        threshold = current_time + timedelta(minutes=threshold_minutes)
        scheduled_time = dep.departure.scheduled_time
        if scheduled_time and scheduled_time < threshold:
            return threshold, threshold_minutes
        return None

    def _filter_stale_scheduled_trains(
        self,
        departures: list[TrainDeparture],
        current_time: datetime,
    ) -> list[TrainDeparture]:
        """Remove SCHEDULED trains close to departure for real-time systems.

        If a train from a system with real-time discovery (NJT, Amtrak, PATH)
        hasn't been OBSERVED by the time it's about to depart, we don't have
        reliable data to show the user. The train is likely:
        - Not running (cancelled or schedule changed)
        - Not being reported by the real-time API
        - Based on stale/incorrect schedule data

        PATCO is excluded because it has no real-time API - schedule data is
        all we have.

        Args:
            departures: List of departures to filter
            current_time: Current time for threshold calculation

        Returns:
            Filtered list with stale SCHEDULED trains removed
        """
        result = []
        filtered_count = 0
        filtered_by_source: dict[str, int] = {}

        for dep in departures:
            cutoff = self._stale_scheduled_cutoff(dep, current_time)
            if cutoff is not None:
                threshold, threshold_minutes = cutoff
                filtered_count += 1
                filtered_by_source[dep.data_source] = (
                    filtered_by_source.get(dep.data_source, 0) + 1
                )
                logger.debug(
                    "filtering_stale_scheduled_train",
                    train_id=dep.train_id,
                    data_source=dep.data_source,
                    scheduled_time=(
                        dep.departure.scheduled_time.isoformat()
                        if dep.departure.scheduled_time
                        else None
                    ),
                    threshold=threshold.isoformat(),
                    threshold_minutes=threshold_minutes,
                )
                continue

            result.append(dep)

        if filtered_count > 0:
            logger.info(
                "filtered_stale_scheduled_trains",
                count=filtered_count,
                by_source=filtered_by_source,
            )

        return result


async def _background_refresh_station(
    service: "DepartureService",
    station_code: str,
    target_date: date,
    skip_individual_refresh: bool,
    hide_departed: bool,
) -> None:
    """Run NJT station JIT refresh in the background with its own DB session.

    Errors are logged but never propagated — the caller already served
    whatever data was in the DB, matching the existing graceful-degradation
    behavior when JIT fails.

    Acquires _background_refresh_semaphore so concurrent refreshes can't
    monopolize the DB connection pool during NJT slowdowns.
    """
    try:
        async with _background_refresh_semaphore:
            async with get_session() as db:
                await service._ensure_fresh_station_data(
                    db,
                    station_code,
                    target_date,
                    skip_individual_refresh,
                    hide_departed,
                )
        logger.info("background_jit_refresh_complete", station_code=station_code)
    except Exception as e:
        logger.warning(
            "background_jit_refresh_failed",
            station_code=station_code,
            error=str(e) or repr(e),
            error_type=type(e).__name__,
        )
