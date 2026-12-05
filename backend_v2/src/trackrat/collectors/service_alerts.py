"""
Service alerts collector.

Fetches service alerts from multiple sources:
- MTA (SUBWAY, LIRR, MNR): GTFS-RT service alert feeds
- NJT: NJ Transit getStationMSG API
- WMATA: WMATA Rail Incidents API

Upserts into the service_alerts table. Supports alert types:
- planned_work: scheduled track work, reroutes, suspensions
- alert: real-time delays, incidents
- elevator: elevator/escalator outages
"""

import hashlib
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast

import httpx
from google.transit import gtfs_realtime_pb2
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from trackrat.collectors.base import FeedFetchError
from trackrat.collectors.njt.client import NJTransitAPIError, NJTransitClient
from trackrat.config.stations import (
    LIRR_ALERTS_FEED_URL,
    MNR_ALERTS_FEED_URL,
    SEPTA_METRO_ALERTS_FEED_URL,
    SEPTA_METRO_ROUTE_STATIONS,
    SEPTA_METRO_ROUTES,
    SEPTA_METRO_STATION_NAMES,
    SEPTA_RR_ALERTS_FEED_URL,
    SEPTA_RR_ROUTE_STATIONS,
    SEPTA_RR_ROUTES,
    SEPTA_RR_STATION_NAMES,
    SUBWAY_ALERTS_FEED_URL,
    map_septa_metro_gtfs_stop,
    map_septa_rr_gtfs_stop,
)
from trackrat.db.engine import get_session
from trackrat.models.database import ServiceAlert

logger = logging.getLogger(__name__)

# Feed configuration: data_source -> alert feed URL
MTA_ALERT_FEEDS: dict[str, str] = {
    "SUBWAY": SUBWAY_ALERTS_FEED_URL,
    "LIRR": LIRR_ALERTS_FEED_URL,
    "MNR": MNR_ALERTS_FEED_URL,
}

# SEPTA GTFS-RT alert feeds (standard format, no auth). The Metro feed
# ("septa-pa-us") also carries bus alerts; _remap_septa_alert drops any alert
# whose only affected routes are ones we don't track.
SEPTA_ALERT_FEEDS: dict[str, str] = {
    "SEPTA_RR": SEPTA_RR_ALERTS_FEED_URL,
    "SEPTA_METRO": SEPTA_METRO_ALERTS_FEED_URL,
}

# Raw SEPTA GTFS route_id -> our line_code, per source (e.g. "WTR" -> "SEPTA-WTR").
_SEPTA_ROUTE_TO_LINE_CODE: dict[str, dict[str, str]] = {
    "SEPTA_RR": {rid: info[0] for rid, info in SEPTA_RR_ROUTES.items()},
    "SEPTA_METRO": {rid: info[0] for rid, info in SEPTA_METRO_ROUTES.items()},
}

# Raw SEPTA GTFS stop_id -> our internal station code, per source. A stop_id
# absent from the map is not a station we serve (the Metro feed's bus stops).
_SEPTA_STOP_MAPPERS: dict[str, Callable[[str], str | None]] = {
    "SEPTA_RR": map_septa_rr_gtfs_stop,
    "SEPTA_METRO": map_septa_metro_gtfs_stop,
}


