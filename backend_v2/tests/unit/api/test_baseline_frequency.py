"""
Tests for the baseline train count calculation used for frequency coloring.

Tests _calculate_baseline_train_count to verify:
- Returns None when no historical segment data exists
- Correctly counts distinct journeys for 1-hour window (same hour + day type)
- Correctly counts distinct journeys for 24-hour window (same day type only)
- Correctly counts distinct journeys for 7-day window (no time/day filter)
- Only counts journeys that match both from and to stations
- Does not count journeys from different data sources

These tests require a PostgreSQL test database because the baseline calculation
uses raw SQL against segment_transit_times.
"""

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from trackrat.api.routes import _calculate_baseline_train_count
from trackrat.models.database import SegmentTransitTime, TrainJourney
from trackrat.utils.time import normalize_to_et

# Wednesday 8am ET = Wednesday 13:00 UTC (ET is UTC-5 in winter)
BASE_TIME = datetime(2025, 6, 18, 12, 0, 0, tzinfo=UTC)  # Wednesday 8am ET (EDT)
BASE_DATE = date(2025, 6, 18)


async def _create_journey_with_segments(
    db: AsyncSession,
    train_id: str,
    segments: list[dict],
    data_source: str = "NJT",
    journey_date: date | None = None,
) -> TrainJourney:
    """Create a TrainJourney with SegmentTransitTime records."""
    jdate = journey_date or BASE_DATE
    journey = TrainJourney(
        train_id=train_id,
        journey_date=jdate,
        line_code="NE",
        line_name="Northeast Corridor",
        destination="Trenton",
        origin_station_code=segments[0]["from_station"],
        terminal_station_code=segments[-1]["to_station"],
        data_source=data_source,
        observation_type="OBSERVED",
        scheduled_departure=segments[0]["departure_time"],
        is_cancelled=False,
        has_complete_journey=True,
        stops_count=len(segments) + 1,
    )
    db.add(journey)
    await db.flush()

    for seg in segments:
        dep_time = seg["departure_time"]
        dep_eastern = normalize_to_et(dep_time)
        stt = SegmentTransitTime(
            journey_id=journey.id,
            from_station_code=seg["from_station"],
            to_station_code=seg["to_station"],
            data_source=data_source,
            line_code="NE",
            scheduled_minutes=seg.get("scheduled_minutes", 15),
            actual_minutes=seg.get("actual_minutes", 15),
            delay_minutes=seg.get("delay_minutes", 0),
            departure_time=dep_time,
            hour_of_day=dep_eastern.hour,
            day_of_week=dep_eastern.weekday(),
        )
        db.add(stt)

    await db.flush()
    return journey


@pytest.mark.asyncio
class TestBaselineNoData:
    """Returns None when no segment data exists."""

    async def test_returns_none_when_empty(self, db_session: AsyncSession):
        result = await _calculate_baseline_train_count(
            db_session, "NJT", ["NY"], ["TR"], hours=1, now=BASE_TIME
        )
        assert result is None, "Expected None when no historical segment data"


