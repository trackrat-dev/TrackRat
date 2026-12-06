#!/usr/bin/env python3
"""Backtest HistoricalTrackPredictor over stored journey history (issue #2077).

Replays ``HistoricalTrackPredictor.predict_track`` against completed departures
that ended up with a known track. Each departure is predicted *as of*
``scheduled_departure - lead_minutes`` using only data that existed then:

- historical distributions come strictly from earlier dates before ``as_of``,
- occupied tracks include only other trains whose track was already posted by
  ``as_of`` and had not yet departed by ``as_of``,
- the target departure's own track never leaks into either query.

Run from ``backend_v2/`` using Poetry:
    poetry run python3 ../scripts/backtest-track-predictions.py \
        --station GCT --source MNR --start 2026-12-01 --end 2026-12-28
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import logging
import os
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import and_, not_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

# Add backend src to path so the trackrat package is importable.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend_v2", "src"))

from trackrat.config.station_configs import get_platform_for_track  # noqa: E402
from trackrat.models.database import JourneyStop, TrainJourney  # noqa: E402
from trackrat.services.historical_track_predictor import (  # noqa: E402
    HistoricalTrackPredictor,
)
from trackrat.services.track_occupancy import TrackOccupancyService  # noqa: E402
from trackrat.utils.time import normalize_to_et, now_et  # noqa: E402

LEVEL_ORDER: tuple[str, ...] = (
    "train_id",
    "time_line_code",
    "line_code",
    "service_provider",
    "static_fallback",
    "none",
)

CSV_FIELDS: tuple[str, ...] = (
    "journey_date",
    "train_id",
    "line_code",
    "scheduled_departure",
    "as_of",
    "track_assigned_at",
    "actual_track",
    "actual_platform",
    "predicted_track",
    "predicted_platform",
    "confidence",
    "prediction_level",
    "historical_records",
    "occupied_tracks_removed",
    "exact_hit",
    "platform_hit",
)


@dataclass(frozen=True)
class BacktestRow:
    """Single evaluated departure and its prediction outcome."""

    journey_date: date
    train_id: str
    line_code: str | None
    scheduled_departure: datetime
    as_of: datetime
    track_assigned_at: datetime | None
    actual_track: str
    actual_platform: str
    predicted_track: str | None
    predicted_platform: str | None
    confidence: float | None
    prediction_level: str
    historical_records: int
    occupied_tracks_removed: int
    exact_hit: bool
    platform_hit: bool


@dataclass(frozen=True)
class LevelStats:
    """Aggregated accuracy metrics for one prediction level."""

    level: str
    total: int
    platform_hits: int
    exact_hits: int

    @property
    def platform_accuracy(self) -> float:
        return (self.platform_hits / self.total) if self.total else 0.0

    @property
    def exact_accuracy(self) -> float:
        return (self.exact_hits / self.total) if self.total else 0.0


@dataclass(frozen=True)
class BacktestSummary:
    """Aggregate backtest result across a date range."""

    station_code: str
    data_source: str
    start_date: date
    end_date: date
    lead_minutes: int
    total: int
    predicted: int
    platform_hits: int
    exact_hits: int
    by_level: tuple[LevelStats, ...]

    @property
    def coverage(self) -> float:
        return (self.predicted / self.total) if self.total else 0.0

    @property
    def platform_accuracy(self) -> float:
        return (self.platform_hits / self.total) if self.total else 0.0

    @property
    def exact_accuracy(self) -> float:
        return (self.exact_hits / self.total) if self.total else 0.0


def score_prediction(
    station_code: str,
    actual_track: str,
    prediction: dict[str, Any] | None,
) -> dict[str, Any]:
    """Score a single predictor output against the actual assigned track.

    A missing prediction (``None``) counts as a miss on both exact track and
    platform and is recorded under ``prediction_level="none"``.
    """
    actual_platform = get_platform_for_track(station_code, actual_track)
    if prediction is None:
        return {
            "actual_platform": actual_platform,
            "predicted_track": None,
            "predicted_platform": None,
            "confidence": None,
            "prediction_level": "none",
            "historical_records": 0,
            "occupied_tracks_removed": 0,
            "exact_hit": False,
            "platform_hit": False,
        }

    features = prediction.get("features_used") or {}
    predicted_platform = prediction.get("primary_prediction")
    predicted_track = prediction.get("primary_track")
    if predicted_track is None:
        track_probs = prediction.get("track_probabilities") or {}
        if track_probs:
            predicted_track = max(track_probs.items(), key=lambda x: x[1])[0]

    confidence = prediction.get("confidence")
    return {
        "actual_platform": actual_platform,
        "predicted_track": predicted_track,
        "predicted_platform": predicted_platform,
        "confidence": float(confidence) if confidence is not None else None,
        "prediction_level": str(features.get("prediction_level", "unknown")),
        "historical_records": int(features.get("historical_records", 0)),
        "occupied_tracks_removed": int(features.get("occupied_tracks_removed", 0)),
        "exact_hit": predicted_track == actual_track,
        "platform_hit": predicted_platform == actual_platform,
    }


def summarize_rows(
    rows: list[BacktestRow],
    *,
    station_code: str,
    data_source: str,
    start_date: date,
    end_date: date,
    lead_minutes: int,
) -> BacktestSummary:
    """Aggregate per-departure rows into overall and per-level statistics."""
    by_level_counts: dict[str, list[int]] = {}
    predicted = 0
    platform_hits = 0
    exact_hits = 0

    for row in rows:
        if row.prediction_level != "none":
            predicted += 1
        if row.platform_hit:
            platform_hits += 1
        if row.exact_hit:
            exact_hits += 1

        bucket = by_level_counts.setdefault(row.prediction_level, [0, 0, 0])
        bucket[0] += 1
        if row.platform_hit:
            bucket[1] += 1
        if row.exact_hit:
            bucket[2] += 1

    order_index = {lvl: idx for idx, lvl in enumerate(LEVEL_ORDER)}
    ordered_levels = sorted(
        by_level_counts,
        key=lambda lvl: (order_index.get(lvl, len(LEVEL_ORDER)), lvl),
    )
    level_stats = tuple(
        LevelStats(
            level=lvl,
            total=by_level_counts[lvl][0],
            platform_hits=by_level_counts[lvl][1],
            exact_hits=by_level_counts[lvl][2],
        )
        for lvl in ordered_levels
    )

    return BacktestSummary(
        station_code=station_code,
        data_source=data_source,
        start_date=start_date,
        end_date=end_date,
        lead_minutes=lead_minutes,
        total=len(rows),
        predicted=predicted,
        platform_hits=platform_hits,
        exact_hits=exact_hits,
        by_level=level_stats,
    )


def format_summary(summary: BacktestSummary) -> str:
    """Format a human-readable summary line and per-level breakdown table."""
    header = (
        f"{summary.station_code} {summary.data_source} "
        f"{summary.start_date.isoformat()}..{summary.end_date.isoformat()}, "
        f"T-{summary.lead_minutes}"
    )
    if summary.total == 0:
        return f"{header}: no departures with known tracks (n=0)"

    inline_levels = ", ".join(
        f"{lvl.level} {lvl.platform_accuracy * 100:.1f}% (n={lvl.total})"
        for lvl in summary.by_level
    )
    lines = [
        f"{header}: "
        f"platform {summary.platform_accuracy * 100:.1f}% (n={summary.total}), "
        f"exact {summary.exact_accuracy * 100:.1f}%, "
        f"coverage {summary.coverage * 100:.1f}%, "
        f"by level: {inline_levels}",
        "",
        f"  {'level':<18} {'n':>6} {'share':>7} {'platform':>9} {'exact':>8}",
    ]
    for lvl in summary.by_level:
        share = (lvl.total / summary.total) * 100
        lines.append(
            f"  {lvl.level:<18} {lvl.total:>6} {share:>6.1f}% "
            f"{lvl.platform_accuracy * 100:>8.1f}% {lvl.exact_accuracy * 100:>7.1f}%"
        )
    return "\n".join(lines)


def write_csv(rows: list[BacktestRow], path: Path) -> None:
    """Write per-departure backtest rows to a CSV file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow(
                {
                    "journey_date": row.journey_date.isoformat(),
                    "train_id": row.train_id,
                    "line_code": row.line_code or "",
                    "scheduled_departure": row.scheduled_departure.isoformat(),
                    "as_of": row.as_of.isoformat(),
                    "track_assigned_at": (
                        row.track_assigned_at.isoformat()
                        if row.track_assigned_at is not None
                        else ""
                    ),
                    "actual_track": row.actual_track,
                    "actual_platform": row.actual_platform,
                    "predicted_track": row.predicted_track or "",
                    "predicted_platform": row.predicted_platform or "",
                    "confidence": (
                        f"{row.confidence:.4f}" if row.confidence is not None else ""
                    ),
                    "prediction_level": row.prediction_level,
                    "historical_records": row.historical_records,
                    "occupied_tracks_removed": row.occupied_tracks_removed,
                    "exact_hit": row.exact_hit,
                    "platform_hit": row.platform_hit,
                }
            )