def _build_septa_station_lines(
    data_source: str,
    route_stations: dict[str, tuple[str, ...]],
    station_names: dict[str, str],
) -> dict[str, tuple[str, ...]]:
    """Index internal station code -> the line codes serving it.

    ``*_ROUTE_STATIONS`` lists only the ``direction_id=0`` sequence, and each
    trolley curb stop is its own station, so the opposite-direction stop of a
    pair is absent from every route list. Such a station borrows the lines of
    the same-named station across the street — the two are one physical stop,
    generated from the same GTFS name. Without that, 271 of the 633 SEPTA Metro
    stations would resolve to no line at all.

    A shared display name is only evidence of a directional twin when every
    same-named station carrying direct membership agrees on the same lines. At a
    multimodal complex it does not: "15th St/City Hall" and "Drexel Station at
    30th St" each name a Market-Frankford platform *and* a subway-surface
    trolley platform, so borrowing their union would assert that a trolley curb
    stop is on L1 and push a trolley disruption to Market-Frankford riders.
    Those stay unresolved and fall back to an unscoped alert, which over-shows
    without claiming something false.

    Line order follows the route table, so results are deterministic.
    """
    code_map = _SEPTA_ROUTE_TO_LINE_CODE[data_source]
    order = {code: i for i, code in enumerate(code_map.values())}

    direct: dict[str, list[str]] = {}
    for route_id, stations in route_stations.items():
        code = code_map.get(route_id)
        if code is None:
            continue
        for station in stations:
            codes = direct.setdefault(station, [])
            if code not in codes:
                codes.append(code)

    by_name: dict[str, list[str]] = {}
    for station, name in station_names.items():
        by_name.setdefault(name, []).append(station)

    resolved: dict[str, tuple[str, ...]] = {}
    for station in station_names:
        lines = set(direct.get(station, ()))
        if not lines:
            twin_lines = {
                frozenset(direct[twin])
                for twin in by_name.get(station_names[station], ())
                if twin in direct
            }
            # One agreed line set = a directional twin. Several = a multimodal
            # complex whose name says nothing about which mode this stop serves.
            if len(twin_lines) == 1:
                lines = set(next(iter(twin_lines)))
        if lines:
            resolved[station] = tuple(sorted(lines, key=lambda c: order[c]))
    return resolved


# Internal station code -> line codes serving it, per source. Used to scope a
# stop-only alert to the lines it actually affects.
_SEPTA_STATION_LINES: dict[str, dict[str, tuple[str, ...]]] = {
    "SEPTA_RR": _build_septa_station_lines(
        "SEPTA_RR", SEPTA_RR_ROUTE_STATIONS, SEPTA_RR_STATION_NAMES
    ),
    "SEPTA_METRO": _build_septa_station_lines(
        "SEPTA_METRO", SEPTA_METRO_ROUTE_STATIONS, SEPTA_METRO_STATION_NAMES
    ),
}


def _septa_lines_serving_stations(stations: set[str], data_source: str) -> list[str]:
    """Return our line codes for every line serving one of ``stations``.

    Empty when none of the stations resolves to a line — a one-way trolley curb
    stop whose twin is also missing from the direction-0 sequences.
    """
    index = _SEPTA_STATION_LINES[data_source]
    order = {
        code: i
        for i, code in enumerate(_SEPTA_ROUTE_TO_LINE_CODE[data_source].values())
    }
    codes: set[str] = set()
    for station in stations:
        codes.update(index.get(station, ()))
    return sorted(codes, key=lambda c: order[c])


