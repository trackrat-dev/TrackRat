"""
Route alert evaluation service.

Checks active subscriptions against recent departure data and sends
push notifications when significant delays or cancellations are detected,
or when train frequency drops significantly below normal levels.
"""

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING
from typing import cast as typing_cast
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from trackrat.services.summary import SummaryService

from sqlalchemy import Time, and_, cast, delete, exists, extract, or_, select
from sqlalchemy import func as sqla_func
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from structlog import get_logger

from trackrat.config.route_topology import ALL_ROUTES, Route
from trackrat.config.stations import expand_station_codes, get_station_name
from trackrat.config.stations.lirr import LIRR_ROUTES
from trackrat.config.stations.mnr import MNR_ROUTES
from trackrat.config.stations.septa_metro import SEPTA_METRO_ROUTES
from trackrat.config.stations.septa_rr import SEPTA_RR_ROUTES
from trackrat.models.database import (
    DeviceToken,
    JourneyStop,
    RouteAlertSubscription,
    ServiceAlert,
    TrainJourney,
    load_journey_stops,
)
from trackrat.services.apns import ApnsSendResult, SimpleAPNSService
from trackrat.services.congestion_types import (
    FREQ_THRESHOLD_REDUCED,
    FREQUENCY_FIRST_SOURCES,
)
from trackrat.utils.time import now_et

logger = get_logger(__name__)

# Thresholds
DELAY_THRESHOLD_MINUTES = 15
DELAY_PERCENT_THRESHOLD = 0.50
COOLDOWN_MINUTES = 30
BASELINE_LOOKBACK_DAYS = 30

MIN_BASELINE_DAYS = 3  # Need at least 3 comparable days for a reliable baseline

# APNS rejects an alert push whose JSON payload exceeds 4 KB. A service-alert
# push carries one id per bundled alert, so a large matched set (SUBWAY runs
# well over 100 active alerts) can cross the limit on its own. Alerts that do
# not fit are not dropped — they stay un-notified and go out next cycle.
APNS_PAYLOAD_LIMIT_BYTES = 4096

# Data sources with real-time data (frequency alerts only apply to these)
REALTIME_SOURCES = {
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
    "SEPTA_METRO",
}

# Data sources where train_id is stable and represents the same daily service
STABLE_TRAIN_ID_SOURCES = {"NJT", "AMTRAK", "LIRR", "MNR", "MBTA", "SEPTA_RR"}

# Data sources that support service alerts (feeds collected by
# collectors/service_alerts.py). Must include every source whose alerts are
# upserted there, or planned-work/service notifications for it never fire.
SERVICE_ALERT_SOURCES = {"SUBWAY", "LIRR", "MNR", "NJT", "SEPTA_RR", "SEPTA_METRO"}

# Build route-ID lookup once at import time
_ROUTES_BY_ID = {route.id: route for route in ALL_ROUTES}

# Build reverse maps from line_code to GTFS route_id for LIRR/MNR
# LIRR: line_code "LIRR-BB" -> GTFS route_id "1"
_LIRR_LINE_CODE_TO_GTFS: dict[str, str] = {
    info[0]: gtfs_id for gtfs_id, info in LIRR_ROUTES.items()
}
# MNR: line_code "MNR-HUD" -> GTFS route_id "1"
_MNR_LINE_CODE_TO_GTFS: dict[str, str] = {
    info[0]: gtfs_id for gtfs_id, info in MNR_ROUTES.items()
}
# SEPTA needs no reverse map: the collector already rewrites raw feed route_ids
# to our line_codes before storing them (collectors/service_alerts.py
# ::_remap_septa_alert), so alerts and route topology share one vocabulary
# ("SEPTA-TRE", "SEPTA-L1"). These sets are derived from the same tables the
# collector maps into, so the two sides cannot drift, and a code that is not in
# them resolves to nothing rather than being passed through blindly.
_SEPTA_LINE_CODES: dict[str, frozenset[str]] = {
    "SEPTA_RR": frozenset(info[0] for info in SEPTA_RR_ROUTES.values()),
    "SEPTA_METRO": frozenset(info[0] for info in SEPTA_METRO_ROUTES.values()),
}


def _line_codes_to_gtfs_ids(data_source: str, line_codes: frozenset[str]) -> set[str]:
    """Map internal line_codes to GTFS route_ids for a given data source."""
    gtfs_ids: set[str] = set()
    for line_code in line_codes:
        if data_source == "SUBWAY":
            gtfs_ids.add(line_code)
        elif data_source == "LIRR":
            gtfs_id = _LIRR_LINE_CODE_TO_GTFS.get(line_code)
            if gtfs_id:
                gtfs_ids.add(gtfs_id)
        elif data_source == "MNR":
            gtfs_id = _MNR_LINE_CODE_TO_GTFS.get(line_code)
            if gtfs_id:
                gtfs_ids.add(gtfs_id)
        elif data_source == "NJT":
            # NJT alert affected_route_ids use the same 2-letter codes
            # as route topology line_codes (e.g., "NE", "NC", "ME")
            gtfs_ids.add(line_code)
        elif data_source in _SEPTA_LINE_CODES:
            # SEPTA alert affected_route_ids are our own line_codes, already
            # remapped by the collector. Only codes the collector can emit for
            # THIS source are accepted, so an obsolete or cross-system code
            # narrows the subscription to nothing instead of widening it.
            if line_code in _SEPTA_LINE_CODES[data_source]:
                gtfs_ids.add(line_code)
    return gtfs_ids


def _is_system_wide(sub: RouteAlertSubscription) -> bool:
    """Check if a subscription is system-wide (no line, station pair, or train)."""
    return (
        not sub.line_id
        and not sub.from_station_code
        and not sub.to_station_code
        and not sub.train_id
    )


def _route_contains_station_pair(
    route: Route, from_station: str, to_station: str
) -> bool:
    """Check a route for a station pair, honoring station equivalence groups."""
    to_codes = expand_station_codes(to_station)
    for from_code in expand_station_codes(from_station):
        for to_code in to_codes:
            if route.contains_segment(from_code, to_code):
                return True
    return False


def _get_gtfs_route_ids_for_subscription(
    sub: RouteAlertSubscription,
) -> set[str]:
    """Get route IDs that an alert subscription covers.

    Maps our internal route topology to the route IDs used in
    service alert feeds (MTA GTFS route_ids, NJT line codes, SEPTA
    line codes as normalized by the service-alerts collector).

    Supports line-based subs (direct route lookup), station-pair
    subs (finds all routes covering the segment), and system-wide
    subs (returns None to match all routes for that data source).

    Returns an empty set if no routes could be resolved (except
    system-wide, which is handled separately).
    """
    if sub.line_id:
        route = _ROUTES_BY_ID.get(sub.line_id)
        if not route:
            return set()
        return _line_codes_to_gtfs_ids(sub.data_source or "", route.line_codes)

    if sub.from_station_code and sub.to_station_code:
        gtfs_ids: set[str] = set()
        ds = sub.data_source or ""
        for route in ALL_ROUTES:
            if route.data_source != ds:
                continue
            if _route_contains_station_pair(
                route, sub.from_station_code, sub.to_station_code
            ):
                gtfs_ids |= _line_codes_to_gtfs_ids(ds, route.line_codes)
        return gtfs_ids

    return set()


