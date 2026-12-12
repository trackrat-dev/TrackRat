"""Real-Postgres integration tests for GTFS-RT reobservation lifecycle (issue #2088).

Verifies the #1489 invariant across LIRR, Metro-North, and Subway JIT paths
against real PostgreSQL (only the upstream feed fetch is stubbed):

1. Non-consecutive feed omissions do not accumulate to 3-strike expiry:
   2 missed cycles + 1 seen cycle + 2 missed cycles keeps the train live
   (``api_error_count`` resets to 0 on sighting).
2. A train expired mid-route after 3 missed cycles (terminal beyond
   ``UNSEEN_COMPLETION_GRACE``, so ``is_completed=False``) un-expires
   (``is_expired=False``, ``api_error_count=0``) when reobserved via
   ``collect()`` or JIT ``collect_journey_details()``.
3. A train completed-on-expiry near its terminal (``is_completed=True``,
   ``is_expired=True``, #2001) stays completed and expired on a late ghost frame.
"""

from datetime import UTC, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from trackrat.collectors.lirr.client import LirrArrival, LIRRClient
from trackrat.collectors.lirr.collector import (
    LIRRCollector,
)
from trackrat.collectors.lirr.collector import (
    _generate_train_id as lirr_train_id,
)
from trackrat.collectors.mnr.client import MnrArrival, MNRClient
from trackrat.collectors.mnr.collector import (
    MNRCollector,
)
from trackrat.collectors.mnr.collector import (
    _generate_train_id as mnr_train_id,
)
from trackrat.collectors.subway.client import SubwayArrival, SubwayClient
from trackrat.collectors.subway.collector import (
    SubwayCollector,
)
from trackrat.collectors.subway.collector import (
    _generate_train_id as subway_train_id,
)
from trackrat.models.database import TrainJourney
from trackrat.utils.time import now_et


class _StubLIRRClient(LIRRClient):
    """Feed stub returning caller-controlled LirrArrival snapshots (no HTTP)."""

    def __init__(self) -> None:
        super().__init__()
        self.arrivals: list[LirrArrival] = []

    async def get_all_arrivals(self) -> list[LirrArrival]:
        return list(self.arrivals)


class _StubMNRClient(MNRClient):
    """Feed stub returning caller-controlled MnrArrival snapshots (no HTTP)."""

    def __init__(self) -> None:
        super().__init__()
        self.arrivals: list[MnrArrival] = []

    async def get_all_arrivals(self) -> list[MnrArrival]:
        return list(self.arrivals)


class _StubSubwayClient(SubwayClient):
    """Feed stub returning caller-controlled SubwayArrival snapshots (no HTTP)."""

    def __init__(self) -> None:
        super().__init__()
        self.arrivals: list[SubwayArrival] = []
        self.feeds: set[str] = {"1234567S"}

    async def get_all_arrivals(self) -> tuple[list[SubwayArrival], set[str]]:
        return list(self.arrivals), set(self.feeds)

    async def get_feed_arrivals(self, route_id: str) -> list[SubwayArrival]:
        return list(self.arrivals)


def _lirr_trip(
    trip_id: str,
    *,
    first_stop_minutes_out: int = 20,
    terminal_minutes_out: int = 50,
    delay_seconds: int = 0,
) -> list[LirrArrival]:
    base = now_et().astimezone(UTC)
    t1 = base + timedelta(minutes=first_stop_minutes_out)
    t2 = base + timedelta(minutes=terminal_minutes_out)
    return [
        LirrArrival(
            station_code="NY",
            gtfs_stop_id="237",
            trip_id=trip_id,
            route_id="1",
            direction_id=0,
            headsign="Babylon",
            arrival_time=t1,
            departure_time=t1,
            delay_seconds=delay_seconds,
            track="18",
        ),
        LirrArrival(
            station_code="JAM",
            gtfs_stop_id="102",
            trip_id=trip_id,
            route_id="1",
            direction_id=0,
            headsign="Babylon",
            arrival_time=t2,
            departure_time=None,
            delay_seconds=delay_seconds,
            track="7",
        ),
    ]


