"""Crowding and car counts for Metro-North and LIRR, from TrainTime.

TrainTime is the MTA's rider app. Its backend serves each station's board with
what the MTA's official GTFS-RT feeds lack: each train's planned and actual
length, a live load rating per car, and a crowding forecast per stop. The
backend is undocumented, so a failure only leaves the crowding fields as they
were (services/crowding.py stops showing a stale live reading by itself).

Runs are matched to journeys by train number (``TRAIN_ID_PREFIXES`` +
``train_num``) and verified against scheduled origin and terminal times
(±60s), so a run whose own journey is completed cannot claim a different train
at the same minute. Stops are matched by scheduled time, which needs no
station-code map.
"""

from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from functools import partial
from typing import Any, cast

import httpx
from sqlalchemy import Row, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from trackrat.db.engine import get_session, retry_on_deadlock
from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.services.crowding import (
    is_newer_reading,
    live_reading,
    record_departure_crowding,
)
from trackrat.settings import get_settings
from trackrat.utils.metrics import track_api_call

logger = get_logger(__name__)

BOARD_URL = "https://backend-unified.mylirr.org/countdown/{board}"
# Grand Central covers Metro-North's main lines; Penn Station and Jamaica the LIRR.
BOARDS = ("0NY", "NYK", "JAM")
# Running trains plus those leaving within two hours, when lengths are planned.
BOARD_HOURS = 2
DATA_SOURCES = ("MNR", "LIRR")  # TrainTime's railroad names match TrackRat's
# TrackRat train ids are the train number behind these: MNR 8819 is "M8819".
TRAIN_ID_PREFIXES = {"MNR": "M", "LIRR": "L"}

# TrainTime load ratings on the shared crowding scale; NO_DATA maps to None.
LEVELS = {
    "EMPTY": "EMPTY",
    "MANY_SEATS": "MANY_SEATS",
    "FEW_SEATS": "FEW_SEATS",
    "SRO": "STANDING",
    "FULL": "FULL",
}

JOURNEY_TIME_TOLERANCE = timedelta(seconds=60)
# 60s absorbs LIRR's 1-minute doors-close offset at Penn Station (details.stops[0]
# vs GTFS scheduled_departure); uniqueness (len(candidates) == 1) still guards ties.
STOP_TIME_TOLERANCE = timedelta(seconds=60)
_TIMEOUT = httpx.Timeout(connect=5.0, read=20.0, write=5.0, pool=5.0)


@track_api_call(
    api_name="traintime",
    endpoint="countdown",
    quiet_exceptions=(httpx.HTTPError, ValueError),
)
async def _fetch_board(client: httpx.AsyncClient, board: str) -> tuple[Any, int]:
    """Fetch a single TrainTime station board and return its JSON payload + size."""
    response = await client.get(
        BOARD_URL.format(board=board),
        params={"hours": BOARD_HOURS, "include_passed": "true"},
        headers={"Accept-Version": "3.0", "Accept": "application/json"},
    )
    response.raise_for_status()
    return response.json(), len(response.content)


async def fetch_runs(client: httpx.AsyncClient) -> tuple[list[dict[str, Any]], int]:
    """Fetch every board, returning its runs (deduplicated) and bytes read.

    A board that fails or returns an unexpected shape is logged and skipped so
    the others still count.
    """
    runs: dict[str, dict[str, Any]] = {}
    bytes_read = 0
    for board in BOARDS:
        try:
            board_runs, content_len = await _fetch_board(client, board)
        except (httpx.HTTPError, ValueError) as e:
            logger.warning("traintime_board_failed", board=board, error=str(e))
            continue
        bytes_read += content_len
        if not isinstance(board_runs, list):
            logger.warning(
                "traintime_board_unexpected_payload",
                board=board,
                payload_type=type(board_runs).__name__,
            )
            continue
        for run in board_runs:
            if not isinstance(run, dict):
                logger.warning(
                    "traintime_run_malformed", board=board, reason="not_dict"
                )
                continue
            train_id = run.get("train_id")
            if not isinstance(train_id, str) or not train_id:
                logger.warning(
                    "traintime_run_malformed", board=board, reason="missing_train_id"
                )
                continue
            runs[train_id] = run
    return list(runs.values()), bytes_read


def _run_consist(run: dict[str, Any]) -> dict[str, Any]:
    consist = run.get("consist")
    return consist if isinstance(consist, dict) else {}


def _run_stops(run: dict[str, Any]) -> list[dict[str, Any]]:
    details = run.get("details")
    if not isinstance(details, dict):
        return []
    stops = details.get("stops")
    if not isinstance(stops, list):
        return []
    return [stop for stop in stops if isinstance(stop, dict)]


def _run_train_id(source: str, run: dict[str, Any]) -> str | None:
    prefix = TRAIN_ID_PREFIXES.get(source)
    train_num = run.get("train_num")
    if prefix is None or not isinstance(train_num, str) or not train_num.strip():
        return None
    return f"{prefix}{train_num.strip()}"


def _parse_epoch(value: Any) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        return datetime.fromtimestamp(value, tz=UTC)
    except (ValueError, OverflowError, OSError):
        return None


