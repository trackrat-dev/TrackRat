"""
GTFS Static Schedule Service for TrackRat.

Handles downloading, parsing, and querying GTFS static schedule data
for displaying train schedules on future days.
"""

import csv
import io
import re
import traceback
import zipfile
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from enum import Enum
from typing import Any

import httpx
from sqlalchemy import and_, delete, exists, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from structlog import get_logger

from trackrat.collectors.path.segment_times import (
    clear_cache as clear_path_segment_times,
)
from trackrat.config.route_topology import NJT_BERGEN_COUNTY, NJT_MAIN_LINE
from trackrat.config.stations import (
    data_sources_for_station,
    expand_station_codes,
    get_bart_route_info,
    get_lirr_route_info,
    get_mbta_route_info,
    get_metra_route_info,
    get_mnr_route_info,
    get_patco_route_info,
    get_path_route_info,
    get_septa_metro_route_info,
    get_septa_rr_route_info,
    get_station_name,
    get_subway_route_info,
    get_wmata_route_info,
    map_gtfs_stop_to_station_code,
)
from trackrat.models.api import (
    DataFreshness,
    DeparturesResponse,
    LineInfo,
    RawStopStatus,
    RouteInfo,
    SimpleStationInfo,
    StationInfo,
    StopDetails,
    TrainDeparture,
    TrainDetails,
    TrainPosition,
)
from trackrat.models.database import (
    GTFSCalendar,
    GTFSCalendarDate,
    GTFSFeedInfo,
    GTFSRoute,
    GTFSStopTime,
    GTFSTrip,
    JourneyStop,
    TrainJourney,
)
from trackrat.utils.sanitize import bounded_text, sanitize_track, validate_track
from trackrat.utils.time import (
    DATETIME_MAX_ET,
    ET,
    PROVIDER_TIMEZONE,
    now_et,
)

logger = get_logger(__name__)

# GTFS Feed URLs
GTFS_FEED_URLS = {
    "NJT": "https://content.njtransit.com/public/developers-resources/rail_data.zip",
    "AMTRAK": "https://content.amtrak.com/content/gtfs/GTFS.zip",
    "PATH": "http://data.trilliumtransit.com/gtfs/path-nj-us/path-nj-us.zip",
    "PATCO": "https://rapid.nationalrtap.org/GTFSFileManagement/UserUploadFiles/13562/PATCO_GTFS.zip",
    "LIRR": "https://rrgtfsfeeds.s3.amazonaws.com/gtfslirr.zip",
    "MNR": "https://rrgtfsfeeds.s3.amazonaws.com/gtfsmnr.zip",
    "SUBWAY": "https://rrgtfsfeeds.s3.amazonaws.com/gtfs_supplemented.zip",
    "METRA": "https://schedules.metrarail.com/gtfs/schedule.zip",
    "WMATA": "https://api.wmata.com/gtfs/rail-gtfs-static.zip",
    "BART": "https://www.bart.gov/dev/schedules/google_transit.zip",
    "MBTA": "https://cdn.mbta.com/MBTA_GTFS.zip",
    "SEPTA_RR": "https://www3.septa.org/developer/google_rail.zip",
    "SEPTA_METRO": "https://www3.septa.org/developer/google_bus.zip",
}

# Sources whose GTFS bundle contains routes we do not ingest. SEPTA's
# google_bus.zip carries all 131 bus routes alongside the Metro rail network;
# we keep only route_type 0 (trolley/light-rail) and 1 (subway). Filtering at
# the route level cascades to trips and stop_times.
GTFS_ROUTE_TYPE_FILTER: dict[str, frozenset[str]] = {
    "SEPTA_METRO": frozenset({"0", "1"}),
}

# Sources whose trips.txt carries the rider-facing train number in block_id
# rather than trip_short_name, keyed to the route types where that holds. NJT
# publishes no trip_short_name and digit-free headsigns, so without this every
# NJT GTFS trip took its internal trip_id as its train number: GTFS rows never
# matched their real-time train by number and showed as "Train TBD" twins, and
# Live Activity materialized permanent ghost rows under the trip_id (issue
# #1839). Commuter-rail blocks (route_type 2) are the train number; light-rail
# blocks are vehicle numbers, and bus substitutions ("PJBUS", "GBUS707") are
# not numeric.
GTFS_BLOCK_ID_TRAIN_NUMBER_ROUTE_TYPES: dict[str, frozenset[str]] = {
    "NJT": frozenset({"2"}),
}

# Data sources whose upstream GTFS feed ships an already-expired service
# calendar (its ``end_date`` is in the past) but whose weekly service pattern is
# still broadly accurate. For these, ``get_active_service_ids`` ignores the
# calendar ``end_date`` bound so the frozen weekly schedule keeps rolling
# forward (the day-of-week match still applies). Without this the source
# contributes zero scheduled departures, leaving trip search / departure boards
# to rely solely on the sparse real-time feed — which produced empty PATH
# transfer results on low-frequency nights (issue #1419). PATH's Trillium feed
# expired 2026-06-01. Scoped deliberately: holiday exceptions (calendar_dates)
# and long-term schedule drift are NOT corrected by this.
#
# Also read by :attr:`GTFSFeedStatus.is_lapsed`, which must not report these
# sources as lapsed: an expired calendar is their accepted steady state, not a
# fault, and a permanent finding on every deployment would train operators to
# ignore the check (issue #1634). Adding a source here therefore also opts it
# out of the lapse alert — confirm that is intended.
GTFS_EXPIRY_EXEMPT_SOURCES: frozenset[str] = frozenset({"PATH"})

# Minimum hours between feed downloads (rate limiting).
#
# Deliberately under 24 even though the refresh cron fires daily. At 24 the
# limit raced its own scheduler: the job runs at 03:00 ET, so a source stamped
# at 03:00:0N one night measured 23.99h the next and skipped itself, then
# refreshed the night after — every source alternated refreshed/skipped, which
# is exactly what production showed for the whole of issue #1646's window. The
# daily cron is what actually bounds download frequency; this constant only
# needs to stop a same-day repeat (e.g. a startup force-check plus the cron).
GTFS_DOWNLOAD_INTERVAL_HOURS = 20

# A feed whose last successful parse is older than this is reported as stale by
# ``GTFSService.get_feed_statuses`` — logged at ERROR by the nightly refresh and
# surfaced on /health. Set above the daily cadence so a single missed night is
# tolerated and only a genuinely stuck source alarms (issue #1646).
GTFS_STALE_FEED_HOURS = 48

# Trip ids per DELETE when clearing a source's stop_times. One bind parameter
# is sent per id and asyncpg hard-caps a statement at 32767 parameters —
# SUBWAY (~82k trips) and MNR (~35k) blew past it, so every refresh after the
# initial load crashed before parsing and their served static schedules froze
# until the stale calendar expired (issue #1588). Chunking also keeps each
# DELETE comfortably inside the engine's statement_timeout (SUBWAY has ~2.4M
# stop_times rows).
GTFS_CLEAR_CHUNK_SIZE = 10_000

# Bounds for exception text that gets logged or persisted to
# GTFSFeedInfo.error_message. A SQLAlchemy statement error embeds the full SQL
# (every rendered placeholder) in str(exc) — ~650 KB for the failure above —
# which exceeded the logging pipeline's entry-size cap, so the nightly
# failures produced no log entries at all (issue #1588).
GTFS_ERROR_MESSAGE_MAX_CHARS = 2_000
GTFS_TRACEBACK_MAX_CHARS = 4_000

# Default line colors when not provided in GTFS
DEFAULT_LINE_COLORS = {
    "NJT": "#003DA5",  # NJ Transit blue
    "AMTRAK": "#004B87",  # Amtrak blue
    "PATH": "#0039A6",  # PATH blue
    "PATCO": "#BC0035",  # PATCO red
    "LIRR": "#0039A6",  # LIRR blue (MTA blue)
    "MNR": "#0039A6",  # Metro-North blue (MTA blue)
    "SUBWAY": "#0039A6",  # NYC Subway blue (MTA blue)
    "METRA": "#00558A",  # Metra blue
    "WMATA": "#004E8C",  # WMATA blue
    "BART": "#009BDA",  # BART blue
    "MBTA": "#80276C",  # MBTA purple
    "SEPTA_RR": "#4F758B",  # SEPTA Regional Rail blue
    "SEPTA_METRO": "#F26100",  # SEPTA Metro (Broad St orange as neutral default)
}

# NJT GTFS route_short_name to line code mapping
# Maps GTFS route abbreviations to the 2-char codes used by the NJT real-time API
# (the API's LINE field) and route_topology.py.
NJT_LINE_CODE_MAPPING = {
    # Northeast Corridor
    "NEC": "NE",
    # North Jersey Coast Line
    "NJCL": "NC",
    "NJCLL": "NC",
    # Morris & Essex Line (Morristown, Dover) — distinct from Montclair-Boonton "MO"
    "MNE": "ME",
    # Gladstone Branch (part of Morris & Essex)
    "MNEG": "GL",
    # Montclair-Boonton Line
    "BNTN": "MO",
    "BNTNM": "MO",
    # Main/Bergen County Line
    "MNBN": "MA",
    "MNBNP": "MA",
    # Pascack Valley Line
    "PASC": "PV",
    # Raritan Valley Line
    "RARV": "RV",
    # Atlantic City Rail Line
    "ATLC": "AC",
    # Princeton Shuttle (Dinky)
    "PRIN": "PR",
}

# Stations served exclusively by the NJT Bergen County Line (not Main Line).
# NJT's static GTFS bundle publishes both Main Line and Bergen County Line
# under a single route (MNBN -> "MA", and Port Jervis MNBNP -> "MA"), with no
# separate "BE" route. Checking whether a trip stops at any Bergen-only station
# disambiguates Bergen County trips ("BE") from Main Line trips ("MA") for
# line-scoped queries and departure/detail labeling (issue #2093).
NJT_BERGEN_ONLY_STATIONS: frozenset[str] = frozenset(
    NJT_BERGEN_COUNTY.stations
) - frozenset(NJT_MAIN_LINE.stations)

_ROUTE_INFO_RESOLVERS = {
    "PATH": get_path_route_info,
    "PATCO": get_patco_route_info,
    "LIRR": get_lirr_route_info,
    "MNR": get_mnr_route_info,
    "SUBWAY": get_subway_route_info,
    "METRA": get_metra_route_info,
    "WMATA": get_wmata_route_info,
    "BART": get_bart_route_info,
    "MBTA": get_mbta_route_info,
    "SEPTA_RR": get_septa_rr_route_info,
    "SEPTA_METRO": get_septa_metro_route_info,
}

_FALLBACK_LINE_CODES = {
    "PATH": "PATH",
    "PATCO": "PATCO",
    "LIRR": "LIRR",
    "MNR": "MNR",
    "WMATA": "WMATA",
}

_FALLBACK_LINE_NAMES = {
    "PATCO": "PATCO Speedline",
    "MNR": "Metro-North",
    "WMATA": "DC Metro",
    "SEPTA_RR": "SEPTA",
    "SEPTA_METRO": "SEPTA",
}

# Sources whose discovery upgrades a SCHEDULED journey to OBSERVED *in place*,
# matched on the unique_train_journey key (train_id, journey_date, data_source).
# Only these can have a row materialized from GTFS at Live Activity registration:
# their real-time collectors adopt that exact row. GTFS-RT systems (subway, LIRR,
# MNR, BART, MBTA, Metra, PATH, WMATA) mint their own train_ids and would create a
# *separate* OBSERVED row, orphaning the materialized one (issue #1298 follow-up).
MATERIALIZE_SCHEDULED_SOURCES = {"NJT", "AMTRAK"}

_NYCT_REALTIME_TRIP_SUFFIX_RE = re.compile(r"(?:^|_)(-?\d+_[^_]+)$")


def _subway_realtime_trip_id(gtfs_trip_id: str) -> str | None:
    """Extract the NYCT real-time trip key from a static or real-time trip ID.

    The supplemented static feed prefixes the real-time key with service data,
    for example ``L0S2-1-3038-S91_077500_1..N03X053`` while GTFS-RT sends
    ``077500_1..N03X053``. Matching the normalized suffix lets the Subway
    collector use the real static trip extent instead of inventing terminals.
    """
    match = _NYCT_REALTIME_TRIP_SUFFIX_RE.search(gtfs_trip_id)
    return match.group(1) if match else None


def _lirr_train_id_from_gtfs(train_id_or_trip_id: str) -> str:
    """Convert LIRR GTFS train number or trip_id to the L-prefixed real-time format.

    LIRR real-time collector generates train IDs as "L{number}" (e.g., "L181").
    GTFS stores the bare number in trip_short_name (e.g., "181") or uses
    trip_id formats:
    - GO-prefix:    "GO103_25_181"       -> 3rd segment is train number
    - Date-suffix:  "7597_2026-02-22"    -> 1st segment is train number

    Args:
        train_id_or_trip_id: Either a bare number ("181") or GTFS trip_id.

    Returns:
        L-prefixed train ID (e.g., "L181").
    """
    if train_id_or_trip_id.startswith("L"):
        return train_id_or_trip_id
    if train_id_or_trip_id.isdigit():
        return f"L{train_id_or_trip_id}"
    parts = train_id_or_trip_id.split("_")
    # Date-suffix format: "7597_2026-02-22" -> train number is 1st segment
    if len(parts) == 2 and "-" in parts[1]:
        return f"L{parts[0]}"
    # GO-prefix format: "GO103_25_181" -> train number is 3rd segment
    if len(parts) >= 3:
        return f"L{parts[2]}"
    # Fallback: prefix as-is
    return f"L{train_id_or_trip_id}"


def _strip_source_prefix(train_id: str, source: str) -> str:
    """Strip transit-system display prefix from train_id for GTFS lookup.

    Display prefixes are added in departure listings to avoid ID collisions
    between systems. This reverses that for GTFS database lookup.

    Examples:
        ("A112", "AMTRAK") -> "112"
        ("L181", "LIRR") -> "181"
        ("M671", "MNR") -> "671"
        ("S1-AFA25GEN-...", "SUBWAY") -> "AFA25GEN-..."
    """
    if source == "AMTRAK" and train_id.startswith("A") and train_id[1:].isdigit():
        return train_id[1:]
    if source == "LIRR" and train_id.startswith("L") and train_id[1:].isdigit():
        return train_id[1:]
    # MNR train numbers can carry letters ("MB1456" -> "B1456")
    if source == "MNR" and train_id.startswith("M"):
        return train_id[1:]
    if source == "METRA" and train_id.startswith("MT") and train_id[2:].isdigit():
        return train_id[2:]
    if source == "SUBWAY" and train_id.startswith("S"):
        dash_idx = train_id.find("-")
        if dash_idx != -1:
            return train_id[dash_idx + 1 :]
    return train_id


def _extract_lirr_train_number(gtfs_trip_id: str) -> str | None:
    """Extract LIRR train number from a date-suffix GTFS-RT trip_id.

    LIRR GTFS-RT uses trip_ids like "6817_2026-02-24" for trains not matching
    the current GTFS static schedule's trip_ids (which use "GO103_25_6817").
    The train number (first segment) matches trip_short_name in GTFS static.

    Args:
        gtfs_trip_id: GTFS-RT trip_id string.

    Returns:
        Train number string (e.g., "6817") if date-suffix format detected,
        None otherwise.
    """
    parts = gtfs_trip_id.split("_")
    if len(parts) == 2 and "-" in parts[1] and parts[0].isdigit():
        return parts[0]
    return None