async def _prune_dead_device(
    db: AsyncSession, device_id: str | None, apns_token: str | None
) -> None:
    """Delete a device registration whose APNS token is permanently invalid.

    Called only for `ApnsSendResult.INVALID_TOKEN` — a 410, meaning the app
    was uninstalled or push disabled. Without this every evaluation cycle
    re-sends to the same dead token forever (issue #1794). This is the only
    pruning path for devices with subscriptions; subscription-less ones are
    never pushed to and are swept by `prune_stale_device_registrations`.

    Deliberately NOT called for `TOKEN_REJECTED` (a permanent 400). That
    response is indistinguishable from what a wrong ``apns_environment`` or
    ``apns_bundle_id`` returns for *every* device, so acting on it would let
    one bad config value erase every registration and cascade away every
    user's alert settings. Only the per-token-conclusive 410 authorizes a
    destructive delete.

    Matched on ``device_id`` **and** ``apns_token`` together, for two
    different reasons:

    - ``device_id`` alone is unsafe across time. ``/devices/register``
      upserts a new token onto the same ``device_id``, so if a device
      re-registers while this evaluation is still awaiting APNS, a 410 for
      the *old* token would otherwise delete the freshly-registered row.
    - ``apns_token`` alone is unsafe across devices. It carries no unique
      constraint, so two registrations could share a token and a
      token-keyed delete would remove more than the device that failed.

    Issued as a Core statement rather than ``db.delete(obj)`` because the
    morning-digest caller works from a detached snapshot where reading an
    ORM attribute is unsafe. ``RouteAlertSubscription`` and
    ``RoutePreference`` both hold ``ondelete="CASCADE"`` on their
    ``device_id`` foreign key, so the database removes them with the parent.
    ``LiveActivityToken`` is an independent table and is unaffected.

    Both columns are non-nullable in the database; the None guards are for
    their ``str | None`` static types, and refuse to issue a DELETE with a
    NULL predicate rather than casting the type away.
    """
    if not device_id or not apns_token:
        return
    result = typing_cast(
        CursorResult[tuple[()]],
        await db.execute(
            delete(DeviceToken).where(
                and_(
                    DeviceToken.device_id == device_id,
                    DeviceToken.apns_token == apns_token,
                )
            )
        ),
    )
    if result.rowcount:
        logger.info("alert_device_token_pruned", device_id=device_id)
    else:
        # The registration changed under us — the device re-registered with a
        # new token while this send was in flight. Leave the new row alone.
        logger.info(
            "alert_device_token_prune_skipped_token_changed", device_id=device_id
        )


async def prune_stale_device_registrations(
    db: AsyncSession, older_than_days: int
) -> int:
    """Delete subscription-less registrations not re-registered in N days.

    iOS calls ``/devices/register`` on every launch whether or not the user
    has alert subscriptions. A registration with no subscriptions is never
    pushed to, so it never draws the APNS 410 that `_prune_dead_device` acts
    on, and would otherwise live forever (issue #1858).

    Devices **with** subscriptions are deliberately exempt. The app does not
    relaunch when an alert arrives, so a user who only reads their alerts can
    go months without re-registering; sweeping them would silently stop the
    alerts they rely on. They are the devices we push to, so an uninstall is
    caught by the 410 path instead.

    ``RoutePreference`` cascades with the row (``ondelete="CASCADE"``). The
    cutoff is computed in the database against the same ``now()`` that
    ``/devices/register`` writes, so app/DB clock skew cannot shift it.

    Returns the number of registrations deleted.
    """
    result = typing_cast(
        CursorResult[tuple[()]],
        await db.execute(
            delete(DeviceToken).where(
                DeviceToken.last_registered_at
                < sqla_func.now() - timedelta(days=older_than_days),
                ~exists().where(
                    RouteAlertSubscription.device_id == DeviceToken.device_id
                ),
            )
        ),
    )
    return result.rowcount or 0


async def evaluate_route_alerts(
    db: AsyncSession, apns_service: SimpleAPNSService
) -> int:
    """
    Evaluate all active route alert subscriptions and send notifications.

    Returns the number of alerts sent.
    """
    now = now_et()
    today = now.date()
    one_hour_ago = now - timedelta(hours=1)
    cooldown_cutoff = now - timedelta(minutes=COOLDOWN_MINUTES)

    # Load all devices with their subscriptions
    result = await db.execute(
        select(DeviceToken).options(selectinload(DeviceToken.subscriptions))
    )
    devices = result.scalars().all()

    alerts_sent = 0
    state_changed = False

    for device in devices:
        for sub in device.subscriptions:
            # Day-of-week check (bitmask: Mon=1, Tue=2, ..., Sun=64)
            day_bit = 1 << now.weekday()
            if not ((sub.active_days or 0) & day_bit):
                continue

            # Time window check
            if not _is_within_time_window(sub, now):
                continue

            # Cooldown check
            if sub.last_alerted_at and sub.last_alerted_at >= cooldown_cutoff:
                continue

            # Train-ID subscriptions: single-train alert logic
            if sub.train_id:
                outcome = await _evaluate_train_subscription(
                    db, sub, device, today, now, apns_service
                )
                if outcome is ApnsSendResult.SUCCESS:
                    alerts_sent += 1
                    state_changed = True
                elif outcome is ApnsSendResult.INVALID_TOKEN:
                    # The registration is gone, and the DB cascade took this
                    # device's remaining subscriptions with it. Touching them
                    # would flush an UPDATE against deleted rows.
                    state_changed = True
                    break
                continue

            # Build query for relevant journeys (line / station-pair / system-wide modes)
            journeys = await _query_journeys_for_subscription(
                db, sub, today, one_hour_ago, now
            )

            if not journeys:
                # Recovery check: if we previously alerted and now there are
                # no journeys to evaluate, skip (don't send recovery when we
                # simply have no data).
                continue

            # Per-subscription delay threshold (or system default)
            delay_threshold = sub.delay_threshold_minutes or DELAY_THRESHOLD_MINUTES

            # Count cancellations and delays
            cancelled_count = 0
            delayed_count = 0
            total_count = len(journeys)

            # For station-pair subs, check arrival delay at the destination
            dest_station = sub.to_station_code if not sub.line_id else None

            for journey in journeys:
                if journey.is_cancelled:
                    cancelled_count += 1
                elif _is_significantly_delayed(
                    journey,
                    to_station_code=dest_station,
                    threshold_minutes=delay_threshold,
                ):
                    delayed_count += 1

            # Per-subscription service threshold (or system default)
            freq_threshold = (
                (sub.service_threshold_pct / 100.0)
                if sub.service_threshold_pct is not None
                else FREQ_THRESHOLD_REDUCED
            )

            # Determine if alert is warranted
            should_alert = False
            alert_type = ""
            frequency_factor: float | None = None

            if cancelled_count > 0 and sub.notify_cancellation:
                # For frequency-first systems with a cancellation threshold,
                # only alert if cancellation rate exceeds the threshold
                if (
                    sub.data_source in FREQUENCY_FIRST_SOURCES
                    and sub.cancellation_threshold_pct is not None
                    and total_count > 0
                ):
                    cancellation_rate = cancelled_count / total_count
                    cancel_threshold = 1.0 - sub.cancellation_threshold_pct / 100.0
                    if cancellation_rate >= cancel_threshold:
                        should_alert = True
                        alert_type = "cancellation"
                else:
                    should_alert = True
                    alert_type = "cancellation"
            elif sub.data_source in FREQUENCY_FIRST_SOURCES:
                # Frequency-first systems (subway, PATH, PATCO): check
                # reduced service instead of delays
                if sub.notify_delay and sub.data_source in REALTIME_SOURCES:
                    active_count = total_count - cancelled_count
                    baseline = await _query_baseline_train_count(db, sub, now)
                    # Halve baseline for directional subs since baseline covers both directions
                    if baseline is not None and sub.direction:
                        baseline *= 0.5
                    if baseline is not None and baseline > 0:
                        frequency_factor = active_count / baseline
                        if frequency_factor < freq_threshold:
                            should_alert = True
                            alert_type = "reduced_service"
            elif (
                sub.notify_delay
                and total_count > 0
                and (delayed_count / total_count) >= DELAY_PERCENT_THRESHOLD
            ):
                # Delay-first systems (NJT, Amtrak, LIRR, MNR): check delays
                should_alert = True
                alert_type = "delay"

            if not should_alert:
                # Recovery: conditions cleared after a previous alert
                # Only check recovery if at least one real-time alert type is enabled
                if (
                    sub.notify_recovery
                    and sub.last_alert_hash
                    and (sub.notify_cancellation or sub.notify_delay)
                ):
                    outcome = await _send_recovery_notification(
                        db, sub, device, now, apns_service
                    )
                    if outcome is ApnsSendResult.SUCCESS:
                        sub.last_alert_hash = None
                        sub.last_alerted_at = now
                        alerts_sent += 1
                        state_changed = True
                    elif outcome is ApnsSendResult.INVALID_TOKEN:
                        state_changed = True
                        break
                continue

            # Dedup via hash
            alert_hash = _compute_alert_hash(
                alert_type,
                cancelled_count,
                delayed_count,
                total_count,
                frequency_factor=frequency_factor,
            )
            if sub.last_alert_hash == alert_hash:
                continue

            # Build notification
            title, body = _build_alert_message(
                sub,
                alert_type,
                cancelled_count,
                delayed_count,
                total_count,
                frequency_factor=frequency_factor,
                delay_threshold=delay_threshold,
            )

            # Send
            if not device.apns_token:
                continue
            custom_data = {
                "route_alert": {
                    "data_source": sub.data_source,
                    "line_id": sub.line_id,
                    "direction": sub.direction,
                    "from_station_code": sub.from_station_code,
                    "to_station_code": sub.to_station_code,
                    "train_id": sub.train_id,
                }
            }
            # Capture the token actually sent to: `device.apns_token` may be
            # a different value by the time the await returns if the device
            # re-registered, and the prune below must key on the token that
            # was rejected, not on whatever is current.
            sent_token = device.apns_token
            send_result = await apns_service.send_alert_notification(
                sent_token, title, body, custom_data=custom_data
            )

            if send_result is ApnsSendResult.INVALID_TOKEN:
                await _prune_dead_device(db, device.device_id, sent_token)
                state_changed = True
                break

            if send_result is ApnsSendResult.SUCCESS:
                sub.last_alerted_at = now
                sub.last_alert_hash = alert_hash
                alerts_sent += 1
                state_changed = True

                logger.info(
                    "route_alert_sent",
                    device_id=device.device_id,
                    data_source=sub.data_source,
                    line_id=sub.line_id,
                    direction=sub.direction,
                    from_station=sub.from_station_code,
                    to_station=sub.to_station_code,
                    train_id=sub.train_id,
                    alert_type=alert_type,
                    cancelled=cancelled_count,
                    delayed=delayed_count,
                    total=total_count,
                    frequency_factor=frequency_factor,
                )

    if state_changed:
        await db.commit()

    logger.info("route_alert_evaluation_complete", alerts_sent=alerts_sent)
    return alerts_sent