def _remap_septa_alert(alert: "ParsedAlert", data_source: str) -> "ParsedAlert | None":
    """Adapt a generically-parsed SEPTA alert to our conventions.

    - Maps raw SEPTA route_ids to our line_codes (``"M1"`` -> ``"SEPTA-M1"``).
    - Drops alerts whose only affected routes are ones we don't track (the Metro
      feed carries bus alerts).
    - Scopes stop-only alerts by the stations they name, and drops the ones whose
      stops we do not serve (issue #1630). The ``septa-pa-us`` feed mixes bus and
      Metro alerts, and a bus disruption scoped purely by ``stop_id`` names no
      route at all — so before this it landed with an empty ``affected_route_ids``,
      which every consumer reads as "applies to the whole system": the alerts API
      returns it for any SEPTA_METRO query, the web banner shows it when
      ``affected_route_ids.length === 0``, iOS shows it for want of a route
      mapping, and system-wide subscribers are pushed it.
    - Keeps genuinely unscoped alerts (no routes *and* no stops) system-wide.
    - SEPTA entity_ids are opaque numbers, so classify by header keyword instead
      of the MTA ``lmm:`` prefix convention.

    Only SEPTA takes this path. MTA elevator alerts are legitimately stop-scoped
    and route-less, so applying the stop rule to them would silently drop them.
    """
    code_map = _SEPTA_ROUTE_TO_LINE_CODE[data_source]
    mapped: list[str] = []
    for r in alert.affected_route_ids:
        code = code_map.get(r)
        if code is not None and code not in mapped:
            mapped.append(code)
    if alert.affected_route_ids and not mapped:
        return None  # only concerns untracked (e.g. bus) routes

    # A named route already scopes the alert; stop entities on top of it must not
    # widen that scope, so they are only consulted when no route survived.
    if not mapped and alert.affected_stop_ids:
        map_stop = _SEPTA_STOP_MAPPERS[data_source]
        stations = {
            code for s in alert.affected_stop_ids if (code := map_stop(s)) is not None
        }
        if not stations:
            return None  # stops we don't serve (e.g. a bus-stop-only disruption)
        mapped = _septa_lines_serving_stations(stations, data_source)
        if not mapped:
            # A station we serve whose lines we can't resolve (a one-way trolley
            # curb stop with no same-named twin on any direction-0 sequence).
            # Keep the alert unscoped rather than hide a real disruption — it is
            # over-broad, but it is genuinely ours, which a bus alert is not.
            logger.debug(
                "%s alert %s: stations %s resolve to no line; left unscoped",
                data_source,
                alert.alert_id,
                sorted(stations),
            )

    header = (alert.header_text or "").lower()
    if "elevator" in header or "escalator" in header:
        alert_type = "elevator"
    else:
        alert_type = "alert"

    return alert.model_copy(
        update={"affected_route_ids": mapped, "alert_type": alert_type}
    )


# NJT MSG_LINE_SCOPE name -> internal line code(s)
# The API returns names like "*Northeast Corridor Line" in MSG_LINE_SCOPE.
# Multiple lines are space-delimited with * prefix: "*Main Line *Bergen County Line"
NJT_LINE_SCOPE_TO_CODES: dict[str, list[str]] = {
    "Northeast Corridor Line": ["NE"],
    "Northeast Corrior Line": ["NE"],  # Known typo in NJT API
    "Northeast Corridor": ["NE"],
    "North Jersey Coast Line": ["NC"],
    "ME Line": ["ME", "GL"],  # Morris & Essex covers Morristown + Gladstone
    "Morris & Essex Line": ["ME", "GL"],
    "Morris and Essex Line": ["ME", "GL"],
    "Morristown Line": ["ME"],
    "Gladstone Branch": ["GL"],
    "Raritan Valley Line": ["RV"],
    "Montclair-Boonton Line": ["MO"],
    "Main Line": ["MA"],
    "Bergen County Line": ["BE"],
    "Port Jervis Line": ["PJ"],
    "Pascack Valley Line": ["PV"],
    "Atlantic City Line": ["AC"],
    "Atlantic City Rail Line": ["AC"],
    # NJT's schedule API sends this abbreviation (issue #1796). This table is
    # exact-match and an unknown name leaves the alert unscoped rather than
    # mis-scoped, so a missing key fails more quietly than a wrong one.
    "Atl. City Line": ["AC"],
    "Princeton Branch": ["PR"],
}


class ParsedAlert(BaseModel):
    """A single parsed service alert from a GTFS-RT feed."""

    alert_id: str
    alert_type: str  # planned_work, alert, elevator
    affected_route_ids: list[str]
    header_text: str
    description_text: str | None
    active_periods: list[dict[str, int | None]]  # [{"start": epoch, "end": epoch}]
    # Raw feed stop_ids from the alert's informed_entity list. SEPTA uses these
    # to tell a stop-only Metro alert from a stop-only bus alert (issue #1630);
    # the E2E suite matches a station closure to a trip pair's endpoint (#2008).
    affected_stop_ids: list[str] = []