class GTFSRefreshOutcome(Enum):
    """Why a :meth:`GTFSService.refresh_feed` call ended the way it did.

    ``refresh_feed`` used to return a bare ``bool``, which collapsed six
    distinct outcomes into ``False``: an unknown source, a rate-limited skip, a
    missing WMATA key, a download failure and a parse failure all surfaced
    downstream as nothing more than ``{source}_refreshed: false``. That is what
    let the SUBWAY/MNR parse failures run unnoticed for thirteen nights — a
    real failure was indistinguishable from the routine nightly skip that every
    healthy source also reported (issue #1646).
    """

    REFRESHED = "refreshed"
    SKIPPED_RATE_LIMITED = "skipped_rate_limited"
    SKIPPED_NO_API_KEY = "skipped_no_api_key"
    SKIPPED_NOT_YET_ACTIVE = "skipped_not_yet_active"
    FAILED_UNKNOWN_SOURCE = "failed_unknown_source"
    FAILED_DOWNLOAD = "failed_download"
    FAILED_PROCESS = "failed_process"

    @property
    def refreshed(self) -> bool:
        """True only when the feed was actually downloaded and parsed.

        Call sites must use this rather than testing the outcome itself: every
        enum member is truthy, so a bare ``if await refresh_feed(...)`` would
        silently read as success on the failure paths.
        """
        return self is GTFSRefreshOutcome.REFRESHED

    @property
    def is_failure(self) -> bool:
        """True when the refresh did not happen *because something broke*.

        The deliberate skips are excluded: being rate limited, having no WMATA
        key configured, or declining a bundle that has not taken effect yet, is
        expected operation and must not raise an alarm.
        """
        return self in (
            GTFSRefreshOutcome.FAILED_UNKNOWN_SOURCE,
            GTFSRefreshOutcome.FAILED_DOWNLOAD,
            GTFSRefreshOutcome.FAILED_PROCESS,
        )


@dataclass(frozen=True)
class GTFSFeedStatus:
    """Freshness of one source's stored GTFS static feed.

    Reads the durable record in ``gtfs_feed_info``, which survives even when a
    failure's log entry does not. Nothing read that table before this — the one
    diagnostic that outlived every night of issue #1646 was unreachable without
    direct database access.
    """

    data_source: str
    last_successful_parse_at: datetime | None
    age_hours: float | None
    trip_count: int | None
    error_message: str | None
    feed_end_date: date | None = None
    days_until_feed_end: int | None = None
    feed_start_date: date | None = None
    days_until_feed_start: int | None = None

    @property
    def is_stale(self) -> bool:
        """True if this source has no usable static schedule behind it.

        A source that has never parsed successfully is stale regardless of age
        — there is no feed at all, which is strictly worse than an old one.
        """
        return self.age_hours is None or self.age_hours > GTFS_STALE_FEED_HOURS

    @property
    def is_lapsed(self) -> bool:
        """True if the parsed bundle's own service period has already ended.

        Orthogonal to :attr:`is_stale`, and not implied by it. Staleness asks
        "when did we last download a feed"; this asks "does the feed we did
        download still describe service". A source re-downloading its bundle
        every night reports ``age_hours`` of a few hours — perfectly fresh —
        while the calendar inside it expired last week and every trip it
        generates is fabricated from a dead timetable.

        That is the dominant failure mode for a schedule-first source (PATCO,
        SEPTA Metro), where the static bundle is not a backstop for real-time
        data but the only thing being served, and it fails silently: departures
        keep appearing, so no coverage or emptiness check notices (issue #1634).

        ``feed_end_date`` is the ``max`` over the retained services' calendar
        ``end_date``s and their ``calendar_dates.txt`` addition dates (so a
        calendar_dates-only feed such as NJT gets a real bound too). GTFS
        defines both as inclusive, so a bundle ending today is still valid. A
        ``None`` end date — a row written before this derivation existed, or a
        bundle with no calendar data for its retained trips — reads as
        unknown, deliberately not treated as lapsed.

        ``GTFS_EXPIRY_EXEMPT_SOURCES`` are excluded. For those an expired
        calendar is not a failure but the documented steady state:
        :meth:`GTFSService.get_active_service_ids` already drops the
        ``end_date`` bound for them so the frozen weekly pattern keeps
        applying (PATH's Trillium feed expired 2026-06-01, issue #1419).
        Reporting them lapsed would put a permanent, un-clearable finding on
        every deployment — the exact way a real signal gets tuned out. The
        underlying ``feed_end_date`` / ``days_until_feed_end`` are still
        reported for them, so the expiry stays visible; only the verdict is
        withheld.
        """
        if self.data_source in GTFS_EXPIRY_EXEMPT_SOURCES:
            return False
        return self.days_until_feed_end is not None and self.days_until_feed_end < 0

    @property
    def is_not_yet_active(self) -> bool:
        """True if the parsed bundle's service period has not started yet.

        The mirror image of :attr:`is_lapsed`, and the half that had no signal
        at all: agencies publish the next bundle *before* it takes effect, so a
        feed can be freshly downloaded, internally valid and weeks from expiry
        while describing no service whatsoever for today.

        SEPTA did exactly this. The bundle adopted on 2026-08-08 was
        ``feed_version v202608090`` with every ``calendar.txt`` row starting
        ``20260809``; Regional Rail served zero departures for a day and a half
        and Metro lost every timetable-only line, while ``/health`` reported
        ``healthy``, ``lapsed_sources: []`` and ``days_until_feed_end: 22``
        (issue #1770). Nothing in the freshness or lapse checks can see this:
        the feed is neither old nor expired, it simply has not begun.

        ``feed_start_date`` is the ``min`` over the retained services'
        calendar ``start_date``s and their ``calendar_dates.txt`` addition
        dates, mirroring how ``feed_end_date`` takes the ``max``. Additions
        count because :meth:`GTFSService.get_active_service_ids` activates an
        addition-dated service with no start-date constraint — a bundle
        bridged by additions before its calendar window opens genuinely serves
        those days and must not read as pending. GTFS defines ``start_date``
        as inclusive, so a bundle starting today is active and only a strictly
        future date counts. A ``None`` start date reads as unknown,
        deliberately not treated as pending, the same way :attr:`is_lapsed`
        treats a missing end date.

        ``GTFS_EXPIRY_EXEMPT_SOURCES`` is deliberately *not* consulted here.
        That exemption exists because those feeds' calendars have already
        expired, which puts their ``start_date`` firmly in the past — they can
        never trip this check, so excluding them would only hide a real future
        regression behind a permanent carve-out.
        """
        return self.days_until_feed_start is not None and self.days_until_feed_start > 0


@dataclass(frozen=True)
class GTFSBundleServiceStatus:
    """Whether a prospective bundle describes service that has already begun.

    Produced by :meth:`GTFSService._bundle_service_status` from the downloaded
    zip alone, before anything is stored. ``in_force`` is three-valued:

    - ``True`` — some retained service is running by today: a ``calendar.txt``
      window covers today, or a ``calendar_dates.txt`` addition falls on or
      before today.
    - ``False`` — the bundle declares service windows but none has begun;
      adopting it would serve nothing until ``service_begins_on``. Only this
      verdict *with a future ``service_begins_on``* declines: all-expired
      (``service_begins_on=None``) is a lapse problem, not an early
      publication, and fails open.
    - ``None`` — unknown: the bundle publishes neither calendar file (NJT), no
      retained row carries dates, or the archive is unreadable.

    ``service_begins_on`` is the earliest retained start or addition date
    strictly after today — for a bundle not in force, the day it would begin
    serving if adopted — or ``None`` when the bundle names no future service.
    """

    in_force: bool | None
    service_begins_on: date | None


def _service_window_verdict(
    calendar_windows: Iterable[tuple[date, date]],
    addition_dates: Iterable[date],
    today: date,
) -> tuple[bool, date | None]:
    """Decide, per service, whether service has begun and when it next starts.

    The single definition of "has this bundle's service begun?", shared by the
    two places that have to answer it from different inputs:
    :meth:`GTFSService._bundle_service_status` reads the windows out of a
    downloaded zip before anything is stored, and
    :meth:`GTFSService._parse_and_store_gtfs` reads them back out of the rows it
    just stored. Both must answer identically — the guard declines a bundle on
    one answer and ``/health`` reports a source pending on the other, so a
    disagreement is a source that is either declined without being reported or
    adopted dark without being noticed (issue #1799).

    Returns ``(begun, earliest_future_start)``:

    - ``begun`` — a window covers today (``start <= today <= end``, both
      inclusive per GTFS) or an addition falls on or before today.
    - ``earliest_future_start`` — the earliest window start or addition date
      strictly after today, or ``None`` when nothing is scheduled to start.

    The two are independent, not exclusive: a bundle in force today can also
    name a later start, and an all-expired bundle is neither begun nor future
    (``(False, None)``) — a lapse, which ``is_lapsed`` owns.

    Deliberately *not* a "does it serve today?" test. Day-of-week bits and
    exact-date matching are what :meth:`GTFSService.get_active_service_ids`
    applies to pick today's trips; applying them here would make every Sunday
    on a weekday-only calendar, and every gap between ``calendar_dates``
    additions, read as a feed that has not started yet. A start date answers
    when the timetable came into effect, not whether it runs a train today.
    """
    begun = False
    future: list[date] = []

    for start, end in calendar_windows:
        if start <= today <= end:
            begun = True
        elif start > today:
            future.append(start)

    for added_on in addition_dates:
        if added_on <= today:
            begun = True
        else:
            future.append(added_on)

    return begun, (min(future) if future else None)


def _gtfs_csv_rows(f: Any) -> Iterator[dict[str, str]]:
    """Iterate a GTFS CSV file as dicts with whitespace-stripped keys/values.

    Some feeds (e.g. Metra's static schedule) use ", " rather than "," as
    the field separator. csv.DictReader splits only on the literal comma,
    so every header/value after the first column keeps a leading space
    (e.g. fieldname " trip_id" instead of "trip_id"), which makes every
    row.get("trip_id") lookup silently miss. Stripping both keys and
    values here is a no-op for well-formed feeds and fixes the malformed
    ones.
    """
    reader = csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig"))
    for row in reader:
        yield {
            (k.strip() if k else k): (v.strip() if isinstance(v, str) else v)
            for k, v in row.items()
        }


