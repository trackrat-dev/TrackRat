"""Tests for point-in-time as_of isolation and scripts/backtest-track-predictions.py (issue #2077).

Verifies the core replay invariants against real PostgreSQL with the real
HistoricalTrackPredictor and TrackOccupancyService:
- a departure's own track never leaks into historical distributions or occupancy,
- tracks posted after the lead time (as_of) never affect occupancy or history,
- tracks already posted for *other* trains by as_of DO count as occupied even
  after those historical runs are marked departed in the database,
- trains that already departed before as_of do not occupy tracks,
- same-day departures and runs outside the as_of-anchored lookback stay out,
- a UTC-aware scheduled departure matches time-of-day history in Eastern time,
- exact-track vs platform scoring, missing-prediction misses, per-level summary,
  CSV export, and end-to-end replay filtering (cancels, terminal arrivals,
  missing tracks).
"""

import csv
import importlib.util
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from trackrat.db.partitioning import ensure_future_partitions
from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.services.historical_track_predictor import (
    HISTORICAL_LOOKBACK_DAYS,
    MIN_TIME_LINE_RECORDS,
    MIN_TRAIN_ID_RECORDS,
    HistoricalTrackPredictor,
)
from trackrat.services.track_occupancy import TrackOccupancyService
from trackrat.utils.time import ET, now_et

_SCRIPT_PATH = (
    Path(__file__).resolve().parents[3] / "scripts" / "backtest-track-predictions.py"
)


