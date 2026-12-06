"""
Unit tests for recency and day-of-week weighting in HistoricalTrackPredictor.

Issue #2078: Historical track distributions weight each run by:
- Recency: 28-day half-life (weight halves every 28 days of age).
- Day of week: 1.35 on the exact same weekday, 0.8 on any other day of the
  same service type (weekday / Saturday / Sunday — never mixed).
- Thresholds: ``total_records`` remains the unweighted count of matching runs
  so ``MIN_*_RECORDS`` thresholds evaluate run counts, not weights.
"""

from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from trackrat.services.historical_track_predictor import (
    OTHER_SAME_SERVICE_DAY_WEIGHT,
    RECENCY_HALF_LIFE_DAYS,
    SAME_WEEKDAY_WEIGHT,
    HistoricalTrackPredictor,
    _aggregate_weighted_distribution,
    _service_type,
)


def _mock_db_returning(rows: list[tuple[str, date, int]]) -> AsyncMock:
    result = AsyncMock()
    result.all = lambda: rows
    db = AsyncMock()
    db.execute = AsyncMock(return_value=result)
    return db


def test_service_type_classification():
    """Mon-Fri are weekday; Saturday and Sunday are distinct service types."""
    # 2026-12-07 is Monday through 2026-12-13 Sunday
    for offset in range(5):
        assert _service_type(date(2026, 12, 7) + timedelta(days=offset)) == "weekday"
    assert _service_type(date(2026, 12, 12)) == "saturday"
    assert _service_type(date(2026, 12, 13)) == "sunday"


def test_recency_half_life_28_days():
    """Weight halves every 28 days of age; negative ages clamp to 0 days."""
    # All Mondays so day-of-week factor (1.35) cancels out across rows
    ref = date(2026, 12, 7)  # Monday
    d0 = ref  # age 0  -> 1.0
    d28 = ref - timedelta(days=28)  # age 28 -> 0.5
    d56 = ref - timedelta(days=56)  # age 56 -> 0.25

    dist = _aggregate_weighted_distribution(
        rows=[("10", d0, 1), ("11", d28, 1), ("12", d56, 1)],
        target_date=ref,
        reference_date=ref,
    )
    assert dist is not None
    assert dist["total_records"] == 3
    total_w = 1.0 + 0.5 + 0.25
    assert dist["track_probabilities"] == {
        "10": pytest.approx(1.0 / total_w),
        "11": pytest.approx(0.5 / total_w),
        "12": pytest.approx(0.25 / total_w),
    }

    # Future row (tomorrow, age -1) clamps to age 0 (same weight as age 0)
    future_tue = ref + timedelta(days=1)
    past_tue = ref - timedelta(days=6)  # Tuesday, age 6
    dist_future = _aggregate_weighted_distribution(
        rows=[("10", future_tue, 1), ("11", past_tue, 1)],
        target_date=ref,
        reference_date=ref,
    )
    assert dist_future is not None
    w_future = 1.0 * OTHER_SAME_SERVICE_DAY_WEIGHT
    w_past = (0.5 ** (6 / RECENCY_HALF_LIFE_DAYS)) * OTHER_SAME_SERVICE_DAY_WEIGHT
    assert dist_future["track_probabilities"]["10"] == pytest.approx(
        w_future / (w_future + w_past)
    )


def test_same_weekday_weighted_above_other_weekdays():
    """Same weekday gets 1.35 while another weekday gets 0.8."""
    target_wed = date(2026, 12, 9)  # Wednesday
    prev_wed = date(2026, 12, 2)  # Wednesday, age 7
    prev_tue = date(2026, 12, 1)  # Tuesday, age 8

    dist = _aggregate_weighted_distribution(
        rows=[("23", prev_wed, 1), ("24", prev_tue, 1)],
        target_date=target_wed,
        reference_date=target_wed,
    )
    assert dist is not None
    assert dist["total_records"] == 2
    w_wed = (0.5 ** (7 / RECENCY_HALF_LIFE_DAYS)) * SAME_WEEKDAY_WEIGHT
    w_tue = (0.5 ** (8 / RECENCY_HALF_LIFE_DAYS)) * OTHER_SAME_SERVICE_DAY_WEIGHT
    assert dist["track_probabilities"]["23"] == pytest.approx(w_wed / (w_wed + w_tue))
    assert dist["track_probabilities"]["24"] == pytest.approx(w_tue / (w_wed + w_tue))
    assert dist["track_probabilities"]["23"] > dist["track_probabilities"]["24"]