def classify_alert_type(entity_id: str) -> str:
    """Classify MTA alert type from entity ID prefix.

    MTA uses entity ID conventions:
    - "lmm:planned_work:NNNNN" for planned/scheduled service changes
    - "lmm:alert:NNNNNN" for real-time delays/incidents
    - "STOPID#ELXXX" for elevator/escalator outages
    """
    if entity_id.startswith("lmm:planned_work:"):
        return "planned_work"
    elif entity_id.startswith("lmm:alert:"):
        return "alert"
    elif "#EL" in entity_id:
        return "elevator"
    return "unknown"


def extract_english_text(translated_string: Any) -> str | None:
    """Extract English plain text from a GTFS-RT TranslatedString."""
    if not translated_string or not translated_string.translation:
        return None
    for t in translated_string.translation:
        if t.language == "en":
            return str(t.text)
    # Fallback: first translation
    if translated_string.translation:
        return str(translated_string.translation[0].text)
    return None


def parse_alert_entity(entity: Any) -> ParsedAlert | None:
    """Parse a single GTFS-RT alert entity into our internal model.

    Returns None if the entity is not a valid alert or has no useful data.
    """
    if not entity.HasField("alert"):
        return None

    alert = entity.alert
    entity_id = entity.id
    alert_type = classify_alert_type(entity_id)

    # Extract affected route_ids and stop_ids from informed_entity list. An
    # entity may carry either, both, or neither; a stop-only entity is the only
    # scope a feed gives some alerts, so discarding it makes them look
    # system-wide (issue #1630).
    route_ids: list[str] = []
    stop_ids: list[str] = []
    for ie in alert.informed_entity:
        if ie.route_id and ie.route_id not in route_ids:
            route_ids.append(ie.route_id)
        if ie.stop_id and ie.stop_id not in stop_ids:
            stop_ids.append(ie.stop_id)

    # Extract text
    header = extract_english_text(alert.header_text)
    if not header:
        return None  # Skip alerts with no header

    description = extract_english_text(alert.description_text)

    # Extract active periods
    active_periods: list[dict[str, int | None]] = []
    for period in alert.active_period:
        start = period.start if period.start else None
        end = period.end if period.end else None
        active_periods.append({"start": start, "end": end})

    return ParsedAlert(
        alert_id=entity_id,
        alert_type=alert_type,
        affected_route_ids=route_ids,
        affected_stop_ids=stop_ids,
        header_text=header,
        description_text=description,
        active_periods=active_periods,
    )


async def fetch_and_parse_alerts(
    feed_url: str, data_source: str, timeout: float = 30.0
) -> list[ParsedAlert]:
    """Fetch a GTFS-RT service alerts feed and parse all alert entities.

    Args:
        feed_url: URL of the GTFS-RT alerts feed
        data_source: Data source identifier (SUBWAY, LIRR, MNR)
        timeout: HTTP request timeout in seconds

    Returns:
        List of parsed alerts
    """
    async with httpx.AsyncClient(
        timeout=timeout,
        headers={
            "User-Agent": "TrackRat/2.0 (MTA Service Alerts Collector)",
            "Accept": "application/x-protobuf",
        },
    ) as client:
        response = await client.get(feed_url)
        response.raise_for_status()

    feed = gtfs_realtime_pb2.FeedMessage()
    feed.ParseFromString(response.content)

    # Deduplicate by alert_id (MTA feeds can contain duplicate entity IDs,
    # e.g. elevator alerts). Last occurrence wins.
    alerts_by_id: dict[str, ParsedAlert] = {}
    for entity in feed.entity:
        parsed = parse_alert_entity(entity)
        if parsed:
            alerts_by_id[parsed.alert_id] = parsed

    alerts = list(alerts_by_id.values())

    logger.info(
        "Parsed %d service alerts from %s feed (%d entities total)",
        len(alerts),
        data_source,
        len(feed.entity),
    )
    return alerts