async def _evaluate_train_subscription(
    db: AsyncSession,
    sub: RouteAlertSubscription,
    device: DeviceToken,
    today: date,
    now: datetime,
    apns_service: SimpleAPNSService,
) -> ApnsSendResult | None:
    """
    Evaluate a train_id subscription and send notification if warranted.

    For a specific train, alert on:
    - Cancellation
    - Delay >= DELAY_THRESHOLD_MINUTES

    Returns the APNS outcome, or None when no push was attempted. Callers
    must compare against ``ApnsSendResult.SUCCESS`` rather than testing
    truthiness — every enum member is truthy, so a bare ``if`` would treat a
    failed send as delivered and suppress the real alert via hash dedup.
    """
    # Find today's journey for this specific train
    result = await db.execute(
        select(TrainJourney).where(
            and_(
                TrainJourney.train_id == sub.train_id,
                TrainJourney.data_source == sub.data_source,
                TrainJourney.journey_date == today,
            )
        )
    )
    journey = result.scalar_one_or_none()

    if not journey:
        return None

    # Per-subscription delay threshold (or system default)
    delay_threshold = sub.delay_threshold_minutes or DELAY_THRESHOLD_MINUTES

    # Determine alert type
    alert_type = ""
    if journey.is_cancelled and sub.notify_cancellation:
        alert_type = "cancellation"
    elif (
        _is_significantly_delayed(journey, threshold_minutes=delay_threshold)
        and sub.notify_delay
    ):
        alert_type = "delay"

    if not alert_type:
        # Recovery: conditions cleared after a previous alert
        if (
            sub.notify_recovery
            and sub.last_alert_hash
            and (sub.notify_cancellation or sub.notify_delay)
        ):
            outcome = await _send_recovery_notification(
                db, sub, device, now, apns_service
            )
            if outcome is ApnsSendResult.SUCCESS:
                sub.last_alert_hash = None
                sub.last_alerted_at = now
            return outcome
        return None

    # Compute delay for message
    delay_minutes = 0
    if (
        alert_type == "delay"
        and journey.actual_departure
        and journey.scheduled_departure
    ):
        delay_minutes = int(
            (journey.actual_departure - journey.scheduled_departure).total_seconds()
            / 60
        )

    # Dedup via hash
    alert_hash = _compute_train_alert_hash(
        sub.train_id or "", alert_type, delay_minutes
    )
    if sub.last_alert_hash == alert_hash:
        return None

    # Build notification
    title, body = _build_train_alert_message(sub, journey, alert_type, delay_minutes)

    if not device.apns_token:
        return None

    custom_data = {
        "route_alert": {
            "data_source": sub.data_source,
            "train_id": sub.train_id,
            "line_id": sub.line_id,
            "direction": sub.direction,
            "from_station_code": sub.from_station_code,
            "to_station_code": sub.to_station_code,
        }
    }
    # See the note in evaluate_route_alerts: prune on the token that was
    # rejected, not on whatever `device.apns_token` holds after the await.
    sent_token = device.apns_token
    send_result = await apns_service.send_alert_notification(
        sent_token, title, body, custom_data=custom_data
    )

    if send_result is ApnsSendResult.INVALID_TOKEN:
        await _prune_dead_device(db, device.device_id, sent_token)
        return send_result

    if send_result is ApnsSendResult.SUCCESS:
        sub.last_alerted_at = now
        sub.last_alert_hash = alert_hash

        logger.info(
            "train_alert_sent",
            device_id=device.device_id,
            data_source=sub.data_source,
            train_id=sub.train_id,
            alert_type=alert_type,
            delay_minutes=delay_minutes,
        )

    return send_result