async def fetch_target_departures(
    db: AsyncSession,
    *,
    station_code: str,
    data_source: str,
    start_date: date,
    end_date: date,
    limit: int | None = None,
) -> list[tuple[TrainJourney, JourneyStop]]:
    """Fetch non-cancelled departures in range that ended up with a known track."""
    is_terminal_arrival = and_(
        TrainJourney.terminal_station_code == station_code,
        TrainJourney.origin_station_code != TrainJourney.terminal_station_code,
    )
    stmt = (
        select(TrainJourney, JourneyStop)
        .join(
            TrainJourney,
            and_(
                JourneyStop.journey_id == TrainJourney.id,
                JourneyStop.journey_date == TrainJourney.journey_date,
            ),
        )
        .where(
            and_(
                JourneyStop.station_code == station_code,
                TrainJourney.data_source == data_source,
                TrainJourney.journey_date >= start_date,
                TrainJourney.journey_date <= end_date,
                JourneyStop.journey_date >= start_date,
                JourneyStop.journey_date <= end_date,
                JourneyStop.track.is_not(None),
                JourneyStop.track != "",
                JourneyStop.scheduled_departure.is_not(None),
                TrainJourney.is_cancelled.is_not(True),
                not_(is_terminal_arrival),
            )
        )
        .order_by(JourneyStop.scheduled_departure.asc(), TrainJourney.train_id.asc())
    )
    if limit is not None:
        stmt = stmt.limit(limit)

    result = await db.execute(stmt)
    return [(journey, stop) for journey, stop in result.all()]


