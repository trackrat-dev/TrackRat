"""
Route alert subscription and service alert API endpoints.

Allows iOS devices to register for push notifications, manage
alert subscriptions for delay/cancellation events, and query
active MTA service alerts (planned work, delays).
"""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import ColumnElement, delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from structlog import get_logger

from trackrat.db.engine import get_db
from trackrat.models.database import (
    TRAIN_ID_MAX_LENGTH,
    DeviceToken,
    RouteAlertSubscription,
    ServiceAlert,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v2", tags=["alerts"])


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------


class DeviceRegisterRequest(BaseModel):
    """Register or update an APNS device token."""

    device_id: str
    apns_token: str


class DeviceRegisterResponse(BaseModel):
    status: str = "registered"


class SubscriptionItem(BaseModel):
    data_source: str
    line_id: str | None = None
    from_station_code: str | None = None
    to_station_code: str | None = None
    train_id: str | None = Field(default=None, max_length=TRAIN_ID_MAX_LENGTH)
    direction: str | None = None
    active_days: int = 127  # Bitmask: Mon=1..Sun=64, 127=all
    active_start_minutes: int | None = None  # Minutes from midnight
    active_end_minutes: int | None = None  # Minutes from midnight
    timezone: str | None = None  # IANA timezone
    delay_threshold_minutes: int | None = None  # NULL = system default
    service_threshold_pct: int | None = None  # NULL = system default
    cancellation_threshold_pct: int | None = None  # NULL = system default
    notify_cancellation: bool = True
    notify_delay: bool = True
    notify_recovery: bool = False
    digest_time_minutes: int | None = None  # Minutes from midnight
    include_planned_work: bool = False

    @model_validator(mode="after")
    def check_subscription_type(self) -> "SubscriptionItem":
        """Require exactly one of: line_id, both station codes, train_id, or none (system-wide)."""
        has_line = bool(self.line_id)
        has_stations = bool(self.from_station_code and self.to_station_code)
        has_train = bool(self.train_id)
        modes = sum([has_line, has_stations, has_train])
        if modes > 1:
            raise ValueError(
                "Must provide at most one of: line_id, both from_station_code "
                "and to_station_code, or train_id. "
                "Provide none for a system-wide subscription."
            )
        # Reject partial station pairs (one set, the other not)
        if bool(self.from_station_code) != bool(self.to_station_code):
            raise ValueError(
                "Both from_station_code and to_station_code must be provided together"
            )
        return self


class SyncSubscriptionsRequest(BaseModel):
    """Full-replace subscription list for a device."""

    device_id: str
    subscriptions: list[SubscriptionItem]


class SubscriptionResponse(BaseModel):
    id: int
    data_source: str
    line_id: str | None = None
    from_station_code: str | None = None
    to_station_code: str | None = None
    train_id: str | None = None
    direction: str | None = None
    active_days: int = 127
    active_start_minutes: int | None = None
    active_end_minutes: int | None = None
    timezone: str | None = None
    delay_threshold_minutes: int | None = None
    service_threshold_pct: int | None = None
    cancellation_threshold_pct: int | None = None
    notify_cancellation: bool = True
    notify_delay: bool = True
    notify_recovery: bool = False
    digest_time_minutes: int | None = None
    include_planned_work: bool = False


class SyncSubscriptionsResponse(BaseModel):
    status: str = "synced"
    count: int


class GetSubscriptionsResponse(BaseModel):
    device_id: str
    subscriptions: list[SubscriptionResponse]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _subscription_identity(
    row: RouteAlertSubscription,
) -> tuple[Any, ...]:
    """Return a hashable key uniquely identifying a subscription's logical target.

    Four mutually exclusive subscription types:
    - Line-based: (data_source, line_id, direction)
    - Station-pair: (data_source, from_station_code, to_station_code)
    - Train-specific: (data_source, train_id)
    - System-wide: (data_source,) — all identifiers are NULL
    """
    if row.train_id:
        return ("train", row.data_source, row.train_id)
    if row.from_station_code and row.to_station_code:
        return ("stations", row.data_source, row.from_station_code, row.to_station_code)
    if row.line_id:
        return ("line", row.data_source, row.line_id, row.direction)
    return ("system", row.data_source)


def _subscription_identity_from_item(
    device_id: str, item: SubscriptionItem
) -> tuple[Any, ...]:
    """Same identity key as ``_subscription_identity`` but from request data."""
    if item.train_id:
        return ("train", item.data_source, item.train_id)
    if item.from_station_code and item.to_station_code:
        return (
            "stations",
            item.data_source,
            item.from_station_code,
            item.to_station_code,
        )
    if item.line_id:
        return ("line", item.data_source, item.line_id, item.direction)
    return ("system", item.data_source)


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.post("/devices/register", response_model=DeviceRegisterResponse)
async def register_device(
    request: DeviceRegisterRequest, db: AsyncSession = Depends(get_db)
) -> DeviceRegisterResponse:
    """Register or update a device's APNS token.

    An atomic upsert rather than select-then-update: a device the
    stale-registration sweep is deleting concurrently waits on the row lock
    and is re-inserted, instead of updating zero rows and failing (#1858).
    ``last_registered_at`` is written even for an unchanged token — the sweep
    keys on it.
    """
    stmt = pg_insert(DeviceToken).values(
        device_id=request.device_id, apns_token=request.apns_token
    )
    await db.execute(
        stmt.on_conflict_do_update(
            index_elements=[DeviceToken.device_id],
            set_={
                "apns_token": stmt.excluded.apns_token,
                "last_registered_at": func.now(),
                "updated_at": func.now(),
            },
        )
    )
    await db.commit()

    logger.info("device_registered", device_id=request.device_id[:8] + "...")
    return DeviceRegisterResponse()


@router.put("/alerts/subscriptions", response_model=SyncSubscriptionsResponse)
async def sync_subscriptions(
    request: SyncSubscriptionsRequest, db: AsyncSession = Depends(get_db)
) -> SyncSubscriptionsResponse:
    """Full-replace all alert subscriptions for a device.

    Preserves server-side notification state (last_alerted_at, last_alert_hash,
    last_digest_at, last_service_alert_ids) when a subscription's logical
    identity matches an existing row, preventing duplicate notifications on
    re-sync.
    """
    # Verify device exists
    existing = await db.execute(
        select(DeviceToken).where(DeviceToken.device_id == request.device_id)
    )
    if not existing.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Device not registered")

    # Read existing subscriptions and build state map keyed by logical identity
    old_rows = await db.execute(
        select(RouteAlertSubscription).where(
            RouteAlertSubscription.device_id == request.device_id
        )
    )
    state_map: dict[tuple[Any, ...], dict[str, Any]] = {}
    for row in old_rows.scalars():
        key = _subscription_identity(row)
        state_map[key] = {
            "last_alerted_at": row.last_alerted_at,
            "last_alert_hash": row.last_alert_hash,
            "last_digest_at": row.last_digest_at,
            "last_service_alert_ids": row.last_service_alert_ids,
        }

    # Delete existing subscriptions
    await db.execute(
        delete(RouteAlertSubscription).where(
            RouteAlertSubscription.device_id == request.device_id
        )
    )

    # Insert new subscriptions, restoring state for matching identities
    for item in request.subscriptions:
        sub = RouteAlertSubscription(
            device_id=request.device_id,
            data_source=item.data_source,
            line_id=item.line_id,
            from_station_code=item.from_station_code,
            to_station_code=item.to_station_code,
            train_id=item.train_id,
            direction=item.direction,
            active_days=item.active_days,
            active_start_minutes=item.active_start_minutes,
            active_end_minutes=item.active_end_minutes,
            timezone=item.timezone,
            delay_threshold_minutes=item.delay_threshold_minutes,
            service_threshold_pct=item.service_threshold_pct,
            cancellation_threshold_pct=item.cancellation_threshold_pct,
            notify_cancellation=item.notify_cancellation,
            notify_delay=item.notify_delay,
            notify_recovery=item.notify_recovery,
            digest_time_minutes=item.digest_time_minutes,
            include_planned_work=item.include_planned_work,
        )
        key = _subscription_identity(sub)
        preserved = state_map.get(key)
        if preserved:
            sub.last_alerted_at = preserved["last_alerted_at"]
            sub.last_alert_hash = preserved["last_alert_hash"]
            sub.last_digest_at = preserved["last_digest_at"]
            sub.last_service_alert_ids = preserved["last_service_alert_ids"]
        db.add(sub)

    await db.commit()

    logger.info(
        "subscriptions_synced",
        device_id=request.device_id,
        count=len(request.subscriptions),
        preserved=sum(
            1
            for item in request.subscriptions
            if _subscription_identity_from_item(request.device_id, item) in state_map
        ),
    )
    return SyncSubscriptionsResponse(count=len(request.subscriptions))


@router.get(
    "/alerts/subscriptions/{device_id}",
    response_model=GetSubscriptionsResponse,
)
async def get_subscriptions(
    device_id: str, db: AsyncSession = Depends(get_db)
) -> GetSubscriptionsResponse:
    """Get all alert subscriptions for a device."""
    existing = await db.execute(
        select(DeviceToken)
        .where(DeviceToken.device_id == device_id)
        .options(selectinload(DeviceToken.subscriptions))
    )
    device = existing.scalar_one_or_none()

    if not device:
        raise HTTPException(status_code=404, detail="Device not registered")

    return GetSubscriptionsResponse(
        device_id=device_id,
        subscriptions=[
            SubscriptionResponse(
                id=sub.id,
                data_source=sub.data_source,
                line_id=sub.line_id,
                from_station_code=sub.from_station_code,
                to_station_code=sub.to_station_code,
                train_id=sub.train_id,
                direction=sub.direction,
                active_days=sub.active_days,
                active_start_minutes=sub.active_start_minutes,
                active_end_minutes=sub.active_end_minutes,
                timezone=sub.timezone,
                delay_threshold_minutes=sub.delay_threshold_minutes,
                service_threshold_pct=sub.service_threshold_pct,
                cancellation_threshold_pct=sub.cancellation_threshold_pct,
                notify_cancellation=sub.notify_cancellation,
                notify_delay=sub.notify_delay,
                notify_recovery=sub.notify_recovery,
                digest_time_minutes=sub.digest_time_minutes,
                include_planned_work=sub.include_planned_work,
            )
            for sub in device.subscriptions
        ],
    )


# ---------------------------------------------------------------------------
# Service alerts (planned work) endpoints
# ---------------------------------------------------------------------------


class ServiceAlertActivePeriod(BaseModel):
    start: int | None = None
    end: int | None = None


class ServiceAlertResponse(BaseModel):
    alert_id: str
    data_source: str
    alert_type: str
    affected_route_ids: list[str]
    affected_stop_ids: list[str]
    header_text: str
    description_text: str | None = None
    active_periods: list[ServiceAlertActivePeriod]


class ServiceAlertsListResponse(BaseModel):
    alerts: list[ServiceAlertResponse]
    count: int


@router.get("/alerts/service", response_model=ServiceAlertsListResponse)
async def get_service_alerts(
    data_source: str | None = Query(
        None, description="Filter by data source (SUBWAY, LIRR, MNR)"
    ),
    alert_type: str | None = Query(
        None, description="Filter by alert type (planned_work, alert, elevator)"
    ),
    db: AsyncSession = Depends(get_db),
) -> ServiceAlertsListResponse:
    """Get active service alerts, optionally filtered by data source and type."""
    conditions: list[ColumnElement[bool]] = [ServiceAlert.is_active.is_(True)]

    if data_source:
        conditions.append(ServiceAlert.data_source == data_source)
    if alert_type:
        conditions.append(ServiceAlert.alert_type == alert_type)

    result = await db.execute(
        select(ServiceAlert).where(*conditions).order_by(ServiceAlert.updated_at.desc())
    )
    alerts = result.scalars().all()

    return ServiceAlertsListResponse(
        alerts=[
            ServiceAlertResponse(
                alert_id=a.alert_id,
                data_source=a.data_source,
                alert_type=a.alert_type,
                affected_route_ids=a.affected_route_ids or [],
                affected_stop_ids=a.affected_stop_ids,
                header_text=a.header_text,
                description_text=a.description_text,
                active_periods=[
                    ServiceAlertActivePeriod(**p)
                    for p in (a.active_periods or [])
                    if isinstance(p, dict)
                ],
            )
            for a in alerts
        ],
        count=len(alerts),
    )