async def _query_journeys_for_subscription(
    db: AsyncSession,
    sub: RouteAlertSubscription,
    today: date,
    window_start: datetime,
    window_end: datetime,
) -> list[TrainJourney]:
    """Query TrainJourney records matching a subscription's filter criteria."""
    base_conditions = [
        TrainJourney.data_source == sub.data_source,
        TrainJourney.journey_date == today,
        TrainJourney.scheduled_departure >= window_start,
        TrainJourney.scheduled_departure <= window_end,
    ]

    if sub.line_id:
        # Line mode: resolve line_id to line_codes via route topology
        route = _ROUTES_BY_ID.get(sub.line_id)
        if not route:
            logger.warning(
                "alert_unknown_line_id",
                line_id=sub.line_id,
                data_source=sub.data_source,
            )
            return []

        line_codes = list(route.line_codes)
        base_conditions.append(TrainJourney.line_code.in_(line_codes))

        result = await db.execute(select(TrainJourney).where(and_(*base_conditions)))
        journeys = list(result.scalars().all())

        # Filter by direction if specified
        if sub.direction:
            journeys = _filter_by_direction(journeys, route, sub.direction)

        return journeys

    elif sub.from_station_code and sub.to_station_code:
        # Station-pair mode: match origin/destination or journey stops
        # Eagerly load stops so _is_significantly_delayed can check
        # arrival delay at the destination station.
        eager_opts = [load_journey_stops(today)]
        from_codes = expand_station_codes(sub.from_station_code)
        to_codes = expand_station_codes(sub.to_station_code)

        # First try direct origin/destination match
        direct_conditions = base_conditions + [
            TrainJourney.origin_station_code.in_(from_codes),
            TrainJourney.terminal_station_code.in_(to_codes),
        ]
        result = await db.execute(
            select(TrainJourney).options(*eager_opts).where(and_(*direct_conditions))
        )
        direct_matches = list(result.scalars().all())

        if direct_matches:
            return direct_matches

        # Fall back: journeys that pass through both stations in order
        from_stop = JourneyStop.__table__.alias("from_stop")
        to_stop = JourneyStop.__table__.alias("to_stop")

        subq = (
            select(from_stop.c.journey_id)
            .join(
                to_stop,
                and_(
                    from_stop.c.journey_id == to_stop.c.journey_id,
                    from_stop.c.journey_date == to_stop.c.journey_date,
                    from_stop.c.stop_sequence < to_stop.c.stop_sequence,
                ),
            )
            .where(
                and_(
                    from_stop.c.journey_date == today,
                    to_stop.c.journey_date == today,
                    from_stop.c.station_code.in_(from_codes),
                    to_stop.c.station_code.in_(to_codes),
                    from_stop.c.stop_sequence.isnot(None),
                    to_stop.c.stop_sequence.isnot(None),
                )
            )
            .scalar_subquery()
        )

        result = await db.execute(
            select(TrainJourney)
            .options(*eager_opts)
            .where(
                and_(
                    *base_conditions,
                    TrainJourney.id.in_(subq),
                )
            )
        )
        return list(result.scalars().all())

    else:
        # System-wide mode: all journeys for this data source
        result = await db.execute(select(TrainJourney).where(and_(*base_conditions)))
        return list(result.scalars().all())


async def _query_baseline_train_count(
    db: AsyncSession,
    sub: RouteAlertSubscription,
    now: datetime,
) -> float | None:
    """
    Compute the average number of trains matching this subscription's scope
    in the same 60-minute time-of-day window and weekday/weekend pattern
    over the last 30 days.

    Uses the same rolling 60-minute window as the current count query
    (scheduled_departure within [now - 1h, now] by time of day) to avoid
    systematic bias from clock-hour boundaries.

    Returns None if insufficient historical data.
    """
    is_weekend = now.weekday() >= 5  # Saturday=5, Sunday=6

    lookback_start = (now - timedelta(days=BASELINE_LOOKBACK_DAYS)).date()
    lookback_end = (now - timedelta(days=1)).date()

    # Use time-of-day window matching the current 60-minute rolling window
    window_start_time = (now - timedelta(hours=1)).time()
    window_end_time = now.time()

    # Extract time of day from scheduled_departure in ET
    departure_time_et = cast(
        sqla_func.timezone("America/New_York", TrainJourney.scheduled_departure),
        Time,
    )

    # Build base conditions: same data source, same time-of-day window, same day type
    # Exclude cancelled trains to match the active_count calculation in evaluate_route_alerts
    base_conditions = [
        TrainJourney.data_source == sub.data_source,
        TrainJourney.journey_date >= lookback_start,
        TrainJourney.journey_date <= lookback_end,
        TrainJourney.is_cancelled.is_not(True),
    ]

    # Time-of-day filter: handle midnight crossover
    if window_start_time <= window_end_time:
        # Normal case: e.g., 09:30 to 10:30
        base_conditions.extend(
            [
                departure_time_et >= window_start_time,
                departure_time_et <= window_end_time,
            ]
        )
    else:
        # Midnight crossover: e.g., 23:30 to 00:30
        base_conditions.append(
            or_(
                departure_time_et >= window_start_time,
                departure_time_et <= window_end_time,
            )
        )

    # Filter weekday/weekend pattern
    if is_weekend:
        base_conditions.append(extract("dow", TrainJourney.journey_date).in_([0, 6]))
    else:
        base_conditions.append(
            extract("dow", TrainJourney.journey_date).in_([1, 2, 3, 4, 5])
        )

    if sub.line_id:
        route = _ROUTES_BY_ID.get(sub.line_id)
        if not route:
            return None
        base_conditions.append(TrainJourney.line_code.in_(list(route.line_codes)))
    elif sub.from_station_code and sub.to_station_code:
        from_codes = expand_station_codes(sub.from_station_code)
        to_codes = expand_station_codes(sub.to_station_code)
        base_conditions.extend(
            [
                TrainJourney.origin_station_code.in_(from_codes),
                TrainJourney.terminal_station_code.in_(to_codes),
            ]
        )
    # else: system-wide — no additional filtering, all journeys for data_source

    # Count trains per day, then average across days
    per_day = (
        select(
            TrainJourney.journey_date,
            sqla_func.count(TrainJourney.id).label("day_count"),
        )
        .where(and_(*base_conditions))
        .group_by(TrainJourney.journey_date)
        .subquery()
    )

    result = await db.execute(
        select(
            sqla_func.avg(per_day.c.day_count),
            sqla_func.count(per_day.c.journey_date),
        )
    )
    row = result.one()
    avg_count, num_days = row[0], row[1]

    if num_days < MIN_BASELINE_DAYS or avg_count is None:
        return None

    return float(avg_count)


def _filter_by_direction(
    journeys: list[TrainJourney],
    route: Route,
    direction: str,
) -> list[TrainJourney]:
    """Keep only journeys traveling toward the given terminus station.

    Direction is determined by comparing station indices in the route's
    ordered stations tuple.  If direction equals the last station,
    keep trains where terminal_idx > origin_idx (forward).  If it
    equals the first station, keep trains where terminal_idx < origin_idx
    (reverse).

    A route may carry two ordered sequences (SEPTA Metro's directions visit
    different station codes), so the sequence is resolved per journey. Indices
    from different sequences are not comparable, and indexing the wrong one
    raises ValueError — which would abort the whole alert run, since
    `evaluate_route_alerts` has no per-subscription handler.
    """
    if direction not in route._station_set:
        logger.warning(
            "unknown_alert_direction",
            direction=direction,
            route=route.name,
            route_id=route.id,
        )
        return journeys

    filtered = []
    for j in journeys:
        origin = j.origin_station_code
        terminal = j.terminal_station_code
        if origin is None or terminal is None:
            continue
        station_list = route.sequence_containing(origin, terminal, direction)
        if station_list is None:
            continue
        o_idx = station_list.index(origin)
        t_idx = station_list.index(terminal)
        toward_end = direction == station_list[-1]
        if toward_end and t_idx > o_idx:
            filtered.append(j)
        elif not toward_end and t_idx < o_idx:
            filtered.append(j)
    return filtered