@pytest.mark.asyncio
class TestBaselineOneHour:
    """1-hour window: matches same hour-of-day and weekday/weekend."""

    async def test_counts_matching_journeys(self, db_session: AsyncSession):
        """30 journeys at hour 8 on weekdays over 30 days → baseline ~1.0."""
        for i in range(30):
            day_offset = i
            dep_time = BASE_TIME - timedelta(days=day_offset)
            # Skip weekends
            if dep_time.weekday() >= 5:
                continue
            await _create_journey_with_segments(
                db_session,
                train_id=f"train_{i}",
                segments=[
                    {
                        "from_station": "NY",
                        "to_station": "NP",
                        "departure_time": dep_time,
                    },
                    {
                        "from_station": "NP",
                        "to_station": "TR",
                        "departure_time": dep_time + timedelta(minutes=15),
                    },
                ],
                journey_date=(BASE_DATE - timedelta(days=day_offset)),
            )
        await db_session.commit()

        result = await _calculate_baseline_train_count(
            db_session, "NJT", ["NY"], ["TR"], hours=1, now=BASE_TIME
        )
        assert result is not None, "Expected a baseline value"
        assert result > 0, f"Expected positive baseline, got {result}"

    async def test_excludes_different_hour(self, db_session: AsyncSession):
        """Journey at a different hour should not be counted for 1-hour baseline."""
        # Create journey at hour 15 (3pm), but query at hour 8
        dep_time = BASE_TIME - timedelta(days=7) + timedelta(hours=7)  # 3pm
        await _create_journey_with_segments(
            db_session,
            train_id="train_wrong_hour",
            segments=[
                {"from_station": "NY", "to_station": "NP", "departure_time": dep_time},
                {
                    "from_station": "NP",
                    "to_station": "TR",
                    "departure_time": dep_time + timedelta(minutes=15),
                },
            ],
            journey_date=(BASE_DATE - timedelta(days=7)),
        )
        await db_session.commit()

        result = await _calculate_baseline_train_count(
            db_session, "NJT", ["NY"], ["TR"], hours=1, now=BASE_TIME
        )
        assert result is None, "Journey at different hour should not be counted"

    async def test_excludes_weekend_when_querying_weekday(
        self, db_session: AsyncSession
    ):
        """Weekend journeys should not appear in weekday 1-hour baseline."""
        # Create journey on a Saturday at the same hour
        # BASE_TIME is Wednesday; Saturday is 3 days later
        saturday = BASE_TIME + timedelta(days=3)
        saturday_date = BASE_DATE + timedelta(days=3)
        # But we need it within the past 30 days - use a past Saturday
        past_saturday = BASE_TIME - timedelta(days=4)  # Previous Saturday
        past_saturday_date = BASE_DATE - timedelta(days=4)

        await _create_journey_with_segments(
            db_session,
            train_id="train_weekend",
            segments=[
                {
                    "from_station": "NY",
                    "to_station": "NP",
                    "departure_time": past_saturday,
                },
                {
                    "from_station": "NP",
                    "to_station": "TR",
                    "departure_time": past_saturday + timedelta(minutes=15),
                },
            ],
            journey_date=past_saturday_date,
        )
        await db_session.commit()

        # Query on a weekday (BASE_TIME is Wednesday)
        result = await _calculate_baseline_train_count(
            db_session, "NJT", ["NY"], ["TR"], hours=1, now=BASE_TIME
        )
        assert result is None, "Weekend journey should not appear in weekday baseline"


@pytest.mark.asyncio
class TestBaselineTwentyFourHour:
    """24-hour window: matches weekday/weekend but not specific hour."""

    async def test_includes_all_hours_same_day_type(self, db_session: AsyncSession):
        """24-hour baseline should count journeys at any hour on matching day type."""
        # Create journeys at different hours spread across 4 weekdays (need >= 3 days)
        # BASE_TIME is Wednesday; use past Wednesdays at 7, 14, 21, 28 days ago
        for idx, day_offset in enumerate([7, 14, 21, 28]):
            hour_offset = idx * 2  # different hours: 0, 2, 4, 6
            dep_time = (
                BASE_TIME - timedelta(days=day_offset) + timedelta(hours=hour_offset)
            )
            await _create_journey_with_segments(
                db_session,
                train_id=f"train_h{hour_offset}",
                segments=[
                    {
                        "from_station": "NY",
                        "to_station": "NP",
                        "departure_time": dep_time,
                    },
                    {
                        "from_station": "NP",
                        "to_station": "TR",
                        "departure_time": dep_time + timedelta(minutes=15),
                    },
                ],
                journey_date=(BASE_DATE - timedelta(days=day_offset)),
            )
        await db_session.commit()

        result = await _calculate_baseline_train_count(
            db_session, "NJT", ["NY"], ["TR"], hours=24, now=BASE_TIME
        )
        assert result is not None, "Expected a baseline for 24-hour window"
        assert result > 0, f"Expected positive baseline, got {result}"