async def run_backtest(
    db: AsyncSession,
    *,
    station_code: str,
    data_source: str,
    start_date: date,
    end_date: date,
    lead_minutes: int = 30,
    limit: int | None = None,
    predictor: HistoricalTrackPredictor | None = None,
) -> tuple[BacktestSummary, list[BacktestRow]]:
    """Replay HistoricalTrackPredictor over every eligible departure in range."""
    if predictor is None:
        predictor = HistoricalTrackPredictor()
        predictor._occupancy_service = TrackOccupancyService()

    departures = await fetch_target_departures(
        db,
        station_code=station_code,
        data_source=data_source,
        start_date=start_date,
        end_date=end_date,
        limit=limit,
    )

    rows: list[BacktestRow] = []
    for journey, stop in departures:
        assert stop.scheduled_departure is not None
        assert stop.track is not None

        scheduled_dep = normalize_to_et(stop.scheduled_departure)
        as_of = scheduled_dep - timedelta(minutes=lead_minutes)
        actual_track = str(stop.track).strip()

        prediction = await predictor.predict_track(
            station_code=station_code,
            train_id=str(journey.train_id),
            line_code=str(journey.line_code) if journey.line_code is not None else None,
            data_source=data_source,
            scheduled_departure=scheduled_dep,
            db=db,
            as_of=as_of,
            exclude_journey_id=int(journey.id),
        )
        scored = score_prediction(station_code, actual_track, prediction)
        rows.append(
            BacktestRow(
                journey_date=journey.journey_date,
                train_id=str(journey.train_id),
                line_code=(
                    str(journey.line_code) if journey.line_code is not None else None
                ),
                scheduled_departure=scheduled_dep,
                as_of=as_of,
                track_assigned_at=(
                    normalize_to_et(stop.track_assigned_at)
                    if stop.track_assigned_at is not None
                    else None
                ),
                actual_track=actual_track,
                actual_platform=scored["actual_platform"],
                predicted_track=scored["predicted_track"],
                predicted_platform=scored["predicted_platform"],
                confidence=scored["confidence"],
                prediction_level=scored["prediction_level"],
                historical_records=scored["historical_records"],
                occupied_tracks_removed=scored["occupied_tracks_removed"],
                exact_hit=scored["exact_hit"],
                platform_hit=scored["platform_hit"],
            )
        )

    summary = summarize_rows(
        rows,
        station_code=station_code,
        data_source=data_source,
        start_date=start_date,
        end_date=end_date,
        lead_minutes=lead_minutes,
    )
    return summary, rows