def _is_within_time_window(sub: RouteAlertSubscription, now: datetime) -> bool:
    """Check if the current time falls within the subscription's active time window.

    Returns True if no time window is configured (always active).
    """
    if sub.active_start_minutes is None or sub.active_end_minutes is None:
        return True
    if not sub.timezone:
        return True

    try:
        tz = ZoneInfo(sub.timezone)
        local_now = now.astimezone(tz)
    except (KeyError, ValueError):
        # Invalid timezone — treat as always active
        return True

    current_minutes = local_now.hour * 60 + local_now.minute
    start = sub.active_start_minutes
    end = sub.active_end_minutes

    if start <= end:
        # Normal range: e.g., 6:00 AM (360) to 10:00 AM (600)
        return start <= current_minutes <= end
    else:
        # Wraps midnight: e.g., 10:00 PM (1320) to 6:00 AM (360)
        return current_minutes >= start or current_minutes <= end


async def _send_recovery_notification(
    db: AsyncSession,
    sub: RouteAlertSubscription,
    device: DeviceToken,
    now: datetime,
    apns_service: SimpleAPNSService,
) -> ApnsSendResult | None:
    """Send an 'all clear' recovery notification when conditions normalize.

    Returns the APNS outcome, or None when no push was attempted. Takes ``db``
    so a permanently invalid token prunes the registration here too, rather
    than leaving recovery as the one path that keeps a dead token alive.
    """
    if not device.apns_token:
        return None

    route_name = _get_route_name(sub)
    title = "Route Clear"
    body = f"Conditions have returned to normal on {route_name}."

    custom_data = {
        "route_alert": {
            "data_source": sub.data_source,
            "line_id": sub.line_id,
            "direction": sub.direction,
            "from_station_code": sub.from_station_code,
            "to_station_code": sub.to_station_code,
            "train_id": sub.train_id,
            "alert_type": "recovery",
        }
    }
    # See the note in evaluate_route_alerts: prune on the token that was
    # rejected, not on whatever `device.apns_token` holds after the await.
    sent_token = device.apns_token
    send_result = await apns_service.send_alert_notification(
        sent_token, title, body, custom_data=custom_data
    )

    if send_result is ApnsSendResult.INVALID_TOKEN:
        await _prune_dead_device(db, device.device_id, sent_token)
        return send_result

    if send_result is ApnsSendResult.SUCCESS:
        logger.info(
            "recovery_alert_sent",
            device_id=device.device_id,
            data_source=sub.data_source,
            line_id=sub.line_id,
            direction=sub.direction,
        )

    return send_result


def _get_route_name(sub: RouteAlertSubscription) -> str:
    """Build a human-readable route name for a subscription."""
    if _is_system_wide(sub):
        return sub.data_source or "Unknown"
    if sub.line_id:
        route = _ROUTES_BY_ID.get(sub.line_id)
        route_name = route.name if route else sub.line_id
        if sub.direction:
            direction_name = get_station_name(sub.direction)
            route_name = f"{route_name} toward {direction_name}"
        return route_name
    elif sub.train_id:
        return f"Train {sub.train_id}"
    else:
        from_name = get_station_name(sub.from_station_code or "")
        to_name = get_station_name(sub.to_station_code or "")
        return f"{from_name} → {to_name}"


def _is_significantly_delayed(
    journey: TrainJourney,
    to_station_code: str | None = None,
    threshold_minutes: int = DELAY_THRESHOLD_MINUTES,
) -> bool:
    """Check if a journey has a delay >= threshold_minutes.

    When *to_station_code* is provided (station-pair subscriptions), also
    checks arrival delay at the destination stop — a train may depart on time
    but arrive late due to en-route delays.
    """
    # Check departure delay (always available for delay-first sources)
    departure_delayed = False
    if journey.actual_departure and journey.scheduled_departure:
        dep_delay = (
            journey.actual_departure - journey.scheduled_departure
        ).total_seconds() / 60
        departure_delayed = dep_delay >= threshold_minutes

    if departure_delayed:
        return True

    # For station-pair subs, also check arrival delay at the destination stop
    if to_station_code and hasattr(journey, "stops") and journey.stops:
        to_station_codes = set(expand_station_codes(to_station_code))
        for stop in journey.stops:
            if (
                stop.station_code in to_station_codes
                and stop.actual_arrival
                and stop.scheduled_arrival
            ):
                arr_delay = (
                    stop.actual_arrival - stop.scheduled_arrival
                ).total_seconds() / 60
                return arr_delay >= threshold_minutes

    return False


def _compute_alert_hash(
    alert_type: str,
    cancelled_count: int,
    delayed_count: int,
    total_count: int,
    *,
    frequency_factor: float | None = None,
) -> str:
    """Generate a deduplication hash for an alert."""
    # Round frequency_factor to 1 decimal to avoid hash churn from tiny float changes
    freq_str = f"{frequency_factor:.1f}" if frequency_factor is not None else "none"
    raw = f"{alert_type}:{cancelled_count}:{delayed_count}:{total_count}:{freq_str}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _build_alert_message(
    sub: RouteAlertSubscription,
    alert_type: str,
    cancelled_count: int,
    delayed_count: int,
    total_count: int,
    *,
    frequency_factor: float | None = None,
    delay_threshold: int = DELAY_THRESHOLD_MINUTES,
) -> tuple[str, str]:
    """Build notification title and body for an alert."""
    route_name = _get_route_name(sub)

    if alert_type == "cancellation":
        cancel_pct = int(cancelled_count / total_count * 100) if total_count else 0
        title = f"{sub.data_source}: {cancel_pct}% of trains cancelled"
        body = f"Over the past hour for {route_name}"
    elif alert_type == "reduced_service":
        pct = int((frequency_factor or 0) * 100)
        title = f"{sub.data_source}: Reduced service on {route_name}"
        active = total_count - cancelled_count
        body = (
            f"Only {active} trains running in the past hour "
            f"({pct}% of normal). Expect longer waits."
        )
    else:
        delay_pct = int(delayed_count / total_count * 100) if total_count else 0
        title = f"{sub.data_source}: {delay_pct}% of trains delayed"
        body = f"Over the past hour for {route_name}"

    return title, body


def _compute_train_alert_hash(
    train_id: str, alert_type: str, delay_minutes: int
) -> str:
    """Generate a deduplication hash for a train-specific alert."""
    # Round delay to nearest 5 minutes to avoid hash churn from minor timing changes
    delay_bucket = (delay_minutes // 5) * 5
    raw = f"train:{train_id}:{alert_type}:{delay_bucket}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _build_train_alert_message(
    sub: RouteAlertSubscription,
    journey: TrainJourney,
    alert_type: str,
    delay_minutes: int,
) -> tuple[str, str]:
    """Build notification title and body for a train-specific alert."""
    route_desc = f"{journey.origin_station_code} → {journey.terminal_station_code}"

    if alert_type == "cancellation":
        title = f"{sub.data_source}: Train {sub.train_id} Cancelled"
        body = f"Train {sub.train_id} ({route_desc}) has been cancelled."
    else:
        title = f"{sub.data_source}: Train {sub.train_id} Delayed"
        body = (
            f"Train {sub.train_id} ({route_desc}) is delayed "
            f"{delay_minutes} minutes."
        )

    return title, body


