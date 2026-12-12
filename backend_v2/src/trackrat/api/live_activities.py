"""
Minimal Live Activities API endpoints.

Simple registration and unregistration for iOS Live Activity tokens.
"""

from datetime import date, datetime, timedelta
from typing import cast

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from structlog import get_logger

from trackrat.db.engine import get_db
from trackrat.models.database import (
    TRAIN_ID_MAX_LENGTH,
    LiveActivityToken,
    TrainJourney,
)
from trackrat.services.gtfs import GTFSService
from trackrat.utils.time import now_et
from trackrat.utils.train import journey_arrives_after, live_activity_journey_query

logger = get_logger(__name__)

# How long a registration receives pushes. Mirrored by
# LiveActivityService.maxTrackingWindow on iOS (issue #1979).
LIVE_ACTIVITY_TTL = timedelta(hours=6)

router = APIRouter(prefix="/api/v2/live-activities", tags=["live-activities"])


class RegisterRequest(BaseModel):
    """Request to register a Live Activity."""

    push_token: str
    activity_id: str
    train_number: str = Field(max_length=TRAIN_ID_MAX_LENGTH)
    origin_code: str
    destination_code: str
    # Disambiguates journeys when train_number collides across transit systems
    # (e.g. NJT and Amtrak both running 1989). Optional for back-compat with
    # older iOS clients that don't send it.
    data_source: str | None = None
    # The run being followed (the train's journey_date). Overnight runs are
    # dated by their own departure, so the train number alone can resolve to
    # this morning's completed run (issue #2046). Optional for older clients.
    journey_date: date | None = None


class RegisterResponse(BaseModel):
    """Response from registration."""

    status: str = "registered"
    expires_at: datetime


@router.post("/register", response_model=RegisterResponse)
async def register_live_activity(
    request: RegisterRequest, db: AsyncSession = Depends(get_db)
) -> RegisterResponse:
    """Register or update an iOS Live Activity for push notifications.

    If a token already exists, updates the associated train and stations.
    Registrations expire after LIVE_ACTIVITY_TTL; a trip arriving after that is
    refused with 422 (issue #1979). Cancelled and completed trips are accepted
    so the push job ends their activity with the reason. Without
    ``journey_date`` (older clients) the run is today's by ET clock, resolved
    by the push job's 2-day window.
    """
    expires_at = now_et() + LIVE_ACTIVITY_TTL

    # Ensure the push job has a train_journeys row to update. SCHEDULED trains
    # that exist only in GTFS static data (not yet discovered) have no row, so
    # the push job would log journey_not_found_for_live_activity every cycle and
    # never push — the on-device countdown goes static (issue #1298). Materialize
    # a SCHEDULED row from GTFS so updates flow until discovery upgrades it to
    # OBSERVED in place. Done before the arrival check below so GTFS-only trips
    # are judged too. Best-effort: never fail registration on error.
    try:
        materialized = await GTFSService().materialize_scheduled_journey(
            db,
            request.train_number,
            request.journey_date or now_et().date(),
            data_source=request.data_source,
        )
        if materialized is not None:
            await db.commit()
    except Exception as e:
        await db.rollback()
        logger.warning(
            "live_activity_journey_materialize_failed",
            train_number=request.train_number,
            data_source=request.data_source,
            error=str(e),
            error_type=type(e).__name__,
        )

    journey = await db.scalar(
        live_activity_journey_query(
            request.train_number, request.data_source, request.journey_date
        ).options(selectinload(TrainJourney.stops))
    )
    if journey is not None and journey_arrives_after(
        journey, request.destination_code, expires_at
    ):
        logger.info(
            "live_activity_registration_refused",
            train_number=request.train_number,
            destination=request.destination_code,
            data_source=request.data_source,
        )
        raise HTTPException(status_code=422, detail="arrives_after_expiry")

    # Check if token already exists
    existing = await db.execute(
        select(LiveActivityToken).where(
            LiveActivityToken.push_token == request.push_token
        )
    )
    token = existing.scalar_one_or_none()

    if token:
        # Update existing token
        token.train_number = request.train_number
        token.origin_code = request.origin_code
        token.destination_code = request.destination_code
        token.data_source = request.data_source
        token.journey_date = request.journey_date
        token.expires_at = expires_at
        token.is_active = True
    else:
        # Create new token
        token = LiveActivityToken(
            push_token=request.push_token,
            activity_id=request.activity_id,
            train_number=request.train_number,
            origin_code=request.origin_code,
            destination_code=request.destination_code,
            data_source=request.data_source,
            journey_date=request.journey_date,
            expires_at=expires_at,
            is_active=True,
        )
        db.add(token)

    await db.commit()

    logger.info(
        "live_activity_registered",
        train_number=request.train_number,
        origin=request.origin_code,
        destination=request.destination_code,
        data_source=request.data_source,
        journey_date=str(request.journey_date) if request.journey_date else None,
    )

    return RegisterResponse(expires_at=expires_at)


@router.delete("/{push_token}")
async def unregister_live_activity(
    push_token: str, db: AsyncSession = Depends(get_db)
) -> dict[str, str]:
    """Unregister a Live Activity by push token. Returns 404 if token not found."""
    result = cast(
        CursorResult[tuple[()]],
        await db.execute(
            delete(LiveActivityToken).where(LiveActivityToken.push_token == push_token)
        ),
    )
    await db.commit()

    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Token not found")

    logger.info("live_activity_unregistered", push_token=push_token)

    return {"status": "unregistered"}