@pytest.fixture(scope="module")
def backtest():
    """Load scripts/backtest-track-predictions.py as an importable module."""
    assert _SCRIPT_PATH.exists(), f"missing script: {_SCRIPT_PATH}"
    spec = importlib.util.spec_from_file_location(
        "backtest_track_predictions", _SCRIPT_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Register in sys.modules before exec so @dataclass(frozen=True) works with
    # `from __future__ import annotations`.
    import sys

    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _et(day: date, hour: int, minute: int) -> datetime:
    return ET.localize(datetime.combine(day, time(hour, minute)))


async def _seed_gct_stop(
    db: AsyncSession,
    *,
    train_id: str,
    journey_date: date,
    scheduled_departure: datetime | None,
    track: str | None,
    track_assigned_at: datetime | None = None,
    actual_departure: datetime | None = None,
    has_departed_station: bool = False,
    line_code: str = "NH",
    data_source: str = "MNR",
    origin_station_code: str = "GCT",
    terminal_station_code: str = "NHV",
    is_cancelled: bool = False,
) -> TrainJourney:
    """Seed one TrainJourney + JourneyStop at GCT."""
    journey = TrainJourney(
        train_id=train_id,
        journey_date=journey_date,
        line_code=line_code,
        destination="New Haven" if terminal_station_code == "NHV" else "Grand Central",
        origin_station_code=origin_station_code,
        terminal_station_code=terminal_station_code,
        data_source=data_source,
        scheduled_departure=scheduled_departure or _et(journey_date, 8, 0),
        is_cancelled=is_cancelled,
    )
    db.add(journey)
    await db.flush()
    db.add(
        JourneyStop(
            journey_id=journey.id,
            journey_date=journey_date,
            station_code="GCT",
            station_name="Grand Central Terminal",
            stop_sequence=1,
            scheduled_departure=scheduled_departure,
            actual_departure=actual_departure,
            has_departed_station=has_departed_station,
            track=track,
            track_assigned_at=track_assigned_at,
        )
    )
    await db.commit()
    return journey


def _real_predictor() -> HistoricalTrackPredictor:
    predictor = HistoricalTrackPredictor()
    predictor._occupancy_service = TrackOccupancyService()
    return predictor


# ---------------------------------------------------------------------------
# As-of isolation tests against real Postgres
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_as_of_excludes_target_own_track_and_future_dates(
    db_session: AsyncSession,
) -> None:
    """Neither the target departure's own track nor later dates may leak into
    historical distributions."""
    target_day = now_et().date() - timedelta(days=2)
    await ensure_future_partitions(
        db_session, reference_date=target_day - timedelta(days=25)
    )
    await db_session.commit()

    # 10 earlier days on track 36.
    for offset in range(1, MIN_TRAIN_ID_RECORDS + 1):
        day = target_day - timedelta(days=offset)
        await _seed_gct_stop(
            db_session,
            train_id="M671",
            journey_date=day,
            scheduled_departure=_et(day, 8, 30),
            track="36",
            track_assigned_at=_et(day, 8, 10),
            actual_departure=_et(day, 8, 30),
            has_departed_station=True,
        )

    # Target departure on track 42 — posted 10 min BEFORE as_of (08:00).
    await _seed_gct_stop(
        db_session,
        train_id="M671",
        journey_date=target_day,
        scheduled_departure=_et(target_day, 8, 30),
        track="42",
        track_assigned_at=_et(target_day, 7, 50),
        actual_departure=_et(target_day, 8, 30),
        has_departed_station=True,
    )

    # 15 future runs on track 38 (after target_day).
    for offset in range(1, 16):
        day = target_day + timedelta(days=offset)
        await _seed_gct_stop(
            db_session,
            train_id="M671",
            journey_date=day,
            scheduled_departure=_et(day, 8, 30),
            track="38",
            track_assigned_at=_et(day, 8, 10),
        )

    predictor = _real_predictor()
    result = await predictor.predict_track(
        station_code="GCT",
        train_id="M671",
        line_code="NH",
        data_source="MNR",
        scheduled_departure=_et(target_day, 8, 30),
        db=db_session,
        as_of=_et(target_day, 8, 0),
    )

    assert result is not None
    print("as_of historical isolation result:", result)
    assert result["features_used"]["prediction_level"] == "train_id"
    assert result["features_used"]["historical_records"] == MIN_TRAIN_ID_RECORDS
    assert result["primary_track"] == "36"
    assert result["primary_prediction"] == "36 & 37"
    assert result["track_probabilities"] == {"36": pytest.approx(1.0)}


@pytest.mark.asyncio
async def test_as_of_excludes_post_midnight_target_own_track(
    db_session: AsyncSession,
) -> None:
    """A post-midnight departure filed under the previous service date must not
    leak into its own historical distribution: its service date passes the
    date filter, so only the scheduled-departure cutoff keeps it out."""
    target_day = now_et().date() - timedelta(days=2)
    await ensure_future_partitions(
        db_session, reference_date=target_day - timedelta(days=20)
    )
    await db_session.commit()

    for offset in range(2, MIN_TRAIN_ID_RECORDS + 2):
        service_day = target_day - timedelta(days=offset)
        dep_day = service_day + timedelta(days=1)
        await _seed_gct_stop(
            db_session,
            train_id="M101",
            journey_date=service_day,
            scheduled_departure=_et(dep_day, 0, 45),
            track="36",
            track_assigned_at=_et(dep_day, 0, 30),
        )

    # Target train: service date is target_day - 1, departs target_day 00:45.
    # as_of = target_day 00:15 -> as_of.date() == target_day, so journey_date
    # (target_day - 1) is strictly < as_of.date(), yet scheduled_departure >= as_of.
    await _seed_gct_stop(
        db_session,
        train_id="M101",
        journey_date=target_day - timedelta(days=1),
        scheduled_departure=_et(target_day, 0, 45),
        track="42",
        track_assigned_at=_et(target_day, 0, 10),
    )

    predictor = _real_predictor()
    result = await predictor.predict_track(
        station_code="GCT",
        train_id="M101",
        line_code="NH",
        data_source="MNR",
        scheduled_departure=_et(target_day, 0, 45),
        db=db_session,
        as_of=_et(target_day, 0, 15),
    )

    assert result is not None
    print("post-midnight result:", result)
    assert result["features_used"]["historical_records"] == MIN_TRAIN_ID_RECORDS
    assert result["primary_track"] == "36"
    assert "42" not in result["track_probabilities"]


@pytest.mark.asyncio
async def test_as_of_excludes_target_own_track_from_occupancy(
    db_session: AsyncSession,
) -> None:
    """At short lead times (inside the occupancy window), the target train's own
    already-posted track must not mark that track occupied and filter itself out."""
    target_day = now_et().date() - timedelta(days=2)
    await ensure_future_partitions(
        db_session, reference_date=target_day - timedelta(days=20)
    )
    await db_session.commit()

    for offset in range(1, MIN_TRAIN_ID_RECORDS + 1):
        day = target_day - timedelta(days=offset)
        await _seed_gct_stop(
            db_session,
            train_id="M671",
            journey_date=day,
            scheduled_departure=_et(day, 8, 30),
            track="36" if offset <= 7 else "38",
            track_assigned_at=_et(day, 8, 10),
        )

    # Target train's track was posted at 08:10, and we predict at T-15 (08:15),
    # inside OCCUPIED_WINDOW_FUTURE_MINUTES (20 min).
    await _seed_gct_stop(
        db_session,
        train_id="M671",
        journey_date=target_day,
        scheduled_departure=_et(target_day, 8, 30),
        track="36",
        track_assigned_at=_et(target_day, 8, 10),
        actual_departure=_et(target_day, 8, 30),
        has_departed_station=True,
    )

    predictor = _real_predictor()
    result = await predictor.predict_track(
        station_code="GCT",
        train_id="M671",
        line_code="NH",
        data_source="MNR",
        scheduled_departure=_et(target_day, 8, 30),
        db=db_session,
        as_of=_et(target_day, 8, 15),
    )

    assert result is not None
    print("short lead-time result:", result)
    assert result["features_used"]["occupied_tracks"] == []
    assert result["primary_track"] == "36"
    assert result["primary_prediction"] == "36 & 37"


@pytest.mark.asyncio
async def test_as_of_occupancy_ignores_tracks_posted_after_lead_time(
    db_session: AsyncSession,
) -> None:
    """Another train's track posted AFTER as_of (or with NULL track_assigned_at)
    must not leak into occupied tracks at as_of."""
    target_day = now_et().date() - timedelta(days=2)
    await ensure_future_partitions(
        db_session, reference_date=target_day - timedelta(days=20)
    )
    await db_session.commit()

    for offset in range(1, MIN_TRAIN_ID_RECORDS + 1):
        day = target_day - timedelta(days=offset)
        await _seed_gct_stop(
            db_session,
            train_id="M671",
            journey_date=day,
            scheduled_departure=_et(day, 8, 30),
            track="36" if offset <= 6 else "38",
            track_assigned_at=_et(day, 8, 10),
        )

    # Other train departing at 08:15 (within 20m of as_of=08:00), but track
    # posted at 08:05 — 5 minutes AFTER as_of.
    await _seed_gct_stop(
        db_session,
        train_id="M669",
        journey_date=target_day,
        scheduled_departure=_et(target_day, 8, 15),
        track="36",
        track_assigned_at=_et(target_day, 8, 5),
        actual_departure=_et(target_day, 8, 15),
        has_departed_station=True,
    )
    # Other train departing at 08:10 with NULL track_assigned_at (unknown post time).
    await _seed_gct_stop(
        db_session,
        train_id="M668",
        journey_date=target_day,
        scheduled_departure=_et(target_day, 8, 10),
        track="36",
        track_assigned_at=None,
        actual_departure=_et(target_day, 8, 10),
        has_departed_station=True,
    )

    predictor = _real_predictor()
    result = await predictor.predict_track(
        station_code="GCT",
        train_id="M671",
        line_code="NH",
        data_source="MNR",
        scheduled_departure=_et(target_day, 8, 30),
        db=db_session,
        as_of=_et(target_day, 8, 0),
    )

    assert result is not None
    print("post-lead-time occupancy result:", result)
    assert result["features_used"]["occupied_tracks"] == []
    assert result["features_used"]["occupied_tracks_removed"] == 0
    assert result["primary_track"] == "36"


@pytest.mark.asyncio
async def test_as_of_occupancy_includes_tracks_posted_by_lead_time(
    db_session: AsyncSession,
) -> None:
    """Another train whose track was already posted by as_of and had not yet
    departed by as_of MUST be counted as occupied even though it is marked
    has_departed_station=True in stored history."""
    target_day = now_et().date() - timedelta(days=2)
    await ensure_future_partitions(
        db_session, reference_date=target_day - timedelta(days=20)
    )
    await db_session.commit()

    for offset in range(1, MIN_TRAIN_ID_RECORDS + 1):
        day = target_day - timedelta(days=offset)
        await _seed_gct_stop(
            db_session,
            train_id="M671",
            journey_date=day,
            scheduled_departure=_et(day, 8, 30),
            track="36" if offset <= 6 else "38",
            track_assigned_at=_et(day, 8, 10),
        )

    # Other train departing at 08:15, track already posted at 07:55 (before as_of=08:00).
    await _seed_gct_stop(
        db_session,
        train_id="M669",
        journey_date=target_day,
        scheduled_departure=_et(target_day, 8, 15),
        track="36",
        track_assigned_at=_et(target_day, 7, 55),
        actual_departure=_et(target_day, 8, 15),
        has_departed_station=True,
    )

    predictor = _real_predictor()
    result = await predictor.predict_track(
        station_code="GCT",
        train_id="M671",
        line_code="NH",
        data_source="MNR",
        scheduled_departure=_et(target_day, 8, 30),
        db=db_session,
        as_of=_et(target_day, 8, 0),
    )

    assert result is not None
    print("pre-lead-time occupancy result:", result)
    assert result["features_used"]["occupied_tracks"] == ["36"]
    assert result["features_used"]["occupied_tracks_removed"] == 1
    assert result["primary_track"] == "38"
    assert result["primary_prediction"] == "38"


@pytest.mark.asyncio
async def test_as_of_occupancy_excludes_already_departed_train(
    db_session: AsyncSession,
) -> None:
    """A train that already departed before as_of has freed its track."""
    target_day = now_et().date() - timedelta(days=2)
    await ensure_future_partitions(
        db_session, reference_date=target_day - timedelta(days=20)
    )
    await db_session.commit()

    for offset in range(1, MIN_TRAIN_ID_RECORDS + 1):
        day = target_day - timedelta(days=offset)
        await _seed_gct_stop(
            db_session,
            train_id="M671",
            journey_date=day,
            scheduled_departure=_et(day, 8, 30),
            track="36" if offset <= 6 else "38",
            track_assigned_at=_et(day, 8, 10),
        )

    # Departed at 07:50 — inside the 20m past window, but already gone by 08:00.
    await _seed_gct_stop(
        db_session,
        train_id="M669",
        journey_date=target_day,
        scheduled_departure=_et(target_day, 7, 50),
        track="36",
        track_assigned_at=_et(target_day, 7, 35),
        actual_departure=_et(target_day, 7, 50),
        has_departed_station=True,
    )

    predictor = _real_predictor()
    result = await predictor.predict_track(
        station_code="GCT",
        train_id="M671",
        line_code="NH",
        data_source="MNR",
        scheduled_departure=_et(target_day, 8, 30),
        db=db_session,
        as_of=_et(target_day, 8, 0),
    )

    assert result is not None
    assert result["features_used"]["occupied_tracks"] == []
    assert result["primary_track"] == "36"


@pytest.mark.asyncio
async def test_as_of_lookback_window_anchored_at_as_of(
    db_session: AsyncSession,
) -> None:
    """The 60-day lookback window is computed relative to as_of, not wall clock.

    The target sits 30 days back, so the runs that must be used are more than
    60 days before today: a wall-clock window would drop every one of them.
    """
    target_day = now_et().date() - timedelta(days=30)
    oldest_day = target_day - timedelta(days=HISTORICAL_LOOKBACK_DAYS + 15)
    await ensure_future_partitions(db_session, reference_date=oldest_day)
    await db_session.commit()

    # 12 runs older than 60 days before target_day -> must be excluded.
    for offset in range(HISTORICAL_LOOKBACK_DAYS + 2, HISTORICAL_LOOKBACK_DAYS + 14):
        day = target_day - timedelta(days=offset)
        await _seed_gct_stop(
            db_session,
            train_id="M671",
            journey_date=day,
            scheduled_departure=_et(day, 8, 30),
            track="38",
            track_assigned_at=_et(day, 8, 10),
        )

    # 10 runs 45-54 days before target_day: inside the as_of window, but 75-84
    # days before today -> must be used.
    for offset in range(45, 45 + MIN_TRAIN_ID_RECORDS):
        day = target_day - timedelta(days=offset)
        await _seed_gct_stop(
            db_session,
            train_id="M671",
            journey_date=day,
            scheduled_departure=_et(day, 8, 30),
            track="36",
            track_assigned_at=_et(day, 8, 10),
        )

    predictor = _real_predictor()
    result = await predictor.predict_track(
        station_code="GCT",
        train_id="M671",
        line_code="NH",
        data_source="MNR",
        scheduled_departure=_et(target_day, 8, 30),
        db=db_session,
        as_of=_et(target_day, 8, 0),
    )

    print("as_of-anchored lookback result:", result)
    assert result is not None, "runs inside the as_of window were not used"
    assert result["features_used"]["prediction_level"] == "train_id"
    assert result["features_used"]["historical_records"] == MIN_TRAIN_ID_RECORDS
    assert result["primary_track"] == "36"


@pytest.mark.asyncio
async def test_as_of_excludes_same_day_departures_already_gone(
    db_session: AsyncSession,
) -> None:
    """History is earlier dates only: a same-day train that left before as_of
    passes the scheduled-departure cutoff, so only the date filter keeps it out."""
    target_day = now_et().date() - timedelta(days=2)
    await ensure_future_partitions(
        db_session, reference_date=target_day - timedelta(days=20)
    )
    await db_session.commit()

    # 10 earlier days of line NH at 08:30 on track 36.
    for offset in range(1, MIN_TIME_LINE_RECORDS + 1):
        day = target_day - timedelta(days=offset)
        await _seed_gct_stop(
            db_session,
            train_id=f"H{offset}",
            journey_date=day,
            scheduled_departure=_et(day, 8, 30),
            track="36",
            track_assigned_at=_et(day, 8, 10),
        )

    # 15 same-day NH trains that left at 08:10 from track 42, before as_of.
    for n in range(15):
        await _seed_gct_stop(
            db_session,
            train_id=f"S{n}",
            journey_date=target_day,
            scheduled_departure=_et(target_day, 8, 10),
            track="42",
            track_assigned_at=_et(target_day, 7, 50),
            actual_departure=_et(target_day, 8, 10),
            has_departed_station=True,
        )

    predictor = _real_predictor()
    result = await predictor.predict_track(
        station_code="GCT",
        train_id="NEW1",
        line_code="NH",
        data_source="MNR",
        scheduled_departure=_et(target_day, 8, 30),
        db=db_session,
        as_of=_et(target_day, 8, 25),
    )

    print("same-day exclusion result:", result)
    assert result is not None
    assert result["features_used"]["prediction_level"] == "time_line_code"
    assert result["features_used"]["historical_records"] == MIN_TIME_LINE_RECORDS
    assert result["track_probabilities"] == {"36": pytest.approx(1.0)}


@pytest.mark.asyncio
async def test_time_of_day_match_with_utc_aware_scheduled_departure(
    db_session: AsyncSession,
) -> None:
    """asyncpg returns timestamptz as UTC-aware, and that is what the live
    /predictions/track handler passes in. An 08:30 ET departure arriving as
    13:30Z must still match the 08:30 ET history; reading its UTC hour looked
    five hours away and silently skipped the time_line_code level."""
    target_day = now_et().date() - timedelta(days=2)
    await ensure_future_partitions(
        db_session, reference_date=target_day - timedelta(days=20)
    )
    await db_session.commit()

    for offset in range(1, MIN_TIME_LINE_RECORDS + 1):
        day = target_day - timedelta(days=offset)
        await _seed_gct_stop(
            db_session,
            train_id=f"H{offset}",
            journey_date=day,
            scheduled_departure=_et(day, 8, 30),
            track="36",
            track_assigned_at=_et(day, 8, 10),
        )

    scheduled_utc = _et(target_day, 8, 30).astimezone(UTC)
    assert scheduled_utc.hour != 8, "fixture must carry a non-Eastern hour"

    predictor = _real_predictor()
    result = await predictor.predict_track(
        station_code="GCT",
        train_id="NEW1",
        line_code="NH",
        data_source="MNR",
        scheduled_departure=scheduled_utc,
        db=db_session,
        as_of=scheduled_utc - timedelta(minutes=30),
    )

    print("UTC-aware scheduled_departure result:", result)
    assert result is not None, "UTC-aware departure matched no time-of-day history"
    assert result["features_used"]["prediction_level"] == "time_line_code"
    assert result["features_used"]["historical_records"] == MIN_TIME_LINE_RECORDS
    assert result["primary_track"] == "36"


# ---------------------------------------------------------------------------
# Backtest script scoring, summary, CSV, CLI, and end-to-end tests
# ---------------------------------------------------------------------------


def test_score_prediction_exact_vs_platform_and_missing(backtest) -> None:
    """Platform grouping hits on island-mate tracks while exact requires the
    exact track; a missing prediction counts as a miss on both."""
    pred = {
        "primary_prediction": "36 & 37",
        "primary_track": "36",
        "track_probabilities": {"36": 0.7, "37": 0.3},
        "confidence": 1.0,
        "features_used": {
            "prediction_level": "train_id",
            "historical_records": 20,
            "occupied_tracks_removed": 1,
        },
    }

    # Same island platform (36 & 37), different exact track.
    mate = backtest.score_prediction("GCT", "37", pred)
    assert mate["actual_platform"] == "36 & 37"
    assert mate["platform_hit"] is True
    assert mate["exact_hit"] is False
    assert mate["prediction_level"] == "train_id"

    # Exact match.
    exact = backtest.score_prediction("GCT", "36", pred)
    assert exact["platform_hit"] is True
    assert exact["exact_hit"] is True

    # Missing prediction counts as a miss.
    miss = backtest.score_prediction("GCT", "36", None)
    assert miss["prediction_level"] == "none"
    assert miss["platform_hit"] is False
    assert miss["exact_hit"] is False
    assert miss["predicted_track"] is None
    assert miss["predicted_platform"] is None


def test_format_summary_and_csv_output(backtest, tmp_path: Path) -> None:
    """Summary formatting matches the expected compact format and CSV writes all rows."""
    day = date(2026, 12, 10)
    rows = [
        backtest.BacktestRow(
            journey_date=day,
            train_id="M671",
            line_code="NH",
            scheduled_departure=_et(day, 8, 30),
            as_of=_et(day, 8, 0),
            track_assigned_at=_et(day, 8, 12),
            track_posted_by_as_of=False,
            actual_track="37",
            actual_platform="36 & 37",
            predicted_track="36",
            predicted_platform="36 & 37",
            confidence=0.8,
            prediction_level="train_id",
            historical_records=15,
            occupied_tracks_removed=0,
            exact_hit=False,
            platform_hit=True,
        ),
        backtest.BacktestRow(
            journey_date=day,
            train_id="M673",
            line_code="NH",
            scheduled_departure=_et(day, 8, 45),
            as_of=_et(day, 8, 15),
            track_assigned_at=_et(day, 8, 5),
            track_posted_by_as_of=True,
            actual_track="38",
            actual_platform="38",
            predicted_track="38",
            predicted_platform="38",
            confidence=0.6,
            prediction_level="time_line_code",
            historical_records=12,
            occupied_tracks_removed=1,
            exact_hit=True,
            platform_hit=True,
        ),
        backtest.BacktestRow(
            journey_date=day,
            train_id="M999",
            line_code="XX",
            scheduled_departure=_et(day, 9, 0),
            as_of=_et(day, 8, 30),
            track_assigned_at=None,
            track_posted_by_as_of=None,
            actual_track="18",
            actual_platform="18 & 19",
            predicted_track=None,
            predicted_platform=None,
            confidence=None,
            prediction_level="none",
            historical_records=0,
            occupied_tracks_removed=0,
            exact_hit=False,
            platform_hit=False,
        ),
    ]

    summary = backtest.summarize_rows(
        rows,
        station_code="GCT",
        data_source="MNR",
        start_date=date(2026, 12, 1),
        end_date=date(2026, 12, 28),
        lead_minutes=30,
    )
    assert summary.total == 3
    assert summary.predicted == 2
    assert summary.coverage == pytest.approx(2 / 3)
    assert summary.platform_accuracy == pytest.approx(2 / 3)
    assert summary.exact_accuracy == pytest.approx(1 / 3)

    text = backtest.format_summary(summary)
    print(text)
    first_line = text.splitlines()[0]
    assert first_line.startswith("GCT MNR 2026-12-01..2026-12-28, T-30: ")
    assert "platform 66.7% (n=3)" in first_line
    assert "exact 33.3%" in first_line
    assert "coverage 66.7%" in first_line
    assert "by level: train_id 100.0% (n=1)" in first_line
    assert "time_line_code 100.0% (n=1)" in first_line
    assert "none 0.0% (n=1)" in first_line

    # Only M671's track was still unposted at as_of: platform hit, exact miss.
    assert summary.not_yet_posted.total == 1
    assert summary.posting_time_unknown == 1
    assert "  track not yet posted at T-30: platform 100.0% (n=1), exact 0.0%" in (
        text.splitlines()
    )
    assert "  already posted: n=1, posting time unknown: n=1" in text.splitlines()

    # Empty summary does not divide by zero.
    empty = backtest.summarize_rows(
        [],
        station_code="GCT",
        data_source="MNR",
        start_date=date(2026, 12, 1),
        end_date=date(2026, 12, 28),
        lead_minutes=30,
    )
    assert "no departures with known tracks (n=0)" in backtest.format_summary(empty)

    # CSV round-trip.
    out = tmp_path / "backtest.csv"
    backtest.write_csv(rows, out)
    with out.open(encoding="utf-8") as f:
        parsed = list(csv.DictReader(f))
    assert len(parsed) == 3
    assert parsed[0]["train_id"] == "M671"
    assert parsed[0]["actual_track"] == "37"
    assert parsed[0]["actual_platform"] == "36 & 37"
    assert parsed[0]["platform_hit"] == "True"
    assert parsed[0]["exact_hit"] == "False"
    assert [r["track_posted_by_as_of"] for r in parsed] == ["False", "True", ""]
    assert parsed[2]["prediction_level"] == "none"
    assert parsed[2]["predicted_track"] == ""


def test_format_history_warning_only_when_lookback_is_truncated(backtest) -> None:
    """Warn exactly when the range starts before a full lookback of stored history."""
    oldest = date(2026, 10, 1)
    full_from = oldest + timedelta(days=HISTORICAL_LOOKBACK_DAYS)

    warning = backtest.format_history_warning(oldest, full_from - timedelta(days=1))
    print(warning)
    assert warning is not None
    assert "stored history starts 2026-10-01" in warning
    assert f"departures before {full_from.isoformat()}" in warning
    assert f"{HISTORICAL_LOOKBACK_DAYS}-day lookback" in warning

    assert backtest.format_history_warning(oldest, full_from) is None
    # No stored journeys at all: nothing to compare against.
    assert backtest.format_history_warning(None, full_from) is None


def test_parse_args_defaults_and_validation(backtest) -> None:
    """CLI defaults to GCT MNR T-30 and rejects invalid ranges/lead times."""
    args = backtest.parse_args(["--start", "2026-12-01", "--end", "2026-12-28"])
    assert args.station == "GCT"
    assert args.source == "MNR"
    assert args.lead_minutes == 30
    assert args.start == date(2026, 12, 1)
    assert args.end == date(2026, 12, 28)

    with pytest.raises(SystemExit):
        backtest.parse_args(["--start", "2026-12-28", "--end", "2026-12-01"])

    with pytest.raises(SystemExit):
        backtest.parse_args(["--lead-minutes", "-5"])


@pytest.mark.asyncio
async def test_run_backtest_end_to_end_real_db(
    backtest, db_session: AsyncSession
) -> None:
    """End-to-end replay over real Postgres verifies departure filtering,
    level breakdown, exact vs platform scoring, and coverage."""
    target_day = now_et().date() - timedelta(days=2)
    await ensure_future_partitions(
        db_session, reference_date=target_day - timedelta(days=20)
    )
    await db_session.commit()

    # 10 earlier days of M671 (line NH, 08:30) always on track 36.
    for offset in range(1, MIN_TRAIN_ID_RECORDS + 1):
        day = target_day - timedelta(days=offset)
        await _seed_gct_stop(
            db_session,
            train_id="M671",
            journey_date=day,
            scheduled_departure=_et(day, 8, 30),
            track="36",
            track_assigned_at=_et(day, 8, 10),
            line_code="NH",
        )

    # Target 1: M671 -> train_id predicts 36 (platform "36 & 37"); actual is 37
    # -> platform HIT, exact MISS.
    await _seed_gct_stop(
        db_session,
        train_id="M671",
        journey_date=target_day,
        scheduled_departure=_et(target_day, 8, 30),
        track="37",
        track_assigned_at=_et(target_day, 8, 12),
        line_code="NH",
    )
    # Target 2: M999 (unseen train_id, same line NH at 08:35) -> falls back to
    # time_line_code predicting 36; actual is 36 -> platform HIT, exact HIT.
    # Its track was posted at 08:00, before its as_of (08:05).
    await _seed_gct_stop(
        db_session,
        train_id="M999",
        journey_date=target_day,
        scheduled_departure=_et(target_day, 8, 35),
        track="36",
        track_assigned_at=_et(target_day, 8, 0),
        line_code="NH",
    )
    # Target 3: M888 on line XX with no history (and GCT has no static fallback)
    # -> returns None -> counts as miss (level "none"), lowers coverage.
    # No posting time was ever stamped for it.
    await _seed_gct_stop(
        db_session,
        train_id="M888",
        journey_date=target_day,
        scheduled_departure=_et(target_day, 9, 0),
        track="18",
        track_assigned_at=None,
        line_code="XX",
    )
    # Excluded: cancelled train.
    await _seed_gct_stop(
        db_session,
        train_id="M777",
        journey_date=target_day,
        scheduled_departure=_et(target_day, 9, 15),
        track="36",
        is_cancelled=True,
    )
    # Excluded: terminal arrival into GCT (not a departure).
    await _seed_gct_stop(
        db_session,
        train_id="M666",
        journey_date=target_day,
        scheduled_departure=_et(target_day, 9, 20),
        track="36",
        origin_station_code="NHV",
        terminal_station_code="GCT",
    )
    # Excluded: no known track.
    await _seed_gct_stop(
        db_session,
        train_id="M555",
        journey_date=target_day,
        scheduled_departure=_et(target_day, 9, 25),
        track=None,
    )

    summary, rows = await backtest.run_backtest(
        db_session,
        station_code="GCT",
        data_source="MNR",
        start_date=target_day,
        end_date=target_day,
        lead_minutes=30,
    )

    print(backtest.format_summary(summary))
    assert [r.train_id for r in rows] == ["M671", "M999", "M888"]
    assert summary.total == 3
    assert summary.predicted == 2
    assert summary.platform_hits == 2
    assert summary.exact_hits == 1
    assert summary.coverage == pytest.approx(2 / 3)

    by_level = {lvl.level: lvl for lvl in summary.by_level}
    assert set(by_level) == {"train_id", "time_line_code", "none"}
    assert by_level["train_id"].platform_hits == 1
    assert by_level["train_id"].exact_hits == 0
    assert by_level["time_line_code"].platform_hits == 1
    assert by_level["time_line_code"].exact_hits == 1
    assert by_level["none"].total == 1
    assert by_level["none"].platform_hits == 0

    # M671 unposted at as_of, M999 already posted, M888 never stamped.
    assert [r.track_posted_by_as_of for r in rows] == [False, True, None]
    assert summary.not_yet_posted.total == 1
    assert summary.not_yet_posted.platform_hits == 1
    assert summary.not_yet_posted.exact_hits == 0
    assert summary.posting_time_unknown == 1

    oldest = await backtest.fetch_oldest_journey_date(db_session, data_source="MNR")
    assert oldest == target_day - timedelta(days=MIN_TRAIN_ID_RECORDS)
    assert (
        await backtest.fetch_oldest_journey_date(db_session, data_source="LIRR") is None
    )