@pytest.mark.asyncio
class TestBaselineSevenDay:
    """7-day window (hours=None): no time/day filtering."""

    async def test_includes_all_days_and_hours(self, db_session: AsyncSession):
        """7-day baseline should include all journeys regardless of hour/day."""
        # Create journeys on 4 different days (need >= 3 days): mix weekdays and weekend
        # Saturday (4 days ago), Sunday (3 days ago), Monday (2 days ago), Tuesday (1 day ago)
        for day_offset in [4, 3, 2, 1]:
            dep_time = BASE_TIME - timedelta(days=day_offset)
            dep_date = BASE_DATE - timedelta(days=day_offset)
            await _create_journey_with_segments(
                db_session,
                train_id=f"train_d{day_offset}",
                segments=[
                    {
                        "from_station": "NY",
                        "to_station": "NP",
                        "departure_time": dep_time,
                    },
                    {
                        "from_station": "NP",
                        "to_station": "TR",
                        "departure_time": dep_time + timedelta(minutes=15),
                    },
                ],
                journey_date=dep_date,
            )
        await db_session.commit()

        # hours=None means days-based query (7 days)
        result = await _calculate_baseline_train_count(
            db_session, "NJT", ["NY"], ["TR"], hours=None, now=BASE_TIME
        )
        assert result is not None, "Expected a baseline for 7-day window"
        assert result > 0, f"Expected positive baseline, got {result}"


@pytest.mark.asyncio
class TestBaselineRouteFiltering:
    """Only counts journeys that match both from and to stations."""

    async def test_excludes_wrong_destination(self, db_session: AsyncSession):
        """Journey from NY to EL (not TR) should not count for NY→TR baseline."""
        dep_time = BASE_TIME - timedelta(days=7)
        await _create_journey_with_segments(
            db_session,
            train_id="train_wrong_dest",
            segments=[
                {"from_station": "NY", "to_station": "NP", "departure_time": dep_time},
                {
                    "from_station": "NP",
                    "to_station": "EL",
                    "departure_time": dep_time + timedelta(minutes=15),
                },
            ],
            journey_date=(BASE_DATE - timedelta(days=7)),
        )
        await db_session.commit()

        result = await _calculate_baseline_train_count(
            db_session, "NJT", ["NY"], ["TR"], hours=1, now=BASE_TIME
        )
        assert result is None, "Journey to wrong destination should not be counted"

    async def test_excludes_wrong_data_source(self, db_session: AsyncSession):
        """Journey from a different data source should not be counted."""
        dep_time = BASE_TIME - timedelta(days=7)
        await _create_journey_with_segments(
            db_session,
            train_id="train_amtrak",
            segments=[
                {"from_station": "NY", "to_station": "NP", "departure_time": dep_time},
                {
                    "from_station": "NP",
                    "to_station": "TR",
                    "departure_time": dep_time + timedelta(minutes=15),
                },
            ],
            data_source="AMTRAK",
            journey_date=(BASE_DATE - timedelta(days=7)),
        )
        await db_session.commit()

        result = await _calculate_baseline_train_count(
            db_session, "NJT", ["NY"], ["TR"], hours=1, now=BASE_TIME
        )
        assert (
            result is None
        ), "Journey from different data source should not be counted"