def unknown_ratings(runs: list[dict[str, Any]]) -> list[str]:
    """Load ratings TrainTime sent that LEVELS doesn't know, for the run log.

    They are treated as no data, so a new name for a crowded level would
    silently hide crowding; logging them makes the gap visible.
    """
    seen: set[str] = set()
    for run in runs:
        if not isinstance(run, dict):
            continue
        consist = _run_consist(run)
        occupancy = consist.get("occupancy")
        if isinstance(occupancy, str) and occupancy:
            seen.add(occupancy)
        cars = consist.get("cars")
        if isinstance(cars, list):
            for car in cars:
                if not isinstance(car, dict):
                    continue
                loading = car.get("loading")
                if isinstance(loading, str) and loading:
                    seen.add(loading)
        for stop in _run_stops(run):
            stop_occ = stop.get("occupancy")
            if isinstance(stop_occ, str) and stop_occ:
                seen.add(stop_occ)
    return sorted(seen - set(LEVELS) - {"NO_DATA"})


def match_journeys(
    runs: list[dict[str, Any]], journeys: Sequence[Row[Any]]
) -> tuple[dict[int, dict[str, Any]], Counter[str]]:
    """Pair runs with journeys by train number and scheduled origin/terminal times.

    A run carrying a train number only matches a journey with that ``train_id``
    (or no ``train_id``), and origin and terminal times must still fall within
    ``JOURNEY_TIME_TOLERANCE`` so runs from another day cannot match. When the
    train number is absent, scheduled times and a known terminal arrival break
    ties. ``journeys`` rows carry id, train_id, data_source,
    scheduled_departure and scheduled_arrival. Returns runs keyed by journey
    id, and counts of matched, unmatched and ambiguous runs per data source.
    """
    claims: dict[int, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
    outcomes: Counter[str] = Counter()
    for run in runs:
        if not isinstance(run, dict):
            logger.warning("traintime_run_malformed", reason="not_dict")
            continue
        source = run.get("railroad")
        if not isinstance(source, str) or not source:
            logger.warning(
                "traintime_run_malformed",
                train_id=run.get("train_id"),
                reason="missing_railroad",
            )
            continue
        stops = _run_stops(run)
        if len(stops) < 2:
            continue
        origin = _parse_epoch(stops[0].get("sched_time"))
        terminal = _parse_epoch(stops[-1].get("sched_time"))
        if origin is None or terminal is None:
            logger.warning(
                "traintime_run_malformed",
                train_id=run.get("train_id"),
                railroad=source,
                reason="missing_sched_time",
            )
            continue
        train_id = _run_train_id(source, run)
        candidates = [
            journey
            for journey in journeys
            if journey.data_source == source
            and (
                train_id is None
                or journey.train_id is None
                or journey.train_id == train_id
            )
            and journey.scheduled_departure is not None
            and abs(journey.scheduled_departure - origin) <= JOURNEY_TIME_TOLERANCE
            and (
                journey.scheduled_arrival is None
                or abs(journey.scheduled_arrival - terminal) <= JOURNEY_TIME_TOLERANCE
            )
        ]
        if len(candidates) > 1 and train_id is not None:
            candidates = [j for j in candidates if j.train_id == train_id] or candidates
        if len(candidates) > 1:
            candidates = [
                j for j in candidates if j.scheduled_arrival is not None
            ] or candidates
        if len(candidates) == 1:
            claims[candidates[0].id].append((source, run))
        else:
            outcomes[f"{source}_{'ambiguous' if candidates else 'unmatched'}"] += 1

    matched: dict[int, dict[str, Any]] = {}
    for journey_id, claimed_runs in claims.items():
        if len(claimed_runs) == 1:
            source, run = claimed_runs[0]
            matched[journey_id] = run
            outcomes[f"{source}_matched"] += 1
        else:
            for source, _ in claimed_runs:
                outcomes[f"{source}_ambiguous"] += 1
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
    if not isinstance(cars, list):
        return None, car_order or []
    passenger_cars = [
        car
        for car in cars
        if isinstance(car, dict) and car.get("revenue") and not car.get("locomotive")
    ]
    if not passenger_cars:
        return None, car_order or []
    numbers: list[int] = []
    for car in passenger_cars:
        number = car.get("number")
        if isinstance(number, bool) or not isinstance(number, int):
            return None, car_order or []
        numbers.append(number)
    levels: list[str] = []
    for car in passenger_cars:
        loading = car.get("loading")
        level = LEVELS.get(loading) if isinstance(loading, str) else None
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
    consist = _run_consist(run)
    values: dict[str, Any] = {}
    car_count = consist.get("actual_len") or consist.get("sched_len")
    if (
        isinstance(car_count, int)
        and not isinstance(car_count, bool)
        and car_count > 0
        and car_count != journey.car_count
    ):
        values["car_count"] = car_count

    occupancy = consist.get("occupancy")
    level = LEVELS.get(occupancy) if isinstance(occupancy, str) else None
    observed_at = _parse_epoch(consist.get("occupancy_timestamp"))
    if not level or observed_at is None:
        return values
    if not is_newer_reading(journey.crowding, observed_at):
        return values
    previous_order = (journey.crowding or {}).get("car_order")
    raw_cars = consist.get("cars")
    levels, order = car_levels(
        raw_cars if isinstance(raw_cars, list) else [], previous_order
    )
    values["crowding"] = {
        **live_reading(level, observed_at, levels),
        "car_order": order,
    }
    return values


def apply_stop_forecasts(stops: list[JourneyStop], run: dict[str, Any]) -> int:
    """Copy TrainTime's per-stop forecast onto the stops with the same
    scheduled time. Returns how many stops carry a forecast."""
    forecasts = 0
    for run_stop in _run_stops(run):
        occupancy = run_stop.get("occupancy")
        level = LEVELS.get(occupancy) if isinstance(occupancy, str) else None
        if not level:
            continue
        scheduled = _parse_epoch(run_stop.get("sched_time"))
        if scheduled is None:
            continue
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

    async def _collect_source(
        self, session: AsyncSession, source: str, runs: list[dict[str, Any]]
    ) -> dict[str, Any]:
        origins = [
            origin
            for run in runs
            if (stops := _run_stops(run))
            and (origin := _parse_epoch(stops[0].get("sched_time"))) is not None
        ]
        run_dates = [date.fromisoformat(run["run_date"]) for run in runs]
        journeys = (
            await session.execute(
                select(
                    TrainJourney.id,
                    TrainJourney.train_id,
                    TrainJourney.data_source,
                    TrainJourney.journey_date,
                    TrainJourney.scheduled_departure,
                    TrainJourney.scheduled_arrival,
                    TrainJourney.car_count,
                    TrainJourney.crowding,
                ).where(
                    TrainJourney.data_source == source,
                    TrainJourney.is_expired.is_not(True),
                    TrainJourney.is_cancelled.is_not(True),
                    TrainJourney.is_completed.is_not(True),
                    TrainJourney.journey_date.between(
                        min(run_dates) - timedelta(days=1),
                        max(run_dates) + timedelta(days=1),
                    ),
                    TrainJourney.scheduled_departure.between(
                        min(origins) - JOURNEY_TIME_TOLERANCE,
                        max(origins) + JOURNEY_TIME_TOLERANCE,
                    ),
                )
            )
        ).all()
        matched, outcomes = match_journeys(runs, journeys)

        journeys_by_id = {journey.id: journey for journey in journeys}
        changes = [
            {"id": journey_id, **values}
            for journey_id, run in sorted(matched.items())
            if (values := apply_run(journeys_by_id[journey_id], run))
        ]
        if changes:
            await session.execute(update(TrainJourney), changes)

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
        stop_forecasts = sum(
            apply_stop_forecasts(stops_by_journey[journey_id], run)
            for journey_id, run in matched.items()
        )
        await session.commit()
        return {
            "outcomes": outcomes,
            "changed_journeys": len(changes),
            "new_live_readings": sum(1 for c in changes if "crowding" in c),
            "stop_forecasts": stop_forecasts,
        }

    async def collect(
        self, session: AsyncSession, runs: list[dict[str, Any]]
    ) -> dict[str, Any]:
        settings = get_settings()
        if settings.is_data_source_disabled("TRAINTIME"):
            return {"runs": 0, "unknown_ratings": []}
        sources = [s for s in DATA_SOURCES if not settings.is_data_source_disabled(s)]
        runs = [
            run
            for run in runs
            if isinstance(run, dict) and run.get("railroad") in sources
        ]
        stats: dict[str, Any] = {
            "runs": len(runs),
            "unknown_ratings": unknown_ratings(runs),
        }
        runs_by_source: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for run in runs:
            stops = _run_stops(run)
            raw_date = run.get("run_date")
            try:
                run_date = (
                    date.fromisoformat(raw_date) if isinstance(raw_date, str) else None
                )
            except ValueError:
                run_date = None
            origin = _parse_epoch(stops[0].get("sched_time")) if stops else None
            if run_date is None or origin is None:
                logger.warning(
                    "traintime_run_malformed",
                    train_id=run.get("train_id"),
                    railroad=run.get("railroad"),
                )
                continue
            runs_by_source[run["railroad"]].append(run)
        if not runs_by_source:
            return stats

        outcomes: Counter[str] = Counter()
        changed_journeys = 0
        new_live_readings = 0
        stop_forecasts = 0
        for source in sources:
            source_runs = runs_by_source.get(source)
            if not source_runs:
                continue
            source_stats = await retry_on_deadlock(
                session, partial(self._collect_source, session, source, source_runs)
            )
            outcomes.update(source_stats["outcomes"])
            changed_journeys += source_stats["changed_journeys"]
            new_live_readings += source_stats["new_live_readings"]
            stop_forecasts += source_stats["stop_forecasts"]

        stats.update(outcomes)
        stats["changed_journeys"] = changed_journeys
        stats["new_live_readings"] = new_live_readings
        stats["stop_forecasts"] = stop_forecasts
        return stats
