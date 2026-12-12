"""
Integration tests verifying PostgreSQL partition pruning on ``journey_stops``
across all 7 hot paths audited in issue #2089.

Each test seeds journeys in both the target window and an out-of-window
partition (old / ``journey_stops_default``), runs the real query against
PostgreSQL via ``journey_stops_partitions_read`` (``EXPLAIN ANALYZE``), and
asserts both behavioral correctness and that only partitions covering the
query's date window were read.
"""

from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from tests.fixtures.partition_scans import journey_stops_partitions_read
from trackrat.api.routes import get_segment_train_details
from trackrat.api.trains import get_train_history
from trackrat.db.partitioning import (
    ensure_future_partitions,
    month_end_exclusive,
    partition_name,
)
from trackrat.models.database import (
    JourneyStop,
    RouteAlertSubscription,
    TrainJourney,
)
from trackrat.services.alert_evaluator import _query_journeys_for_subscription
from trackrat.services.congestion import CongestionAnalyzer
from trackrat.services.delay_forecaster import DelayForecaster
from trackrat.services.departure import DepartureService
from trackrat.services.direct_forecaster import DirectArrivalForecaster
from trackrat.services.historical_track_predictor import HistoricalTrackPredictor
from trackrat.services.summary import SummaryService
from trackrat.utils.time import now_et


def _partitions_for_range(start_date: date, end_date: date) -> set[str]:
    """Monthly ``journey_stops`` partition names overlapping [start_date, end_date]."""
    names: set[str] = set()
    cursor = start_date.replace(day=1)
    end_month = end_date.replace(day=1)
    while cursor <= end_month:
        names.add(partition_name("journey_stops", cursor.year, cursor.month))
        cursor = month_end_exclusive(cursor.year, cursor.month)
    return names


def _make_journey(
    *,
    train_id: str,
    dep_time: datetime,
    journey_date: date | None = None,
    data_source: str = "NJT",
    line_code: str = "NE",
    origin: str = "NY",
    terminal: str = "TR",
    observation_type: str = "OBSERVED",
    last_updated_at: datetime | None = None,
    stops: list[JourneyStop] | None = None,
) -> TrainJourney:
    updated = last_updated_at or dep_time
    journey = TrainJourney(
        train_id=train_id,
        journey_date=journey_date or dep_time.date(),
        data_source=data_source,
        line_code=line_code,
        line_name="Northeast Corridor",
        destination=terminal,
        origin_station_code=origin,
        terminal_station_code=terminal,
        observation_type=observation_type,
        scheduled_departure=dep_time,
        actual_departure=dep_time,
        first_seen_at=updated,
        last_updated_at=updated,
        update_count=1,
    )
    if stops is not None:
        journey.stops = stops
    return journey


def _three_stop_chain(
    dep_time: datetime,
    *,
    actual: bool = True,
    track: str | None = None,
    has_departed: bool = True,
) -> list[JourneyStop]:
    """NY -> NP -> TR chain so intermediate (NP -> TR) lookups exercise stop joins."""
    mid = dep_time + timedelta(minutes=15)
    end = dep_time + timedelta(minutes=45)
    return [
        JourneyStop(
            station_code="NY",
            station_name="New York Penn Station",
            stop_sequence=0,
            scheduled_departure=dep_time,
            actual_departure=dep_time if actual else None,
            has_departed_station=has_departed,
            track=track,
        ),
        JourneyStop(
            station_code="NP",
            station_name="Newark Penn Station",
            stop_sequence=1,
            scheduled_arrival=mid,
            scheduled_departure=mid + timedelta(minutes=1),
            actual_arrival=mid if actual else None,
            actual_departure=(mid + timedelta(minutes=1)) if actual else None,
            arrival_source="api_observed" if actual else None,
            has_departed_station=has_departed,
            track=track,
        ),
        JourneyStop(
            station_code="TR",
            station_name="Trenton",
            stop_sequence=2,
            scheduled_arrival=end,
            actual_arrival=end if actual else None,
            arrival_source="api_observed" if actual else None,
            has_departed_station=False,
        ),
    ]