def _parse_iso_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Invalid date {value!r}; expected YYYY-MM-DD"
        ) from exc


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    yesterday = now_et().date() - timedelta(days=1)
    parser = argparse.ArgumentParser(
        description="Replay HistoricalTrackPredictor over stored history."
    )
    parser.add_argument(
        "--station",
        default="GCT",
        help="Station code to evaluate (default: GCT)",
    )
    parser.add_argument(
        "--source",
        default="MNR",
        help="Transit data source (default: MNR)",
    )
    parser.add_argument(
        "--start",
        type=_parse_iso_date,
        default=None,
        help="Start journey date inclusive, YYYY-MM-DD (default: 27 days before --end)",
    )
    parser.add_argument(
        "--end",
        type=_parse_iso_date,
        default=yesterday,
        help=f"End journey date inclusive, YYYY-MM-DD (default: {yesterday.isoformat()})",
    )
    parser.add_argument(
        "--lead-minutes",
        type=int,
        default=30,
        help="Minutes before scheduled departure to evaluate at (default: 30)",
    )
    parser.add_argument(
        "--csv",
        type=Path,
        default=None,
        help="Optional path to write per-departure results as CSV",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="Async Postgres URL (default: TRACKRAT_DATABASE_URL from settings)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional cap on number of departures evaluated",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Show per-prediction INFO logs",
    )

    args = parser.parse_args(argv)
    if args.start is None:
        args.start = args.end - timedelta(days=27)
    if args.start > args.end:
        parser.error(
            f"--start ({args.start.isoformat()}) must be on or before "
            f"--end ({args.end.isoformat()})"
        )
    if args.lead_minutes < 0:
        parser.error("--lead-minutes must be >= 0")
    if args.limit is not None and args.limit <= 0:
        parser.error("--limit must be > 0")
    return args


def _configure_logging(verbose: bool) -> None:
    """Silence per-call predictor INFO logs unless --verbose is requested."""
    import structlog

    level = logging.INFO if verbose else logging.WARNING
    logging.basicConfig(level=level)
    structlog.configure(
        wrapper_class=structlog.make_filtering_bound_logger(level),
    )


async def _run_cli(args: argparse.Namespace) -> int:
    db_url = args.database_url
    if not db_url:
        from trackrat.settings import get_settings

        db_url = str(get_settings().database_url)
    elif db_url.startswith("postgresql://"):
        db_url = db_url.replace("postgresql://", "postgresql+asyncpg://", 1)

    engine = create_async_engine(
        db_url,
        connect_args={
            "command_timeout": 60,
            "server_settings": {"timezone": "America/New_York"},
        },
    )
    session_factory = async_sessionmaker(
        engine, expire_on_commit=False, class_=AsyncSession
    )
    try:
        async with session_factory() as session:
            summary, rows = await run_backtest(
                session,
                station_code=args.station,
                data_source=args.source,
                start_date=args.start,
                end_date=args.end,
                lead_minutes=args.lead_minutes,
                limit=args.limit,
            )
    finally:
        await engine.dispose()

    print(format_summary(summary))
    if args.csv is not None:
        write_csv(rows, args.csv)
        print(f"Wrote {len(rows)} rows to {args.csv}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    _configure_logging(args.verbose)
    return asyncio.run(_run_cli(args))


if __name__ == "__main__":
    raise SystemExit(main())
