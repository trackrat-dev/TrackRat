"""Integration tests for Live Activity JIT refresh commit visibility (#2086).

Runs ``SchedulerService.update_live_activities`` end-to-end against real
PostgreSQL with both its ``psycopg2`` ``SyncSession`` and its ``asyncpg``
``get_session()`` JIT session (plus real ``JustInTimeUpdateService``).

Only external network edges (the transit collector HTTP call and APNs) are
replaced by minimal in-process stand-ins. The collector mutates ORM rows and
calls ``session.flush()`` ONLY — never ``commit()`` — matching production
collectors so PostgreSQL ``READ COMMITTED`` visibility is exercised for real.
"""

from collections.abc import AsyncGenerator, Callable
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import sessionmaker

from tests.conftest import TEST_DATABASE_URL
from trackrat.db.engine import close_engine
from trackrat.models.database import JourneyStop, LiveActivityToken, TrainJourney
from trackrat.services.apns import ApnsSendResult
from trackrat.services.jit import JustInTimeUpdateService
from trackrat.services.scheduler import SchedulerService
from trackrat.utils.time import now_et


class _RecordingApns:
    """In-process stand-in for APNs recording update and end payloads."""

    def __init__(self) -> None:
        self.updates: list[tuple[str, dict[str, Any]]] = []
        self.ends: list[tuple[str, dict[str, Any]]] = []

    async def send_live_activity_update(
        self, push_token: str, state: dict[str, Any]
    ) -> ApnsSendResult:
        self.updates.append((push_token, state))
        return ApnsSendResult.SUCCESS

    async def send_live_activity_end(
        self, push_token: str, state: dict[str, Any]
    ) -> ApnsSendResult:
        self.ends.append((push_token, state))
        return ApnsSendResult.SUCCESS


class _FlushOnlyCollector:
    """Minimal collector that mutates a journey and calls ``flush()`` only.

    Production collectors never call ``commit()``; they rely on
    ``get_session()`` committing on ``__aexit__``.
    """

    def __init__(self, mutate: Callable[[TrainJourney], None] | None = None) -> None:
        self._mutate = mutate
        self.calls: list[str | None] = []

    async def collect_journey_details(
        self, session: AsyncSession, journey: TrainJourney
    ) -> None:
        self.calls.append(journey.train_id)
        if self._mutate is not None:
            self._mutate(journey)
        await session.flush()


@pytest.fixture
async def live_activity_sync_engine(
    db_engine: Any,
) -> AsyncGenerator[Any, None]:
    """Provide a psycopg2 engine sharing ``db_engine``'s PostgreSQL tables and
    ensure the module-global asyncpg pool is cleanly bound to this test's loop.
    """
    await close_engine()
    sync_url = TEST_DATABASE_URL.replace("+asyncpg", "+psycopg2")
    engine = create_engine(sync_url)
    try:
        yield engine
    finally:
        engine.dispose()
        await close_engine()


def _seed_journey_and_token(
    sync_engine: Any,
    *,
    train_id: str,
    data_source: str,
    origin_code: str,
    destination_code: str,
    departure_offset: timedelta,
    last_updated_offset: timedelta,
    origin_track: str | None = None,
    is_completed: bool = False,
    is_cancelled: bool = False,
    is_expired: bool = False,
    has_complete_journey: bool = True,
    track_notified_at: datetime | None = None,
) -> tuple[datetime, str]:
    """Insert a TrainJourney, two JourneyStops, and an active LiveActivityToken."""
    now = now_et()
    departure = now + departure_offset
    arrival = departure + timedelta(minutes=45)
    push_token = f"tok-{data_source.lower()}-{train_id}"

    journey = TrainJourney(
        train_id=train_id,
        journey_date=departure.date(),
        line_code="NE",
        destination=destination_code,
        origin_station_code=origin_code,
        terminal_station_code=destination_code,
        data_source=data_source,
        observation_type="OBSERVED",
        scheduled_departure=departure,
        scheduled_arrival=arrival,
        is_completed=is_completed,
        is_cancelled=is_cancelled,
        is_expired=is_expired,
        has_complete_journey=has_complete_journey,
        stops_count=2,
        last_updated_at=now - last_updated_offset,
    )
    journey.stops = [
        JourneyStop(
            station_code=origin_code,
            station_name=origin_code,
            stop_sequence=1,
            scheduled_departure=departure,
            updated_departure=departure,
            track=origin_track,
            has_departed_station=False,
        ),
        JourneyStop(
            station_code=destination_code,
            station_name=destination_code,
            stop_sequence=2,
            scheduled_arrival=arrival,
            updated_arrival=arrival,
            has_departed_station=False,
        ),
    ]
    token = LiveActivityToken(
        activity_id=f"act-{train_id}",
        push_token=push_token,
        train_number=train_id,
        origin_code=origin_code,
        destination_code=destination_code,
        data_source=data_source,
        journey_date=departure.date(),
        is_active=True,
        expires_at=now + timedelta(hours=2),
        track_notified_at=track_notified_at,
    )

    with sessionmaker(bind=sync_engine)() as session:
        session.add(journey)
        session.add(token)
        session.commit()

    return departure, push_token