def _mnr_trip(
    trip_id: str,
    train_number: str,
    *,
    first_stop_minutes_out: int = 20,
    terminal_minutes_out: int = 50,
    delay_seconds: int = 0,
) -> list[MnrArrival]:
    base = now_et().astimezone(UTC)
    t1 = base + timedelta(minutes=first_stop_minutes_out)
    t2 = base + timedelta(minutes=terminal_minutes_out)
    return [
        MnrArrival(
            station_code="GCT",
            gtfs_stop_id="1",
            trip_id=trip_id,
            train_number=train_number,
            route_id="1",
            direction_id=0,
            headsign="Croton-Harmon",
            arrival_time=t1,
            departure_time=t1,
            delay_seconds=delay_seconds,
            track="24",
        ),
        MnrArrival(
            station_code="HRL",
            gtfs_stop_id="4",
            trip_id=trip_id,
            train_number=train_number,
            route_id="1",
            direction_id=0,
            headsign="Croton-Harmon",
            arrival_time=t2,
            departure_time=None,
            delay_seconds=delay_seconds,
            track=None,
        ),
    ]


def _subway_trip(
    trip_id: str,
    *,
    first_stop_minutes_out: int = 15,
    terminal_minutes_out: int = 45,
) -> list[SubwayArrival]:
    base = now_et().astimezone(UTC)
    t1 = base + timedelta(minutes=first_stop_minutes_out)
    t2 = base + timedelta(minutes=terminal_minutes_out)
    return [
        SubwayArrival(
            station_code="S137",
            gtfs_stop_id="137N",
            trip_id=trip_id,
            route_id="1",
            direction_id=0,
            headsign="Van Cortlandt Park-242 St",
            arrival_time=t1,
            departure_time=t1,
            delay_seconds=0,
            track=None,
            nyct_train_id="01 1200+ 242/SFT",
            is_assigned=True,
        ),
        SubwayArrival(
            station_code="S127",
            gtfs_stop_id="127N",
            trip_id=trip_id,
            route_id="1",
            direction_id=0,
            headsign="Van Cortlandt Park-242 St",
            arrival_time=t2,
            departure_time=None,
            delay_seconds=0,
            track=None,
            nyct_train_id="01 1200+ 242/SFT",
            is_assigned=True,
        ),
    ]


async def _fetch_journey(
    db_session: AsyncSession, data_source: str, train_id: str
) -> TrainJourney:
    db_session.expunge_all()
    return (
        await db_session.execute(
            select(TrainJourney)
            .where(
                TrainJourney.data_source == data_source,
                TrainJourney.train_id == train_id,
            )
            .options(selectinload(TrainJourney.stops))
        )
    ).scalar_one()


async def _count_journeys(
    db_session: AsyncSession, data_source: str, train_id: str
) -> int:
    rows = (
        (
            await db_session.execute(
                select(TrainJourney).where(
                    TrainJourney.data_source == data_source,
                    TrainJourney.train_id == train_id,
                )
            )
        )
        .scalars()
        .all()
    )
    return len(rows)