@pytest.mark.asyncio
class TestBaselineNumericAccuracy:
    """Verify the actual numeric baseline values from per-day averaging."""

    async def test_per_day_average_1hour(self, db_session: AsyncSession):
        """3 weekdays with 2, 4, 6 trains at same hour → avg 4.0 per day."""
        weekday_offsets = []
        for i in range(1, 30):
            dt = BASE_TIME - timedelta(days=i)
            if dt.weekday() < 5:
                weekday_offsets.append(i)
            if len(weekday_offsets) >= 3:
                break

        train_counts = [2, 4, 6]
        for day_idx, day_offset in enumerate(weekday_offsets):
            dep_base = BASE_TIME - timedelta(days=day_offset)
            for t in range(train_counts[day_idx]):
                await _create_journey_with_segments(
                    db_session,
                    train_id=f"train_d{day_offset}_t{t}",
                    segments=[
                        {
                            "from_station": "NY",
                            "to_station": "NP",
                            "departure_time": dep_base + timedelta(minutes=t * 5),
                        },
                        {
                            "from_station": "NP",
                            "to_station": "TR",
                            "departure_time": dep_base + timedelta(minutes=t * 5 + 15),
                        },
                    ],
                    journey_date=(BASE_DATE - timedelta(days=day_offset)),
                )
        await db_session.commit()

        result = await _calculate_baseline_train_count(
            db_session, "NJT", ["NY"], ["TR"], hours=1, now=BASE_TIME
        )
        assert result is not None, "Expected a baseline value"
        assert (
            result == 4.0
        ), f"Expected per-day average of 4.0 (mean of 2,4,6), got {result}"

    async def test_per_day_average_24hour(self, db_session: AsyncSession):
        """3 weekdays with 1, 2, 3 trains → avg 2.0 per day."""
        weekday_offsets = []
        for i in range(1, 30):
            dt = BASE_TIME - timedelta(days=i)
            if dt.weekday() < 5:
                weekday_offsets.append(i)
            if len(weekday_offsets) >= 3:
                break

        train_counts = [1, 2, 3]
        for day_idx, day_offset in enumerate(weekday_offsets):
            dep_base = BASE_TIME - timedelta(days=day_offset)
            for t in range(train_counts[day_idx]):
                await _create_journey_with_segments(
                    db_session,
                    train_id=f"train_d{day_offset}_t{t}",
                    segments=[
                        {
                            "from_station": "NY",
                            "to_station": "NP",
                            "departure_time": dep_base + timedelta(hours=t * 2),
                        },
                        {
                            "from_station": "NP",
                            "to_station": "TR",
                            "departure_time": dep_base
                            + timedelta(hours=t * 2, minutes=15),
                        },
                    ],
                    journey_date=(BASE_DATE - timedelta(days=day_offset)),
                )
        await db_session.commit()

        result = await _calculate_baseline_train_count(
            db_session, "NJT", ["NY"], ["TR"], hours=24, now=BASE_TIME
        )
        assert result is not None, "Expected a baseline value"
        assert (
            result == 2.0
        ), f"Expected per-day average of 2.0 (mean of 1,2,3), got {result}"

    async def test_minimum_3_days_required(self, db_session: AsyncSession):
        """Baseline requires at least 3 days of data; 2 days should return None."""
        weekday_offsets = []
        for i in range(1, 30):
            dt = BASE_TIME - timedelta(days=i)
            if dt.weekday() < 5:
                weekday_offsets.append(i)
            if len(weekday_offsets) >= 2:
                break

        for day_offset in weekday_offsets:
            dep_time = BASE_TIME - timedelta(days=day_offset)
            await _create_journey_with_segments(
                db_session,
                train_id=f"train_d{day_offset}",
                segments=[
                    {
                        "from_station": "NY",
                        "to_station": "NP",
                        "departure_time": dep_time,
                    },
                    {
                        "from_station": "NP",
                        "to_station": "TR",
                        "departure_time": dep_time + timedelta(minutes=15),
                    },
                ],
                journey_date=(BASE_DATE - timedelta(days=day_offset)),
            )
        await db_session.commit()

        result = await _calculate_baseline_train_count(
            db_session, "NJT", ["NY"], ["TR"], hours=1, now=BASE_TIME
        )
        assert result is None, f"Expected None with only 2 days of data, got {result}"