def parse_njt_line_scope(line_scope: str) -> list[str]:
    """Parse NJT MSG_LINE_SCOPE into internal line codes.

    The API uses '*'-prefixed names, space-delimited for multiple lines:
    - Single: "*North Jersey Coast Line"
    - Multiple: "*Main Line *Bergen County Line"
    - None: " " (single space)

    Returns:
        List of internal line codes (e.g., ["NE", "NC"]).
    """
    if not line_scope or line_scope.strip() == "":
        return []

    # Split on '*' to get individual line names
    codes: list[str] = []
    for part in line_scope.split("*"):
        name = part.strip()
        if not name:
            continue
        mapped = NJT_LINE_SCOPE_TO_CODES.get(name)
        if mapped:
            for code in mapped:
                if code not in codes:
                    codes.append(code)
        else:
            logger.warning("NJT unknown line scope: %s", name)
    return codes


def parse_njt_station_scope(station_scope: str) -> list[str]:
    """Parse NJT MSG_STATION_SCOPE into station display names.

    The API returns comma-separated station names with '*' prefixes,
    e.g. "*Newark Penn Station,*Metropark". A single space " " means
    no station scope.

    Returns:
        List of station display names (e.g., ["Newark Penn Station", "Metropark"]).
    """
    if not station_scope or station_scope.strip() == "":
        return []

    names: list[str] = []
    for part in station_scope.split(","):
        name = part.strip().lstrip("*").strip()
        if name and name not in names:
            names.append(name)
    return names


def parse_njt_message(msg: dict[str, Any]) -> ParsedAlert | None:
    """Parse a single NJT getStationMSG response into a ParsedAlert.

    Args:
        msg: A single message dict from the getStationMSG API.

    Returns:
        ParsedAlert or None if the message has no useful text.
    """
    text = (msg.get("MSG_TEXT") or "").strip()
    if not text:
        return None

    # Build a stable alert_id from MSG_ID if present, otherwise hash the text
    msg_id = (msg.get("MSG_ID") or "").strip()
    if msg_id:
        alert_id = f"njt-rss-{msg_id}"
    else:
        # For non-RSS messages without MSG_ID, use a hash of the text
        text_hash = hashlib.md5(text.encode()).hexdigest()[:12]
        alert_id = f"njt-msg-{text_hash}"

    # Classify: RSS source = real-time delay alerts, others = general advisories
    source = (msg.get("MSG_SOURCE") or "").strip()
    if source == "RSS_NJTRailAlerts":
        alert_type = "alert"
    else:
        alert_type = "planned_work"

    # Extract affected route IDs from line scope
    line_scope = msg.get("MSG_LINE_SCOPE") or ""
    affected_route_ids = parse_njt_line_scope(line_scope)

    # If no line scope, try to include station names in description for context
    station_scope = msg.get("MSG_STATION_SCOPE") or ""
    station_names = parse_njt_station_scope(station_scope)

    # Build description with station context if available
    description = None
    if station_names:
        description = f"Stations: {', '.join(station_names)}"

    # Parse publication time as active period
    active_periods: list[dict[str, int | None]] = []
    pub_utc = (msg.get("MSG_PUBDATE_UTC") or "").strip()
    if pub_utc:
        try:
            # Format: "12/21/2023 4:13:00 PM"
            dt = datetime.strptime(pub_utc, "%m/%d/%Y %I:%M:%S %p")
            dt = dt.replace(tzinfo=UTC)
            epoch = int(dt.timestamp())
            active_periods.append({"start": epoch, "end": None})
        except ValueError:
            logger.debug("NJT msg unparseable date: %s", pub_utc)

    return ParsedAlert(
        alert_id=alert_id,
        alert_type=alert_type,
        affected_route_ids=affected_route_ids,
        header_text=text,
        description_text=description,
        active_periods=active_periods,
    )