class TestLIRRReobservationLifecycle:
    """Issue #2088 — LIRR omission strike reset and mid-route un-expiry."""

    @pytest.mark.asyncio
    async def test_lirr_non_consecutive_misses_do_not_expire(
        self, db_session: AsyncSession
    ):
        client = _StubLIRRClient()
        collector = LIRRCollector(client=client)
        target, steady = "GO2088_LIRR_101", "GO2088_LIRR_999"
        tid = lirr_train_id(target)

        # Cycle 1: discover both trips
        client.arrivals = _lirr_trip(target) + _lirr_trip(steady)
        stats = await collector.collect(db_session)
        print(f"LIRR discover: {stats}")
        assert stats["discovered"] == 2

        # Cycles 2-3: target omitted twice -> api_error_count == 2, still active
        client.arrivals = _lirr_trip(steady)
        for miss in (1, 2):
            await collector.collect(db_session)
            row = await _fetch_journey(db_session, "LIRR", tid)
            print(
                f"LIRR after miss {miss}: errors={row.api_error_count} "
                f"expired={row.is_expired}"
            )
            assert row.api_error_count == miss
            assert row.is_expired is False

        # Cycle 4: target seen again -> strike counter resets to 0
        client.arrivals = _lirr_trip(target) + _lirr_trip(steady)
        await collector.collect(db_session)
        row = await _fetch_journey(db_session, "LIRR", tid)
        print(
            f"LIRR after sighting: errors={row.api_error_count} "
            f"expired={row.is_expired}"
        )
        assert row.api_error_count == 0
        assert row.is_expired is False

        # Cycles 5-6: two more misses must NOT expire the train
        client.arrivals = _lirr_trip(steady)
        for miss in (1, 2):
            await collector.collect(db_session)
            row = await _fetch_journey(db_session, "LIRR", tid)
            print(
                f"LIRR after second miss {miss}: errors={row.api_error_count} "
                f"expired={row.is_expired}"
            )
            assert row.api_error_count == miss
            assert row.is_expired is False

    @pytest.mark.asyncio
    async def test_lirr_mid_route_expired_journey_unexpires_on_collect(
        self, db_session: AsyncSession
    ):
        client = _StubLIRRClient()
        collector = LIRRCollector(client=client)
        target, steady = "GO2088_LIRR_102", "GO2088_LIRR_998"
        tid = lirr_train_id(target)

        client.arrivals = _lirr_trip(target) + _lirr_trip(steady)
        await collector.collect(db_session)

        # 3 missed cycles expire the train mid-route (terminal 50 min out -> not completed)
        client.arrivals = _lirr_trip(steady)
        for _ in range(3):
            await collector.collect(db_session)
        expired_row = await _fetch_journey(db_session, "LIRR", tid)
        print(
            f"LIRR expired mid-route: expired={expired_row.is_expired} "
            f"completed={expired_row.is_completed} errors={expired_row.api_error_count}"
        )
        assert expired_row.is_expired is True
        assert expired_row.is_completed is False
        assert expired_row.api_error_count == 3

        # Reappearance in feed un-expires the existing row without duplicating it
        client.arrivals = _lirr_trip(target, delay_seconds=120) + _lirr_trip(steady)
        stats = await collector.collect(db_session)
        print(f"LIRR reappear collect stats: {stats}")
        reobserved = await _fetch_journey(db_session, "LIRR", tid)
        print(
            f"LIRR after reappear: expired={reobserved.is_expired} "
            f"errors={reobserved.api_error_count} updates={reobserved.update_count}"
        )
        assert stats["discovered"] == 0
        assert stats["updated"] == 2
        assert await _count_journeys(db_session, "LIRR", tid) == 1
        assert reobserved.is_expired is False
        assert reobserved.api_error_count == 0

    @pytest.mark.asyncio
    async def test_lirr_mid_route_expired_journey_unexpires_on_jit(
        self, db_session: AsyncSession
    ):
        client = _StubLIRRClient()
        collector = LIRRCollector(client=client)
        target, steady = "GO2088_LIRR_103", "GO2088_LIRR_997"
        tid = lirr_train_id(target)

        client.arrivals = _lirr_trip(target) + _lirr_trip(steady)
        await collector.collect(db_session)

        client.arrivals = _lirr_trip(steady)
        for _ in range(3):
            await collector.collect(db_session)
        expired_row = await _fetch_journey(db_session, "LIRR", tid)
        assert expired_row.is_expired is True
        assert expired_row.is_completed is False

        # JIT refresh reobserves the expired train and brings it back
        client.arrivals = _lirr_trip(target, delay_seconds=180)
        await collector.collect_journey_details(db_session, expired_row)
        await db_session.commit()

        refreshed = await _fetch_journey(db_session, "LIRR", tid)
        print(
            f"LIRR after JIT: expired={refreshed.is_expired} "
            f"errors={refreshed.api_error_count}"
        )
        assert refreshed.is_expired is False
        assert refreshed.api_error_count == 0

    @pytest.mark.asyncio
    async def test_lirr_completed_on_expiry_stays_final_on_ghost_frame(
        self, db_session: AsyncSession
    ):
        """A trip dropped near its terminal completes on expiry (#2001) and must
        not be un-expired by a late ghost frame."""
        client = _StubLIRRClient()
        collector = LIRRCollector(client=client)
        target, steady = "GO2088_LIRR_104", "GO2088_LIRR_996"
        tid = lirr_train_id(target)

        # Terminal only 2 min ahead -> inside UNSEEN_COMPLETION_GRACE (10 min)
        client.arrivals = _lirr_trip(
            target, first_stop_minutes_out=-5, terminal_minutes_out=2
        ) + _lirr_trip(steady)
        await collector.collect(db_session)

        client.arrivals = _lirr_trip(steady)
        for _ in range(3):
            await collector.collect(db_session)
        finished = await _fetch_journey(db_session, "LIRR", tid)
        print(
            f"LIRR completed on expiry: completed={finished.is_completed} "
            f"expired={finished.is_expired} errors={finished.api_error_count}"
        )
        assert finished.is_completed is True
        assert finished.is_expired is True

        # Late ghost frame must not un-expire a completed row
        client.arrivals = _lirr_trip(
            target, first_stop_minutes_out=-5, terminal_minutes_out=2
        ) + _lirr_trip(steady)
        await collector.collect(db_session)
        after_ghost = await _fetch_journey(db_session, "LIRR", tid)
        print(
            f"LIRR after ghost frame: completed={after_ghost.is_completed} "
            f"expired={after_ghost.is_expired} errors={after_ghost.api_error_count}"
        )
        assert after_ghost.is_completed is True
        assert after_ghost.is_expired is True
        assert after_ghost.api_error_count == 3