@pytest.mark.asyncio
class TestBaselineDirectionEnforcement:
    """Verify that reverse-direction trains are excluded."""

    async def test_excludes_reverse_direction(self, db_session: AsyncSession):
        """A TR→NY train should not count when querying NY→TR baseline.

        Segments for a TR→NY train: TR→NP (departs first), NP→NY (departs later).
        When querying from=NY, to=TR, the from segment (NP→NY) departs AFTER the
        to segment (TR→NP), so it should be excluded by departure_time ordering.
        """
        # Need at least 3 days for baseline, create reverse-direction trains
        weekday_offsets = []
        for i in range(1, 30):
            dt = BASE_TIME - timedelta(days=i)
            if dt.weekday() < 5:
                weekday_offsets.append(i)
            if len(weekday_offsets) >= 5:
                break

        for day_offset in weekday_offsets:
            dep_time = BASE_TIME - timedelta(days=day_offset)
            # Reverse direction: TR→NP→NY
            await _create_journey_with_segments(
                db_session,
                train_id=f"reverse_d{day_offset}",
                segments=[
                    {
                        "from_station": "TR",
                        "to_station": "NP",
                        "departure_time": dep_time,
                    },
                    {
                        "from_station": "NP",
                        "to_station": "NY",
                        "departure_time": dep_time + timedelta(minutes=15),
                    },
                ],
                journey_date=(BASE_DATE - timedelta(days=day_offset)),
            )
        await db_session.commit()

        # Query for NY→TR (forward direction) - should not match reverse trains
        result = await _calculate_baseline_train_count(
            db_session, "NJT", ["NY"], ["TR"], hours=1, now=BASE_TIME
        )
        assert (
            result is None
        ), f"Reverse-direction trains should not count for NY→TR baseline, got {result}"


@pytest.mark.asyncio
class TestBaselineWindowScaling:
    """Verify baseline_train_count scales properly for days and hours windows (issue #2090)."""

    async def _seed_weekdays(
        self, db_session: AsyncSession, train_counts: list[int]
    ) -> None:
        """Seed 3 recent weekdays with the given per-day train counts."""
        weekday_offsets = []
        for i in range(1, 30):
            dt = BASE_TIME - timedelta(days=i)
            if dt.weekday() < 5:
                weekday_offsets.append(i)
            if len(weekday_offsets) >= len(train_counts):
                break

        for day_idx, day_offset in enumerate(weekday_offsets):
            dep_base = BASE_TIME - timedelta(days=day_offset)
            for t in range(train_counts[day_idx]):
                await _create_journey_with_segments(
                    db_session,
                    train_id=f"scale_d{day_offset}_t{t}",
                    segments=[
                        {
                            "from_station": "NY",
                            "to_station": "NP",
                            "departure_time": dep_base + timedelta(minutes=t * 10),
                        },
                        {
                            "from_station": "NP",
                            "to_station": "TR",
                            "departure_time": dep_base + timedelta(minutes=t * 10 + 15),
                        },
                    ],
                    journey_date=(BASE_DATE - timedelta(days=day_offset)),
                )
        await db_session.commit()

    async def test_scales_by_days_when_hours_is_none(self, db_session: AsyncSession):
        """With avg 8.0 trains/day, days=1 -> 8.0, days=7 -> 56.0, days=30 -> 240.0."""
        await self._seed_weekdays(db_session, [4, 8, 12])

        res_1d = await _calculate_baseline_train_count(
            db_session, "NJT", ["NY"], ["TR"], hours=None, now=BASE_TIME, days=1
        )
        res_7d = await _calculate_baseline_train_count(
            db_session, "NJT", ["NY"], ["TR"], hours=None, now=BASE_TIME, days=7
        )
        res_30d = await _calculate_baseline_train_count(
            db_session, "NJT", ["NY"], ["TR"], hours=None, now=BASE_TIME, days=30
        )

        assert res_1d == 8.0, f"Expected 8.0 for days=1, got {res_1d}"
        assert res_7d == 56.0, f"Expected 56.0 for days=7, got {res_7d}"
        assert res_30d == 240.0, f"Expected 240.0 for days=30, got {res_30d}"

    async def test_scales_by_hours_fraction_when_hours_gt_1(
        self, db_session: AsyncSession
    ):
        """With avg 8.0 trains/day, hours=3 -> 1.0, hours=6 -> 2.0, hours=24 -> 8.0, hours=168 -> 56.0."""
        await self._seed_weekdays(db_session, [4, 8, 12])

        res_3h = await _calculate_baseline_train_count(
            db_session, "NJT", ["NY"], ["TR"], hours=3, now=BASE_TIME
        )
        res_6h = await _calculate_baseline_train_count(
            db_session, "NJT", ["NY"], ["TR"], hours=6, now=BASE_TIME
        )
        res_24h = await _calculate_baseline_train_count(
            db_session, "NJT", ["NY"], ["TR"], hours=24, now=BASE_TIME
        )
        res_168h = await _calculate_baseline_train_count(
            db_session, "NJT", ["NY"], ["TR"], hours=168, now=BASE_TIME
        )

        assert res_3h == 1.0, f"Expected 1.0 for hours=3, got {res_3h}"
        assert res_6h == 2.0, f"Expected 2.0 for hours=6, got {res_6h}"
        assert res_24h == 8.0, f"Expected 8.0 for hours=24, got {res_24h}"
        assert res_168h == 56.0, f"Expected 56.0 for hours=168, got {res_168h}"

    async def test_compute_route_history_forwards_days_to_baseline(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ):
        """compute_route_history passes `days` through to _calculate_baseline_train_count."""
        from trackrat.api import routes as routes_mod

        await self._seed_weekdays(db_session, [4, 8, 12])
        monkeypatch.setattr(routes_mod, "now_et", lambda: normalize_to_et(BASE_TIME))

        resp_1d = await routes_mod.compute_route_history(
            db_session, "NY", "TR", "NJT", days=1
        )
        resp_30d = await routes_mod.compute_route_history(
            db_session, "NY", "TR", "NJT", days=30
        )

        assert resp_1d.route.baseline_train_count == 8.0
        assert resp_30d.route.baseline_train_count == 240.0