async def fetch_and_parse_njt_alerts() -> list[ParsedAlert]:
    """Fetch NJT service messages and parse into ParsedAlert objects.

    Calls getStationMSG with no filters to get all active messages.
    """
    async with NJTransitClient() as client:
        messages = await client.get_station_messages()

    # Deduplicate by alert_id — NJT messages without MSG_ID use a text hash,
    # so identical messages or duplicate MSG_IDs would collide. Last wins.
    alerts_by_id: dict[str, ParsedAlert] = {}
    for msg in messages:
        parsed = parse_njt_message(msg)
        if parsed:
            alerts_by_id[parsed.alert_id] = parsed

    alerts = list(alerts_by_id.values())

    logger.info(
        "Parsed %d NJT service alerts from %d messages",
        len(alerts),
        len(messages),
    )
    return alerts


async def _fetch_and_parse_wmata_alerts() -> list[ParsedAlert] | None:
    """Fetch WMATA rail incidents and parse into ParsedAlert objects.

    Returns None if no API key is configured (WMATA is optional).
    """
    from trackrat.collectors.wmata.client import WMATAClient
    from trackrat.settings import get_settings

    settings = get_settings()
    if not settings.wmata_api_key:
        return None

    async with WMATAClient(api_key=settings.wmata_api_key) as client:
        incidents = await client.get_incidents()

    alerts = []
    for incident in incidents:
        # Map WMATA IncidentType to our alert_type
        # "Delay" and "Alert" are the common types; treat both as real-time alerts
        alert_type = "alert"

        alerts.append(
            ParsedAlert(
                alert_id=f"WMATA-{incident.incident_id}",
                alert_type=alert_type,
                affected_route_ids=incident.lines_affected,
                header_text=incident.description[:200] if incident.description else "",
                description_text=incident.description,
                active_periods=[
                    {
                        "start": (
                            int(incident.date_updated.timestamp())
                            if incident.date_updated
                            else None
                        ),
                        "end": None,
                    }
                ],
            )
        )

    logger.info(
        "Parsed %d WMATA service alerts from %d incidents",
        len(alerts),
        len(incidents),
    )
    return alerts


async def upsert_service_alerts(
    session: AsyncSession, alerts: list[ParsedAlert], data_source: str
) -> dict[str, int]:
    """Upsert parsed alerts into the service_alerts table.

    Inserts new alerts, updates changed alerts, and marks missing alerts
    as inactive. Uses alert_id + data_source as the unique key.

    Returns:
        Stats dict with counts of inserted, updated, deactivated alerts.
    """
    stats = {"inserted": 0, "updated": 0, "deactivated": 0}

    # Load all existing alerts for this data source (including inactive,
    # so we can reactivate them instead of inserting duplicates)
    result = await session.execute(
        select(ServiceAlert).where(
            ServiceAlert.data_source == data_source,
        )
    )
    existing_by_id: dict[str, ServiceAlert] = {
        sa.alert_id: sa for sa in result.scalars().all() if sa.alert_id is not None
    }

    seen_ids: set[str] = set()

    for alert in alerts:
        seen_ids.add(alert.alert_id)
        existing = existing_by_id.get(alert.alert_id)

        if existing:
            # Update if content changed
            changed = False
            if existing.header_text != alert.header_text:
                existing.header_text = alert.header_text
                changed = True
            if existing.description_text != alert.description_text:
                existing.description_text = alert.description_text
                changed = True
            if existing.active_periods != alert.active_periods:
                existing.active_periods = alert.active_periods
                changed = True
            if existing.affected_route_ids != alert.affected_route_ids:
                existing.affected_route_ids = alert.affected_route_ids
                changed = True
            if existing.affected_stop_ids != alert.affected_stop_ids:
                existing.affected_stop_ids = alert.affected_stop_ids
                changed = True
            if existing.alert_type != alert.alert_type:
                existing.alert_type = alert.alert_type
                changed = True
            if not existing.is_active:
                existing.is_active = True
                changed = True
            if changed:
                stats["updated"] += 1
        else:
            # Insert new alert
            new_alert = ServiceAlert(
                alert_id=alert.alert_id,
                data_source=data_source,
                alert_type=alert.alert_type,
                affected_route_ids=alert.affected_route_ids,
                affected_stop_ids=alert.affected_stop_ids,
                header_text=alert.header_text,
                description_text=alert.description_text,
                active_periods=alert.active_periods,
            )
            session.add(new_alert)
            stats["inserted"] += 1

    # Deactivate alerts no longer in the feed
    for alert_id, existing in existing_by_id.items():
        if alert_id not in seen_ids and existing.is_active:
            existing.is_active = False
            stats["deactivated"] += 1

    return stats


