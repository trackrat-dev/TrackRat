"""Crowding and car counts for Metro-North and LIRR, from TrainTime.

TrainTime is the MTA's rider app. Its backend serves each station's board with
what the MTA's official GTFS-RT feeds lack: each train's planned and actual
length, a live load rating per car, and a crowding forecast per stop. The
backend is undocumented, so a failure only leaves the crowding fields as they
were (services/crowding.py stops showing a stale live reading by itself).

TrainTime identifies trains by train number, while TrackRat's Metro-North ids
come from GTFS trip ids, so runs are matched to journeys by scheduled times:
the origin departure, then the terminal arrival to break ties. Stops are
matched the same way, which needs no station-code map.
"""

from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

import httpx
from sqlalchemy import Row, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from trackrat.db.engine import get_session
from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.services.crowding import (
    is_newer_reading,
    live_reading,
    record_departure_crowding,
)
from trackrat.settings import get_settings

logger = get_logger(__name__)

BOARD_URL = "https://backend-unified.mylirr.org/countdown/{board}"
# Grand Central covers Metro-North's main lines; Penn Station and Jamaica the LIRR.
BOARDS = ("0NY", "NYK", "JAM")
# Running trains plus those leaving within two hours, when lengths are planned.
BOARD_HOURS = 2
DATA_SOURCES = ("MNR", "LIRR")  # TrainTime's railroad names match TrackRat's

# TrainTime load ratings on the shared crowding scale; NO_DATA maps to None.
LEVELS = {
    "EMPTY": "EMPTY",
    "MANY_SEATS": "MANY_SEATS",
    "FEW_SEATS": "FEW_SEATS",
    "SRO": "STANDING",
    "FULL": "FULL",
}

JOURNEY_TIME_TOLERANCE = timedelta(seconds=60)
STOP_TIME_TOLERANCE = timedelta(seconds=30)
_TIMEOUT = httpx.Timeout(connect=5.0, read=20.0, write=5.0, pool=5.0)


async def fetch_runs(client: httpx.AsyncClient) -> tuple[list[dict[str, Any]], int]:
    """Fetch every board, returning its runs (deduplicated) and bytes read.

    A board that fails is logged and skipped so the others still count.
    """
    runs: dict[str, dict[str, Any]] = {}
    bytes_read = 0
    for board in BOARDS:
        try:
            response = await client.get(
                BOARD_URL.format(board=board),
                params={"hours": BOARD_HOURS, "include_passed": "true"},
                headers={"Accept-Version": "3.0", "Accept": "application/json"},
            )
            response.raise_for_status()
            board_runs = response.json()
        except (httpx.HTTPError, ValueError) as e:
            logger.warning("traintime_board_failed", board=board, error=str(e))
            continue
        bytes_read += len(response.content)
        for run in board_runs:
            runs[run["train_id"]] = run
    return list(runs.values()), bytes_read


def unknown_ratings(runs: list[dict[str, Any]]) -> list[str]:
    """Load ratings TrainTime sent that LEVELS doesn't know, for the run log.

    They are treated as no data, so a new name for a crowded level would
    silently hide crowding; logging them makes the gap visible.
    """
    seen: set[str] = set()
    for run in runs:
        consist = run.get("consist") or {}
        seen.add(consist.get("occupancy") or "NO_DATA")
        seen.update(
            car.get("loading") or "NO_DATA" for car in consist.get("cars") or []
        )
        seen.update(
            stop.get("occupancy") or "NO_DATA" for stop in run["details"]["stops"]
        )
    return sorted(seen - set(LEVELS) - {"NO_DATA"})


def _time(epoch: int) -> datetime:
    return datetime.fromtimestamp(epoch, tz=UTC)


def match_journeys(
    runs: list[dict[str, Any]], journeys: Sequence[Row[Any]]
) -> tuple[dict[int, dict[str, Any]], Counter[str]]:
    """Pair runs with journeys by their scheduled origin and terminal times.

    ``journeys`` rows carry id, data_source, scheduled_departure and
    scheduled_arrival. Returns runs keyed by journey id, and counts of
    matched, unmatched and ambiguous runs per data source.
    """
    matched: dict[int, dict[str, Any]] = {}
    outcomes: Counter[str] = Counter()
    for run in runs:
        source, stops = run["railroad"], run["details"]["stops"]
        if len(stops) < 2:
            continue
        origin = _time(stops[0]["sched_time"])
        terminal = _time(stops[-1]["sched_time"])
        candidates = [
            journey
            for journey in journeys
            if journey.data_source == source
            and abs(journey.scheduled_departure - origin) <= JOURNEY_TIME_TOLERANCE
        ]
        if len(candidates) > 1:
            candidates = [
                journey
                for journey in candidates
                if journey.scheduled_arrival is not None
                and abs(journey.scheduled_arrival - terminal) <= JOURNEY_TIME_TOLERANCE
            ]
        if len(candidates) == 1:
            matched[candidates[0].id] = run
            outcomes[f"{source}_matched"] += 1
        else:
            outcomes[f"{source}_{'ambiguous' if candidates else 'unmatched'}"] += 1
    return matched, outcomes