class TestMNRReobservationLifecycle:
    """Issue #2088 — MNR omission strike reset and mid-route un-expiry."""

    @pytest.mark.asyncio
    async def test_mnr_non_consecutive_misses_do_not_expire(
        self, db_session: AsyncSession
    ):
        client = _StubMNRClient()
        collector = MNRCollector(client=client)
        target_trip, target_num = "MNR_TRIP_201", "721"
        steady_trip, steady_num = "MNR_TRIP_999", "799"
        tid = mnr_train_id(target_num)

        client.arrivals = _mnr_trip(target_trip, target_num) + _mnr_trip(
            steady_trip, steady_num
        )
        stats = await collector.collect(db_session)
        print(f"MNR discover: {stats}")
        assert stats["discovered"] == 2

        # 2 missed cycles
        client.arrivals = _mnr_trip(steady_trip, steady_num)
        for miss in (1, 2):
            await collector.collect(db_session)
            row = await _fetch_journey(db_session, "MNR", tid)
            print(
                f"MNR after miss {miss}: errors={row.api_error_count} "
                f"expired={row.is_expired}"
            )
            assert row.api_error_count == miss
            assert row.is_expired is False

        # 1 seen cycle resets api_error_count to 0
        client.arrivals = _mnr_trip(target_trip, target_num) + _mnr_trip(
            steady_trip, steady_num
        )
        await collector.collect(db_session)
        row = await _fetch_journey(db_session, "MNR", tid)
        assert row.api_error_count == 0
        assert row.is_expired is False

        # 2 more missed cycles do not expire
        client.arrivals = _mnr_trip(steady_trip, steady_num)
        for miss in (1, 2):
            await collector.collect(db_session)
            row = await _fetch_journey(db_session, "MNR", tid)
            print(
                f"MNR after second miss {miss}: errors={row.api_error_count} "
                f"expired={row.is_expired}"
            )
            assert row.api_error_count == miss
            assert row.is_expired is False

    @pytest.mark.asyncio
    async def test_mnr_mid_route_expired_journey_unexpires_on_collect(
        self, db_session: AsyncSession
    ):
        client = _StubMNRClient()
        collector = MNRCollector(client=client)
        target_trip, target_num = "MNR_TRIP_202", "722"
        steady_trip, steady_num = "MNR_TRIP_998", "798"
        tid = mnr_train_id(target_num)

        client.arrivals = _mnr_trip(target_trip, target_num) + _mnr_trip(
            steady_trip, steady_num
        )
        await collector.collect(db_session)

        client.arrivals = _mnr_trip(steady_trip, steady_num)
        for _ in range(3):
            await collector.collect(db_session)
        expired_row = await _fetch_journey(db_session, "MNR", tid)
        assert expired_row.is_expired is True
        assert expired_row.is_completed is False
        assert expired_row.api_error_count == 3

        client.arrivals = _mnr_trip(
            target_trip, target_num, delay_seconds=120
        ) + _mnr_trip(steady_trip, steady_num)
        stats = await collector.collect(db_session)
        reobserved = await _fetch_journey(db_session, "MNR", tid)
        print(
            f"MNR after reappear: stats={stats} expired={reobserved.is_expired} "
            f"errors={reobserved.api_error_count}"
        )
        assert stats["discovered"] == 0
        assert stats["updated"] == 2
        assert await _count_journeys(db_session, "MNR", tid) == 1
        assert reobserved.is_expired is False
        assert reobserved.api_error_count == 0

    @pytest.mark.asyncio
    async def test_mnr_mid_route_expired_journey_unexpires_on_jit(
        self, db_session: AsyncSession
    ):
        client = _StubMNRClient()
        collector = MNRCollector(client=client)
        target_trip, target_num = "MNR_TRIP_203", "723"
        steady_trip, steady_num = "MNR_TRIP_997", "797"
        tid = mnr_train_id(target_num)

        client.arrivals = _mnr_trip(target_trip, target_num) + _mnr_trip(
            steady_trip, steady_num
        )
        await collector.collect(db_session)

        client.arrivals = _mnr_trip(steady_trip, steady_num)
        for _ in range(3):
            await collector.collect(db_session)
        expired_row = await _fetch_journey(db_session, "MNR", tid)
        assert expired_row.is_expired is True
        assert expired_row.is_completed is False

        client.arrivals = _mnr_trip(target_trip, target_num, delay_seconds=180)
        await collector.collect_journey_details(db_session, expired_row)
        await db_session.commit()

        refreshed = await _fetch_journey(db_session, "MNR", tid)
        print(
            f"MNR after JIT: expired={refreshed.is_expired} "
            f"errors={refreshed.api_error_count}"
        )
        assert refreshed.is_expired is False
        assert refreshed.api_error_count == 0