async def deactivate_disabled_source_alerts(
    session: AsyncSession, disabled_sources: set[str]
) -> int:
    """Mark active service alerts for disabled data sources inactive.

    A disabled source's alert feed is skipped by ``collect_service_alerts``, so
    ``upsert_service_alerts``' normal "no longer in the feed -> is_active=False"
    sweep never runs for it. Without this, any alerts that were active at the
    moment the source was disabled stay ``is_active=True`` indefinitely and keep
    being served by ``GET /alerts/service`` and pushed by the route-alert
    evaluator (both of which only filter on ``is_active``). This sweep silences
    them, so disabling a source via ``TRACKRAT_DISABLED_DATA_SOURCES`` also turns
    off its service alerts.

    Returns the number of rows deactivated (0 when there are no disabled sources
    or none have active alerts, so it is idempotent across runs).
    """
    if not disabled_sources:
        return 0
    result = cast(
        CursorResult[tuple[()]],
        await session.execute(
            update(ServiceAlert)
            .where(
                ServiceAlert.is_active.is_(True),
                ServiceAlert.data_source.in_(disabled_sources),
            )
            .values(is_active=False)
            .execution_options(synchronize_session=False)
        ),
    )
    return result.rowcount or 0


async def collect_service_alerts() -> dict[str, Any]:
    """Collect service alerts from all feeds (MTA + NJT).

    This is the main entry point called by the scheduler.
    Fetches all feeds, upserts alerts, and returns stats.
    """
    from trackrat.settings import get_settings

    settings = get_settings()
    all_stats: dict[str, Any] = {}
    attempted_sources: set[str] = set()
    failed_sources: list[str] = []

    async with get_session() as session:
        # Turn off any still-active alerts for disabled sources first — their
        # feeds are skipped below, so upsert_service_alerts never deactivates
        # them. Isolated in a savepoint so a failure here can't abort the rest
        # of the collection run.
        try:
            async with session.begin_nested():
                deactivated = await deactivate_disabled_source_alerts(
                    session, settings.disabled_data_source_set
                )
            if deactivated:
                all_stats["disabled_deactivated"] = deactivated
                logger.info(
                    "Deactivated %d active alert(s) for disabled source(s): %s",
                    deactivated,
                    sorted(settings.disabled_data_source_set),
                )
        except Exception as e:
            logger.error(
                "Failed to deactivate disabled-source alerts: %s", e, exc_info=True
            )

        # MTA feeds (GTFS-RT)
        for data_source, feed_url in MTA_ALERT_FEEDS.items():
            if settings.is_data_source_disabled(data_source):
                continue
            attempted_sources.add(data_source)
            try:
                alerts = await fetch_and_parse_alerts(feed_url, data_source)
                # Use savepoint so a DB error on one feed doesn't poison
                # the transaction for remaining feeds
                async with session.begin_nested():
                    stats = await upsert_service_alerts(session, alerts, data_source)
                all_stats[data_source] = {
                    "total_parsed": len(alerts),
                    **stats,
                }
                logger.info(
                    "Service alerts collected for %s: %s",
                    data_source,
                    stats,
                )
            except httpx.HTTPError as e:
                logger.warning("Failed to fetch %s service alerts: %s", data_source, e)
                all_stats[data_source] = {"error": str(e)}
                failed_sources.append(data_source)
            except Exception as e:
                logger.error(
                    "Error collecting %s service alerts: %s",
                    data_source,
                    e,
                    exc_info=True,
                )
                all_stats[data_source] = {"error": str(e)}
                failed_sources.append(data_source)

        # SEPTA feeds (GTFS-RT). Reuse the generic parser, then remap route_ids
        # to our line_codes and drop bus-only alerts from the Metro feed.
        for data_source, feed_url in SEPTA_ALERT_FEEDS.items():
            if settings.is_data_source_disabled(data_source):
                continue
            attempted_sources.add(data_source)
            try:
                raw_alerts = await fetch_and_parse_alerts(feed_url, data_source)
                alerts = [
                    remapped
                    for a in raw_alerts
                    if (remapped := _remap_septa_alert(a, data_source)) is not None
                ]
                async with session.begin_nested():
                    stats = await upsert_service_alerts(session, alerts, data_source)
                all_stats[data_source] = {"total_parsed": len(alerts), **stats}
                logger.info("Service alerts collected for %s: %s", data_source, stats)
            except httpx.HTTPError as e:
                logger.warning("Failed to fetch %s service alerts: %s", data_source, e)
                all_stats[data_source] = {"error": str(e)}
                failed_sources.append(data_source)
            except Exception as e:
                logger.error(
                    "Error collecting %s service alerts: %s",
                    data_source,
                    e,
                    exc_info=True,
                )
                all_stats[data_source] = {"error": str(e)}
                failed_sources.append(data_source)

        # NJT feed (getStationMSG API)
        if not settings.is_data_source_disabled("NJT"):
            attempted_sources.add("NJT")
            try:
                njt_alerts = await fetch_and_parse_njt_alerts()
                async with session.begin_nested():
                    stats = await upsert_service_alerts(session, njt_alerts, "NJT")
                all_stats["NJT"] = {
                    "total_parsed": len(njt_alerts),
                    **stats,
                }
                logger.info("Service alerts collected for NJT: %s", stats)
            except NJTransitAPIError as e:
                logger.warning("Failed to fetch NJT service alerts: %s", e)
                all_stats["NJT"] = {"error": str(e)}
                failed_sources.append("NJT")
            except Exception as e:
                logger.error(
                    "Error collecting NJT service alerts: %s",
                    e,
                    exc_info=True,
                )
                all_stats["NJT"] = {"error": str(e)}
                failed_sources.append("NJT")

        # WMATA feed (Rail Incidents API)
        if not settings.is_data_source_disabled("WMATA"):
            try:
                wmata_alerts = await _fetch_and_parse_wmata_alerts()
                if wmata_alerts is not None:
                    attempted_sources.add("WMATA")
                    async with session.begin_nested():
                        stats = await upsert_service_alerts(
                            session, wmata_alerts, "WMATA"
                        )
                    all_stats["WMATA"] = {
                        "total_parsed": len(wmata_alerts),
                        **stats,
                    }
                    logger.info("Service alerts collected for WMATA: %s", stats)
            except Exception as e:
                logger.error(
                    "Error collecting WMATA service alerts: %s",
                    e,
                    exc_info=True,
                )
                all_stats["WMATA"] = {"error": str(e)}
                attempted_sources.add("WMATA")
                failed_sources.append("WMATA")

        if attempted_sources and len(failed_sources) == len(attempted_sources):
            raise FeedFetchError(
                f"All {len(failed_sources)} enabled service alert feeds failed: "
                f"{', '.join(failed_sources)}"
            )

        await session.commit()

    return all_stats
