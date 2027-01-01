"""Integration tests for the JIT refresh floor and NJT lock coalescing (#2198).

Runs ``JustInTimeUpdateService.ensure_fresh_data`` against real PostgreSQL so
the advisory lock and READ COMMITTED re-read are exercised for real. Only the
upstream ``getTrainStopList`` edge is replaced, by an in-process collector that
records each call and stamps ``last_updated_at`` like the real one does.
"""

import asyncio
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.services.jit import MIN_REFRESH_AGE_SECONDS, JustInTimeUpdateService
from trackrat.utils.locks import acquire_njt_journey_lock
from trackrat.utils.time import now_et


class _RecordingCollector:
    """Stands in for the NJT collector's upstream call: records and stamps."""

    def __init__(self) -> None:
        self.calls: list[str | None] = []

    async def collect_journey_details(
        self, session: AsyncSession, journey: TrainJourney
    ) -> None:
        self.calls.append(journey.train_id)
        journey.last_updated_at = now_et()
        await session.flush()


async def _seed(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    last_updated_offset: timedelta,
    has_complete_journey: bool = True,
    is_expired: bool = False,
) -> TrainJourney:
    now = now_et()
    departure = now + timedelta(hours=1)
    journey = TrainJourney(
        train_id="3837",
        journey_date=departure.date(),
        line_code="NE",
        destination="Trenton",
        origin_station_code="NY",
        terminal_station_code="TR",
        data_source="NJT",
        observation_type="OBSERVED",
        scheduled_departure=departure,
        has_complete_journey=has_complete_journey,
        is_expired=is_expired,
        stops_count=1,
        last_updated_at=now - last_updated_offset,
    )
    journey.stops = [
        JourneyStop(
            station_code="NY",
            station_name="New York Penn Station",
            stop_sequence=1,
            scheduled_departure=departure,
        )
    ]
    async with session_maker() as session:
        session.add(journey)
        await session.commit()
    return journey


@pytest.fixture
def session_maker(db_engine: Any) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(db_engine, expire_on_commit=False, class_=AsyncSession)


@pytest.fixture
def jit_and_collector() -> tuple[JustInTimeUpdateService, _RecordingCollector]:
    jit = JustInTimeUpdateService()
    collector = _RecordingCollector()
    jit._njt_collector = collector  # type: ignore[assignment]
    return jit, collector


@pytest.mark.asyncio
class TestJitRefreshFloor:
    async def _ensure(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        jit: JustInTimeUpdateService,
        journey: TrainJourney,
        force_refresh: bool,
    ) -> TrainJourney | None:
        async with session_maker() as session:
            result = await jit.ensure_fresh_data(
                session,
                journey.train_id,
                journey.journey_date,
                force_refresh=force_refresh,
                data_source="NJT",
            )
            await session.commit()
            return result

    async def test_forced_refresh_within_floor_does_not_call_upstream(
        self, session_maker, jit_and_collector
    ) -> None:
        jit, collector = jit_and_collector
        journey = await _seed(session_maker, last_updated_offset=timedelta(seconds=3))

        await self._ensure(session_maker, jit, journey, force_refresh=True)

        print(
            f"collector calls within {MIN_REFRESH_AGE_SECONDS}s floor: {collector.calls}"
        )
        assert collector.calls == []

    async def test_forced_refresh_past_floor_calls_upstream(
        self, session_maker, jit_and_collector
    ) -> None:
        jit, collector = jit_and_collector
        journey = await _seed(
            session_maker,
            last_updated_offset=timedelta(seconds=MIN_REFRESH_AGE_SECONDS + 10),
        )

        await self._ensure(session_maker, jit, journey, force_refresh=True)

        print(f"collector calls past floor: {collector.calls}")
        assert collector.calls == ["3837"]

    async def test_forced_refresh_never_touches_expired_journey(
        self, session_maker, jit_and_collector
    ) -> None:
        jit, collector = jit_and_collector
        journey = await _seed(
            session_maker, last_updated_offset=timedelta(minutes=10), is_expired=True
        )

        await self._ensure(session_maker, jit, journey, force_refresh=True)

        print(f"collector calls for expired journey: {collector.calls}")
        assert collector.calls == []

    async def test_incomplete_journey_repeated_views_call_upstream_once(
        self, session_maker, jit_and_collector
    ) -> None:
        """A train whose stop list never completes is fetched once per floor,
        not once per request (the NJTransitNullDataError case)."""
        jit, collector = jit_and_collector
        journey = await _seed(
            session_maker,
            last_updated_offset=timedelta(minutes=5),
            has_complete_journey=False,
        )

        for _ in range(3):
            await self._ensure(session_maker, jit, journey, force_refresh=False)

        print(f"collector calls over 3 views of incomplete journey: {collector.calls}")
        assert collector.calls == ["3837"]

    async def test_concurrent_request_coalesces_behind_lock_holder(
        self, session_maker, jit_and_collector
    ) -> None:
        """A request that finds the row stale but waits on another writer's
        lock re-reads the committed row and skips the upstream call."""
        jit, collector = jit_and_collector
        journey = await _seed(session_maker, last_updated_offset=timedelta(minutes=5))

        async with session_maker() as holder:
            await acquire_njt_journey_lock(
                holder, journey.train_id, journey.journey_date
            )
            waiter = asyncio.create_task(
                self._ensure(session_maker, jit, journey, force_refresh=True)
            )
            await asyncio.sleep(0.5)
            assert not waiter.done(), "waiter should be blocked on the journey lock"
            row = await holder.scalar(
                select(TrainJourney).where(TrainJourney.id == journey.id)
            )
            assert row is not None
            row.last_updated_at = now_et()
            await holder.commit()

        result = await waiter
        print(f"collector calls after coalescing: {collector.calls}")
        assert collector.calls == []
        assert result is not None
        age = (now_et() - result.last_updated_at).total_seconds()
        print(f"returned journey age: {age:.1f}s")
        assert age < MIN_REFRESH_AGE_SECONDS