@pytest.mark.asyncio
class TestBaselinePartitionPruning:
    """segment_transit_times is partitioned by departure_time; both stt and stt2
    must prune partitions older than the 30-day baseline window (issue #2090)."""

    async def test_prunes_historical_segment_transit_times_partitions(
        self, db_session: AsyncSession
    ):
        from sqlalchemy import text

        from tests.fixtures.partition_scans import partitions_read
        from trackrat.db.partitioning import create_partition_sql, get_partitioned_table

        pt = get_partitioned_table("segment_transit_times")
        for year, month in ((2025, 4), (2025, 5), (2025, 6)):
            await db_session.execute(text(create_partition_sql(pt, year, month)))
        await db_session.commit()

        # April rows are >30 days before BASE_TIME (2025-06-18) and must be pruned.
        for label, dep_time in (
            ("apr", datetime(2025, 4, 15, 12, 0, tzinfo=UTC)),
            ("may_1", datetime(2025, 5, 22, 12, 0, tzinfo=UTC)),
            ("jun_1", datetime(2025, 6, 10, 12, 0, tzinfo=UTC)),
            ("jun_2", datetime(2025, 6, 17, 12, 0, tzinfo=UTC)),
        ):
            await _create_journey_with_segments(
                db_session,
                train_id=f"part_{label}",
                segments=[
                    {
                        "from_station": "NY",
                        "to_station": "NP",
                        "departure_time": dep_time,
                    },
                    {
                        "from_station": "NP",
                        "to_station": "TR",
                        "departure_time": dep_time + timedelta(minutes=15),
                    },
                ],
                journey_date=dep_time.date(),
            )
        await db_session.commit()

        read, plan = await partitions_read(
            db_session,
            "segment_transit_times",
            lambda: _calculate_baseline_train_count(
                db_session, "NJT", ["NY"], ["TR"], hours=None, now=BASE_TIME, days=30
            ),
        )
        print(f"segment_transit_times partitions read: {sorted(read)}\n{plan}")

        assert "segment_transit_times_y2025_m04" not in read
        assert "segment_transit_times_default" not in read
        assert read <= {
            "segment_transit_times_y2025_m05",
            "segment_transit_times_y2025_m06",
        }
        assert len(read) >= 1