class GTFSService:
    """Service for managing GTFS static schedule data."""

    # In-memory cache for active service IDs. Keyed by (data_source, date).
    # Service IDs don't change intra-day, so caching eliminates ~2 DB queries
    # per (source, date) pair on every departure call.
    _service_id_cache: dict[tuple[str, date], set[str]] = {}

    # Keys for which the "no active services" warning has already fired today,
    # so a broken feed logs once per (source, date) instead of every call.
    _empty_service_warned: set[tuple[str, date]] = set()

    def __init__(self, timeout: float = 120.0):
        """Initialize the GTFS service.

        Args:
            timeout: HTTP request timeout in seconds (GTFS files can be large)
        """
        self.timeout = timeout
        # Static Subway trip IDs carry a service prefix that GTFS-RT omits.
        # Build one normalized index per active service set instead of issuing
        # an unindexed suffix query for every one of ~500 trips each cycle.
        # None marks an ambiguous normalized ID and must never be selected.
        self._subway_rt_trip_id_cache: dict[
            tuple[date, frozenset[str]], dict[str, int | None]
        ] = {}

    def clear_subway_realtime_trip_cache(self) -> None:
        """Discard the per-collection Subway static-trip index."""
        self._subway_rt_trip_id_cache.clear()

    async def refresh_feed(
        self,
        db: AsyncSession,
        data_source: str,
        force: bool = False,
    ) -> GTFSRefreshOutcome:
        """Download and parse GTFS feed for a data source.

        Args:
            db: Database session
            data_source: "NJT" or "AMTRAK"
            force: If True, skip the rate limit check

        Returns:
            The :class:`GTFSRefreshOutcome` naming what happened. Callers must
            branch on ``.refreshed`` / ``.is_failure`` rather than on the
            returned value's truthiness — see the enum's docstring for why a
            plain bool here hid issue #1646.
        """
        if data_source not in GTFS_FEED_URLS:
            logger.error("Unknown GTFS data source", data_source=data_source)
            return GTFSRefreshOutcome.FAILED_UNKNOWN_SOURCE

        # Check rate limit
        feed_info = await self._get_or_create_feed_info(db, data_source)

        if not force and feed_info.last_downloaded_at:
            hours_since_download = (
                now_et() - feed_info.last_downloaded_at
            ).total_seconds() / 3600
            if hours_since_download < GTFS_DOWNLOAD_INTERVAL_HOURS:
                logger.info(
                    "Skipping GTFS download - rate limited",
                    data_source=data_source,
                    hours_since_download=round(hours_since_download, 1),
                    next_allowed_in_hours=round(
                        GTFS_DOWNLOAD_INTERVAL_HOURS - hours_since_download, 1
                    ),
                )
                return GTFSRefreshOutcome.SKIPPED_RATE_LIMITED

        url = GTFS_FEED_URLS[data_source]
        logger.info("Downloading GTFS feed", data_source=data_source, url=url)

        try:
            # Download the GTFS zip file
            # WMATA requires API key header for GTFS feed access
            headers: dict[str, str] = {}
            if data_source == "WMATA":
                from trackrat.settings import get_settings

                wmata_key = get_settings().wmata_api_key
                if wmata_key:
                    headers["api_key"] = wmata_key
                else:
                    logger.warning("WMATA GTFS download skipped: no API key configured")
                    return GTFSRefreshOutcome.SKIPPED_NO_API_KEY

            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.get(url, headers=headers, follow_redirects=True)
                response.raise_for_status()
                zip_data = response.content

            # A retired feed URL tends to redirect to an HTML page served 200,
            # which `raise_for_status` accepts. Reject it as a download failure
            # naming what actually arrived, instead of an opaque BadZipFile
            # from the parse (issue #1986: MTA moved the LIRR/MNR bundles and
            # the old URLs began serving the mta.info homepage).
            if not zipfile.is_zipfile(io.BytesIO(zip_data)):
                return await self._record_refresh_failure(
                    db,
                    data_source,
                    "download",
                    ValueError(
                        f"GTFS download is not a zip archive: "
                        f"final_url={response.url} "
                        f"content_type={response.headers.get('content-type')} "
                        f"bytes={len(zip_data)}"
                    ),
                )

            # Update download timestamp
            feed_info.last_downloaded_at = now_et()
            await db.flush()

            # Decline a bundle whose service has not begun yet, when a usable
            # bundle is already stored.
            #
            # Agencies publish the next bundle before it takes effect, and
            # storing one is destructive: `_parse_and_store_gtfs` clears the
            # source's existing rows first. Adopting an early publication
            # therefore deletes the timetable currently in force and replaces it
            # with one describing no service for today, so the source serves
            # nothing until the start date arrives — while looking freshly
            # parsed and weeks from expiry.
            #
            # SEPTA published `v202608090` (every calendar row starting
            # 20260809) on 2026-08-08. Production had no prior SEPTA bundle so
            # nothing was lost, but any deployment already holding one would
            # have gone dark; SEPTA publishes weekly, so this recurs whenever
            # they publish early (issue #1769).
            #
            # "Has not begun" is a per-service verdict, not min(start_date):
            # expired historical calendar rows and rows belonging to filtered-
            # out routes (SEPTA's bus network) would make the minimum read as
            # past while every retained service is still future, and a bundle
            # whose calendar window opens tomorrow can legitimately serve today
            # through calendar_dates additions. `_bundle_service_status` walks
            # the retained services; unknown fails open and adopts.
            #
            # The decline also requires the *stored* bundle to be usable —
            # expiry-exempt, or with a feed_end_date that has not passed. A
            # lapsed stored bundle serves nothing either, so declining its
            # replacement would keep the source dark and gamble adoption on the
            # start-date morning's download; the future bundle at least heals
            # itself the day its service begins, so it is adopted with a
            # distinct warning instead.
            #
            # Declining is safe to repeat: `last_downloaded_at` is still stamped
            # above, so the rate limit holds and the daily refresh simply tries
            # again — adopting the bundle once it is in force. The stored feed's
            # `age_hours` keeps climbing in the meantime, which is accurate: the
            # deployment *is* serving an older bundle, and that is the honest
            # signal to surface rather than suppress. It has a cost: past
            # GTFS_STALE_FEED_HOURS (48h), an agency publishing three or more
            # days early escalates the nightly summary to error via
            # `stale_sources` and degrades /health until the start date arrives.
            # That is deliberate — the deployment really is running on an aging
            # bundle it cannot replace yet, and `declined_sources` on the same
            # log line says why.
            #
            # `today` is the Eastern date for every source, deliberately —
            # the same clock the serving path uses: `get_active_service_ids`
            # is asked for the ET date regardless of agency timezone
            # (services/departure.py), so a bundle whose window opens on ET
            # date D is served from ET midnight of D. Judging it by the
            # provider's local date would decline it for the first hours of
            # that ET day (BART: three), delaying adoption past the moment
            # serving would already use it. The mirror check in
            # get_feed_statuses dates by ET for the same reason.
            # An all-expired bundle (in_force False but no future service
            # named) is deliberately NOT declined: that is a lapse problem the
            # lapse detection owns, not an early publication — and PATH's
            # permanently-expired exempt feed must stay refreshable, or a
            # decline loop would pin it to its first stored copy forever.
            today = now_et().date()
            bundle = self._bundle_service_status(zip_data, data_source, today)
            if bundle.in_force is False and bundle.service_begins_on is not None:
                begins_on = bundle.service_begins_on.isoformat()
                days_until_start = (bundle.service_begins_on - today).days
                stored_is_usable = data_source in GTFS_EXPIRY_EXEMPT_SOURCES or (
                    feed_info.feed_end_date is not None
                    and feed_info.feed_end_date >= today
                )
                if feed_info.last_successful_parse_at is not None:
                    if stored_is_usable:
                        logger.warning(
                            "gtfs_refresh_declined_not_yet_active",
                            data_source=data_source,
                            service_begins_on=begins_on,
                            days_until_start=days_until_start,
                        )
                        await db.commit()
                        return GTFSRefreshOutcome.SKIPPED_NOT_YET_ACTIVE

                    # The stored bundle has lapsed: both bundles describe no
                    # service today, but the future one at least starts serving
                    # on its own once its start date arrives, while declining
                    # it makes recovery depend on that morning's download
                    # succeeding. Adopt the self-healing option and say so.
                    logger.warning(
                        "gtfs_adopting_future_bundle_over_lapsed",
                        data_source=data_source,
                        service_begins_on=begins_on,
                        days_until_start=days_until_start,
                        stored_feed_end_date=(
                            feed_info.feed_end_date.isoformat()
                            if feed_info.feed_end_date
                            else None
                        ),
                    )
                else:
                    # Nothing stored to fall back on — a first-ever download
                    # for this source. Take it, because an unusable bundle
                    # still beats no bundle once its start date arrives, but
                    # say so loudly: the source serves nothing until then, and
                    # this is the one path that reaches the dark state the
                    # guard above prevents. The detection side of it is issue
                    # #1770.
                    logger.error(
                        "gtfs_first_bundle_not_yet_active",
                        data_source=data_source,
                        service_begins_on=begins_on,
                        days_until_start=days_until_start,
                    )

            # Parse and store the data
            # Same `today` the guard above decided on. A refresh that straddles
            # ET midnight would otherwise let the guard rule on day N and the
            # stats derive against day N+1 — the split verdict
            # `_service_window_verdict` exists to prevent.
            stats = await self._parse_and_store_gtfs(
                db, data_source, zip_data, today=today
            )

            # Update feed info with stats
            feed_info.last_successful_parse_at = now_et()
            feed_info.route_count = stats.get("routes", 0)
            feed_info.trip_count = stats.get("trips", 0)
            feed_info.stop_time_count = stats.get("stop_times", 0)
            feed_info.feed_start_date = stats.get("start_date")
            feed_info.feed_end_date = stats.get("end_date")
            feed_info.error_message = None

            await db.commit()

            # Invalidate service ID cache for this data source
            # (calendar data may have changed)
            GTFSService._service_id_cache = {
                k: v
                for k, v in GTFSService._service_id_cache.items()
                if k[0] != data_source
            }
            GTFSService._empty_service_warned = {
                k for k in GTFSService._empty_service_warned if k[0] != data_source
            }
            if data_source == "SUBWAY":
                self.clear_subway_realtime_trip_cache()
            if data_source == "PATH":
                # Segment times are derived from these stop_times; drop the
                # cached copy so the collector reloads from the new bundle.
                clear_path_segment_times()

            logger.info(
                "GTFS feed refreshed successfully",
                data_source=data_source,
                routes=stats.get("routes"),
                trips=stats.get("trips"),
                stop_times=stats.get("stop_times"),
            )
            return GTFSRefreshOutcome.REFRESHED

        except httpx.HTTPError as e:
            return await self._record_refresh_failure(db, data_source, "download", e)

        except Exception as e:
            return await self._record_refresh_failure(db, data_source, "process", e)

    async def _record_refresh_failure(
        self,
        db: AsyncSession,
        data_source: str,
        stage: str,
        exc: Exception,
    ) -> GTFSRefreshOutcome:
        """Log a refresh failure and persist it to feed_info, both bounded.

        Everything emitted or persisted here is truncated: a SQLAlchemy
        statement error embeds the full SQL text in ``str(exc)`` (~650 KB for
        a bulk statement), and an oversized entry is dropped by the logging
        pipeline instead of ingested — which is how the SUBWAY/MNR refresh
        failed nightly for weeks with zero log entries (issue #1588). The
        traceback is truncated from the head so the stack frames survive and
        the giant message (which comes last) is what gets cut.

        Returns the matching failure outcome so ``refresh_feed`` can return
        this call's result directly.
        """
        outcome = (
            GTFSRefreshOutcome.FAILED_DOWNLOAD
            if stage == "download"
            else GTFSRefreshOutcome.FAILED_PROCESS
        )
        error_msg = bounded_text(str(exc), GTFS_ERROR_MESSAGE_MAX_CHARS)
        tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        logger.error(
            "gtfs_refresh_failed",
            data_source=data_source,
            stage=stage,
            error_type=type(exc).__name__,
            error=error_msg,
            traceback=bounded_text(tb, GTFS_TRACEBACK_MAX_CHARS),
        )
        await db.rollback()
        feed_info = await self._get_or_create_feed_info(db, data_source)
        feed_info.error_message = f"{stage}: {error_msg}"
        await db.commit()
        return outcome

    async def _get_or_create_feed_info(
        self, db: AsyncSession, data_source: str
    ) -> GTFSFeedInfo:
        """Get or create feed info record for a data source."""
        result = await db.execute(
            select(GTFSFeedInfo).where(GTFSFeedInfo.data_source == data_source)
        )
        feed_info = result.scalar_one_or_none()

        if not feed_info:
            feed_info = GTFSFeedInfo(
                data_source=data_source,
                feed_url=GTFS_FEED_URLS[data_source],
            )
            db.add(feed_info)
            await db.flush()

        return feed_info

    def _retained_service_ids(
        self, zf: zipfile.ZipFile, data_source: str
    ) -> set[str] | None:
        """Service ids the parse would actually keep, or ``None`` for all.

        ``GTFS_ROUTE_TYPE_FILTER`` makes some bundles (SEPTA's ``google_bus.zip``)
        carry far more than what gets ingested: `_parse_routes` drops the ~131
        bus routes, and trips/stop_times cascade off that. A service window
        check that ignored the filter would read the bus network's calendar and
        declare the bundle "in force" while every retained rail service was
        still in the future — exactly the rows that end up served.

        Sources without a filter return ``None`` (every service counts). So
        does a filtered bundle missing ``routes.txt`` or ``trips.txt``: the
        restriction cannot be computed, and over-counting services only ever
        fails toward adopting — the safe direction for this guard.
        """
        route_type_filter = GTFS_ROUTE_TYPE_FILTER.get(data_source)
        if route_type_filter is None:
            return None

        names = set(zf.namelist())
        if "routes.txt" not in names or "trips.txt" not in names:
            return None

        retained_routes: set[str] = set()
        with zf.open("routes.txt") as f:
            for row in _gtfs_csv_rows(f):
                if row.get("route_type", "") in route_type_filter:
                    route_id = row.get("route_id", "")
                    if route_id:
                        retained_routes.add(route_id)

        service_ids: set[str] = set()
        with zf.open("trips.txt") as f:
            for row in _gtfs_csv_rows(f):
                if row.get("route_id", "") in retained_routes:
                    service_id = row.get("service_id", "")
                    if service_id:
                        service_ids.add(service_id)

        return service_ids

    def _bundle_service_status(
        self, zip_data: bytes, data_source: str, today: date
    ) -> GTFSBundleServiceStatus:
        """Whether a bundle's retained service has begun, read without storing.

        The read-only counterpart to the calendar stats that
        :meth:`_parse_and_store_gtfs` derives, and it has to be read-only: that
        method's first act is ``_clear_existing_data``, so by the time those
        stats exist the bundle currently in force has already been deleted.
        Anything wanting to *decline* a bundle must decide before then.

        "In force" is decided per retained service (see
        :meth:`_retained_service_ids`), not from ``min(calendar.start_date)``:
        real bundles keep expired historical calendar rows whose ancient start
        date would mask an otherwise all-future timetable, and bundles whose
        ``calendar.txt`` window opens tomorrow can still serve today through
        ``calendar_dates.txt`` additions. A retained calendar row covering
        today (``start_date <= today <= end_date``, both inclusive per GTFS) or
        a retained ``exception_type == 1`` addition dated today or earlier
        means the bundle's service has begun.

        Unknown — no calendar file at all (NJT publishes neither), no retained
        row carrying dates, or an unreadable archive — reports
        ``in_force=None``, never ``False``. That direction is deliberate. The
        only thing the caller can do with this verdict is refuse an update, so
        an unknown reading as "not in force" would pin the source to its
        current bundle indefinitely, turning a conservative guard into the
        outage it exists to prevent.

        Malformed dates fail open through :meth:`_parse_gtfs_date`, which never
        raises — it falls back to today's date, so a corrupt row reads as a
        window covering today and the bundle is adopted. A genuinely corrupt
        archive is caught here, reported unknown, and then fails inside
        :meth:`_parse_and_store_gtfs` as ``FAILED_PROCESS`` — the outcome that
        carries the stage and error text; the guard must not be what surfaces
        it.
        """
        try:
            with zipfile.ZipFile(io.BytesIO(zip_data)) as zf:
                names = set(zf.namelist())
                if "calendar.txt" not in names and "calendar_dates.txt" not in names:
                    return GTFSBundleServiceStatus(
                        in_force=None, service_begins_on=None
                    )

                retained = self._retained_service_ids(zf, data_source)

                calendar_windows: list[tuple[date, date]] = []
                addition_dates: list[date] = []

                if "calendar.txt" in names:
                    with zf.open("calendar.txt") as f:
                        for row in _gtfs_csv_rows(f):
                            if (
                                retained is not None
                                and row.get("service_id", "") not in retained
                            ):
                                continue
                            if not row.get("start_date") or not row.get("end_date"):
                                continue
                            calendar_windows.append(
                                (
                                    self._parse_gtfs_date(row["start_date"]),
                                    self._parse_gtfs_date(row["end_date"]),
                                )
                            )

                if "calendar_dates.txt" in names:
                    with zf.open("calendar_dates.txt") as f:
                        for row in _gtfs_csv_rows(f):
                            if row.get("exception_type", "") != "1":
                                continue
                            if (
                                retained is not None
                                and row.get("service_id", "") not in retained
                            ):
                                continue
                            if not row.get("date"):
                                continue
                            addition_dates.append(self._parse_gtfs_date(row["date"]))
        except Exception as e:
            logger.warning("gtfs_bundle_service_window_unreadable", error=str(e))
            return GTFSBundleServiceStatus(in_force=None, service_begins_on=None)

        if not calendar_windows and not addition_dates:
            return GTFSBundleServiceStatus(in_force=None, service_begins_on=None)

        in_force, begins_on = _service_window_verdict(
            calendar_windows, addition_dates, today
        )
        return GTFSBundleServiceStatus(in_force=in_force, service_begins_on=begins_on)

    async def _parse_and_store_gtfs(
        self,
        db: AsyncSession,
        data_source: str,
        zip_data: bytes,
        today: date | None = None,
    ) -> dict[str, Any]:
        """Parse GTFS zip and store in database.

        Returns stats about what was parsed. ``start_date`` / ``end_date`` are
        the bundle's service-period bounds over the calendar windows and
        calendar_dates additions of the services the retained trips reference,
        and become ``gtfs_feed_info.feed_start_date`` / ``feed_end_date``, which
        :attr:`GTFSFeedStatus.is_not_yet_active` and
        :attr:`GTFSFeedStatus.is_lapsed` read. Either key is absent when the
        bundle carries no calendar data for its retained trips.

        ``end_date`` is a plain ``max()``. ``start_date`` is **not** a plain
        ``min()`` — see the derivation below and issue #1799.

        ``today`` is the date those bounds are judged against, passed in by
        :meth:`refresh_feed` so the stored bounds and the guard's decline
        verdict cannot be decided against different days on a refresh that
        crosses ET midnight. It defaults to ``now_et().date()`` for any caller
        that has no verdict to stay consistent with.
        """
        # Clear existing data for this source
        await self._clear_existing_data(db, data_source)

        stats: dict[str, Any] = {}

        with zipfile.ZipFile(io.BytesIO(zip_data)) as zf:
            file_list = zf.namelist()
            logger.debug("GTFS zip contents", files=file_list)

            # Parse routes first (needed for FK)
            block_train_number_routes: set[str] = set()
            if "routes.txt" in file_list:
                routes, block_train_number_routes = await self._parse_routes(
                    db, data_source, zf
                )
                stats["routes"] = len(routes)
            else:
                logger.warning("No routes.txt in GTFS", data_source=data_source)
                routes = {}

            # Parse calendar
            calendar_services: set[str] = set()
            if "calendar.txt" in file_list:
                calendar_services = await self._parse_calendar(db, data_source, zf)
                stats["calendar_entries"] = len(calendar_services)

            # Parse calendar_dates (exceptions)
            if "calendar_dates.txt" in file_list:
                exceptions = await self._parse_calendar_dates(db, data_source, zf)
                stats["calendar_exceptions"] = exceptions

            # Parse stops to build stop_id -> name mapping
            stops: dict[str, str] = {}
            if "stops.txt" in file_list:
                stops = self._parse_stops(zf)
                stats["stops"] = len(stops)

            # Parse trips
            if "trips.txt" in file_list:
                trips = await self._parse_trips(
                    db, data_source, zf, routes, block_train_number_routes
                )
                stats["trips"] = len(trips)
            else:
                logger.warning("No trips.txt in GTFS", data_source=data_source)
                trips = {}

            # Parse stop_times
            if "stop_times.txt" in file_list:
                stop_times_count = await self._parse_stop_times(
                    db, data_source, zf, trips, stops
                )
                stats["stop_times"] = stop_times_count

            # Service-period bounds, scoped to the services the retained trips
            # actually reference. `_clear_existing_data` ran first, so the
            # GTFSTrip rows for this source are exactly the trips kept after
            # GTFS_ROUTE_TYPE_FILTER — a shared bundle's excluded routes (the
            # ~131 bus routes in SEPTA_METRO's google_bus.zip) must not let
            # their calendar rows set the window for a network we don't ingest —
            # a running bus calendar could hide a Metro one that has not begun,
            # and symmetrically a lapsed one.
            #
            # calendar_dates.txt additions (exception_type 1) count toward both
            # bounds because `get_active_service_ids` activates an addition-
            # dated service with no start-date constraint: a bundle bridged by
            # additions before its calendar window opens genuinely serves those
            # days and must not read as pending, and a calendar_dates-only feed
            # (NJT) gets real bounds instead of none.
            retained_services = (
                select(GTFSTrip.service_id)
                .where(GTFSTrip.data_source == data_source)
                .distinct()
                .scalar_subquery()
            )
            calendar_rows = (
                await db.execute(
                    select(GTFSCalendar.start_date, GTFSCalendar.end_date).where(
                        and_(
                            GTFSCalendar.data_source == data_source,
                            GTFSCalendar.service_id.in_(retained_services),
                        )
                    )
                )
            ).all()
            # `GTFSCalendarDate.date` is NOT NULL, so the `is not None` filter
            # drops nothing — it narrows the column's Optional-typed value so
            # the dates can be compared rather than only aggregated.
            addition_dates = [
                d
                for d in (
                    await db.execute(
                        select(GTFSCalendarDate.date).where(
                            and_(
                                GTFSCalendarDate.data_source == data_source,
                                GTFSCalendarDate.exception_type == 1,
                                GTFSCalendarDate.service_id.in_(retained_services),
                            )
                        )
                    )
                ).scalars()
                if d is not None
            ]
            start_candidates = [row[0] for row in calendar_rows] + addition_dates
            end_candidates = [row[1] for row in calendar_rows] + addition_dates
            if start_candidates:
                # NOT `min(start_candidates)`. A bare minimum answers "what is
                # the oldest date this bundle mentions", and real bundles keep
                # expired historical calendar rows — so one retained row from
                # last season drags the minimum into the past and
                # `is_not_yet_active` reads False for a timetable that
                # describes no service today. That is #1770's original symptom
                # reachable through the check built to catch it, and it lands
                # exactly where detection is the only defense: the guard above
                # declines a not-yet-active bundle only when a usable one is
                # stored, and both paths that adopt one anyway
                # (`gtfs_first_bundle_not_yet_active`,
                # `gtfs_adopting_future_bundle_over_lapsed`) are also when a
                # freshly published bundle is most likely to carry historical
                # rows (issue #1799).
                #
                # So derive it with the same per-service predicate the guard
                # uses. Begun => the minimum is genuinely in the past (some
                # window covers today, so its start is <= today and the
                # minimum is <= that) and reads as active. Not begun with a
                # future start => report that start, so `is_not_yet_active`
                # fires. Not begun with no future start => all-expired; keep
                # the minimum so the bundle reads lapsed rather than pending,
                # which is `is_lapsed`'s call to make off `end_candidates`.
                begun, begins_on = _service_window_verdict(
                    [(row[0], row[1]) for row in calendar_rows],
                    addition_dates,
                    today if today is not None else now_et().date(),
                )
                stats["start_date"] = (
                    min(start_candidates) if begun or begins_on is None else begins_on
                )
            if end_candidates:
                stats["end_date"] = max(end_candidates)

        await db.flush()
        return stats

    async def _clear_existing_data(self, db: AsyncSession, data_source: str) -> None:
        """Clear existing GTFS data for a source before refresh."""
        # Delete in reverse FK order
        # First, get all trip IDs for this source
        result = await db.execute(
            select(GTFSTrip.id).where(GTFSTrip.data_source == data_source)
        )
        trip_ids = [row[0] for row in result.all()]

        # Chunked: one bind param per id, and asyncpg caps a statement at
        # 32767 — a single IN over SUBWAY's ~82k trips (or MNR's ~35k) raised
        # instantly here on every refresh after the initial load, freezing
        # the served static schedule until its calendar expired (issue #1588).
        for i in range(0, len(trip_ids), GTFS_CLEAR_CHUNK_SIZE):
            chunk = trip_ids[i : i + GTFS_CLEAR_CHUNK_SIZE]
            await db.execute(
                delete(GTFSStopTime).where(GTFSStopTime.trip_id.in_(chunk))
            )

        await db.execute(delete(GTFSTrip).where(GTFSTrip.data_source == data_source))
        await db.execute(delete(GTFSRoute).where(GTFSRoute.data_source == data_source))
        await db.execute(
            delete(GTFSCalendar).where(GTFSCalendar.data_source == data_source)
        )
        await db.execute(
            delete(GTFSCalendarDate).where(GTFSCalendarDate.data_source == data_source)
        )

        await db.flush()

    async def _parse_routes(
        self, db: AsyncSession, data_source: str, zf: zipfile.ZipFile
    ) -> tuple[dict[str, int], set[str]]:
        """Parse routes.txt and store in database.

        Returns the route_id -> db_id mapping and the route_ids whose trips
        carry their train number in block_id
        (``GTFS_BLOCK_ID_TRAIN_NUMBER_ROUTE_TYPES``).
        """
        routes: dict[str, int] = {}
        block_train_number_routes: set[str] = set()

        route_type_filter = GTFS_ROUTE_TYPE_FILTER.get(data_source)
        block_train_number_types = GTFS_BLOCK_ID_TRAIN_NUMBER_ROUTE_TYPES.get(
            data_source, frozenset()
        )
        with zf.open("routes.txt") as f:
            for row in _gtfs_csv_rows(f):
                route_id = row.get("route_id", "")
                if route_id in routes:
                    continue

                # Drop routes we don't ingest (e.g. SEPTA bus routes in the
                # Metro bundle); trips/stop_times cascade off the routes dict.
                if route_type_filter is not None and (
                    row.get("route_type", "") not in route_type_filter
                ):
                    continue

                route = GTFSRoute(
                    data_source=data_source,
                    route_id=route_id,
                    route_short_name=row.get("route_short_name"),
                    route_long_name=row.get("route_long_name"),
                    route_color=row.get("route_color"),
                )
                db.add(route)
                await db.flush()
                if route.route_id and route.id is not None:
                    routes[route.route_id] = route.id
                if row.get("route_type", "") in block_train_number_types:
                    block_train_number_routes.add(route_id)

        return routes, block_train_number_routes

    async def _parse_calendar(
        self, db: AsyncSession, data_source: str, zf: zipfile.ZipFile
    ) -> set[str]:
        """Parse calendar.txt and store in database. Returns set of service_ids."""
        services: set[str] = set()

        with zf.open("calendar.txt") as f:
            for row in _gtfs_csv_rows(f):
                service_id = row.get("service_id", "")
                if not service_id or service_id in services:
                    continue

                calendar = GTFSCalendar(
                    data_source=data_source,
                    service_id=service_id,
                    monday=row.get("monday") == "1",
                    tuesday=row.get("tuesday") == "1",
                    wednesday=row.get("wednesday") == "1",
                    thursday=row.get("thursday") == "1",
                    friday=row.get("friday") == "1",
                    saturday=row.get("saturday") == "1",
                    sunday=row.get("sunday") == "1",
                    start_date=self._parse_gtfs_date(row.get("start_date", "")),
                    end_date=self._parse_gtfs_date(row.get("end_date", "")),
                )
                db.add(calendar)
                services.add(service_id)

        await db.flush()
        return services

    async def _parse_calendar_dates(
        self, db: AsyncSession, data_source: str, zf: zipfile.ZipFile
    ) -> int:
        """Parse calendar_dates.txt and store in database. Returns count."""
        count = 0
        seen_keys: set[tuple[str, str]] = set()

        with zf.open("calendar_dates.txt") as f:
            for row in _gtfs_csv_rows(f):
                service_id = row.get("service_id", "")
                date_str = row.get("date", "")
                exception_type = row.get("exception_type", "")

                if not service_id or not date_str or not exception_type:
                    continue

                key = (service_id, date_str)
                if key in seen_keys:
                    continue
                seen_keys.add(key)

                calendar_date = GTFSCalendarDate(
                    data_source=data_source,
                    service_id=service_id,
                    date=self._parse_gtfs_date(date_str),
                    exception_type=int(exception_type),
                )
                db.add(calendar_date)
                count += 1

        await db.flush()
        return count

    def _parse_stops(self, zf: zipfile.ZipFile) -> dict[str, str]:
        """Parse stops.txt and return stop_id -> stop_name mapping."""
        stops: dict[str, str] = {}

        with zf.open("stops.txt") as f:
            for row in _gtfs_csv_rows(f):
                stop_id = row.get("stop_id", "")
                stop_name = row.get("stop_name", "")
                if stop_id and stop_name:
                    stops[stop_id] = stop_name

        return stops

    async def _parse_trips(
        self,
        db: AsyncSession,
        data_source: str,
        zf: zipfile.ZipFile,
        routes: dict[str, int],
        block_train_number_routes: set[str],
    ) -> dict[str, int]:
        """Parse trips.txt and store in database. Returns trip_id -> db_id mapping.

        ``block_train_number_routes`` are the route_ids whose numeric block_id
        is the train number (see ``GTFS_BLOCK_ID_TRAIN_NUMBER_ROUTE_TYPES``).
        """
        trips: dict[str, int] = {}
        batch: list[GTFSTrip] = []
        batch_trip_ids: list[str] = []  # Track trip_ids in current batch
        batch_size = 500

        with zf.open("trips.txt") as f:
            for row in _gtfs_csv_rows(f):
                # Sanitize trip_id: replace spaces with underscores for URL safety.
                # PATCO GTFS uses trip_ids like "Sunday Westbound_T25" which break
                # HTTP requests when used as path parameters.
                trip_id = row.get("trip_id", "").replace(" ", "_")
                route_id = row.get("route_id", "")

                if not trip_id or route_id not in routes:
                    continue

                if trip_id in trips or trip_id in batch_trip_ids:
                    continue

                headsign = row.get("trip_headsign", "")

                # Extract train_id from trip_short_name, a train-number
                # block_id, or the headsign. NJT zero-pads 2-3 digit blocks
                # ("0409") while real time reports the bare number (#1921).
                short_name = row.get("trip_short_name", "")
                block_id = row.get("block_id", "")
                block_train_number = (
                    block_id.lstrip("0") or "0"
                    if route_id in block_train_number_routes and block_id.isdigit()
                    else None
                )
                train_id = (
                    short_name or block_train_number or self._extract_train_id(headsign)
                )

                direction_str = row.get("direction_id", "")
                direction_id = int(direction_str) if direction_str.isdigit() else None

                trip = GTFSTrip(
                    data_source=data_source,
                    trip_id=trip_id,
                    route_id=routes[route_id],
                    service_id=row.get("service_id", ""),
                    trip_headsign=headsign,
                    train_id=train_id,
                    direction_id=direction_id,
                )
                batch.append(trip)
                batch_trip_ids.append(trip_id)

                if len(batch) >= batch_size:
                    db.add_all(batch)
                    await db.flush()
                    # Map trip_ids to db ids after flush
                    for i, t in enumerate(batch):
                        if t.id is not None:
                            trips[batch_trip_ids[i]] = t.id
                    batch = []
                    batch_trip_ids = []

        # Add remaining
        if batch:
            db.add_all(batch)
            await db.flush()
            for i, t in enumerate(batch):
                if t.id is not None:
                    trips[batch_trip_ids[i]] = t.id

        return trips

    async def _parse_stop_times(
        self,
        db: AsyncSession,
        data_source: str,
        zf: zipfile.ZipFile,
        trips: dict[str, int],
        stops: dict[str, str],
    ) -> int:
        """Parse stop_times.txt and store in database. Returns count."""
        count = 0
        batch: list[GTFSStopTime] = []
        batch_size = 1000

        with zf.open("stop_times.txt") as f:
            for row in _gtfs_csv_rows(f):
                # Must match the sanitization applied in _parse_trips
                trip_id = row.get("trip_id", "").replace(" ", "_")
                if trip_id not in trips:
                    continue

                gtfs_stop_id = row.get("stop_id", "")
                stop_name = stops.get(gtfs_stop_id, "")

                # Map to our internal station code
                station_code = map_gtfs_stop_to_station_code(
                    gtfs_stop_id, stop_name, data_source
                )

                seq_str = row.get("stop_sequence", "")
                pickup_str = row.get("pickup_type", "0")
                dropoff_str = row.get("drop_off_type", "0")
                raw_track = row.get("track")
                track = sanitize_track(raw_track) if raw_track else None
                if track and station_code:
                    track = validate_track(station_code, track, data_source)

                stop_time = GTFSStopTime(
                    trip_id=trips[trip_id],
                    stop_sequence=int(seq_str) if seq_str.isdigit() else 0,
                    gtfs_stop_id=gtfs_stop_id,
                    station_code=station_code,
                    arrival_time=row.get("arrival_time"),
                    departure_time=row.get("departure_time"),
                    pickup_type=int(pickup_str) if pickup_str.isdigit() else 0,
                    drop_off_type=int(dropoff_str) if dropoff_str.isdigit() else 0,
                    track=track,
                )
                batch.append(stop_time)
                count += 1

                if len(batch) >= batch_size:
                    db.add_all(batch)
                    await db.flush()
                    batch = []

        # Add remaining
        if batch:
            db.add_all(batch)
            await db.flush()

        return count

    def _parse_gtfs_date(self, date_str: str) -> date:
        """Parse GTFS date format (YYYYMMDD)."""
        if not date_str or len(date_str) != 8:
            return date.today()
        try:
            return date(int(date_str[:4]), int(date_str[4:6]), int(date_str[6:8]))
        except ValueError:
            logger.warning("Invalid GTFS date", date_str=date_str)
            return date.today()

    def _extract_train_id(self, headsign: str) -> str | None:
        """Try to extract train number from headsign."""
        if not headsign:
            return None
        # Look for a number at the start or end
        import re

        match = re.search(r"\b(\d{2,4})\b", headsign)
        return match.group(1) if match else None

    def _parse_gtfs_time(
        self, time_str: str, target_date: date, data_source: str | None = None
    ) -> datetime | None:
        """Parse GTFS time string (HH:MM:SS, can be >24:00) to datetime.

        GTFS static schedule times are local clock times in the agency's
        timezone. The correct timezone is looked up from PROVIDER_TIMEZONE,
        defaulting to Eastern if the provider is unknown.

        Args:
            time_str: Time string like "14:30:00" or "25:30:00"
            target_date: The service date
            data_source: Provider identifier (e.g., "METRA", "BART") for
                timezone lookup. Defaults to Eastern if None or unknown.

        Returns:
            Timezone-aware datetime in the provider's local timezone,
            handling overnight trips
        """
        if not time_str:
            return None

        parts = time_str.split(":")
        if len(parts) < 2:
            return None

        try:
            hours = int(parts[0])
            minutes = int(parts[1])
            seconds = int(parts[2]) if len(parts) > 2 else 0
        except ValueError:
            return None

        # Handle times >= 24:00 (overnight trips)
        days_offset = hours // 24
        hours = hours % 24

        base_dt = datetime.combine(target_date, time(hours, minutes, seconds))
        if days_offset > 0:
            base_dt += timedelta(days=days_offset)

        # Localize to the provider's timezone (defaults to ET for unknown providers)
        tz = PROVIDER_TIMEZONE.get(data_source, ET) if data_source else ET
        return tz.localize(base_dt)

    @staticmethod
    def _gtfs_time_cutoff(
        time_from: datetime, target_date: date, data_source: str
    ) -> str | None:
        """Convert a `time_from` datetime into a GTFS HH:MM:SS cutoff string.

        GTFS departure_time values are zero-padded local clock times, with
        hours possibly >= 24 for overnight trips. They sort lexicographically
        in the same order as the wall-clock times they represent, so a string
        comparison `departure_time >= cutoff` filters correctly.

        Returns None when time_from is at or before the start of target_date
        in the provider's timezone (no rows on target_date can be excluded).
        """
        tz = PROVIDER_TIMEZONE.get(data_source, ET)
        target_midnight = tz.localize(datetime.combine(target_date, time(0, 0)))
        if time_from <= target_midnight:
            return None
        local_time = time_from.astimezone(tz)
        day_offset = (local_time.date() - target_date).days
        hours = local_time.hour + day_offset * 24
        minutes = local_time.minute
        seconds = local_time.second
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"

    async def get_active_service_ids(
        self, db: AsyncSession, data_source: str, target_date: date
    ) -> set[str]:
        """Get service IDs that are active on a given date.

        Considers both calendar.txt (weekly patterns) and
        calendar_dates.txt (exceptions/additions).
        Results are cached in-memory since service IDs don't change intra-day.
        """
        cache_key = (data_source, target_date)
        cached = GTFSService._service_id_cache.get(cache_key)
        if cached is not None:
            return cached

        active_services: set[str] = set()
        removed_services: set[str] = set()

        # Day of week (0=Monday, 6=Sunday)
        dow = target_date.weekday()
        dow_columns = [
            GTFSCalendar.monday,
            GTFSCalendar.tuesday,
            GTFSCalendar.wednesday,
            GTFSCalendar.thursday,
            GTFSCalendar.friday,
            GTFSCalendar.saturday,
            GTFSCalendar.sunday,
        ]

        # Get services from calendar that run on this day of week.
        # Expiry-exempt sources (e.g. PATH, whose upstream feed's calendar has
        # already expired) skip the end_date bound so their stale-but-accurate
        # weekly schedule keeps applying via the day-of-week match (issue #1419).
        calendar_conditions = [
            GTFSCalendar.data_source == data_source,
            GTFSCalendar.start_date <= target_date,
            dow_columns[dow] == True,  # noqa: E712
        ]
        if data_source not in GTFS_EXPIRY_EXEMPT_SOURCES:
            calendar_conditions.append(GTFSCalendar.end_date >= target_date)

        result = await db.execute(
            select(GTFSCalendar.service_id).where(and_(*calendar_conditions))
        )
        for row in result.all():
            active_services.add(row[0])

        # Check calendar_dates for exceptions
        result = await db.execute(
            select(GTFSCalendarDate.service_id, GTFSCalendarDate.exception_type).where(
                and_(
                    GTFSCalendarDate.data_source == data_source,
                    GTFSCalendarDate.date == target_date,
                )
            )
        )
        for row in result.all():
            service_id, exception_type = row
            if exception_type == 1:  # Service added
                active_services.add(service_id)
            elif exception_type == 2:  # Service removed
                removed_services.add(service_id)

        # Remove services that are explicitly removed on this date
        active_services -= removed_services

        # Cache the result — service IDs are stable for a given date.
        # Evict entries older than yesterday to prevent unbounded growth, while
        # keeping yesterday's so an empty result doesn't get recomputed (and its
        # warning re-fired) on every call for still-active overnight trips
        # (journey_date can trail today by up to a day, e.g. lirr/collector.py).
        # Use pop() instead of dict replacement to avoid clobbering concurrent inserts.
        from trackrat.utils.time import now_et as _now_et

        cutoff = _now_et().date() - timedelta(days=1)
        stale_keys = [k for k in GTFSService._service_id_cache if k[1] < cutoff]
        for k in stale_keys:
            GTFSService._service_id_cache.pop(k, None)
        stale_warned_keys = [
            k for k in GTFSService._empty_service_warned if k[1] < cutoff
        ]
        for k in stale_warned_keys:
            GTFSService._empty_service_warned.discard(k)

        # Don't cache an empty result: it usually means a broken/partial GTFS
        # import rather than a genuine service-free day, so the next call
        # should re-check rather than serve the poisoned empty set all day.
        if active_services:
            GTFSService._service_id_cache[cache_key] = active_services

        return active_services

    async def get_train_ids_not_running(
        self,
        db: AsyncSession,
        data_source: str,
        train_ids: Iterable[str],
        target_date: date,
    ) -> set[str] | None:
        """Return the train_ids the stored timetable says do not run on target_date.

        A train_id is returned only when the feed *knows* its train number (some
        trip carries it) yet no trip with that number has service on
        ``target_date``. Numbers the feed has never heard of are not returned:
        absence from the feed is not evidence the train doesn't run — Amtrak's
        national GTFS omits whole state-supported services (the San Joaquins)
        that are real and live (issue #1881).

        Returns ``None`` when the feed has no service at all on ``target_date``
        (no feed stored, or its calendar does not cover the date). That is
        "unknown", not "nothing runs", and callers must fail open on it.

        Reads service IDs fresh rather than from ``_service_id_cache``: that
        cache is per-process and only the process that refreshes the feed
        clears it, so another replica could hold the previous bundle's IDs.
        Matched against the new bundle's trips, they would report every known
        train as not running, and callers act destructively on this result.
        """
        GTFSService._service_id_cache.pop((data_source, target_date), None)
        service_ids = await self.get_active_service_ids(db, data_source, target_date)
        if not service_ids:
            return None

        result = await db.execute(
            select(GTFSTrip.train_id, GTFSTrip.service_id)
            .where(
                GTFSTrip.data_source == data_source,
                GTFSTrip.train_id.is_not(None),
            )
            .distinct()
        )
        known: set[str] = set()
        running: set[str] = set()
        for number, service_id in result.all():
            known.add(number)
            if service_id in service_ids:
                running.add(number)

        return {
            train_id
            for train_id in train_ids
            if (number := _strip_source_prefix(train_id, data_source)) in known
            and number not in running
        }

    async def get_path_route_stop_times(
        self,
        db: AsyncSession,
        route_id: str,
        terminus_station: str,
        observed_terminus_time: datetime,
    ) -> list[tuple[str, datetime | None, datetime | None]] | None:
        """Get stop times for a PATH route going TO the terminus station.

        Finds a GTFS trip on the specified route where the LAST stop matches
        the terminus_station. This ensures we get the correct direction for
        bidirectional PATH routes (e.g., HOB-33 goes both Hoboken→33rd and
        33rd→Hoboken).

        Args:
            db: Database session
            route_id: Transiter/GTFS route ID (e.g., "859" for HOB-33)
            terminus_station: Internal station code of the terminus (e.g., "P33")
            observed_terminus_time: When the train will arrive at terminus

        Returns:
            List of (station_code, arrival_time, departure_time) tuples,
            ordered from origin to terminus. Times may be None for origin/terminus.
            Returns None if no GTFS data available or no trip in correct direction.
        """
        target_date = observed_terminus_time.date()

        # Get active service IDs for PATH on this date
        service_ids = await self.get_active_service_ids(db, "PATH", target_date)
        if not service_ids:
            logger.warning(
                "path_no_active_services",
                route_id=route_id,
                target_date=str(target_date),
            )
            return None

        # Find the GTFSRoute by route_id
        route_result = await db.execute(
            select(GTFSRoute.id).where(
                and_(
                    GTFSRoute.data_source == "PATH",
                    GTFSRoute.route_id == route_id,
                )
            )
        )
        route_row = route_result.first()
        if not route_row:
            logger.warning(
                "path_route_not_found",
                route_id=route_id,
            )
            return None

        gtfs_route_db_id = route_row[0]

        # Find a trip going TO the terminus (last stop = terminus_station)
        # We use a subquery to find the max stop_sequence per trip, then filter
        # for trips where that last stop is the terminus_station
        gtfs_trip_id = await self._find_trip_ending_at_station(
            db, gtfs_route_db_id, terminus_station, service_ids
        )

        if not gtfs_trip_id:
            logger.warning(
                "path_no_trip_to_terminus",
                route_id=route_id,
                terminus_station=terminus_station,
                service_ids=list(service_ids)[:5],
            )
            return None

        # Get all stop times for this trip, ordered by sequence
        stops_result = await db.execute(
            select(
                GTFSStopTime.station_code,
                GTFSStopTime.stop_sequence,
                GTFSStopTime.arrival_time,
                GTFSStopTime.departure_time,
            )
            .where(GTFSStopTime.trip_id == gtfs_trip_id)
            .order_by(GTFSStopTime.stop_sequence)
        )
        stop_rows = stops_result.all()

        if not stop_rows:
            logger.warning(
                "path_no_stop_times",
                route_id=route_id,
                trip_id=gtfs_trip_id,
            )
            return None

        # Parse stop times
        parsed_stops: list[tuple[str, datetime | None, datetime | None]] = []
        terminus_scheduled_time: datetime | None = None

        for station_code, _sequence, arrival_str, departure_str in stop_rows:
            if not station_code:
                continue

            arrival_dt = self._parse_gtfs_time(arrival_str, target_date, "PATH")
            departure_dt = self._parse_gtfs_time(departure_str, target_date, "PATH")

            parsed_stops.append((station_code, arrival_dt, departure_dt))

            # The last stop should be the terminus
            if station_code == terminus_station and arrival_dt:
                terminus_scheduled_time = arrival_dt

        if not parsed_stops:
            return None

        # Verify the last stop is indeed the terminus
        if parsed_stops[-1][0] != terminus_station:
            logger.warning(
                "path_trip_wrong_direction",
                route_id=route_id,
                terminus_station=terminus_station,
                actual_last_stop=parsed_stops[-1][0],
            )
            return None

        # Use the last stop's arrival time as terminus time
        if terminus_scheduled_time is None:
            terminus_scheduled_time = parsed_stops[-1][1]

        if terminus_scheduled_time is None:
            logger.warning(
                "path_no_terminus_time",
                route_id=route_id,
                terminus_station=terminus_station,
            )
            return None

        # Calculate time delta: how much to adjust all times
        time_delta = observed_terminus_time - terminus_scheduled_time

        # Apply delta to all stop times
        adjusted_stops: list[tuple[str, datetime | None, datetime | None]] = []
        for station_code, arrival_dt, departure_dt in parsed_stops:
            adjusted_arrival = arrival_dt + time_delta if arrival_dt else None
            adjusted_departure = departure_dt + time_delta if departure_dt else None
            adjusted_stops.append((station_code, adjusted_arrival, adjusted_departure))

        logger.debug(
            "path_stop_times_from_gtfs",
            route_id=route_id,
            terminus_station=terminus_station,
            stop_count=len(adjusted_stops),
            origin_station=adjusted_stops[0][0] if adjusted_stops else None,
            time_delta_minutes=time_delta.total_seconds() / 60,
        )

        return adjusted_stops

    async def _find_trip_ending_at_station(
        self,
        db: AsyncSession,
        route_db_id: int,
        terminus_station: str,
        service_ids: set[str],
    ) -> int | None:
        """Find a GTFS trip that ends at the specified station.

        Args:
            db: Database session
            route_db_id: Database ID of the GTFSRoute
            terminus_station: Station code where trip should end
            service_ids: Active service IDs

        Returns:
            Database ID of a matching GTFSTrip, or None if not found
        """
        from sqlalchemy import func

        # Subquery to find the max stop_sequence for each trip
        max_seq_subq = (
            select(
                GTFSStopTime.trip_id,
                func.max(GTFSStopTime.stop_sequence).label("max_seq"),
            )
            .group_by(GTFSStopTime.trip_id)
            .subquery()
        )

        # Find trips where the last stop is the terminus_station
        result = await db.execute(
            select(GTFSTrip.id)
            .join(max_seq_subq, GTFSTrip.id == max_seq_subq.c.trip_id)
            .join(
                GTFSStopTime,
                and_(
                    GTFSStopTime.trip_id == GTFSTrip.id,
                    GTFSStopTime.stop_sequence == max_seq_subq.c.max_seq,
                ),
            )
            .where(
                and_(
                    GTFSTrip.route_id == route_db_id,
                    GTFSTrip.service_id.in_(service_ids),
                    GTFSStopTime.station_code == terminus_station,
                )
            )
            .limit(1)
        )
        row = result.first()
        return row[0] if row else None

    async def get_path_route_stop_times_from_origin(
        self,
        db: AsyncSession,
        origin_station: str,
        destination_station: str,
        departure_time: datetime,
    ) -> list[tuple[str, datetime | None, datetime | None]] | None:
        """Get stop times for a PATH route from origin to destination.

        Finds a GTFS trip that starts at origin_station and ends at destination_station,
        then returns all stop times along the route, adjusted to match the observed
        departure time.

        Args:
            db: Database session
            origin_station: Internal station code of the origin (e.g., "PHO")
            destination_station: Internal station code of destination (e.g., "P33")
            departure_time: Observed departure time from origin

        Returns:
            List of (station_code, arrival_time, departure_time) tuples,
            ordered from origin to destination. Returns None if no GTFS data.
        """
        target_date = departure_time.date()

        # Get active service IDs for PATH
        service_ids = await self.get_active_service_ids(db, "PATH", target_date)
        if not service_ids:
            logger.warning(
                "path_no_active_services_origin",
                origin=origin_station,
                destination=destination_station,
                target_date=str(target_date),
            )
            return None

        # Find a trip that goes from origin to destination
        trip_id = await self._find_trip_from_origin_to_destination(
            db, origin_station, destination_station, service_ids
        )

        if not trip_id:
            logger.debug(
                "path_no_trip_origin_to_dest",
                origin=origin_station,
                destination=destination_station,
            )
            return None

        # Get all stop times for this trip
        stops_result = await db.execute(
            select(
                GTFSStopTime.station_code,
                GTFSStopTime.stop_sequence,
                GTFSStopTime.arrival_time,
                GTFSStopTime.departure_time,
            )
            .where(GTFSStopTime.trip_id == trip_id)
            .order_by(GTFSStopTime.stop_sequence)
        )
        stop_rows = stops_result.all()

        if not stop_rows:
            return None

        # Parse stop times
        parsed_stops: list[tuple[str, datetime | None, datetime | None]] = []
        origin_scheduled_time: datetime | None = None

        for station_code, _sequence, arrival_str, departure_str in stop_rows:
            if not station_code:
                continue

            arrival_dt = self._parse_gtfs_time(arrival_str, target_date, "PATH")
            departure_dt = self._parse_gtfs_time(departure_str, target_date, "PATH")

            parsed_stops.append((station_code, arrival_dt, departure_dt))

            # Record origin departure time for adjustment
            if station_code == origin_station and departure_dt:
                origin_scheduled_time = departure_dt

        if not parsed_stops or origin_scheduled_time is None:
            return None

        # Verify the route goes origin -> destination
        if (
            parsed_stops[0][0] != origin_station
            or parsed_stops[-1][0] != destination_station
        ):
            logger.debug(
                "path_trip_wrong_route",
                expected_origin=origin_station,
                expected_dest=destination_station,
                actual_origin=parsed_stops[0][0],
                actual_dest=parsed_stops[-1][0],
            )
            return None

        # Calculate time delta and adjust all stop times
        time_delta = departure_time - origin_scheduled_time

        adjusted_stops: list[tuple[str, datetime | None, datetime | None]] = []
        for station_code, arrival_dt, departure_dt in parsed_stops:
            adjusted_arrival = arrival_dt + time_delta if arrival_dt else None
            adjusted_departure = departure_dt + time_delta if departure_dt else None
            adjusted_stops.append((station_code, adjusted_arrival, adjusted_departure))

        logger.debug(
            "path_stop_times_from_origin",
            origin=origin_station,
            destination=destination_station,
            stop_count=len(adjusted_stops),
            time_delta_minutes=time_delta.total_seconds() / 60,
        )

        return adjusted_stops

    async def _find_trip_from_origin_to_destination(
        self,
        db: AsyncSession,
        origin_station: str,
        destination_station: str,
        service_ids: set[str],
    ) -> int | None:
        """Find a GTFS trip that goes from origin to destination.

        Args:
            db: Database session
            origin_station: Station code where trip should start
            destination_station: Station code where trip should end
            service_ids: Active service IDs

        Returns:
            Database ID of a matching GTFSTrip, or None if not found
        """
        from sqlalchemy import func

        # Find trips where first stop is origin and last stop is destination
        # Subquery for min stop_sequence (origin)
        min_seq_subq = (
            select(
                GTFSStopTime.trip_id,
                func.min(GTFSStopTime.stop_sequence).label("min_seq"),
            )
            .group_by(GTFSStopTime.trip_id)
            .subquery()
        )

        # Subquery for max stop_sequence (destination)
        max_seq_subq = (
            select(
                GTFSStopTime.trip_id,
                func.max(GTFSStopTime.stop_sequence).label("max_seq"),
            )
            .group_by(GTFSStopTime.trip_id)
            .subquery()
        )

        # Find trips that match both criteria
        # First, find trips where origin is the first stop
        origin_trips = (
            select(GTFSTrip.id)
            .join(min_seq_subq, GTFSTrip.id == min_seq_subq.c.trip_id)
            .join(
                GTFSStopTime,
                and_(
                    GTFSStopTime.trip_id == GTFSTrip.id,
                    GTFSStopTime.stop_sequence == min_seq_subq.c.min_seq,
                ),
            )
            .where(
                and_(
                    GTFSTrip.data_source == "PATH",
                    GTFSTrip.service_id.in_(service_ids),
                    GTFSStopTime.station_code == origin_station,
                )
            )
        ).subquery()

        # Then find trips where destination is the last stop
        result = await db.execute(
            select(GTFSTrip.id)
            .join(max_seq_subq, GTFSTrip.id == max_seq_subq.c.trip_id)
            .join(
                GTFSStopTime,
                and_(
                    GTFSStopTime.trip_id == GTFSTrip.id,
                    GTFSStopTime.stop_sequence == max_seq_subq.c.max_seq,
                ),
            )
            .where(
                and_(
                    GTFSTrip.id.in_(select(origin_trips.c.id)),
                    GTFSStopTime.station_code == destination_station,
                )
            )
            .limit(1)
        )
        row = result.first()
        return row[0] if row else None

    async def get_scheduled_departures(
        self,
        db: AsyncSession,
        from_station: str,
        to_station: str | None,
        target_date: date,
        limit: int = 50,
        data_sources: list[str] | None = None,
        time_from: datetime | None = None,
        line_codes: list[str] | None = None,
        label_matched_stop: bool = False,
        time_to: datetime | None = None,
    ) -> DeparturesResponse:
        """Get scheduled departures from GTFS data for a future date.

        Args:
            db: Database session
            from_station: Departure station code
            to_station: Destination station code (optional)
            target_date: The date to get schedules for
            limit: Maximum number of results
            data_sources: If provided, only query these data sources
            time_from: If provided, only return departures at or after this time.
                Applied after sort, before limit — critical for high-frequency
                providers (e.g. SUBWAY) whose first `limit` trains would
                otherwise all fall inside the overnight window.
            time_to: If provided, only return departures before this time,
                filtered in SQL so a caller wanting a narrow slice (the
                departures merge's next-service-day overlap, issue #2070)
                does not build the day's first 250 rows to discard them.
            line_codes: If provided, only return these canonical line codes.
                Applied in SQL before the per-source result cap.
            label_matched_stop: Label boarding and alighting with the concrete
                equivalent stop matched in GTFS instead of the requested code.

        Returns:
            DeparturesResponse with scheduled trains
        """
        departures: list[TrainDeparture] = []

        # All known GTFS data sources
        all_source_names = [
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

        # Filter to requested sources if specified, then prune to sources that
        # serve from_station (and to_station when provided) so unscoped boards
        # don't fan out across non-serving systems (issue #2084).
        sources_to_query = (
            [s for s in all_source_names if s in data_sources]
            if data_sources
            else all_source_names
        )
        serving_sources = data_sources_for_station(from_station)
        if to_station:
            serving_sources = serving_sources & data_sources_for_station(to_station)
        sources_to_query = [s for s in sources_to_query if s in serving_sources]

        # Get active service IDs only for requested sources
        all_services: dict[str, set[str]] = {}
        for source in sources_to_query:
            service_ids = await self.get_active_service_ids(db, source, target_date)
            if service_ids:
                all_services[source] = service_ids

        for data_source, service_ids in all_services.items():
            source_departures = await self._query_departures_for_source(
                db=db,
                data_source=data_source,
                service_ids=service_ids,
                from_station=from_station,
                to_station=to_station,
                target_date=target_date,
                time_from=time_from,
                line_codes=line_codes,
                label_matched_stop=label_matched_stop,
                time_to=time_to,
            )
            departures.extend(source_departures)

        if line_codes:
            requested_line_codes = set(line_codes)
            departures = [
                departure
                for departure in departures
                if departure.line.code in requested_line_codes
            ]

        # Sort by departure time
        # Use timezone-aware constant for safe comparison with ET-localized times
        departures.sort(key=lambda d: d.departure.scheduled_time or DATETIME_MAX_ET)

        # Apply limit
        departures = departures[:limit]

        return DeparturesResponse(
            departures=departures,
            metadata={
                "from_station": {
                    "code": from_station,
                    "name": get_station_name(from_station),
                },
                "to_station": (
                    {
                        "code": to_station,
                        "name": get_station_name(to_station),
                    }
                    if to_station
                    else None
                ),
                "count": len(departures),
                "generated_at": now_et().isoformat(),
            },
        )

    async def _query_departures_for_source(
        self,
        db: AsyncSession,
        data_source: str,
        service_ids: set[str],
        from_station: str,
        to_station: str | None,
        target_date: date,
        time_from: datetime | None = None,
        line_codes: list[str] | None = None,
        label_matched_stop: bool = False,
        time_to: datetime | None = None,
    ) -> list[TrainDeparture]:
        """Query GTFS tables for departures from a specific data source."""
        departures: list[TrainDeparture] = []

        # Translate time_from into a GTFS HH:MM:SS cutoff so we can filter in
        # SQL. Without this, the LIMIT below truncates high-frequency providers
        # (SUBWAY) to overnight-only departures sorted by clock time.
        time_from_cutoff = (
            self._gtfs_time_cutoff(time_from, target_date, data_source)
            if time_from is not None
            else None
        )
        later_stop = aliased(GTFSStopTime)
        to_codes = expand_station_codes(to_station) if to_station else None
        later_stop_conditions = [
            later_stop.trip_id == GTFSStopTime.trip_id,
            later_stop.stop_sequence > GTFSStopTime.stop_sequence,
        ]
        if to_codes is not None:
            later_stop_conditions.append(later_stop.station_code.in_(to_codes))
        where_clauses = [
            GTFSTrip.data_source == data_source,
            GTFSTrip.service_id.in_(service_ids),
            GTFSStopTime.station_code.in_(expand_station_codes(from_station)),
            # Without to_station: a trip's last stop is where it terminates, not
            # a departure (issue #1882). With to_station: requiring a later stop
            # at to_codes both excludes terminating trips and keeps non-matching
            # branches at hubs (NY, GCT, JAM, S127) from consuming the 250-row
            # cap before Python filters to_station (issue #2084).
            exists().where(*later_stop_conditions),
        ]
        if time_from_cutoff is not None:
            where_clauses.append(GTFSStopTime.departure_time >= time_from_cutoff)
        if time_to is not None:
            time_to_cutoff = self._gtfs_time_cutoff(time_to, target_date, data_source)
            if time_to_cutoff is None:
                # time_to is at or before the service day's start: no row on
                # target_date can depart before it.
                return []
            where_clauses.append(GTFSStopTime.departure_time < time_to_cutoff)

        if line_codes:
            requested_line_codes = set(line_codes)
            wants_njt_bergen = data_source == "NJT" and "BE" in requested_line_codes
            wants_njt_main = data_source == "NJT" and "MA" in requested_line_codes
            routes_result = await db.execute(
                select(
                    GTFSRoute.id,
                    GTFSRoute.route_id,
                    GTFSRoute.route_short_name,
                    GTFSRoute.route_long_name,
                    GTFSRoute.route_color,
                ).where(GTFSRoute.data_source == data_source)
            )
            matching_route_ids: list[int] = []
            njt_combined_route_ids: list[int] = []
            for route in routes_result:
                route_line_code = self._route_info_for_gtfs_route(
                    data_source=data_source,
                    gtfs_route_id=route.route_id,
                    route_short=route.route_short_name,
                    route_long=route.route_long_name,
                    route_color=route.route_color,
                )[0]
                is_njt_combined = data_source == "NJT" and route_line_code == "MA"
                if route_line_code in requested_line_codes or (
                    is_njt_combined and wants_njt_bergen
                ):
                    matching_route_ids.append(route.id)
                    if is_njt_combined:
                        njt_combined_route_ids.append(route.id)
            if not matching_route_ids:
                return []
            where_clauses.append(GTFSTrip.route_id.in_(matching_route_ids))

            # NJT combines Main and Bergen County onto a single GTFS route
            # (MNBN/MNBNP -> "MA"). Push the Bergen-stop branch check into SQL
            # before the 250-row cap when only one of MA/BE is requested so the
            # sibling line neither leaks into the response nor consumes the cap.
            if njt_combined_route_ids and wants_njt_bergen != wants_njt_main:
                bergen_stop = aliased(GTFSStopTime)
                is_bergen_trip = exists().where(
                    bergen_stop.trip_id == GTFSTrip.id,
                    bergen_stop.station_code.in_(NJT_BERGEN_ONLY_STATIONS),
                )
                branch_filter = is_bergen_trip if wants_njt_bergen else ~is_bergen_trip
                if len(njt_combined_route_ids) == len(matching_route_ids):
                    where_clauses.append(branch_filter)
                else:
                    where_clauses.append(
                        or_(
                            GTFSTrip.route_id.notin_(njt_combined_route_ids),
                            branch_filter,
                        )
                    )

        # Find trips that have the from_station
        # We need to join trips -> stop_times to find matching trips
        result = await db.execute(
            select(
                GTFSTrip.id,
                GTFSTrip.trip_id,  # GTFS trip_id string for unique identification
                GTFSTrip.train_id,
                GTFSTrip.trip_headsign,
                GTFSTrip.service_id,
                GTFSRoute.route_id,  # GTFS route_id string (e.g., "859")
                GTFSRoute.route_short_name,
                GTFSRoute.route_long_name,
                GTFSRoute.route_color,
                GTFSStopTime.departure_time,
                GTFSStopTime.stop_sequence,
                GTFSStopTime.station_code,
            )
            .join(GTFSRoute, GTFSTrip.route_id == GTFSRoute.id)
            .join(GTFSStopTime, GTFSTrip.id == GTFSStopTime.trip_id)
            .where(and_(*where_clauses))
            .order_by(GTFSStopTime.departure_time)
            # Cap results to avoid fetching hundreds of trips for high-volume
            # providers like SUBWAY. Callers apply their own limit (typically
            # 50-200) after merge/filter, so 250 provides ample headroom.
            .limit(250)
        )

        trips_data = result.all()

        # Pre-fetch destination station data in one query to avoid N+1 problem
        to_station_data: dict[int, list[tuple[str | None, str | None, int, str]]] = {}
        if to_codes is not None and trips_data:
            trip_ids = [row[0] for row in trips_data]
            dest_result = await db.execute(
                select(
                    GTFSStopTime.trip_id,
                    GTFSStopTime.arrival_time,
                    GTFSStopTime.departure_time,
                    GTFSStopTime.stop_sequence,
                    GTFSStopTime.station_code,
                ).where(
                    and_(
                        GTFSStopTime.trip_id.in_(trip_ids),
                        GTFSStopTime.station_code.in_(to_codes),
                    )
                )
            )
            for dest_row in dest_result.all():
                to_station_data.setdefault(dest_row[0], []).append(
                    (dest_row[1], dest_row[2], dest_row[3], dest_row[4])
                )

        # Identify NJT Main/Bergen trips that run via the Bergen County branch
        # (only queried when NJT returned combined-route trips).
        njt_bergen_trip_ids: set[int] = set()
        if data_source == "NJT" and trips_data:
            combined_trip_ids = {
                row[0]
                for row in trips_data
                if self._route_info_for_gtfs_route(
                    data_source=data_source,
                    gtfs_route_id=row[5],
                    route_short=row[6],
                    route_long=row[7],
                    route_color=row[8],
                )[0]
                == "MA"
            }
            if combined_trip_ids:
                bergen_result = await db.execute(
                    select(GTFSStopTime.trip_id)
                    .where(
                        GTFSStopTime.trip_id.in_(combined_trip_ids),
                        GTFSStopTime.station_code.in_(NJT_BERGEN_ONLY_STATIONS),
                    )
                    .distinct()
                )
                njt_bergen_trip_ids = {
                    trip_id
                    for trip_id in bergen_result.scalars().all()
                    if trip_id is not None
                }

        for row in trips_data:
            (
                db_trip_id,
                gtfs_trip_id,  # GTFS trip_id string for unique identification
                train_id,
                headsign,
                service_id,
                gtfs_route_id,  # GTFS route_id string (e.g., "859")
                route_short,
                route_long,
                route_color,
                dep_time_str,
                dep_sequence,
                matched_from_station,
            ) = row

            # If to_station specified, verify this trip also stops there after from_station
            arrival_time_str = None
            matched_to_station = None
            if to_station:
                dest_info = min(
                    (
                        candidate
                        for candidate in to_station_data.get(db_trip_id, [])
                        if candidate[2] > dep_sequence
                    ),
                    key=lambda candidate: candidate[2],
                    default=None,
                )
                if not dest_info:
                    # Trip doesn't stop at destination, or stops before origin
                    continue
                arrival_time_str = dest_info[0]
                if label_matched_stop and not arrival_time_str:
                    arrival_time_str = dest_info[1]
                matched_to_station = dest_info[3]

            # Parse times
            departure_dt = self._parse_gtfs_time(dep_time_str, target_date, data_source)
            arrival_dt = (
                self._parse_gtfs_time(arrival_time_str, target_date, data_source)
                if arrival_time_str
                else None
            )

            if not departure_dt:
                continue

            line_code, line_name, line_color = self._route_info_for_gtfs_route(
                data_source=data_source,
                gtfs_route_id=gtfs_route_id,
                route_short=route_short,
                route_long=route_long,
                route_color=route_color,
                is_njt_bergen=db_trip_id in njt_bergen_trip_ids,
            )

            # Determine effective train_id:
            # - If train_id is set (from trip_short_name, e.g., Amtrak/NJT), use it
            # - Otherwise fall back to gtfs_trip_id for lookup purposes
            # For Amtrak, train_id will be the actual train number (e.g., "112")
            # NJT GTFS has no trip_short_name; its train number comes from
            # block_id (GTFS_BLOCK_ID_TRAIN_NUMBER_ROUTE_TYPES), so NJT rows
            # dedup against real-time by train number like Amtrak's.
            effective_train_id = train_id if train_id else gtfs_trip_id

            # Add "A" prefix for Amtrak to match real-time format (e.g., "112" -> "A112")
            if (
                data_source == "AMTRAK"
                and effective_train_id
                and not effective_train_id.startswith("A")
            ):
                effective_train_id = f"A{effective_train_id}"

            # Add "L" prefix for LIRR to match real-time format (e.g., "181" -> "L181")
            if data_source == "LIRR" and effective_train_id:
                effective_train_id = _lirr_train_id_from_gtfs(effective_train_id)

            # Add "M" prefix for MNR to match real-time format (e.g., "671" -> "M671")
            if data_source == "MNR" and effective_train_id:
                effective_train_id = f"M{effective_train_id}"

            # Add "S{route}-" prefix for SUBWAY to distinguish from other systems.
            # Use full GTFS trip_id (not truncated) so detail endpoint can
            # reverse-lookup the trip by stripping the prefix.
            if (
                data_source == "SUBWAY"
                and effective_train_id
                and not effective_train_id.startswith("S")
            ):
                route_prefix = route_short or "X"
                effective_train_id = f"S{route_prefix}-{effective_train_id}"

            departure = TrainDeparture(
                train_id=effective_train_id,
                journey_date=target_date,
                line=LineInfo(code=line_code, name=line_name, color=line_color),
                destination=headsign or "Unknown",
                departure=StationInfo(
                    code=(matched_from_station if label_matched_stop else from_station),
                    name=get_station_name(
                        matched_from_station if label_matched_stop else from_station
                    ),
                    scheduled_time=departure_dt,
                    updated_time=None,
                    actual_time=None,
                    track=None,
                ),
                arrival=(
                    StationInfo(
                        code=(
                            matched_to_station
                            if label_matched_stop and matched_to_station
                            else to_station
                        ),
                        name=get_station_name(
                            matched_to_station
                            if label_matched_stop and matched_to_station
                            else to_station
                        ),
                        scheduled_time=arrival_dt,
                        updated_time=None,
                        actual_time=None,
                        track=None,
                    )
                    if to_station
                    and (
                        arrival_dt
                        or (label_matched_stop and matched_to_station is not None)
                    )
                    else None
                ),
                train_position=TrainPosition(
                    last_departed_station_code=None,
                    at_station_code=None,
                    next_station_code=None,
                    between_stations=False,
                ),
                data_freshness=DataFreshness(
                    last_updated=now_et(),
                    age_seconds=0,
                    update_count=None,
                    collection_method=None,
                ),
                data_source=data_source,
                observation_type="SCHEDULED",
                is_cancelled=False,
            )
            departures.append(departure)

        return departures

    @staticmethod
    def _route_info_for_gtfs_route(
        *,
        data_source: str,
        gtfs_route_id: str,
        route_short: str | None,
        route_long: str | None,
        route_color: str | None,
        is_njt_bergen: bool = False,
    ) -> tuple[str, str, str]:
        """Resolve a stored GTFS route to canonical code, name, and color."""
        resolver = _ROUTE_INFO_RESOLVERS.get(data_source)
        resolved = resolver(gtfs_route_id) if resolver else None

        if resolved:
            line_code, line_name, line_color = resolved
        else:
            if data_source == "NJT" and route_short:
                line_code = NJT_LINE_CODE_MAPPING.get(route_short, route_short)
            elif data_source == "SUBWAY":
                line_code = route_short or f"SUBWAY-{gtfs_route_id}"
            elif data_source in ("SEPTA_RR", "SEPTA_METRO"):
                line_code = route_short or f"SEPTA-{gtfs_route_id}"
            else:
                line_code = route_short or _FALLBACK_LINE_CODES.get(
                    data_source, data_source[:2]
                )
            line_name = (
                route_long
                or route_short
                or (
                    f"Subway {gtfs_route_id}"
                    if data_source == "SUBWAY"
                    else _FALLBACK_LINE_NAMES.get(data_source, data_source)
                )
            )
            if data_source == "NJT" and line_code == "MA" and is_njt_bergen:
                line_code = "BE"
                if route_short != "MNBNP":
                    line_name = NJT_BERGEN_COUNTY.name
            line_color = route_color or DEFAULT_LINE_COLORS.get(data_source, "#666666")

        if not line_color.startswith("#"):
            line_color = f"#{line_color}"
        return line_code[:20], line_name, line_color

    async def get_feed_statuses(
        self, db: AsyncSession, data_sources: Sequence[str]
    ) -> list[GTFSFeedStatus]:
        """Report stored-feed freshness for each requested source.

        Sources with no ``gtfs_feed_info`` row at all, and sources whose row has
        never recorded a successful parse, both come back with
        ``age_hours=None`` — which :attr:`GTFSFeedStatus.is_stale` treats as
        stale. Absence of a feed is a worse state than an old feed, not a
        missing data point to be skipped over.

        ``days_until_feed_end`` and ``days_until_feed_start`` are resolved here
        rather than inside :attr:`GTFSFeedStatus.is_lapsed` /
        :attr:`GTFSFeedStatus.is_not_yet_active` so the dataclass stays a pure
        value object with no hidden clock read — the same reason ``age_hours``
        is precomputed. "Today" is deliberately the Eastern date for every
        source — the serving path asks ``get_active_service_ids`` for the ET
        date regardless of agency timezone, so it is the clock that decides
        whether departures are actually served; see the comment in the loop.
        """
        rows = (
            (
                await db.execute(
                    select(GTFSFeedInfo).where(
                        GTFSFeedInfo.data_source.in_(list(data_sources))
                    )
                )
            )
            .scalars()
            .all()
        )
        by_source = {row.data_source: row for row in rows}

        now = now_et()
        # One Eastern date for every source, deliberately. GTFS calendar dates
        # are agency-local, so a per-source date (utils/time.now_for_provider)
        # would be the spec-correct reading — but it is not what this check is
        # for. `get_active_service_ids` is asked for the Eastern date on every
        # source (services/departure.py), so the Eastern date is what decides
        # whether departures are actually served. Judging the bundle by the
        # agency's own date would report BART "not yet active" — and fail the
        # deployment gate — for the three hours after Eastern midnight during
        # which its departures are being served fine. The residual skew belongs
        # to the serving path's ET dating, not here; every source that reaches
        # this loop today is Eastern (BART and Metra are in the disabled set).
        today = now.date()
        statuses = []
        for source in data_sources:
            feed_info = by_source.get(source)
            parsed_at = feed_info.last_successful_parse_at if feed_info else None
            end_date = feed_info.feed_end_date if feed_info else None
            start_date = feed_info.feed_start_date if feed_info else None
            statuses.append(
                GTFSFeedStatus(
                    data_source=source,
                    last_successful_parse_at=parsed_at,
                    age_hours=(
                        round((now - parsed_at).total_seconds() / 3600, 1)
                        if parsed_at
                        else None
                    ),
                    trip_count=feed_info.trip_count if feed_info else None,
                    error_message=feed_info.error_message if feed_info else None,
                    feed_end_date=end_date,
                    days_until_feed_end=((end_date - today).days if end_date else None),
                    feed_start_date=start_date,
                    days_until_feed_start=(
                        (start_date - today).days if start_date else None
                    ),
                )
            )
        return statuses

    async def is_feed_available(self, db: AsyncSession, data_source: str) -> bool:
        """Check if GTFS data is available for a data source."""
        result = await db.execute(
            select(GTFSFeedInfo.last_successful_parse_at).where(
                GTFSFeedInfo.data_source == data_source
            )
        )
        row = result.first()
        return row is not None and row[0] is not None

    async def get_feed_info(
        self, db: AsyncSession, data_source: str
    ) -> GTFSFeedInfo | None:
        """Get feed info for a data source."""
        result = await db.execute(
            select(GTFSFeedInfo).where(GTFSFeedInfo.data_source == data_source)
        )
        return result.scalar_one_or_none()

    async def _find_trip_in_source(
        self,
        db: AsyncSession,
        train_id: str,
        source: str,
        service_ids: set[str],
        match_field: str,
    ) -> Any:
        """Find a trip in a specific source by train_id or trip_id.

        Args:
            db: Database session
            train_id: The ID to search for
            source: Data source (NJT, AMTRAK, PATH, PATCO)
            service_ids: Active service IDs for the target date
            match_field: "train_id" or "trip_id"

        Returns:
            Trip row tuple or None if not found
        """
        field = GTFSTrip.train_id if match_field == "train_id" else GTFSTrip.trip_id
        result = await db.execute(
            select(
                GTFSTrip.id,
                GTFSTrip.trip_id,
                GTFSTrip.train_id,
                GTFSTrip.trip_headsign,
                GTFSRoute.route_id,
                GTFSRoute.route_short_name,
                GTFSRoute.route_long_name,
                GTFSRoute.route_color,
            )
            .join(GTFSRoute, GTFSTrip.route_id == GTFSRoute.id)
            .where(
                and_(
                    GTFSTrip.data_source == source,
                    GTFSTrip.service_id.in_(service_ids),
                    field == train_id,
                )
            )
        )
        return result.first()

    async def get_train_details(
        self,
        db: AsyncSession,
        train_id: str,
        target_date: date,
        data_source: str | None = None,
    ) -> TrainDetails | None:
        """Get train details from GTFS data for future dates.

        Args:
            db: Database session
            train_id: Train ID or GTFS trip_id to look up
            target_date: The date to get schedule for
            data_source: Optional data source filter (NJT, AMTRAK, PATH, PATCO).
                        If provided, only searches that source.
                        If not provided, uses two-phase search:
                        1. Search all sources for train_id (real train numbers)
                        2. Fall back to trip_id (GTFS internal IDs)

        Returns:
            TrainDetails if the train is found in GTFS, None otherwise.
        """
        logger.info(
            "gtfs_get_train_details",
            train_id=train_id,
            target_date=str(target_date),
            data_source=data_source,
        )

        # Normalize prefixed train IDs: strip prefix for lookup since GTFS stores without it
        # (We add prefixes for display consistency with real-time data)
        search_train_id = (
            _strip_source_prefix(train_id, data_source) if data_source else train_id
        )

        from trackrat.services.departure import active_data_sources

        sources_to_search = active_data_sources([data_source] if data_source else None)

        # Cache service_ids per source to avoid repeated queries
        source_service_ids: dict[str, set[str]] = {}
        for source in sources_to_search:
            service_ids = await self.get_active_service_ids(db, source, target_date)
            if service_ids:
                source_service_ids[source] = service_ids

        trip_row = None
        matched_source = None

        if data_source:
            # Single source mode: try train_id first, then trip_id
            if data_source in source_service_ids:
                service_ids = source_service_ids[data_source]
                trip_row = await self._find_trip_in_source(
                    db, search_train_id, data_source, service_ids, "train_id"
                )
                if not trip_row:
                    trip_row = await self._find_trip_in_source(
                        db, search_train_id, data_source, service_ids, "trip_id"
                    )
                if trip_row:
                    matched_source = data_source
        else:
            # Two-phase search: prioritize train_id (real numbers) over trip_id (GTFS IDs)
            # Phase 1: Search all sources for train_id match
            for source, service_ids in source_service_ids.items():
                # Strip source-specific prefix (e.g., A112->112, S1-trip->trip)
                lookup_id = _strip_source_prefix(train_id, source)
                trip_row = await self._find_trip_in_source(
                    db, lookup_id, source, service_ids, "train_id"
                )
                if trip_row:
                    matched_source = source
                    break

            # Phase 2: Fall back to trip_id match
            if not trip_row:
                for source, service_ids in source_service_ids.items():
                    lookup_id = _strip_source_prefix(train_id, source)
                    trip_row = await self._find_trip_in_source(
                        db, lookup_id, source, service_ids, "trip_id"
                    )
                    if trip_row:
                        matched_source = source
                        break

        if not trip_row or not matched_source:
            logger.info(
                "gtfs_train_details_not_found",
                train_id=train_id,
                target_date=str(target_date),
                data_source=data_source,
            )
            return None

        (
            db_trip_id,
            gtfs_trip_id,  # GTFS trip_id string
            stored_train_id,  # train_id from trip_short_name (e.g., Amtrak "112")
            headsign,
            gtfs_route_id,  # GTFS route_id string
            route_short,
            route_long,
            route_color,
        ) = trip_row

        # Get all stops for this trip
        stops_result = await db.execute(
            select(
                GTFSStopTime.station_code,
                GTFSStopTime.stop_sequence,
                GTFSStopTime.arrival_time,
                GTFSStopTime.departure_time,
            )
            .where(GTFSStopTime.trip_id == db_trip_id)
            .order_by(GTFSStopTime.stop_sequence)
        )
        stop_rows = stops_result.all()

        if not stop_rows:
            logger.info(
                "gtfs_train_details_no_stops",
                train_id=train_id,
                target_date=str(target_date),
                data_source=matched_source,
            )
            return None

        # Build stops list (skip stops without mapped station codes)
        stops: list[StopDetails] = []
        for station_code, stop_sequence, arrival_time, departure_time in stop_rows:
            if not station_code:
                continue

            arrival_dt = self._parse_gtfs_time(
                arrival_time, target_date, matched_source
            )
            departure_dt = self._parse_gtfs_time(
                departure_time, target_date, matched_source
            )

            stops.append(
                StopDetails(
                    station=SimpleStationInfo(
                        code=station_code,
                        name=get_station_name(station_code),
                    ),
                    stop_sequence=stop_sequence or 0,
                    scheduled_arrival=arrival_dt,
                    scheduled_departure=departure_dt,
                    updated_arrival=None,
                    updated_departure=None,
                    actual_arrival=None,
                    actual_departure=None,
                    track=None,
                    track_assigned_at=None,
                    raw_status=RawStopStatus(
                        amtrak_status=None,
                        njt_departed_flag=None,
                    ),
                    has_departed_station=False,
                    predicted_arrival=None,
                    predicted_arrival_samples=None,
                )
            )

        if not stops:
            logger.info(
                "gtfs_train_details_no_mapped_stops",
                train_id=train_id,
                target_date=str(target_date),
                data_source=matched_source,
            )
            return None

        # Use stored_train_id (trip_short_name, or NJT block_id) if available (e.g., Amtrak "112", NJT "3243")
        # Otherwise use gtfs_trip_id as fallback
        effective_train_id = stored_train_id if stored_train_id else gtfs_trip_id

        # Add "A" prefix for Amtrak to match real-time format (e.g., "112" -> "A112")
        if (
            matched_source == "AMTRAK"
            and effective_train_id
            and not effective_train_id.startswith("A")
        ):
            effective_train_id = f"A{effective_train_id}"

        # Add "L" prefix for LIRR to match real-time format (e.g., "181" -> "L181")
        if matched_source == "LIRR" and effective_train_id:
            effective_train_id = _lirr_train_id_from_gtfs(effective_train_id)

        # Add "M" prefix for MNR to match real-time format (e.g., "671" -> "M671")
        if matched_source == "MNR" and effective_train_id:
            effective_train_id = f"M{effective_train_id}"

        # Add "S{route}-" prefix for SUBWAY (full trip_id, not truncated)
        if (
            matched_source == "SUBWAY"
            and effective_train_id
            and not effective_train_id.startswith("S")
        ):
            effective_train_id = f"S{route_short or 'X'}-{effective_train_id}"

        is_njt_bergen = matched_source == "NJT" and any(
            stop.station.code in NJT_BERGEN_ONLY_STATIONS for stop in stops
        )
        line_code, line_name, line_color = self._route_info_for_gtfs_route(
            data_source=matched_source,
            gtfs_route_id=gtfs_route_id,
            route_short=route_short,
            route_long=route_long,
            route_color=route_color,
            is_njt_bergen=is_njt_bergen,
        )

        # Get origin and destination from stops
        origin_stop = stops[0]
        dest_stop = stops[-1]

        # Get feed info for last_updated time
        feed_info = await self.get_feed_info(db, matched_source)
        last_updated = feed_info.last_successful_parse_at if feed_info else now_et()

        logger.info(
            "gtfs_train_details_found",
            train_id=effective_train_id,
            data_source=matched_source,
            stops_count=len(stops),
        )

        return TrainDetails(
            train_id=effective_train_id,
            journey_date=target_date,
            line=LineInfo(code=line_code, name=line_name, color=line_color),
            route=RouteInfo(
                origin=origin_stop.station.name,
                destination=headsign or dest_stop.station.name,
                origin_code=origin_stop.station.code,
                destination_code=dest_stop.station.code,
            ),
            train_position=TrainPosition(
                last_departed_station_code=None,
                at_station_code=None,
                next_station_code=None,
                between_stations=False,
            ),
            stops=stops,
            data_freshness=DataFreshness(
                last_updated=last_updated or now_et(),
                age_seconds=int(
                    (now_et() - (last_updated or now_et())).total_seconds()
                ),
                update_count=None,
                collection_method="scheduled",
            ),
            data_source=matched_source,
            observation_type="SCHEDULED",
            raw_train_state=None,
            is_cancelled=False,
            is_completed=False,
            progress=None,
            predicted_arrival=None,
        )

    async def materialize_scheduled_journey(
        self,
        db: AsyncSession,
        train_id: str,
        target_date: date,
        data_source: str | None = None,
    ) -> TrainJourney | None:
        """Create a SCHEDULED ``train_journeys`` row from GTFS static data.

        Live Activities can be started for SCHEDULED trains that exist only in
        the GTFS static schedule (no ``train_journeys`` row until discovery
        observes the train). The Live Activity push job queries ``train_journeys``
        exclusively and has no GTFS fallback, so without a row it logs
        ``journey_not_found_for_live_activity`` every cycle and never pushes an
        update — the on-device countdown goes static (issue #1298).

        Materializing a SCHEDULED row lets the push job deliver scheduled-time
        updates immediately. NJT/Amtrak discovery later upgrades the same row to
        OBSERVED in place, matched via the ``unique_train_journey`` key
        (train_id, journey_date, data_source), so no duplicate is created. Only
        sources in ``MATERIALIZE_SCHEDULED_SOURCES`` are eligible — GTFS-RT
        systems mint their own train_ids and would orphan the materialized row.

        Returns the existing or newly-created journey, or ``None`` if the train
        is not present in GTFS, has no usable scheduled departure, or belongs to
        a source without in-place SCHEDULED→OBSERVED upgrade.
        """
        existing: TrainJourney | None = await db.scalar(
            self._scheduled_journey_lookup(train_id, target_date, data_source)
        )
        if existing:
            return existing

        details = await self.get_train_details(
            db, train_id, target_date, data_source=data_source
        )
        if details is None or not details.stops:
            return None

        # Gate on the *resolved* source: a null data_source (older iOS clients)
        # only resolves to a concrete source after get_train_details' two-phase
        # search. Materializing for any other source would create a row no
        # collector adopts, silently re-introducing stale Live Activities.
        if details.data_source not in MATERIALIZE_SCHEDULED_SOURCES:
            return None

        origin = details.stops[0]
        dest = details.stops[-1]
        # ``scheduled_departure`` is NOT NULL on TrainJourney; fall back to the
        # origin's scheduled arrival, then bail if neither is available.
        scheduled_departure = origin.scheduled_departure or origin.scheduled_arrival
        if scheduled_departure is None:
            logger.info(
                "gtfs_materialize_no_scheduled_departure",
                train_id=train_id,
                target_date=str(target_date),
            )
            return None

        journey = TrainJourney(
            train_id=details.train_id,
            journey_date=target_date,
            line_code=details.line.code[:15],
            line_name=details.line.name,
            line_color=details.line.color,
            destination=details.route.destination[:100],
            origin_station_code=details.route.origin_code,
            terminal_station_code=details.route.destination_code,
            data_source=details.data_source,
            observation_type="SCHEDULED",
            scheduled_departure=scheduled_departure,
            scheduled_arrival=dest.scheduled_arrival or dest.scheduled_departure,
            has_complete_journey=False,
            stops_count=len(details.stops),
        )
        db.add(journey)
        for stop in details.stops:
            db.add(
                JourneyStop(
                    journey=journey,
                    station_code=stop.station.code,
                    station_name=stop.station.name,
                    stop_sequence=stop.stop_sequence,
                    scheduled_arrival=stop.scheduled_arrival,
                    scheduled_departure=stop.scheduled_departure,
                    has_departed_station=False,
                )
            )

        try:
            await db.flush()
        except IntegrityError:
            # A concurrent request or discovery created the row first — adopt it
            # via the unique_train_journey key instead of failing.
            await db.rollback()
            adopted: TrainJourney | None = await db.scalar(
                self._scheduled_journey_lookup(
                    details.train_id, target_date, details.data_source
                )
            )
            return adopted

        logger.info(
            "gtfs_scheduled_journey_materialized",
            train_id=details.train_id,
            journey_date=str(target_date),
            data_source=details.data_source,
            stops_count=len(details.stops),
        )
        return journey

    @staticmethod
    def _scheduled_journey_lookup(
        train_id: str, target_date: date, data_source: str | None
    ) -> Any:
        """Build the existence query used to dedupe materialized journeys."""
        conditions = [
            TrainJourney.train_id == train_id,
            TrainJourney.journey_date == target_date,
        ]
        if data_source:
            conditions.append(TrainJourney.data_source == data_source)
        return select(TrainJourney).where(and_(*conditions))

    async def get_static_stop_times(
        self,
        db: AsyncSession,
        data_source: str,
        gtfs_trip_id: str,
        target_date: date,
    ) -> list[dict[str, Any]] | None:
        """Get all stops for a GTFS trip from static schedule data.

        Used by MTA collectors to backfill origin/passed stops that are
        missing from GTFS-RT feeds (e.g., LIRR drops origin terminal
        from outbound trips).

        Args:
            db: Database session
            data_source: "LIRR", "MNR", or "SUBWAY"
            gtfs_trip_id: The GTFS trip_id string from the RT feed; for MNR,
                the train number (trip_short_name), since MNR's RT trip_ids
                never appear in GTFS static
            target_date: Service date for time parsing and service_id lookup

        Returns:
            Ordered list of stop dicts with keys: station_code, stop_sequence,
            arrival_time (datetime), departure_time (datetime).
            None if trip not found in static data.
        """
        service_ids = await self.get_active_service_ids(db, data_source, target_date)
        if not service_ids:
            warn_key = (data_source, target_date)
            if warn_key not in GTFSService._empty_service_warned:
                GTFSService._empty_service_warned.add(warn_key)
                logger.error(
                    "gtfs_static_no_active_services",
                    data_source=data_source,
                    target_date=str(target_date),
                )
            return None

        db_trip_id: int | None = None
        trip_train_id: str | None = None
        realtime_trip_id = (
            _subway_realtime_trip_id(gtfs_trip_id) if data_source == "SUBWAY" else None
        )
        if realtime_trip_id == gtfs_trip_id:
            db_trip_id = await self._resolve_subway_static_trip_id(
                db,
                realtime_trip_id,
                target_date,
                service_ids,
            )
            if db_trip_id is None:
                logger.debug(
                    "gtfs_static_trip_not_found",
                    data_source=data_source,
                    trip_id=gtfs_trip_id,
                    target_date=str(target_date),
                    service_id_count=len(service_ids),
                )
                return None
        else:
            trip_row = await self._find_trip_in_source(
                db,
                gtfs_trip_id,
                data_source,
                service_ids,
                "train_id" if data_source == "MNR" else "trip_id",
            )
            if not trip_row:
                # LIRR GTFS-RT uses date-suffix trip_ids (e.g.,
                # "6817_2026-02-24") that don't exist in GTFS static. Extract
                # the train number and try matching trip_short_name.
                train_number = _extract_lirr_train_number(gtfs_trip_id)
                if train_number:
                    trip_row = await self._find_trip_in_source(
                        db, train_number, data_source, service_ids, "train_id"
                    )
                if not trip_row:
                    logger.debug(
                        "gtfs_static_trip_not_found",
                        data_source=data_source,
                        trip_id=gtfs_trip_id,
                        target_date=str(target_date),
                        service_id_count=len(service_ids),
                    )
                    return None
            db_trip_id = trip_row.id
            if isinstance(trip_row.train_id, str) and trip_row.train_id:
                trip_train_id = trip_row.train_id

        stops_result = await db.execute(
            select(
                GTFSStopTime.station_code,
                GTFSStopTime.stop_sequence,
                GTFSStopTime.arrival_time,
                GTFSStopTime.departure_time,
            )
            .where(GTFSStopTime.trip_id == db_trip_id)
            .order_by(GTFSStopTime.stop_sequence)
        )

        stop_rows = stops_result.all()
        if not stop_rows:
            return None

        stops = []
        for row in stop_rows:
            arrival_dt = self._parse_gtfs_time(
                row.arrival_time, target_date, data_source
            )
            departure_dt = self._parse_gtfs_time(
                row.departure_time, target_date, data_source
            )
            if not arrival_dt:
                continue
            stop_dict: dict[str, Any] = {
                "station_code": row.station_code,
                "stop_sequence": row.stop_sequence,
                "arrival_time": arrival_dt,
                "departure_time": departure_dt or arrival_dt,
            }
            if trip_train_id is not None:
                stop_dict["train_id"] = trip_train_id
            stops.append(stop_dict)

        return stops if stops else None

    async def get_scheduled_departure_at_station(
        self,
        db: AsyncSession,
        data_source: str,
        train_id: str,
        target_date: date,
        station_code: str,
    ) -> datetime | None:
        """Static-schedule departure of a train (by train number) at one station.

        Used by the NJT collector to resolve an origin's scheduled departure
        when getTrainStopList omits SCHED_DEP_DATE (issue #2041).

        Returns:
            The scheduled departure, or None when no active trip for that train
            number on ``target_date`` stops at ``station_code``, or when active
            trips disagree on the time there. ``GTFSTrip.train_id`` is not
            unique, so the station filter runs in the same query as the trip
            match rather than after picking an arbitrary trip.
        """
        service_ids = await self.get_active_service_ids(db, data_source, target_date)
        if not service_ids:
            return None
        result = await db.execute(
            select(GTFSStopTime.departure_time)
            .join(GTFSTrip, GTFSStopTime.trip_id == GTFSTrip.id)
            .where(
                GTFSTrip.data_source == data_source,
                GTFSTrip.service_id.in_(service_ids),
                GTFSTrip.train_id == train_id,
                GTFSStopTime.station_code == station_code,
                GTFSStopTime.departure_time.is_not(None),
            )
            .distinct()
        )
        departure_times = [t for t in result.scalars().all() if t is not None]
        if len(departure_times) != 1:
            if departure_times:
                logger.warning(
                    "gtfs_station_departure_ambiguous",
                    data_source=data_source,
                    train_id=train_id,
                    target_date=str(target_date),
                    station_code=station_code,
                    departure_times=sorted(departure_times),
                )
            return None
        return self._parse_gtfs_time(departure_times[0], target_date, data_source)

    async def get_planned_track_at_station(
        self,
        db: AsyncSession,
        data_source: str,
        train_id: str,
        target_date: date,
        station_code: str,
    ) -> str | None:
        """Static-schedule planned track for a train at one station (issue #2078).

        Mirrors ``get_scheduled_departure_at_station``: resolves active GTFS
        services for ``target_date``, strips any display prefix from
        ``train_id`` (e.g., ``M671`` -> ``671``), and returns the planned track
        when active trips agree on a single non-empty track at ``station_code``.
        """
        if not train_id or not data_source:
            return None
        gtfs_train_id = _strip_source_prefix(train_id, data_source)
        service_ids = await self.get_active_service_ids(db, data_source, target_date)
        if not service_ids:
            return None
        station_codes = expand_station_codes(station_code)
        result = await db.execute(
            select(GTFSStopTime.track)
            .join(GTFSTrip, GTFSStopTime.trip_id == GTFSTrip.id)
            .where(
                GTFSTrip.data_source == data_source,
                GTFSTrip.service_id.in_(service_ids),
                GTFSTrip.train_id == gtfs_train_id,
                GTFSStopTime.station_code.in_(station_codes),
                GTFSStopTime.track.is_not(None),
            )
            .distinct()
        )
        tracks = [t for t in result.scalars().all() if t]
        if len(tracks) != 1:
            if tracks:
                logger.warning(
                    "gtfs_planned_track_ambiguous",
                    data_source=data_source,
                    train_id=train_id,
                    target_date=str(target_date),
                    station_code=station_code,
                    tracks=sorted(tracks),
                )
            return None
        return tracks[0]

    async def _resolve_subway_static_trip_id(
        self,
        db: AsyncSession,
        realtime_trip_id: str,
        target_date: date,
        service_ids: set[str],
    ) -> int | None:
        """Resolve one NYCT real-time trip ID through an active-service index."""
        cache_key = (target_date, frozenset(service_ids))
        trip_index = self._subway_rt_trip_id_cache.get(cache_key)
        if trip_index is None:
            result = await db.execute(
                select(GTFSTrip.id, GTFSTrip.trip_id).where(
                    and_(
                        GTFSTrip.data_source == "SUBWAY",
                        GTFSTrip.service_id.in_(service_ids),
                    )
                )
            )
            trip_index = {}
            ambiguous_ids: set[str] = set()
            for db_trip_id, static_trip_id in result.all():
                normalized = _subway_realtime_trip_id(static_trip_id)
                if normalized is None or normalized in ambiguous_ids:
                    continue
                existing = trip_index.get(normalized)
                if existing is not None and existing != db_trip_id:
                    trip_index[normalized] = None
                    ambiguous_ids.add(normalized)
                else:
                    trip_index[normalized] = db_trip_id

            self._subway_rt_trip_id_cache[cache_key] = trip_index
            if ambiguous_ids:
                logger.warning(
                    "gtfs_subway_realtime_trip_ids_ambiguous",
                    target_date=str(target_date),
                    ambiguous_count=len(ambiguous_ids),
                )

            cutoff = now_et().date() - timedelta(days=1)
            stale_keys = [
                key for key in self._subway_rt_trip_id_cache if key[0] < cutoff
            ]
            for key in stale_keys:
                self._subway_rt_trip_id_cache.pop(key, None)

        return trip_index.get(realtime_trip_id)