# ---------------------------------------------------------------------------
# Morning digest evaluation
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _DigestWorkItem:
    """Snapshot of one subscription's data needed for digest evaluation.

    See ``evaluate_morning_digests`` for why we materialize subscription
    fields up front instead of reading them inside the loop body.
    """

    device_id: str | None
    apns_token: str | None
    digest_time_minutes: int | None
    timezone: str | None
    active_days: int
    last_digest_at: datetime | None
    data_source: str | None
    line_id: str | None
    direction: str | None
    from_station_code: str | None
    to_station_code: str | None
    train_id: str | None
    route_name: str


async def evaluate_morning_digests(
    db: AsyncSession, apns_service: SimpleAPNSService
) -> int:
    """
    Send morning digest notifications for subscriptions whose digest time
    falls within the current 5-minute evaluation window.

    Returns the number of digests sent.
    """
    from trackrat.services.summary import SummaryService

    result = await db.execute(
        select(DeviceToken).options(selectinload(DeviceToken.subscriptions))
    )
    devices = result.scalars().all()

    # Materialize the work list into plain (sub, snapshot) pairs up front.
    # _generate_digest_summary calls db.rollback() on error (issue #1334)
    # which expires every ORM instance attached to this session; later reads
    # of `sub.X` / `device.X` would then trigger an implicit refresh from
    # sync attribute access and raise MissingGreenlet. Keeping the data in
    # plain snapshots decouples loop iteration from ORM state. `sub` is
    # still kept around as a handle for the eventual last_digest_at write —
    # attribute *assignment* on an expired instance is safe; only reads
    # trigger a refresh.
    work_items: list[tuple[RouteAlertSubscription, _DigestWorkItem]] = []
    for device in devices:
        for sub in device.subscriptions:
            work_items.append(
                (
                    sub,
                    _DigestWorkItem(
                        device_id=device.device_id,
                        apns_token=device.apns_token,
                        digest_time_minutes=sub.digest_time_minutes,
                        timezone=sub.timezone,
                        active_days=sub.active_days or 0,
                        last_digest_at=sub.last_digest_at,
                        data_source=sub.data_source,
                        line_id=sub.line_id,
                        direction=sub.direction,
                        from_station_code=sub.from_station_code,
                        to_station_code=sub.to_station_code,
                        train_id=sub.train_id,
                        route_name=_get_route_name(sub),
                    ),
                )
            )

    summary_service = SummaryService()
    digests_sent = 0
    # Device registrations pruned mid-loop. Their remaining work items must be
    # skipped: the DB cascade already removed those subscription rows, so the
    # `sub.last_digest_at` write below would flush an UPDATE matching no rows.
    pruned_device_ids: set[str | None] = set()

    for sub, snap in work_items:
        if snap.device_id in pruned_device_ids:
            continue

        if snap.digest_time_minutes is None or not snap.timezone:
            continue

        try:
            local_now = datetime.now(ZoneInfo(snap.timezone))
        except (KeyError, ValueError):
            continue

        # Check if within ±2 min window of digest time
        current_minutes = local_now.hour * 60 + local_now.minute
        diff = abs(current_minutes - snap.digest_time_minutes)
        # Handle midnight wrap (e.g., current=1438, digest=2 → diff should be 4)
        if diff > 720:
            diff = 1440 - diff
        if diff > 2:
            continue

        # Day-of-week check
        day_bit = 1 << local_now.weekday()
        if not (snap.active_days & day_bit):
            continue

        # Already sent today?
        if snap.last_digest_at:
            last_digest_local = snap.last_digest_at.astimezone(ZoneInfo(snap.timezone))
            if last_digest_local.date() == local_now.date():
                continue

        summary = await _generate_digest_summary(
            db,
            summary_service,
            data_source=snap.data_source,
            line_id=snap.line_id,
            direction=snap.direction,
            from_station_code=snap.from_station_code,
            to_station_code=snap.to_station_code,
            train_id=snap.train_id,
        )

        if not summary or not snap.apns_token:
            continue

        custom_data = {
            "route_alert": {
                "data_source": snap.data_source,
                "line_id": snap.line_id,
                "direction": snap.direction,
                "from_station_code": snap.from_station_code,
                "to_station_code": snap.to_station_code,
                "train_id": snap.train_id,
                "alert_type": "digest",
            }
        }
        body = f"Daily digest: {summary}"
        send_result = await apns_service.send_alert_notification(
            snap.apns_token, snap.route_name, body, custom_data=custom_data
        )

        if send_result is ApnsSendResult.INVALID_TOKEN:
            # Prune from the snapshot's device_id — no ORM attribute is read,
            # which matters here because a prior _generate_digest_summary
            # rollback may have expired every instance in this session.
            await _prune_dead_device(db, snap.device_id, snap.apns_token)
            await db.commit()
            pruned_device_ids.add(snap.device_id)
            continue

        if send_result is ApnsSendResult.SUCCESS:
            # Assignment is safe on an expired ORM instance: it sets the
            # pending value without triggering a refresh.
            #
            # Commit immediately rather than batching at the end of the loop:
            # a later subscription's summary failure triggers db.rollback()
            # inside _generate_digest_summary, which would discard any
            # uncommitted last_digest_at assignments from prior iterations.
            # The push has already been delivered to APNS at that point, so
            # losing the timestamp would cause the same digest to re-fire on
            # the next 5-minute scheduler tick.
            sub.last_digest_at = datetime.now(UTC)
            await db.commit()
            digests_sent += 1

            logger.info(
                "morning_digest_sent",
                device_id=snap.device_id,
                data_source=snap.data_source,
                line_id=snap.line_id,
                route_name=snap.route_name,
            )

    logger.info("morning_digest_evaluation_complete", digests_sent=digests_sent)
    return digests_sent


def _resolve_digest_endpoints(route: Route, direction: str | None) -> tuple[str, str]:
    """Resolve `(from_station, to_station)` for a line morning digest.

    Routes with `reverse_stations` (SEPTA Metro) model each direction as its
    own forward-only sequence (`stations[0] -> stations[-1]` outbound,
    `reverse_stations[0] -> reverse_stations[-1]` inbound). A shared terminus
    (e.g. D1's `SEPM15497` == `stations[0]` == `reverse_stations[-1]`) matches
    `stations` first in `sequence_containing`, and clients that only hold
    `stations` send `stations[0]` for the reverse direction (e.g. T2's
    `SEPM20932`), so any reverse direction on a dual-sequence route must use
    `reverse_stations` directly rather than pairing `stations[-1]` with
    `direction`.
    """
    if not direction or direction == route.stations[-1]:
        return route.stations[0], route.stations[-1]
    if route.reverse_stations:
        return route.reverse_stations[0], route.reverse_stations[-1]
    return route.stations[-1], direction