@pytest.mark.asyncio
class TestJourneyStopsPartitionPruning:
    """EXPLAIN ANALYZE partition-pruning checks for issue #2089."""

    async def test_alert_evaluator_station_pair_fallback_prunes_partitions(
        self, db_session: AsyncSession
    ):
        """Item 1: _query_journeys_for_subscription station-pair fallback + selectinload."""
        now = now_et()
        today = now.date()
        recent_dep = now - timedelta(minutes=30)
        old_dep = now - timedelta(days=95)

        # Pin journey_date=today so running between 00:00-00:30 ET does not
        # file the fixture under yesterday when recent_dep = now - 30m.
        recent = _make_journey(
            train_id="AE1",
            dep_time=recent_dep,
            journey_date=today,
            stops=_three_stop_chain(recent_dep),
        )
        old = _make_journey(
            train_id="AE_OLD",
            dep_time=old_dep,
            stops=_three_stop_chain(old_dep),
        )
        db_session.add_all([recent, old])
        await db_session.commit()

        # Non-terminal pair (NP -> TR) forces the JourneyStop self-join fallback.
        sub = RouteAlertSubscription(
            device_id="dev-1",
            data_source="NJT",
            from_station_code="NP",
            to_station_code="TR",
        )

        matched: list[TrainJourney] = []

        async def _run() -> None:
            matched.extend(
                await _query_journeys_for_subscription(
                    db_session,
                    sub,
                    today,
                    now - timedelta(hours=2),
                    now + timedelta(hours=1),
                )
            )

        read, plan = await journey_stops_partitions_read(db_session, _run)
        expected = {partition_name("journey_stops", today.year, today.month)}
        assert read == expected, (
            f"Read {sorted(read)}, expected {sorted(expected)}\n{plan}"
        )
        assert [j.train_id for j in matched] == ["AE1"]
        assert len(matched[0].stops) == 3

    async def test_congestion_stop_pairs_and_current_positions_prune_partitions(
        self, db_session: AsyncSession
    ):
        """Item 2: congestion _stop_pairs_cte and _load_current_positions."""
        now = now_et()
        dep = now - timedelta(minutes=60)
        old_dep = now - timedelta(days=95)

        recent = _make_journey(
            train_id="CG1",
            dep_time=dep,
            last_updated_at=now - timedelta(minutes=5),
            stops=_three_stop_chain(dep),
        )
        old = _make_journey(
            train_id="CG_OLD",
            dep_time=old_dep,
            last_updated_at=old_dep,
            stops=_three_stop_chain(old_dep),
        )
        db_session.add_all([recent, old])
        await db_session.commit()

        analyzer = CongestionAnalyzer()
        expected = _partitions_for_range(
            (now - timedelta(hours=3)).date() - timedelta(days=1),
            now.date() + timedelta(days=1),
        )

        segments = []

        async def _run_agg() -> None:
            segments.extend(
                await analyzer.get_network_congestion_optimized(
                    db_session, time_window_hours=3, data_source="NJT"
                )
            )

        read_agg, plan_agg = await journey_stops_partitions_read(db_session, _run_agg)
        assert read_agg <= expected, (
            f"Read {sorted(read_agg)}, expected <= {sorted(expected)}\n{plan_agg}"
        )
        assert "journey_stops_default" not in read_agg
        assert len(segments) >= 1

        async def _run_pos() -> None:
            await analyzer._load_current_positions(db_session, [recent])

        read_pos, plan_pos = await journey_stops_partitions_read(db_session, _run_pos)
        expected_pos = {
            partition_name(
                "journey_stops", recent.journey_date.year, recent.journey_date.month
            )
        }
        assert read_pos == expected_pos, (
            f"Read {sorted(read_pos)}, expected {sorted(expected_pos)}\n{plan_pos}"
        )
        assert len(recent.stops) == 1
        assert recent.stops[0].station_code == "NP"

    async def test_direct_forecaster_prunes_partitions(self, db_session: AsyncSession):
        """Item 3: DirectArrivalForecaster._get_all_segment_transit_times."""
        now = now_et()
        old_dep = now - timedelta(days=95)
        journeys = [
            _make_journey(
                train_id=f"DF{i}",
                dep_time=now - timedelta(minutes=60 + i * 5),
                stops=_three_stop_chain(now - timedelta(minutes=60 + i * 5)),
            )
            for i in range(3)
        ]
        journeys.append(
            _make_journey(
                train_id="DF_OLD",
                dep_time=old_dep,
                stops=_three_stop_chain(old_dep),
            )
        )
        db_session.add_all(journeys)
        await db_session.commit()

        forecaster = DirectArrivalForecaster()
        result_map: dict = {}

        async def _run() -> None:
            result_map.update(
                await forecaster._get_all_segment_transit_times(
                    db_session, ["NY", "NP", "TR"], "NJT", line_code="NE"
                )
            )

        read, plan = await journey_stops_partitions_read(db_session, _run)
        expected = _partitions_for_range(
            now.date() - timedelta(days=1), now.date() + timedelta(days=1)
        )
        assert read <= expected, (
            f"Read {sorted(read)}, expected <= {sorted(expected)}\n{plan}"
        )
        assert "journey_stops_default" not in read
        assert ("NY", "NP") in result_map

    async def test_summary_route_similar_and_train_prune_partitions(
        self, db_session: AsyncSession
    ):
        """Item 4: SummaryService.get_route_summary, _get_similar_trains_journeys, get_train_summary."""
        now = now_et()
        dep = now - timedelta(minutes=30)
        old_dep = now - timedelta(days=95)

        recent = _make_journey(
            train_id="SM1",
            dep_time=dep,
            stops=_three_stop_chain(dep),
        )
        # Day-3 multi-day Amtrak train: journey_date is its origin date 3 days
        # ago while its stops depart now; must not be dropped by pruning.
        multiday_amtrak = _make_journey(
            train_id="5",
            dep_time=dep,
            journey_date=now.date() - timedelta(days=3),
            data_source="AMTRAK",
            line_code="CZ",
            stops=_three_stop_chain(dep),
        )
        old = _make_journey(
            train_id="SM_OLD",
            dep_time=old_dep,
            stops=_three_stop_chain(old_dep),
        )
        db_session.add_all([recent, multiday_amtrak, old])
        await db_session.commit()

        service = SummaryService()
        expected_short = _partitions_for_range(
            (now - timedelta(minutes=120)).date() - timedelta(days=3),
            now.date() + timedelta(days=1),
        )

        read_route, plan_route = await journey_stops_partitions_read(
            db_session,
            lambda: service.get_route_summary(
                db_session, "NY", "TR", data_source="NJT"
            ),
        )
        assert read_route <= expected_short, f"Read {sorted(read_route)}\n{plan_route}"
        assert "journey_stops_default" not in read_route

        similar: list[TrainJourney] = []

        async def _run_similar() -> None:
            similar.extend(
                await service._get_similar_trains_journeys(
                    db_session, "NY", "TR", "NJT"
                )
            )

        read_sim, plan_sim = await journey_stops_partitions_read(
            db_session, _run_similar
        )
        assert read_sim <= expected_short, f"Read {sorted(read_sim)}\n{plan_sim}"
        assert [j.train_id for j in similar] == ["SM1"]

        amtrak_similar = await service._get_similar_trains_journeys(
            db_session, "NY", "TR", "AMTRAK"
        )
        assert [j.train_id for j in amtrak_similar] == ["5"]

        read_train, plan_train = await journey_stops_partitions_read(
            db_session,
            lambda: service.get_train_summary(db_session, "SM1", "NY", "TR"),
        )
        expected_30d = _partitions_for_range(
            now.date() - timedelta(days=30), now.date() + timedelta(days=1)
        )
        assert read_train <= expected_30d, f"Read {sorted(read_train)}\n{plan_train}"
        assert "journey_stops_default" not in read_train

    async def test_train_history_and_segment_details_prune_partitions(
        self, db_session: AsyncSession
    ):
        """Item 5: api/trains.py get_train_history(include_route_trains=True) and api/routes.py get_segment_train_details."""
        now = now_et()
        dep = now - timedelta(minutes=30)
        old_dep = now - timedelta(days=95)

        recent = _make_journey(
            train_id="TH1",
            dep_time=dep,
            stops=_three_stop_chain(dep, track="5"),
        )
        other_route = _make_journey(
            train_id="TH2",
            dep_time=dep - timedelta(minutes=15),
            stops=_three_stop_chain(dep - timedelta(minutes=15), track="6"),
        )
        old = _make_journey(
            train_id="TH1",
            dep_time=old_dep,
            stops=_three_stop_chain(old_dep, track="7"),
        )
        db_session.add_all([recent, other_route, old])
        await db_session.commit()

        history_resp = None

        async def _run_history() -> None:
            nonlocal history_resp
            history_resp = await get_train_history(
                train_id="TH1",
                days=2,
                from_station="NY",
                to_station="TR",
                include_route_trains=True,
                db=db_session,
            )

        read_hist, plan_hist = await journey_stops_partitions_read(
            db_session, _run_history
        )
        expected_hist = _partitions_for_range(
            now.date() - timedelta(days=2), now.date()
        )
        assert read_hist <= expected_hist, f"Read {sorted(read_hist)}\n{plan_hist}"
        assert "journey_stops_default" not in read_hist
        assert history_resp is not None
        assert history_resp.statistics["total_journeys"] == 1
        assert history_resp.route_statistics is not None
        assert history_resp.route_statistics["total_journeys"] == 2

        seg_resp = None

        async def _run_seg() -> None:
            nonlocal seg_resp
            seg_resp = await get_segment_train_details(
                from_station="NY",
                to_station="NP",
                data_source="NJT",
                start_time=now - timedelta(hours=2),
                end_time=now,
                limit=50,
                status=None,
                db=db_session,
            )

        read_seg, plan_seg = await journey_stops_partitions_read(db_session, _run_seg)
        expected_seg = _partitions_for_range(
            (now - timedelta(hours=2)).date() - timedelta(days=3),
            now.date() + timedelta(days=1),
        )
        assert read_seg <= expected_seg, f"Read {sorted(read_seg)}\n{plan_seg}"
        assert "journey_stops_default" not in read_seg
        assert seg_resp is not None
        assert len(seg_resp.trains) == 2

    async def test_track_predictor_and_delay_forecaster_prune_partitions(
        self, db_session: AsyncSession
    ):
        """Item 6: HistoricalTrackPredictor (4 queries) and DelayForecaster (3 stop queries + single-pass hour/day)."""
        now = now_et()
        dep = now - timedelta(hours=2)
        old_dep = now - timedelta(days=95)

        # Ensure monthly partitions cover the full 60-day lookback window (as in
        # production); create_all() only bootstraps the previous month forward.
        await ensure_future_partitions(
            db_session, reference_date=now.date() - timedelta(days=60)
        )
        await db_session.commit()

        recent = _make_journey(
            train_id="FP1",
            dep_time=dep,
            stops=_three_stop_chain(dep, track="4"),
        )
        old = _make_journey(
            train_id="FP1",
            dep_time=old_dep,
            stops=_three_stop_chain(old_dep, track="9"),
        )
        db_session.add_all([recent, old])
        await db_session.commit()

        expected_60d = _partitions_for_range(
            now.date() - timedelta(days=60), now.date() + timedelta(days=1)
        )

        tp = HistoricalTrackPredictor()
        for label, coro_fn in [
            (
                "train_id",
                lambda: tp._get_train_id_distribution(db_session, "NY", "FP1"),
            ),
            (
                "time_line",
                lambda: tp._get_time_line_distribution(db_session, "NY", "NE", dep),
            ),
            (
                "line_code",
                lambda: tp._get_line_code_distribution(db_session, "NY", "NE"),
            ),
            ("service", lambda: tp._get_service_distribution(db_session, "NY", "NJT")),
        ]:
            read, plan = await journey_stops_partitions_read(db_session, coro_fn)
            assert read <= expected_60d, (
                f"{label} read {sorted(read)}, expected <= {sorted(expected_60d)}\n{plan}"
            )
            assert "journey_stops_default" not in read

        df = DelayForecaster()
        for label, coro_fn in [
            (
                "stop_train_id",
                lambda: df._get_stop_train_id_stats(db_session, "FP1", "NP", "NJT"),
            ),
            (
                "stop_line_code",
                lambda: df._get_stop_line_code_stats(db_session, "NE", "NP", "NJT"),
            ),
            (
                "stop_data_source",
                lambda: df._get_stop_data_source_stats(db_session, "NP", "NJT"),
            ),
        ]:
            read, plan = await journey_stops_partitions_read(db_session, coro_fn)
            assert read <= expected_60d, (
                f"{label} read {sorted(read)}, expected <= {sorted(expected_60d)}\n{plan}"
            )
            assert "journey_stops_default" not in read

        # Bonus check: _get_hour_day_adjustment runs in a single DB query.
        statements: list[str] = []

        def _count(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        sync_engine = db_session.bind.sync_engine
        event.listen(sync_engine, "before_cursor_execute", _count)
        try:
            adj = await df._get_hour_day_adjustment(
                db_session, "NY", "NJT", hour=dep.hour, day_of_week=dep.isoweekday()
            )
        finally:
            event.remove(sync_engine, "before_cursor_execute", _count)

        assert adj == 1.0
        assert len(statements) == 1

    async def test_departure_service_queries_prune_partitions(
        self, db_session: AsyncSession
    ):
        """Item 7: get_departures, get_recent_departures, and _get_path_cutoff_time."""
        now = now_et()
        today = now.date()
        upcoming_dep = now + timedelta(minutes=20)
        recent_dep = now - timedelta(minutes=30)
        old_dep = now - timedelta(days=95)

        # Pin journey_date=today so running between 23:40-23:59 ET does not
        # file upcoming (now + 20m) under tomorrow where NJT date=today filters
        # it out.
        upcoming = _make_journey(
            train_id="DP1",
            dep_time=upcoming_dep,
            journey_date=today,
            last_updated_at=now - timedelta(seconds=10),
            stops=_three_stop_chain(upcoming_dep, actual=False, has_departed=False),
        )
        recent = _make_journey(
            train_id="DP2",
            dep_time=recent_dep,
            journey_date=today,
            stops=_three_stop_chain(recent_dep, actual=True, has_departed=True),
        )
        path_upcoming = _make_journey(
            train_id="PATH1",
            dep_time=upcoming_dep,
            journey_date=today,
            data_source="PATH",
            line_code="NWK-WTC",
            origin="WTC",
            terminal="NWK",
            last_updated_at=now - timedelta(minutes=1),
            stops=[
                JourneyStop(
                    station_code="WTC",
                    station_name="World Trade Center",
                    stop_sequence=0,
                    scheduled_departure=upcoming_dep,
                ),
                JourneyStop(
                    station_code="NWK",
                    station_name="Newark",
                    stop_sequence=1,
                    scheduled_arrival=upcoming_dep + timedelta(minutes=25),
                ),
            ],
        )
        old = _make_journey(
            train_id="DP_OLD",
            dep_time=old_dep,
            stops=_three_stop_chain(old_dep),
        )
        db_session.add_all([upcoming, recent, path_upcoming, old])
        await db_session.commit()

        service = DepartureService()

        # 1. get_departures (date specified, NJT only)
        dep_resp = None

        async def _run_deps() -> None:
            nonlocal dep_resp
            dep_resp = await service.get_departures(
                db_session,
                from_station="NY",
                to_station="TR",
                date=today,
                data_sources=["NJT"],
                skip_inline_refresh=True,
                skip_individual_refresh=True,
            )

        read_dep, plan_dep = await journey_stops_partitions_read(db_session, _run_deps)
        expected_dep = _partitions_for_range(today - timedelta(days=1), today)
        assert read_dep <= expected_dep, f"Read {sorted(read_dep)}\n{plan_dep}"
        assert "journey_stops_default" not in read_dep
        assert dep_resp is not None
        assert any(d.train_id == "DP1" for d in dep_resp.departures)

        # 2. get_recent_departures
        recent_resp = None

        async def _run_recent() -> None:
            nonlocal recent_resp
            recent_resp = await service.get_recent_departures(
                db_session,
                from_station="NY",
                to_station="TR",
                window_minutes=120,
                data_sources=["NJT"],
            )

        read_rec, plan_rec = await journey_stops_partitions_read(
            db_session, _run_recent
        )
        expected_rec = _partitions_for_range(
            (now - timedelta(minutes=120)).date() - timedelta(days=1), today
        )
        assert read_rec <= expected_rec, f"Read {sorted(read_rec)}\n{plan_rec}"
        assert "journey_stops_default" not in read_rec
        assert recent_resp is not None
        assert [d.train_id for d in recent_resp.departures] == ["DP2"]

        # 3. _get_path_cutoff_time
        cutoff_res = None

        async def _run_path() -> None:
            nonlocal cutoff_res
            cutoff_res = await service._get_path_cutoff_time(
                db_session, "WTC", now, today
            )

        read_path, plan_path = await journey_stops_partitions_read(
            db_session, _run_path
        )
        expected_path = _partitions_for_range(
            today - timedelta(days=1), today + timedelta(days=1)
        )
        assert read_path <= expected_path, f"Read {sorted(read_path)}\n{plan_path}"
        assert "journey_stops_default" not in read_path
        assert cutoff_res is not None
        assert cutoff_res > now
