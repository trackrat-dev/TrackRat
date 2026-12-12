"""Crowding from the CAPACITY block NJ Transit sends with trains.

For trains with passenger counters, NJT's station boards (getTrainSchedule)
and stop lists (getTrainStopList) carry a CAPACITY entry: the train's load as
a colour, when it was counted, and counts per car. Only the train-level colour
is used. The per-car list is not reliable enough to show: in the boards
captured while building this, six of seven trains listed a car twice or
skipped positions, so it gives neither a car count nor a quieter section.
"""

from collections.abc import Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.services.crowding import (
    is_newer_reading,
    live_reading,
    record_departure_crowding,
)
from trackrat.utils.time import parse_njt_time

logger = get_logger(__name__)

# NJT's load colours on the shared crowding scale. Red, NJT's fullest tier, is
# read as standing room rather than packed. Any other colour is logged so it
# can be added.
CAPACITY_COLORS = {
    "#0B6623": "MANY_SEATS",
    "#FFD300": "FEW_SEATS",
    "#FF0000": "STANDING",
}


async def apply_njt_capacity(
    session: AsyncSession,
    journey: TrainJourney,
    capacity: list[dict[str, Any]] | None,
    stops: Sequence[JourneyStop] | None = None,
) -> None:
    """Store the train's load from a CAPACITY block as its live reading, and
    on the stop the train had just left. Call it after updating the stops."""
    if not capacity or not isinstance(capacity, list):
        return
    entry = capacity[0]  # one entry per train
    if not isinstance(entry, dict):
        logger.warning(
            "njt_capacity_unreadable",
            train_id=journey.train_id,
            entry_type=type(entry).__name__,
        )
        return
    raw_color = entry.get("CUR_CAPACITY_COLOR")
    color = raw_color.strip().upper() if isinstance(raw_color, str) else ""
    counted_at = entry.get("CREATED_TIME")
    level = CAPACITY_COLORS.get(color)
    try:
        # Crowding is optional: a bad count must not fail the train's update.
        observed_at = (
            parse_njt_time(counted_at)
            if level and isinstance(counted_at, str) and counted_at
            else None
        )
    except (ValueError, TypeError, OverflowError):
        observed_at = None
    if level is None or observed_at is None:
        logger.warning(
            "njt_capacity_unreadable",
            train_id=journey.train_id,
            color=color,
            created_time=counted_at,
        )
        return
    if not is_newer_reading(journey.crowding, observed_at):
        return
    journey.crowding = live_reading(level, observed_at, None)
    if stops is not None:
        journey_stops = list(stops)
    else:
        journey_stops = list(
            await session.scalars(
                select(JourneyStop).where(
                    JourneyStop.journey_id == journey.id,
                    JourneyStop.journey_date == journey.journey_date,
                )
            )
        )
    record_departure_crowding(journey_stops, level, observed_at)