async def _generate_digest_summary(
    db: AsyncSession,
    summary_service: "SummaryService",
    *,
    data_source: str | None,
    line_id: str | None,
    direction: str | None,
    from_station_code: str | None,
    to_station_code: str | None,
    train_id: str | None,
) -> str | None:
    """Generate digest text for a subscription using SummaryService.

    Accepts primitive subscription fields (not the ORM instance) because the
    caller's loop runs over many subs sharing one session: a SQL failure here
    triggers `db.rollback()` (issue #1334), which expires every ORM instance
    attached to the session. Reading expired attributes from sync code in the
    next iteration would raise MissingGreenlet, so the caller pre-materializes
    the values it needs.
    """
    try:
        if line_id:
            route = _ROUTES_BY_ID.get(line_id)
            if not route:
                return None
            from_station, to_station = _resolve_digest_endpoints(route, direction)
            result = await summary_service.get_route_summary(
                db,
                from_station=from_station,
                to_station=to_station,
                data_source=data_source,
            )
        elif from_station_code and to_station_code:
            result = await summary_service.get_route_summary(
                db,
                from_station=from_station_code,
                to_station=to_station_code,
                data_source=data_source,
            )
        elif train_id:
            result = await summary_service.get_train_summary(
                db,
                train_id=train_id,
            )
        else:
            # System-wide: use network summary for the data source
            result = await summary_service.get_network_summary(
                db,
                data_source=data_source,
            )

        # For push notifications, use body (descriptive) over headline (terse)
        # to avoid redundancy — headline contains stats like "85% on time" or
        # "every ~10 min" that the body already describes in natural language.
        if result.body:
            return result.body
        if result.headline:
            return result.headline
        return None
    except Exception:
        # Roll back so the next subscription in the loop reuses a clean
        # session. Without this, any SQL failure (timeout, deadlock, etc.)
        # inside summary_service leaves the asyncpg connection's transaction
        # in an invalid state and subsequent queries fail with "Can't
        # reconnect until invalid transaction is rolled back."
        try:
            await db.rollback()
        except Exception:
            logger.warning(
                "digest_summary_rollback_failed",
                data_source=data_source,
                line_id=line_id,
                exc_info=True,
            )
        logger.warning(
            "digest_summary_generation_failed",
            data_source=data_source,
            line_id=line_id,
            exc_info=True,
        )
        return None


# ---------------------------------------------------------------------------
# Service alert (planned work) evaluation
# ---------------------------------------------------------------------------


async def evaluate_service_alerts(
    db: AsyncSession, apns_service: SimpleAPNSService
) -> int:
    """Evaluate planned work alerts for subscriptions with include_planned_work=True.

    Checks active service alerts against user subscriptions and sends
    push notifications for planned work that is currently active on
    subscribed routes.

    Returns the number of alerts sent.
    """
    now = now_et()
    now_epoch = int(now.timestamp())

    # Load devices with subscriptions that opt into planned work
    result = await db.execute(
        select(DeviceToken).options(selectinload(DeviceToken.subscriptions))
    )
    devices = result.scalars().all()

    # Load all active service alerts (planned_work + real-time)
    alert_result = await db.execute(
        select(ServiceAlert).where(
            ServiceAlert.is_active.is_(True),
            ServiceAlert.data_source.in_(SERVICE_ALERT_SOURCES),
        )
    )
    all_alerts = list(alert_result.scalars().all())

    # No early return on an empty feed: subscriptions still need their notified
    # sets pruned, or ids for alerts that have all gone would be retained and
    # would suppress those alerts if they came back.

    alerts_sent = 0

    # Live alert ids per source, used to prune each subscription's notified set
    # to alerts that still exist. all_alerts is already the active set, so this
    # needs no extra query.
    active_alert_ids_by_source: dict[str, set[str]] = {}
    for alert in all_alerts:
        active_alert_ids_by_source.setdefault(str(alert.data_source), set()).add(
            str(alert.alert_id)
        )

    # Track (apns_token, alert_id) pairs already sent this cycle to prevent
    # duplicate notifications when multiple subscriptions on the same device
    # match the same service alert (e.g. bidirectional route subscriptions).
    sent_device_alerts: set[tuple[str, str]] = set()

    for device in devices:
        if not device.apns_token:
            continue

        for sub in device.subscriptions:
            if not sub.include_planned_work:
                continue

            # Day-of-week check (bitmask: Mon=1, Tue=2, ..., Sun=64)
            day_bit = 1 << now.weekday()
            if not ((sub.active_days or 0) & day_bit):
                continue

            # Time window check
            if not _is_within_time_window(sub, now):
                continue

            if sub.data_source not in SERVICE_ALERT_SOURCES:
                continue

            # Drop ids for alerts that have left the feed, before anything reads
            # the notified set. This bounds its size, and it has to happen even
            # on cycles where this subscription matches nothing — otherwise a
            # dead id lingers and suppresses that alert if it ever comes back.
            active_alert_ids = active_alert_ids_by_source.get(
                str(sub.data_source), set()
            )
            _record_notified_alert_ids(sub, set(), active_alert_ids)

            # System-wide subs match ALL alerts for the data source
            is_sw = _is_system_wide(sub)

            if not is_sw:
                # Get GTFS route_ids this subscription covers
                gtfs_route_ids = _get_gtfs_route_ids_for_subscription(sub)
                if not gtfs_route_ids:
                    continue
            else:
                gtfs_route_ids = None  # sentinel: match all routes

            # Find alerts affecting this subscription's routes
            matching_alerts = _find_matching_alerts(
                all_alerts,
                sub.data_source,
                gtfs_route_ids,
                now_epoch,
            )

            if not matching_alerts:
                continue

            # Check which alerts are new (not already notified)
            already_notified = {str(i) for i in (sub.last_service_alert_ids or [])}
            new_alerts = [
                a for a in matching_alerts if str(a.alert_id) not in already_notified
            ]

            if not new_alerts:
                continue

            # Filter out alerts already sent to this device via another subscription
            # alert_id is non-nullable in the DB; str() satisfies mypy's Column type inference
            unsent_alerts = [
                a
                for a in new_alerts
                if (device.apns_token, str(a.alert_id)) not in sent_device_alerts
            ]

            if not unsent_alerts:
                # Another subscription on this device already delivered these,
                # so they genuinely reached the user. Mark them notified here
                # too, or this subscription retries them every cycle.
                logger.info(
                    "service_alert_deduplicated",
                    device_id=device.device_id,
                    data_source=sub.data_source,
                    from_station=sub.from_station_code,
                    to_station=sub.to_station_code,
                    skipped_alert_count=len(new_alerts),
                    alert_ids=[str(a.alert_id) for a in new_alerts],
                )
                _record_notified_alert_ids(
                    sub, {str(a.alert_id) for a in new_alerts}, active_alert_ids
                )
                continue

            # Bundle only as many alerts as fit in one push; the rest keep their
            # un-notified state and go out on the next cycle.
            batch = _service_alert_batch_for_payload(sub, unsent_alerts)
            deferred_count = len(unsent_alerts) - len(batch)
            if deferred_count:
                logger.info(
                    "service_alert_payload_capped",
                    device_id=device.device_id,
                    data_source=sub.data_source,
                    sent_alert_count=len(batch),
                    deferred_alert_count=deferred_count,
                )

            title, body = _build_service_alert_message(sub, batch)
            custom_data = {"service_alert": _build_service_alert_payload(sub, batch)}
            # Capture the token actually sent to: `device.apns_token` may be
            # a different value by the time the await returns if the device
            # re-registered, and the prune below must key on the token that
            # was rejected, not on whatever is current.
            sent_token = device.apns_token
            send_result = await apns_service.send_alert_notification(
                sent_token, title, body, custom_data=custom_data
            )

            if send_result is ApnsSendResult.INVALID_TOKEN:
                logger.warning(
                    "service_alert_device_token_invalid",
                    device_id=device.device_id,
                    data_source=sub.data_source,
                    alert_count=len(batch),
                )
                await _prune_dead_device(db, device.device_id, sent_token)
                # The cascade removed this device's other subscriptions, and
                # _record_notified_alert_ids writes to every one of them on
                # each cycle — stop before that hits a deleted row.
                break

            if send_result is ApnsSendResult.SUCCESS:
                for a in batch:
                    sent_device_alerts.add((device.apns_token, str(a.alert_id)))
                alerts_sent += 1

                # Only now are these alerts genuinely notified. Marking them
                # before the send meant a rejected push (a dead token, or a
                # payload over the 4 KB limit) lost them permanently.
                _record_notified_alert_ids(
                    sub, {str(a.alert_id) for a in batch}, active_alert_ids
                )

                logger.info(
                    "service_alert_sent",
                    device_id=device.device_id,
                    data_source=sub.data_source,
                    line_id=sub.line_id,
                    from_station=sub.from_station_code,
                    to_station=sub.to_station_code,
                    new_alert_count=len(batch),
                    alert_ids=[str(a.alert_id) for a in batch],
                )
            else:
                logger.warning(
                    "service_alert_send_failed",
                    device_id=device.device_id,
                    data_source=sub.data_source,
                    alert_count=len(batch),
                )

    # Commit unconditionally: a cycle that sends nothing can still have pruned
    # dead ids out of a subscription's notified set, and gating the commit on
    # alerts_sent would throw that away.
    await db.commit()

    logger.info("service_alert_evaluation_complete", alerts_sent=alerts_sent)
    return alerts_sent