class TestSubwayJITReobservationLifecycle:
    """Issue #2088 — Subway JIT refresh un-expires a mid-route expired journey."""

    @pytest.mark.asyncio
    async def test_subway_mid_route_expired_journey_unexpires_on_jit(
        self, db_session: AsyncSession
    ):
        client = _StubSubwayClient()
        collector = SubwayCollector(client=client)
        target, steady = "091150_1..N03R", "091400_1..N03R"
        tid = subway_train_id(target, "1")

        client.arrivals = _subway_trip(target) + _subway_trip(steady)
        await collector.collect(db_session)

        # Subway expires on the second consecutive missed snapshot when its
        # feed group succeeded (#2130)
        client.arrivals = _subway_trip(steady)
        for _ in range(2):
            await collector.collect(db_session)
        expired_row = await _fetch_journey(db_session, "SUBWAY", tid)
        print(
            f"Subway expired mid-route: expired={expired_row.is_expired} "
            f"completed={expired_row.is_completed}"
        )
        assert expired_row.is_expired is True
        assert expired_row.is_completed is False

        # JIT refresh brings the train back
        client.arrivals = _subway_trip(target)
        await collector.collect_journey_details(db_session, expired_row)
        await db_session.commit()

        refreshed = await _fetch_journey(db_session, "SUBWAY", tid)
        print(
            f"Subway after JIT: expired={refreshed.is_expired} "
            f"errors={refreshed.api_error_count}"
        )
        assert refreshed.is_expired is False
        assert refreshed.api_error_count == 0