def test_service_types_are_never_mixed():
    """Weekday, Saturday, and Sunday histories stay strictly separated."""
    mon = date(2026, 12, 7)
    sat = date(2026, 12, 5)
    sun = date(2026, 12, 6)
    rows = [("1", mon, 5), ("2", sat, 5), ("3", sun, 5)]

    weekday_dist = _aggregate_weighted_distribution(
        rows, target_date=mon, reference_date=mon
    )
    assert weekday_dist is not None
    assert weekday_dist["total_records"] == 5
    assert weekday_dist["track_probabilities"] == {"1": pytest.approx(1.0)}

    sat_dist = _aggregate_weighted_distribution(
        rows, target_date=sat, reference_date=mon
    )
    assert sat_dist is not None
    assert sat_dist["total_records"] == 5
    assert sat_dist["track_probabilities"] == {"2": pytest.approx(1.0)}

    sun_dist = _aggregate_weighted_distribution(
        rows, target_date=sun, reference_date=mon
    )
    assert sun_dist is not None
    assert sun_dist["total_records"] == 5
    assert sun_dist["track_probabilities"] == {"3": pytest.approx(1.0)}

    # No matching service type returns None
    only_weekend = [("2", sat, 10), ("3", sun, 10)]
    assert (
        _aggregate_weighted_distribution(
            only_weekend, target_date=mon, reference_date=mon
        )
        is None
    )


def test_total_records_is_unweighted_run_count():
    """Thresholds check raw run count even when old runs have low total weight."""
    ref = date(2026, 12, 7)  # Monday
    # 10 runs on Tuesdays 55 days ago: each has weight ~0.256 * 0.8 ≈ 0.205,
    # so total weight is ~2.05 (< 10), yet total_records must still be 10.
    old_tue = ref - timedelta(days=55)
    assert old_tue.weekday() == 1  # Tuesday (weekday)
    dist = _aggregate_weighted_distribution(
        rows=[("15", old_tue, 10)],
        target_date=ref,
        reference_date=ref,
    )
    assert dist is not None
    assert dist["total_records"] == 10
    assert dist["track_probabilities"] == {"15": pytest.approx(1.0)}


@pytest.mark.asyncio
async def test_all_four_historical_methods_apply_recency_and_weekday_weighting():
    """Every historical fallback level applies the same weighting and filtering."""
    from trackrat.utils.time import now_et

    today = now_et().date()
    # Pick a Monday target and two weekday history rows (a recent Monday vs
    # an older Tuesday) plus a Saturday row that must be excluded.
    monday = today - timedelta(days=today.weekday())
    recent_mon = monday
    older_tue = monday - timedelta(days=27)  # Tuesday, 4 weeks earlier
    saturday = monday - timedelta(days=2)  # Saturday, must be excluded

    rows = [
        ("20", recent_mon, 1),
        ("21", older_tue, 1),
        ("99", saturday, 50),
    ]
    predictor = HistoricalTrackPredictor()
    dep = datetime(monday.year, monday.month, monday.day, 13, 0, tzinfo=UTC)

    results = [
        await predictor._get_train_id_distribution(
            _mock_db_returning(rows), "GCT", "M671", target_date=monday
        ),
        await predictor._get_time_line_distribution(
            _mock_db_returning(rows), "GCT", "HUD", dep, target_date=monday
        ),
        await predictor._get_line_code_distribution(
            _mock_db_returning(rows), "GCT", "HUD", target_date=monday
        ),
        await predictor._get_service_distribution(
            _mock_db_returning(rows), "GCT", "MNR", target_date=monday
        ),
    ]

    for dist in results:
        assert dist is not None
        assert dist["total_records"] == 2
        assert "99" not in dist["track_probabilities"]
        assert dist["track_probabilities"]["20"] > dist["track_probabilities"]["21"]