def car_levels(
    cars: list[dict[str, Any]], car_order: list[int] | None
) -> tuple[list[str] | None, list[int]]:
    """Return the passenger cars' levels front car first, and the car order
    to remember for this train.

    TrainTime sometimes reverses a running train's car list, or swaps whole
    pairs of cars, for a few minutes. Car numbers don't change during a run,
    so a reading is reoriented against the order first seen; one that is
    neither that order nor its reverse gives no levels. A different set of
    cars is a new consist and starts a new order.
    """
    passenger_cars = [
        car for car in cars if car.get("revenue") and not car.get("locomotive")
    ]
    numbers = [car["number"] for car in passenger_cars]
    levels: list[str] = []
    for car in passenger_cars:
        level = LEVELS.get(car.get("loading", ""))
        if level is None:
            return None, car_order or numbers
        levels.append(level)
    if car_order is None or set(numbers) != set(car_order) or numbers == car_order:
        return levels or None, numbers
    if numbers == car_order[::-1]:
        return levels[::-1], car_order
    return None, car_order


def apply_run(journey: Row[Any], run: dict[str, Any]) -> dict[str, Any]:
    """Return the journey's car count and live reading from a run, keeping
    only values that differ from what the journey row already holds."""
    consist = run.get("consist") or {}
    values: dict[str, Any] = {}
    car_count = consist.get("actual_len") or consist.get("sched_len")
    if car_count and car_count != journey.car_count:
        values["car_count"] = car_count

    level = LEVELS.get(consist.get("occupancy", ""))
    sensed_at = consist.get("occupancy_timestamp")
    if not level or not sensed_at:
        return values
    observed_at = _time(sensed_at)
    if not is_newer_reading(journey.crowding, observed_at):
        return values
    previous_order = (journey.crowding or {}).get("car_order")
    levels, order = car_levels(consist.get("cars") or [], previous_order)
    values["crowding"] = {
        **live_reading(level, observed_at, levels),
        "car_order": order,
    }
    return values


def apply_stop_forecasts(stops: list[JourneyStop], run: dict[str, Any]) -> int:
    """Copy TrainTime's per-stop forecast onto the stops with the same
    scheduled time. Returns how many stops carry a forecast."""
    forecasts = 0
    for run_stop in run["details"]["stops"]:
        level = LEVELS.get(run_stop.get("occupancy", ""))
        if not level:
            continue
        scheduled = _time(run_stop["sched_time"])
        candidates = [
            stop
            for stop in stops
            if any(
                time is not None and abs(time - scheduled) <= STOP_TIME_TOLERANCE
                for time in (stop.scheduled_departure, stop.scheduled_arrival)
            )
        ]
        if len(candidates) == 1:
            forecasts += 1
            if candidates[0].crowding_forecast != level:
                candidates[0].crowding_forecast = level
    return forecasts


class TrainTimeCollector:
    """Polls TrainTime boards and stores crowding on matching journeys."""

    async def run(self) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            runs, bytes_read = await fetch_runs(client)
        async with get_session() as session:
            stats = await self.collect(session, runs)
        stats["bytes_read"] = bytes_read
        logger.info("traintime_collection_complete", **stats)
        return stats

    async def collect(
        self, session: AsyncSession, runs: list[dict[str, Any]]
    ) -> dict[str, Any]:
        settings = get_settings()
        sources = [s for s in DATA_SOURCES if not settings.is_data_source_disabled(s)]
        runs = [run for run in runs if run.get("railroad") in sources]
        stats: dict[str, Any] = {
            "runs": len(runs),
            "unknown_ratings": unknown_ratings(runs),
        }
        origins = [
            stops[0]["sched_time"] for run in runs if (stops := run["details"]["stops"])
        ]
        if not origins:
            return stats

        run_dates = [date.fromisoformat(run["run_date"]) for run in runs]
        journeys = (
            await session.execute(
                select(
                    TrainJourney.id,
                    TrainJourney.data_source,
                    TrainJourney.journey_date,
                    TrainJourney.scheduled_departure,
                    TrainJourney.scheduled_arrival,
                    TrainJourney.car_count,
                    TrainJourney.crowding,
                ).where(
                    TrainJourney.data_source.in_(sources),
                    TrainJourney.journey_date.between(
                        min(run_dates) - timedelta(days=1),
                        max(run_dates) + timedelta(days=1),
                    ),
                    TrainJourney.scheduled_departure.between(
                        _time(min(origins)) - JOURNEY_TIME_TOLERANCE,
                        _time(max(origins)) + JOURNEY_TIME_TOLERANCE,
                    ),
                )
            )
        ).all()
        matched, outcomes = match_journeys(runs, journeys)
        stats.update(outcomes)

        journeys_by_id = {journey.id: journey for journey in journeys}
        changes = [
            {"id": journey_id, **values}
            for journey_id, run in sorted(matched.items())
            if (values := apply_run(journeys_by_id[journey_id], run))
        ]
        if changes:
            await session.execute(update(TrainJourney), changes)
        stats["changed_journeys"] = len(changes)
        stats["new_live_readings"] = sum(1 for c in changes if "crowding" in c)

        stops_by_journey: dict[int, list[JourneyStop]] = defaultdict(list)
        if matched:
            dates = {journeys_by_id[journey_id].journey_date for journey_id in matched}
            for stop in await session.scalars(
                select(JourneyStop).where(
                    JourneyStop.journey_id.in_(list(matched)),
                    JourneyStop.journey_date.in_(dates),
                )
            ):
                stops_by_journey[cast(int, stop.journey_id)].append(stop)
        for change in changes:
            if reading := change.get("crowding"):
                record_departure_crowding(
                    stops_by_journey[change["id"]],
                    reading["level"],
                    datetime.fromisoformat(reading["observed_at"]),
                )
        stats["stop_forecasts"] = sum(
            apply_stop_forecasts(stops_by_journey[journey_id], run)
            for journey_id, run in matched.items()
        )
        await session.commit()
        return stats