def _make_scheduler(
    sync_engine: Any,
    apns: _RecordingApns,
    jit_service: JustInTimeUpdateService,
) -> SchedulerService:
    scheduler = SchedulerService(apns_service=apns)  # type: ignore[arg-type]
    scheduler._sync_engine = sync_engine
    scheduler.jit_service = jit_service
    return scheduler


@pytest.mark.asyncio
class TestLiveActivityJitRefresh:
    """Real-PostgreSQL verification of Live Activity JIT refresh semantics."""

    async def test_jit_refresh_track_and_delay_visible_in_same_tick(
        self, live_activity_sync_engine: Any
    ) -> None:
        """Issue #2086: SyncSession must re-query AFTER jit_session commits so
        track assignment and delay updates flushed by JIT reach APNs in the
        same scheduler tick rather than being delayed a full 60s cycle.
        """
        departure, push_token = _seed_journey_and_token(
            live_activity_sync_engine,
            train_id="3821",
            data_source="NJT",
            origin_code="NY",
            destination_code="TR",
            departure_offset=timedelta(minutes=20),
            last_updated_offset=timedelta(seconds=90),
            origin_track=None,
            track_notified_at=None,
        )
        delayed_departure = departure + timedelta(minutes=12)

        def assign_track_and_delay(journey: TrainJourney) -> None:
            origin = next(s for s in journey.stops if s.station_code == "NY")
            origin.track = "7"
            origin.updated_departure = delayed_departure
            origin.updated_arrival = delayed_departure
            journey.last_updated_at = now_et()

        collector = _FlushOnlyCollector(assign_track_and_delay)
        jit = JustInTimeUpdateService()
        jit._njt_collector = collector  # type: ignore[assignment]
        apns = _RecordingApns()
        scheduler = _make_scheduler(live_activity_sync_engine, apns, jit)

        await scheduler.update_live_activities()

        assert collector.calls == ["3821"]
        assert apns.ends == []
        assert len(apns.updates) == 1
        sent_token, content_state = apns.updates[0]
        assert sent_token == push_token
        assert content_state["track"] == "7"
        assert content_state["status"] == "BOARDING"
        assert (
            datetime.fromisoformat(content_state["scheduledDepartureTime"])
            == delayed_departure
        )
        assert content_state["alertMetadata"]["alert_type"] == "track_assigned"

        # Token should now be marked notified so the banner does not repeat.
        with sessionmaker(bind=live_activity_sync_engine)() as session:
            stored = session.scalar(
                select(LiveActivityToken).where(
                    LiveActivityToken.push_token == push_token
                )
            )
            assert stored is not None
            assert stored.track_notified_at is not None

    async def test_jit_refresh_completion_sends_end_in_same_tick(
        self, live_activity_sync_engine: Any
    ) -> None:
        """Issue #2086: If JIT refresh marks the journey completed, the same
        tick must send an APNs ``end`` push and deactivate the token instead of
        sending an ``update`` push and leaving the Live Activity alive.
        """
        _, push_token = _seed_journey_and_token(
            live_activity_sync_engine,
            train_id="3822",
            data_source="NJT",
            origin_code="NY",
            destination_code="TR",
            departure_offset=timedelta(minutes=-30),
            last_updated_offset=timedelta(seconds=90),
            origin_track="4",
            track_notified_at=now_et() - timedelta(minutes=35),
        )

        def mark_completed(journey: TrainJourney) -> None:
            journey.is_completed = True
            journey.last_updated_at = now_et()

        collector = _FlushOnlyCollector(mark_completed)
        jit = JustInTimeUpdateService()
        jit._njt_collector = collector  # type: ignore[assignment]
        apns = _RecordingApns()
        scheduler = _make_scheduler(live_activity_sync_engine, apns, jit)

        await scheduler.update_live_activities()

        assert collector.calls == ["3822"]
        assert apns.updates == []
        assert len(apns.ends) == 1
        sent_token, final_state = apns.ends[0]
        assert sent_token == push_token
        assert final_state["endReason"] == "completed"

        with sessionmaker(bind=live_activity_sync_engine)() as session:
            stored = session.scalar(
                select(LiveActivityToken).where(
                    LiveActivityToken.push_token == push_token
                )
            )
            assert stored is not None
            assert stored.is_active is False

    async def test_jit_refresh_cancellation_sends_end_in_same_tick(
        self, live_activity_sync_engine: Any
    ) -> None:
        """Issue #2086: A journey marked cancelled during JIT refresh also ends
        in the same tick with ``endReason == 'cancelled'``.
        """
        _, push_token = _seed_journey_and_token(
            live_activity_sync_engine,
            train_id="3823",
            data_source="NJT",
            origin_code="NY",
            destination_code="TR",
            departure_offset=timedelta(minutes=25),
            last_updated_offset=timedelta(seconds=90),
            origin_track="2",
            track_notified_at=now_et() - timedelta(minutes=5),
        )

        def mark_cancelled(journey: TrainJourney) -> None:
            journey.is_cancelled = True
            journey.last_updated_at = now_et()

        collector = _FlushOnlyCollector(mark_cancelled)
        jit = JustInTimeUpdateService()
        jit._njt_collector = collector  # type: ignore[assignment]
        apns = _RecordingApns()
        scheduler = _make_scheduler(live_activity_sync_engine, apns, jit)

        await scheduler.update_live_activities()

        assert collector.calls == ["3823"]
        assert apns.updates == []
        assert len(apns.ends) == 1
        assert apns.ends[0][0] == push_token
        assert apns.ends[0][1]["endReason"] == "cancelled"

    async def test_high_freq_source_respects_needs_refresh(
        self, live_activity_sync_engine: Any
    ) -> None:
        """Issue #2086: High-frequency collector sources (e.g. SUBWAY, 240s
        threshold) must not be force-refreshed every 60s when not in a track
        assignment window.
        """
        _seed_journey_and_token(
            live_activity_sync_engine,
            train_id="SUB1",
            data_source="SUBWAY",
            origin_code="127",
            destination_code="132",
            departure_offset=timedelta(minutes=5),
            last_updated_offset=timedelta(seconds=90),
        )

        collector = _FlushOnlyCollector()
        jit = JustInTimeUpdateService()
        jit._subway_collector = collector  # type: ignore[assignment]
        apns = _RecordingApns()
        scheduler = _make_scheduler(live_activity_sync_engine, apns, jit)

        await scheduler.update_live_activities()

        assert collector.calls == []
        assert len(apns.updates) == 1
        assert apns.ends == []

    async def test_expired_journey_not_polled_without_track_window(
        self, live_activity_sync_engine: Any
    ) -> None:
        """Issue #2086: ``is_expired=True`` journeys must not be force-polled
        when ``force_refresh_for_track`` is False.
        """
        _seed_journey_and_token(
            live_activity_sync_engine,
            train_id="A123",
            data_source="AMTRAK",
            origin_code="NYP",
            destination_code="PHL",
            departure_offset=timedelta(minutes=10),
            last_updated_offset=timedelta(minutes=5),
            is_expired=True,
        )

        collector = _FlushOnlyCollector()
        jit = JustInTimeUpdateService()
        jit._amtrak_collector = collector  # type: ignore[assignment]
        apns = _RecordingApns()
        scheduler = _make_scheduler(live_activity_sync_engine, apns, jit)

        await scheduler.update_live_activities()

        assert collector.calls == []
        assert len(apns.updates) == 1
        assert apns.ends == []

    async def test_imminent_track_window_forces_refresh_on_high_freq_source(
        self, live_activity_sync_engine: Any
    ) -> None:
        """Issue #2086: LIRR/MNR trains within 30 min of departure awaiting a
        track still force-refresh even when ``last_updated_at`` is younger than
        ``needs_refresh()``'s 240s high-frequency threshold, and deliver the
        newly assigned track in the same tick.
        """
        _, push_token = _seed_journey_and_token(
            live_activity_sync_engine,
            train_id="L701",
            data_source="LIRR",
            origin_code="NYK",
            destination_code="JAM",
            departure_offset=timedelta(minutes=15),
            last_updated_offset=timedelta(seconds=30),
            origin_track=None,
            track_notified_at=None,
        )

        def assign_track(journey: TrainJourney) -> None:
            origin = next(s for s in journey.stops if s.station_code == "NYK")
            origin.track = "14"
            journey.last_updated_at = now_et()

        collector = _FlushOnlyCollector(assign_track)
        jit = JustInTimeUpdateService()
        jit._lirr_collector = collector  # type: ignore[assignment]
        apns = _RecordingApns()
        scheduler = _make_scheduler(live_activity_sync_engine, apns, jit)

        await scheduler.update_live_activities()

        assert collector.calls == ["L701"]
        assert len(apns.updates) == 1
        assert apns.updates[0][0] == push_token
        assert apns.updates[0][1]["track"] == "14"
        assert apns.updates[0][1]["alertMetadata"]["alert_type"] == "track_assigned"

    async def test_already_completed_journey_skips_jit_refresh(
        self, live_activity_sync_engine: Any
    ) -> None:
        """A journey already marked completed before the tick goes straight to
        the ``end`` push without invoking JIT refresh (even if stale/no track).
        """
        _, push_token = _seed_journey_and_token(
            live_activity_sync_engine,
            train_id="3824",
            data_source="NJT",
            origin_code="NY",
            destination_code="TR",
            departure_offset=timedelta(minutes=10),
            last_updated_offset=timedelta(minutes=5),
            origin_track=None,
            is_completed=True,
        )

        collector = _FlushOnlyCollector()
        jit = JustInTimeUpdateService()
        jit._njt_collector = collector  # type: ignore[assignment]
        apns = _RecordingApns()
        scheduler = _make_scheduler(live_activity_sync_engine, apns, jit)

        await scheduler.update_live_activities()

        assert collector.calls == []
        assert apns.updates == []
        assert len(apns.ends) == 1
        assert apns.ends[0][0] == push_token
        assert apns.ends[0][1]["endReason"] == "completed"