def _find_matching_alerts(
    alerts: list[ServiceAlert],
    data_source: str,
    gtfs_route_ids: set[str] | None,
    now_epoch: int,
) -> list[ServiceAlert]:
    """Find service alerts that match a subscription and are currently active.

    Returns alerts that:
    1. Are for the same data source
    2. Affect at least one of the subscription's routes (or all if gtfs_route_ids is None)
    3. Have at least one active period that is currently active (started and not yet ended)
    """
    matching: list[ServiceAlert] = []

    for alert in alerts:
        if alert.data_source != data_source:
            continue

        # Check route overlap (None = system-wide, match all)
        if gtfs_route_ids is not None:
            alert_routes = set(alert.affected_route_ids or [])
            if not alert_routes & gtfs_route_ids:
                continue

        if alert.is_active_at(now_epoch):
            matching.append(alert)

    return matching


def _get_route_name_for_subscription(sub: RouteAlertSubscription) -> str:
    """Get a human-readable route name for a subscription."""
    if _is_system_wide(sub):
        return sub.data_source or "Unknown"
    if sub.line_id:
        route = _ROUTES_BY_ID.get(sub.line_id)
        return route.name if route else sub.line_id
    if sub.from_station_code and sub.to_station_code:
        # Find the first matching route name for this station pair
        for route in ALL_ROUTES:
            if route.data_source != sub.data_source:
                continue
            if _route_contains_station_pair(
                route, sub.from_station_code, sub.to_station_code
            ):
                return route.name
    return sub.data_source or "Unknown"


def _build_service_alert_payload(
    sub: RouteAlertSubscription,
    alerts: list[ServiceAlert],
) -> dict[str, object]:
    """Build the ``service_alert`` custom-data block for a push.

    Args:
        sub: Subscription the push is for
        alerts: Alerts bundled into this push

    Returns:
        The custom-data block sent under the ``service_alert`` key
    """
    payload: dict[str, object] = {
        "data_source": sub.data_source,
        "alert_count": len(alerts),
        "alert_ids": [str(a.alert_id) for a in alerts],
    }
    if sub.line_id:
        payload["line_id"] = sub.line_id
    if sub.from_station_code:
        payload["from_station_code"] = sub.from_station_code
        payload["to_station_code"] = sub.to_station_code
    return payload


def _service_alert_payload_size(
    sub: RouteAlertSubscription,
    alerts: list[ServiceAlert],
) -> int:
    """Measure the APNS document that bundling these alerts would produce.

    Mirrors the envelope ``SimpleAPNSService.send_alert_notification`` posts,
    so the budget is checked against the real thing rather than an estimate.
    Serialized with the default separators, which are never more compact than
    what the HTTP client emits — so this can overestimate but never under.

    Args:
        sub: Subscription the push is for
        alerts: Alerts bundled into this push

    Returns:
        Size of the encoded payload in bytes
    """
    title, body = _build_service_alert_message(sub, alerts)
    document = {
        "aps": {"alert": {"title": title, "body": body}, "sound": "default"},
        "service_alert": _build_service_alert_payload(sub, alerts),
    }
    return len(json.dumps(document).encode("utf-8"))


def _service_alert_batch_for_payload(
    sub: RouteAlertSubscription,
    alerts: list[ServiceAlert],
) -> list[ServiceAlert]:
    """Return the longest leading run of alerts whose push stays under the limit.

    Payload size grows monotonically with the number of bundled alerts (one id
    each; the body is already summarized as "+N more"), so the largest fitting
    prefix is found by bisection. At least one alert is always returned: a
    single alert too large on its own must still be attempted rather than
    silently wedging every later alert behind it.

    Args:
        sub: Subscription the push is for
        alerts: Candidate alerts, in the order they should be delivered

    Returns:
        The prefix of ``alerts`` to send this cycle
    """
    if (
        not alerts
        or _service_alert_payload_size(sub, alerts) <= APNS_PAYLOAD_LIMIT_BYTES
    ):
        return alerts

    low, high = 1, len(alerts)
    while low < high:
        mid = (low + high + 1) // 2
        if _service_alert_payload_size(sub, alerts[:mid]) <= APNS_PAYLOAD_LIMIT_BYTES:
            low = mid
        else:
            high = mid - 1
    return alerts[:low]


def _record_notified_alert_ids(
    sub: RouteAlertSubscription,
    newly_notified: set[str],
    active_alert_ids: set[str],
) -> None:
    """Remember which alerts this subscription has been told about.

    The stored set is pruned to alerts still active in the feed. Retaining ids
    for alerts that have since disappeared is what forced the old fixed 50-id
    cap, and that cap could not cover a matched set larger than itself: ids
    fell off the tail while still active and were re-pushed every cycle,
    forever. Pruning against the live set bounds the list by the feed instead,
    so it can never outgrow the alerts it exists to dedupe.

    Writes only on a real change, to avoid dirtying every subscription on
    every one of the 5-minute evaluation cycles.

    Args:
        sub: Subscription to update in place
        newly_notified: Alert ids delivered (or covered by a sibling) this cycle
        active_alert_ids: Alert ids currently active for the subscription's source
    """
    previously_notified = {str(i) for i in (sub.last_service_alert_ids or [])}
    retained = sorted((previously_notified | newly_notified) & active_alert_ids)
    if list(sub.last_service_alert_ids or []) != retained:
        sub.last_service_alert_ids = retained


def _build_service_alert_message(
    sub: RouteAlertSubscription,
    alerts: list[ServiceAlert],
) -> tuple[str, str]:
    """Build notification title and body for service alert(s)."""
    route_name = _get_route_name_for_subscription(sub)

    if len(alerts) == 1:
        alert = alerts[0]
        label = (
            "Planned work" if alert.alert_type == "planned_work" else "Service alert"
        )
        title = f"{sub.data_source}: {label} on {route_name}"
        body = alert.header_text or ""
    else:
        all_planned = all(a.alert_type == "planned_work" for a in alerts)
        label = "planned work alerts" if all_planned else "service alerts"
        title = f"{sub.data_source}: {len(alerts)} {label} for {route_name}"
        # Show first alert's header with count
        body = alerts[0].header_text or ""
        if len(alerts) > 1:
            body += f" (+{len(alerts) - 1} more)"

    return title, body
