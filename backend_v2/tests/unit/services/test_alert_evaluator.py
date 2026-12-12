"""
Tests for route alert evaluation service.

Uses real PostgreSQL via db_session fixture. APNS send calls are mocked
since we cannot hit Apple's servers in tests.
"""

import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from trackrat.api.alerts import DeviceRegisterRequest, register_device
from trackrat.config.route_topology import Route
from trackrat.models.database import (
    DeviceToken,
    JourneyStop,
    RouteAlertSubscription,
    RoutePreference,
    TrainJourney,
)
from trackrat.services.alert_evaluator import (
    _ROUTES_BY_ID,
    COOLDOWN_MINUTES,
    DELAY_THRESHOLD_MINUTES,
    FREQUENCY_FIRST_SOURCES,
    MIN_BASELINE_DAYS,
    SERVICE_ALERT_SOURCES,
    _build_alert_message,
    _build_train_alert_message,
    _compute_alert_hash,
    _compute_train_alert_hash,
    _filter_by_direction,
    _generate_digest_summary,
    _is_significantly_delayed,
    _is_within_time_window,
    _resolve_digest_endpoints,
    evaluate_morning_digests,
    evaluate_route_alerts,
    prune_stale_device_registrations,
)
from trackrat.services.apns import ApnsSendResult
from trackrat.utils.time import ET, now_et


def _make_apns(
    send_returns: ApnsSendResult = ApnsSendResult.SUCCESS,
) -> AsyncMock:
    """Create a mock APNS service that records calls.

    Returns an `ApnsSendResult` rather than a bool: every enum member is
    truthy, so a mock still returning True/False would let a bare `if sent:`
    regression pass silently (issue #1794).
    """
    apns = AsyncMock()
    apns.send_alert_notification = AsyncMock(return_value=send_returns)
    return apns


def _make_journey(
    db: AsyncSession,
    *,
    train_id: str,
    data_source: str = "NJT",
    line_code: str = "NE",
    origin: str = "NY",
    terminal: str = "TR",
    delay_minutes: int = 0,
    is_cancelled: bool = False,
    minutes_ago: int = 30,
) -> TrainJourney:
    """Create a TrainJourney record in the past hour window."""
    now = now_et()
    sched = now - timedelta(minutes=minutes_ago)
    actual = sched + timedelta(minutes=delay_minutes) if delay_minutes else sched

    journey = TrainJourney(
        train_id=train_id,
        journey_date=now.date(),
        line_code=line_code,
        line_name="Northeast Corridor",
        destination="Trenton",
        origin_station_code=origin,
        terminal_station_code=terminal,
        data_source=data_source,
        scheduled_departure=sched,
        actual_departure=actual if not is_cancelled else None,
        is_cancelled=is_cancelled,
        has_complete_journey=True,
    )
    db.add(journey)
    return journey


def _make_device_and_sub(
    db: AsyncSession,
    *,
    device_id: str = "test-device-1",
    apns_token: str = "fake-token-abc",
    data_source: str = "NJT",
    line_id: str | None = None,
    from_station: str | None = None,
    to_station: str | None = None,
    train_id: str | None = None,
    direction: str | None = None,
    active_days: int = 127,
    active_start_minutes: int | None = None,
    active_end_minutes: int | None = None,
    timezone: str | None = None,
    delay_threshold_minutes: int | None = None,
    service_threshold_pct: int | None = None,
    notify_cancellation: bool = True,
    notify_delay: bool = True,
    notify_recovery: bool = False,
    digest_time_minutes: int | None = None,
) -> tuple[DeviceToken, RouteAlertSubscription]:
    """Create a DeviceToken + RouteAlertSubscription pair."""
    device = DeviceToken(device_id=device_id, apns_token=apns_token)
    db.add(device)

    sub = RouteAlertSubscription(
        device_id=device_id,
        data_source=data_source,
        line_id=line_id,
        from_station_code=from_station,
        to_station_code=to_station,
        train_id=train_id,
        direction=direction,
        active_days=active_days,
        active_start_minutes=active_start_minutes,
        active_end_minutes=active_end_minutes,
        timezone=timezone,
        delay_threshold_minutes=delay_threshold_minutes,
        service_threshold_pct=service_threshold_pct,
        notify_cancellation=notify_cancellation,
        notify_delay=notify_delay,
        notify_recovery=notify_recovery,
        digest_time_minutes=digest_time_minutes,
    )
    db.add(sub)
    return device, sub


@pytest.mark.asyncio
class TestAlertEvaluator:
    """Tests for evaluate_route_alerts()."""

    async def test_no_subscriptions_sends_no_alerts(self, db_session: AsyncSession):
        """With zero subscriptions, zero alerts are sent."""
        apns = _make_apns()
        count = await evaluate_route_alerts(db_session, apns)
        assert count == 0
        apns.send_alert_notification.assert_not_called()

    async def test_cancellation_triggers_alert(self, db_session: AsyncSession):
        """A single cancellation should trigger an alert."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            from_station="NY",
            to_station="TR",
        )
        _make_journey(
            db_session,
            train_id="1001",
            origin="NY",
            terminal="TR",
            is_cancelled=True,
            minutes_ago=20,
        )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 1
        apns.send_alert_notification.assert_called_once()

        call_args = apns.send_alert_notification.call_args
        title = call_args.args[1]
        assert "cancelled" in title.lower(), f"Title should mention cancelled: {title}"

    async def test_delay_above_threshold_triggers_alert(self, db_session: AsyncSession):
        """When >=50% of trains are delayed 15+ min, an alert fires."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            from_station="NY",
            to_station="TR",
        )
        # 2 of 2 delayed = 100% > 50%
        _make_journey(
            db_session,
            train_id="2001",
            delay_minutes=DELAY_THRESHOLD_MINUTES,
            minutes_ago=30,
        )
        _make_journey(
            db_session,
            train_id="2002",
            delay_minutes=DELAY_THRESHOLD_MINUTES + 5,
            minutes_ago=15,
        )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 1
        apns.send_alert_notification.assert_called_once()

        call_args = apns.send_alert_notification.call_args
        assert "Delay" in call_args.args[1] or "delay" in call_args.args[1].lower()

    async def test_arrival_delay_triggers_alert_for_station_pair(
        self, db_session: AsyncSession
    ):
        """Train departs on time but arrives 20+ min late at destination → alert fires.

        This tests that station-pair subscriptions check arrival delay at the
        destination stop, not just departure delay at the origin.
        """
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            from_station="NY",
            to_station="TR",
        )
        now = now_et()
        sched = now - timedelta(minutes=30)

        # 2 of 2 trains depart on time but arrive late at TR
        for i, train_id in enumerate(["arr-late-1", "arr-late-2"]):
            journey = TrainJourney(
                train_id=train_id,
                journey_date=now.date(),
                line_code="NE",
                line_name="Northeast Corridor",
                destination="Trenton",
                origin_station_code="NY",
                terminal_station_code="TR",
                data_source="NJT",
                scheduled_departure=sched + timedelta(minutes=i * 5),
                actual_departure=sched + timedelta(minutes=i * 5),  # on-time departure
                is_cancelled=False,
                has_complete_journey=True,
            )
            db_session.add(journey)
            await db_session.flush()

            # Destination stop: scheduled arrival 60min after departure,
            # but actual arrival is 20min late
            sched_arrival = sched + timedelta(minutes=i * 5 + 60)
            stop = JourneyStop(
                journey_id=journey.id,
                journey_date=journey.journey_date,
                station_code="TR",
                station_name="Trenton",
                stop_sequence=5,
                scheduled_arrival=sched_arrival,
                actual_arrival=sched_arrival + timedelta(minutes=20),
            )
            db_session.add(stop)

        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert (
            count == 1
        ), "Expected alert when trains depart on time but arrive 20+ min late at destination"
        apns.send_alert_notification.assert_called_once()

        call_args = apns.send_alert_notification.call_args
        assert "Delay" in call_args.args[1] or "delay" in call_args.args[1].lower()
        print(f"  Arrival delay alert: {call_args.args[1]} — {call_args.args[2]}")

    async def test_delay_below_threshold_no_alert(self, db_session: AsyncSession):
        """When <50% of trains are delayed, no alert fires."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            from_station="NY",
            to_station="TR",
        )
        # 1 of 3 delayed = 33% < 50%
        _make_journey(
            db_session,
            train_id="3001",
            delay_minutes=DELAY_THRESHOLD_MINUTES + 5,
            minutes_ago=40,
        )
        _make_journey(db_session, train_id="3002", delay_minutes=0, minutes_ago=30)
        _make_journey(db_session, train_id="3003", delay_minutes=0, minutes_ago=20)
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 0
        apns.send_alert_notification.assert_not_called()

    async def test_cooldown_prevents_duplicate_alert(self, db_session: AsyncSession):
        """If last_alerted_at is within 30 min, no alert fires."""
        apns = _make_apns()
        device, sub = _make_device_and_sub(
            db_session,
            data_source="NJT",
            from_station="NY",
            to_station="TR",
        )
        # Mark as recently alerted
        sub.last_alerted_at = now_et() - timedelta(minutes=COOLDOWN_MINUTES - 5)

        _make_journey(
            db_session,
            train_id="4001",
            is_cancelled=True,
            minutes_ago=20,
        )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 0
        apns.send_alert_notification.assert_not_called()

    async def test_hash_dedup_prevents_repeat(self, db_session: AsyncSession):
        """Same alert hash should not fire again."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            from_station="NY",
            to_station="TR",
        )
        _make_journey(
            db_session,
            train_id="5001",
            is_cancelled=True,
            minutes_ago=20,
        )
        await db_session.flush()

        # First call should send
        count1 = await evaluate_route_alerts(db_session, apns)
        assert count1 == 1

        # Reset cooldown but keep hash
        result = await db_session.execute(select(RouteAlertSubscription))
        sub = result.scalar_one()
        sub.last_alerted_at = now_et() - timedelta(minutes=COOLDOWN_MINUTES + 1)
        await db_session.flush()

        apns.send_alert_notification.reset_mock()

        # Second call should be deduped
        count2 = await evaluate_route_alerts(db_session, apns)
        assert count2 == 0
        apns.send_alert_notification.assert_not_called()

    async def test_line_mode_filters_by_line_code(self, db_session: AsyncSession):
        """Line-mode subscription should only match journeys with matching line_code."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            line_id="njt-nec",  # NEC line
        )
        # NEC journey (should match)
        _make_journey(
            db_session,
            train_id="6001",
            line_code="NE",
            is_cancelled=True,
            minutes_ago=20,
        )
        # Different line (should NOT match)
        _make_journey(
            db_session,
            train_id="6002",
            line_code="RV",
            is_cancelled=True,
            minutes_ago=20,
        )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 1

        call_args = apns.send_alert_notification.call_args
        title = call_args.args[1]
        # Should mention 100% (1/1 matching train cancelled), not 50% (2 total across lines)
        assert "100% of trains cancelled" in title

    async def test_station_pair_matches_origin_destination(
        self, db_session: AsyncSession
    ):
        """Station-pair subscription should match origin/destination."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            from_station="NY",
            to_station="TR",
        )
        # Matching journey
        _make_journey(
            db_session,
            train_id="7001",
            origin="NY",
            terminal="TR",
            is_cancelled=True,
            minutes_ago=20,
        )
        # Different route (should NOT match)
        _make_journey(
            db_session,
            train_id="7002",
            origin="NP",
            terminal="AB",
            is_cancelled=True,
            minutes_ago=20,
        )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 1

    async def test_station_pair_matches_equivalent_origin_destination(
        self, db_session: AsyncSession
    ):
        """Station-pair subscriptions should honor station equivalence groups."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="PATH",
            from_station="HB",
            to_station="P33",
        )
        _make_journey(
            db_session,
            train_id="PATH_PHO_P33_1001",
            data_source="PATH",
            line_code="HOB-33",
            origin="PHO",
            terminal="P33",
            is_cancelled=True,
            minutes_ago=20,
        )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 1
        apns.send_alert_notification.assert_called_once()
        call_kwargs = apns.send_alert_notification.call_args.kwargs
        route_alert = call_kwargs["custom_data"]["route_alert"]
        assert route_alert["data_source"] == "PATH"
        assert route_alert["from_station_code"] == "HB"
        assert route_alert["to_station_code"] == "P33"

    async def test_custom_data_includes_route_alert_metadata(
        self, db_session: AsyncSession
    ):
        """Alert notification should include route_alert custom data with subscription metadata."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            from_station="NY",
            to_station="TR",
        )
        _make_journey(
            db_session,
            train_id="9001",
            origin="NY",
            terminal="TR",
            is_cancelled=True,
            minutes_ago=20,
        )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 1

        call_kwargs = apns.send_alert_notification.call_args.kwargs
        assert "custom_data" in call_kwargs
        route_alert = call_kwargs["custom_data"]["route_alert"]
        assert route_alert["data_source"] == "NJT"
        assert route_alert["from_station_code"] == "NY"
        assert route_alert["to_station_code"] == "TR"
        assert route_alert["line_id"] is None

    async def test_custom_data_includes_line_id_for_line_mode(
        self, db_session: AsyncSession
    ):
        """Line-mode subscription should include line_id in custom data."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            line_id="njt-nec",
        )
        _make_journey(
            db_session,
            train_id="9002",
            line_code="NE",
            is_cancelled=True,
            minutes_ago=20,
        )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 1

        call_kwargs = apns.send_alert_notification.call_args.kwargs
        route_alert = call_kwargs["custom_data"]["route_alert"]
        assert route_alert["data_source"] == "NJT"
        assert route_alert["line_id"] == "njt-nec"
        assert route_alert["from_station_code"] is None
        assert route_alert["to_station_code"] is None

    async def test_apns_failure_does_not_update_state(self, db_session: AsyncSession):
        """If APNS send fails, last_alerted_at should NOT be updated."""
        apns = _make_apns(send_returns=ApnsSendResult.TRANSIENT_FAILURE)
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            from_station="NY",
            to_station="TR",
        )
        _make_journey(
            db_session,
            train_id="8001",
            is_cancelled=True,
            minutes_ago=20,
        )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 0

        result = await db_session.execute(select(RouteAlertSubscription))
        sub = result.scalar_one()
        assert sub.last_alerted_at is None

    async def test_reduced_service_triggers_alert_for_realtime_source(
        self, db_session: AsyncSession
    ):
        """When train count drops below 50% of baseline, a reduced service alert fires.

        Uses a fixed time (Wednesday 2pm ET) to avoid flakiness from midnight
        crossover, DST transitions, or hour-boundary races between independent
        now_et() calls in the test helpers vs the evaluator.
        """
        # Pin time: Wednesday 2026-01-14 14:00 ET — a weekday, far from
        # midnight, no DST ambiguity (firmly EST).
        fixed_now = ET.localize(datetime(2026, 1, 14, 14, 0, 0))

        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="SUBWAY",
            from_station="A01",
            to_station="B01",
        )

        # Create baseline: 10 trains per matching weekday, spread within the
        # rolling 60-minute window the evaluator uses for both current and
        # baseline counts.
        baseline_days_added = 0
        for days_ago in range(1, 35):
            # Normalize to correct DST offset for the target date — pytz
            # timedelta arithmetic preserves the original UTC offset, so
            # replace() would keep EDT even for dates that should be EST.
            past_date = ET.normalize(fixed_now - timedelta(days=days_ago))
            # Must match weekday/weekend pattern
            if (past_date.weekday() >= 5) != (fixed_now.weekday() >= 5):
                continue
            for i in range(10):
                # Spread trains within the past 50 minutes relative to
                # fixed_now's time-of-day so they fall inside the rolling
                # 60-min window. Use ET.localize on a naive datetime to get
                # the correct UTC offset for the target date (EST vs EDT).
                pd = past_date.date()
                sched = ET.localize(
                    datetime(
                        pd.year, pd.month, pd.day, fixed_now.hour, fixed_now.minute, 0
                    )
                    - timedelta(minutes=i * 5)
                )
                journey = TrainJourney(
                    train_id=f"baseline-{days_ago}-{i}",
                    journey_date=sched.date(),
                    line_code="A",
                    line_name="A Train",
                    destination="Far Rockaway",
                    origin_station_code="A01",
                    terminal_station_code="B01",
                    data_source="SUBWAY",
                    scheduled_departure=sched,
                    actual_departure=sched,
                    is_cancelled=False,
                    has_complete_journey=True,
                )
                db_session.add(journey)
            baseline_days_added += 1
            if baseline_days_added >= MIN_BASELINE_DAYS + 1:
                break

        # Current hour: only 3 trains (30% of baseline ~10)
        for i in range(3):
            sched = fixed_now - timedelta(minutes=10 + i * 10)
            journey = TrainJourney(
                train_id=f"current-{i}",
                journey_date=fixed_now.date(),
                line_code="A",
                line_name="A Train",
                destination="Far Rockaway",
                origin_station_code="A01",
                terminal_station_code="B01",
                data_source="SUBWAY",
                scheduled_departure=sched,
                actual_departure=sched,
                is_cancelled=False,
                has_complete_journey=True,
            )
            db_session.add(journey)
        await db_session.flush()

        with patch("trackrat.services.alert_evaluator.now_et", return_value=fixed_now):
            count = await evaluate_route_alerts(db_session, apns)
        assert count == 1
        apns.send_alert_notification.assert_called_once()

        call_args = apns.send_alert_notification.call_args
        title = call_args.args[1]
        body = call_args.args[2]
        assert "Reduced service" in title or "reduced service" in title.lower()
        assert "trains running" in body.lower()
        print(f"  Alert title: {title}")
        print(f"  Alert body: {body}")

    async def test_no_reduced_service_alert_for_schedule_only_source(
        self, db_session: AsyncSession
    ):
        """PATCO (schedule-only) should not get reduced service alerts."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="PATCO",
            from_station="PA1",
            to_station="PA2",
        )
        # Only 1 train running, no baseline data
        _make_journey(
            db_session,
            train_id="patco-1",
            data_source="PATCO",
            line_code="PATCO",
            origin="PA1",
            terminal="PA2",
            delay_minutes=0,
            minutes_ago=20,
        )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 0
        apns.send_alert_notification.assert_not_called()

    async def test_no_reduced_service_when_frequency_above_threshold(
        self, db_session: AsyncSession
    ):
        """When train count is above 50% of baseline, no reduced service alert fires."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="PATH",
            from_station="WTC",
            to_station="NWK",
        )

        now = now_et()
        # Create baseline: 6 trains per comparable day within the rolling
        # 60-minute window
        baseline_days_added = 0
        for days_ago in range(1, 35):
            past_date = ET.normalize(now - timedelta(days=days_ago))
            if (past_date.weekday() >= 5) != (now.weekday() >= 5):
                continue
            for i in range(6):
                pd = past_date.date()
                sched = ET.localize(
                    datetime(pd.year, pd.month, pd.day, now.hour, now.minute, 0)
                    - timedelta(minutes=i * 10)
                )
                journey = TrainJourney(
                    train_id=f"path-base-{days_ago}-{i}",
                    journey_date=sched.date(),
                    line_code="NWK",
                    line_name="Newark-WTC",
                    destination="Newark",
                    origin_station_code="WTC",
                    terminal_station_code="NWK",
                    data_source="PATH",
                    scheduled_departure=sched,
                    actual_departure=sched,
                    is_cancelled=False,
                    has_complete_journey=True,
                )
                db_session.add(journey)
            baseline_days_added += 1
            if baseline_days_added >= MIN_BASELINE_DAYS + 1:
                break

        # Current hour: 4 trains running (67% of baseline ~6) — above 50% threshold
        for i in range(4):
            _make_journey(
                db_session,
                train_id=f"path-now-{i}",
                data_source="PATH",
                line_code="NWK",
                origin="WTC",
                terminal="NWK",
                delay_minutes=0,
                minutes_ago=10 + i * 10,
            )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 0
        apns.send_alert_notification.assert_not_called()


@pytest.mark.asyncio
class TestSystemAwareAlertPriority:
    """Tests for system-aware alert evaluation: frequency-first vs delay-first."""

    async def test_subway_delays_do_not_trigger_delay_alert(
        self, db_session: AsyncSession
    ):
        """SUBWAY (frequency-first) with 100% delayed trains should NOT get a delay alert.

        This is the core bug fix: subway users should never receive 'Delays on X'
        notifications. Only cancellation or reduced_service alerts are valid for
        frequency-first systems.
        """
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="SUBWAY",
            from_station="A01",
            to_station="B01",
        )
        # Create 3 heavily delayed trains (100% delayed — well above 50% threshold)
        for i in range(3):
            _make_journey(
                db_session,
                train_id=f"subway-delay-{i}",
                data_source="SUBWAY",
                line_code="A",
                origin="A01",
                terminal="B01",
                delay_minutes=DELAY_THRESHOLD_MINUTES + 10,
                minutes_ago=10 + i * 10,
            )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert (
            count == 0
        ), "SUBWAY should NOT get delay alerts — frequency-first systems skip delay checks"
        apns.send_alert_notification.assert_not_called()
        print("  Verified: SUBWAY with heavy delays → no alert (frequency-first)")

    async def test_path_delays_do_not_trigger_delay_alert(
        self, db_session: AsyncSession
    ):
        """PATH (frequency-first) with heavy delays should NOT get a delay alert."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="PATH",
            from_station="WTC",
            to_station="NWK",
        )
        # 2 of 2 delayed = 100%
        _make_journey(
            db_session,
            train_id="path-d1",
            data_source="PATH",
            line_code="NWK",
            origin="WTC",
            terminal="NWK",
            delay_minutes=DELAY_THRESHOLD_MINUTES + 5,
            minutes_ago=15,
        )
        _make_journey(
            db_session,
            train_id="path-d2",
            data_source="PATH",
            line_code="NWK",
            origin="WTC",
            terminal="NWK",
            delay_minutes=DELAY_THRESHOLD_MINUTES + 10,
            minutes_ago=30,
        )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert (
            count == 0
        ), "PATH should NOT get delay alerts — frequency-first systems skip delay checks"
        apns.send_alert_notification.assert_not_called()
        print("  Verified: PATH with heavy delays → no alert (frequency-first)")

    async def test_njt_reduced_frequency_does_not_trigger_alert(
        self, db_session: AsyncSession
    ):
        """NJT (delay-first) with reduced frequency should NOT get a reduced_service alert.

        Delay-first systems only check cancellations and delays, not frequency.
        """
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            from_station="NY",
            to_station="TR",
        )

        now = now_et()
        # Create baseline: 10 trains per comparable day
        baseline_days_added = 0
        for days_ago in range(1, 35):
            past_date = ET.normalize(now - timedelta(days=days_ago))
            if (past_date.weekday() >= 5) != (now.weekday() >= 5):
                continue
            for i in range(10):
                pd = past_date.date()
                sched = ET.localize(
                    datetime(pd.year, pd.month, pd.day, now.hour, now.minute, 0)
                    - timedelta(minutes=i * 5)
                )
                journey = TrainJourney(
                    train_id=f"njt-base-{days_ago}-{i}",
                    journey_date=sched.date(),
                    line_code="NE",
                    line_name="Northeast Corridor",
                    destination="Trenton",
                    origin_station_code="NY",
                    terminal_station_code="TR",
                    data_source="NJT",
                    scheduled_departure=sched,
                    actual_departure=sched,
                    is_cancelled=False,
                    has_complete_journey=True,
                )
                db_session.add(journey)
            baseline_days_added += 1
            if baseline_days_added >= MIN_BASELINE_DAYS + 1:
                break

        # Current hour: only 2 on-time trains (20% of baseline ~10)
        # This WOULD have triggered reduced_service under the old fallback logic
        for i in range(2):
            _make_journey(
                db_session,
                train_id=f"njt-now-{i}",
                data_source="NJT",
                line_code="NE",
                origin="NY",
                terminal="TR",
                delay_minutes=0,
                minutes_ago=10 + i * 20,
            )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert (
            count == 0
        ), "NJT should NOT get reduced_service alerts — delay-first systems skip frequency checks"
        apns.send_alert_notification.assert_not_called()
        print("  Verified: NJT with reduced frequency → no alert (delay-first)")

    async def test_subway_cancellation_still_triggers(self, db_session: AsyncSession):
        """Cancellations are universal — SUBWAY cancellation should still alert."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="SUBWAY",
            from_station="A01",
            to_station="B01",
        )
        _make_journey(
            db_session,
            train_id="subway-cancel-1",
            data_source="SUBWAY",
            line_code="A",
            origin="A01",
            terminal="B01",
            is_cancelled=True,
            minutes_ago=20,
        )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 1
        apns.send_alert_notification.assert_called_once()

        call_args = apns.send_alert_notification.call_args
        title = call_args.args[1]
        assert "cancelled" in title.lower(), f"Title should mention cancelled: {title}"
        assert "SUBWAY" in title
        print(f"  Verified: SUBWAY cancellation fires correctly — {title}")

    async def test_frequency_first_sources_constant(self):
        """FREQUENCY_FIRST_SOURCES should match iOS preferredHighlightMode == .health.

        SEPTA Metro (subway + trolley) is frequency-first like the other rapid-transit
        systems; SEPTA Regional Rail is NOT — it is a delay-first commuter railroad and
        must stay out of this set.
        """
        assert FREQUENCY_FIRST_SOURCES == {
            "SUBWAY",
            "PATH",
            "PATCO",
            "WMATA",
            "BART",
            "SEPTA_METRO",
        }
        assert "SEPTA_METRO" in FREQUENCY_FIRST_SOURCES
        assert "SEPTA_RR" not in FREQUENCY_FIRST_SOURCES
        # Verify no overlap: frequency-first should not include delay-first systems
        delay_first = {"NJT", "AMTRAK", "LIRR", "MNR", "SEPTA_RR"}
        assert FREQUENCY_FIRST_SOURCES.isdisjoint(
            delay_first
        ), "Frequency-first and delay-first sets must not overlap"
        print(f"  FREQUENCY_FIRST_SOURCES = {FREQUENCY_FIRST_SOURCES}")
        print(f"  Delay-first systems = {delay_first}")

    async def test_service_alert_sources_cover_collected_feeds(self):
        """SERVICE_ALERT_SOURCES must include every source the collector upserts.

        The evaluator only loads and notifies on service alerts whose data_source
        is in SERVICE_ALERT_SOURCES (see evaluate_planned_work_alerts). If a source
        is collected into the service_alerts table but missing here, its planned-
        work / service-change notifications silently never fire. SEPTA_RR and
        SEPTA_METRO are the regression guard: their feeds are collected in
        collectors/service_alerts.py (SEPTA_ALERT_FEEDS), so subscribers must be
        eligible for their alerts.
        """
        from trackrat.collectors.service_alerts import (
            MTA_ALERT_FEEDS,
            SEPTA_ALERT_FEEDS,
        )

        # Every GTFS-RT feed the collector upserts (MTA + SEPTA) plus NJT must be
        # notifiable. (WMATA alerts are also collected but WMATA is a disabled
        # source, so it is intentionally not in this notification allow-list.)
        expected = set(MTA_ALERT_FEEDS) | set(SEPTA_ALERT_FEEDS) | {"NJT"}
        missing = expected - SERVICE_ALERT_SOURCES
        assert not missing, (
            f"Collected alert sources missing from SERVICE_ALERT_SOURCES: {missing}. "
            f"Their planned-work notifications will never fire."
        )
        assert {"SEPTA_RR", "SEPTA_METRO"} <= SERVICE_ALERT_SOURCES
        print(f"  SERVICE_ALERT_SOURCES = {SERVICE_ALERT_SOURCES}")


class TestIsSignificantlyDelayed:
    """Tests for _is_significantly_delayed helper."""

    def test_departure_delay_above_threshold(self):
        """Departure delay >= 15 min → delayed."""
        now = now_et()
        journey = TrainJourney(
            train_id="100",
            journey_date=now.date(),
            line_code="NE",
            line_name="NEC",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            data_source="NJT",
            scheduled_departure=now - timedelta(minutes=45),
            actual_departure=now - timedelta(minutes=30),  # 15 min late
            has_complete_journey=True,
        )
        assert _is_significantly_delayed(journey) is True

    def test_departure_delay_below_threshold(self):
        """Departure delay < 15 min → not delayed."""
        now = now_et()
        journey = TrainJourney(
            train_id="101",
            journey_date=now.date(),
            line_code="NE",
            line_name="NEC",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            data_source="NJT",
            scheduled_departure=now - timedelta(minutes=40),
            actual_departure=now - timedelta(minutes=30),  # 10 min late
            has_complete_journey=True,
        )
        assert _is_significantly_delayed(journey) is False

    def test_arrival_delay_at_destination_stop(self):
        """On-time departure but late arrival at to_station → delayed."""
        now = now_et()
        journey = TrainJourney(
            train_id="102",
            journey_date=now.date(),
            line_code="NE",
            line_name="NEC",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            data_source="NJT",
            scheduled_departure=now - timedelta(minutes=60),
            actual_departure=now - timedelta(minutes=60),  # on-time departure
            has_complete_journey=True,
        )
        sched_arr = now - timedelta(minutes=10)
        stop = JourneyStop(
            journey_id=1,
            station_code="TR",
            station_name="Trenton",
            stop_sequence=5,
            scheduled_arrival=sched_arr,
            actual_arrival=sched_arr + timedelta(minutes=20),  # 20 min late arrival
        )
        journey.stops = [stop]

        # Without to_station_code: departure is on time → not delayed
        assert _is_significantly_delayed(journey) is False
        # With to_station_code: arrival is 20 min late → delayed
        assert _is_significantly_delayed(journey, to_station_code="TR") is True

    def test_arrival_delay_ignored_for_wrong_station(self):
        """Arrival delay at a non-destination station is not checked."""
        now = now_et()
        journey = TrainJourney(
            train_id="103",
            journey_date=now.date(),
            line_code="NE",
            line_name="NEC",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            data_source="NJT",
            scheduled_departure=now - timedelta(minutes=60),
            actual_departure=now - timedelta(minutes=60),  # on-time departure
            has_complete_journey=True,
        )
        sched_arr = now - timedelta(minutes=30)
        stop = JourneyStop(
            journey_id=1,
            station_code="NP",  # Newark, not Trenton
            station_name="Newark Penn",
            stop_sequence=2,
            scheduled_arrival=sched_arr,
            actual_arrival=sched_arr + timedelta(minutes=25),  # 25 min late at NP
        )
        journey.stops = [stop]

        # Checking arrival at TR, but only NP stop exists → not delayed
        assert _is_significantly_delayed(journey, to_station_code="TR") is False

    def test_no_actual_times_not_delayed(self):
        """Missing actual departure/arrival → not delayed."""
        now = now_et()
        journey = TrainJourney(
            train_id="104",
            journey_date=now.date(),
            line_code="NE",
            line_name="NEC",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            data_source="NJT",
            scheduled_departure=now - timedelta(minutes=60),
            actual_departure=None,
            has_complete_journey=False,
        )
        assert _is_significantly_delayed(journey) is False


class TestAlertHelpers:
    """Tests for alert evaluator helper functions."""

    def test_build_alert_message_reduced_service(self):
        """reduced_service alert message includes train count and frequency info."""
        sub = RouteAlertSubscription(
            device_id="test",
            data_source="SUBWAY",
            from_station_code="A01",
            to_station_code="B01",
        )
        title, body = _build_alert_message(
            sub, "reduced_service", 0, 0, 5, frequency_factor=0.3
        )
        assert "Reduced service" in title
        assert "SUBWAY" in title
        assert "trains running" in body
        assert "30%" in body
        print(f"  Title: {title}")
        print(f"  Body: {body}")

    def test_build_alert_message_cancellation(self):
        """Cancellation alerts still work correctly with frequency_factor."""
        sub = RouteAlertSubscription(
            device_id="test",
            data_source="NJT",
            line_id="njt-nec",
        )
        title, body = _build_alert_message(
            sub, "cancellation", 2, 0, 10, frequency_factor=None
        )
        assert "20% of trains cancelled" in title
        assert "Over the past hour" in body
        print(f"  Title: {title}")
        print(f"  Body: {body}")

    def test_compute_alert_hash_includes_frequency(self):
        """Hash should differ based on frequency_factor."""
        hash1 = _compute_alert_hash("reduced_service", 0, 0, 5, frequency_factor=0.3)
        hash2 = _compute_alert_hash("reduced_service", 0, 0, 5, frequency_factor=0.4)
        hash3 = _compute_alert_hash("reduced_service", 0, 0, 5, frequency_factor=None)
        assert (
            hash1 != hash2
        ), "Different frequency factors should produce different hashes"
        assert hash1 != hash3, "None vs 0.3 should produce different hashes"

    def test_compute_alert_hash_rounds_frequency(self):
        """Tiny frequency differences should produce the same hash (rounded to 1 decimal)."""
        hash1 = _compute_alert_hash("reduced_service", 0, 0, 5, frequency_factor=0.31)
        hash2 = _compute_alert_hash("reduced_service", 0, 0, 5, frequency_factor=0.34)
        assert hash1 == hash2, "0.31 and 0.34 both round to 0.3"

    def test_build_train_alert_message_cancellation(self):
        """Train cancellation alert message includes train ID and route."""
        sub = RouteAlertSubscription(
            device_id="test",
            data_source="NJT",
            train_id="3254",
        )
        journey = TrainJourney(
            train_id="3254",
            journey_date=now_et().date(),
            line_code="NE",
            line_name="Northeast Corridor",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            data_source="NJT",
            scheduled_departure=now_et(),
            is_cancelled=True,
            has_complete_journey=True,
        )
        title, body = _build_train_alert_message(sub, journey, "cancellation", 0)
        assert "3254" in title
        assert "Cancelled" in title
        assert "NJT" in title
        assert "NY → TR" in body
        print(f"  Title: {title}")
        print(f"  Body: {body}")

    def test_build_train_alert_message_delay(self):
        """Train delay alert message includes delay minutes."""
        sub = RouteAlertSubscription(
            device_id="test",
            data_source="NJT",
            train_id="3254",
        )
        now = now_et()
        journey = TrainJourney(
            train_id="3254",
            journey_date=now.date(),
            line_code="NE",
            line_name="Northeast Corridor",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            data_source="NJT",
            scheduled_departure=now - timedelta(minutes=40),
            actual_departure=now - timedelta(minutes=20),
            is_cancelled=False,
            has_complete_journey=True,
        )
        title, body = _build_train_alert_message(sub, journey, "delay", 20)
        assert "Delayed" in title
        assert "3254" in title
        assert "20 minutes" in body
        print(f"  Title: {title}")
        print(f"  Body: {body}")

    def test_compute_train_alert_hash_buckets_delay(self):
        """Train alert hash buckets delay to nearest 5 minutes."""
        hash1 = _compute_train_alert_hash("3254", "delay", 17)
        hash2 = _compute_train_alert_hash("3254", "delay", 18)
        hash3 = _compute_train_alert_hash("3254", "delay", 22)
        assert hash1 == hash2, "17 and 18 both bucket to 15"
        assert hash1 != hash3, "15 bucket != 20 bucket"

    def test_compute_train_alert_hash_differs_by_type(self):
        """Cancellation and delay produce different hashes."""
        hash_cancel = _compute_train_alert_hash("3254", "cancellation", 0)
        hash_delay = _compute_train_alert_hash("3254", "delay", 15)
        assert hash_cancel != hash_delay


@pytest.mark.asyncio
class TestTrainSubscriptionAlerts:
    """Tests for train_id subscription evaluation."""

    async def test_cancelled_train_triggers_alert(self, db_session: AsyncSession):
        """A cancelled train matching a train_id subscription should alert."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            train_id="3254",
            active_days=127,
        )
        _make_journey(
            db_session,
            train_id="3254",
            origin="NY",
            terminal="TR",
            is_cancelled=True,
            minutes_ago=20,
        )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 1
        apns.send_alert_notification.assert_called_once()

        call_args = apns.send_alert_notification.call_args
        title = call_args.args[1]
        body = call_args.args[2]
        assert "3254" in title
        assert "Cancelled" in title
        print(f"  Title: {title}")
        print(f"  Body: {body}")

    async def test_delayed_train_triggers_alert(self, db_session: AsyncSession):
        """A significantly delayed train matching a train_id subscription should alert."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            train_id="3254",
            active_days=127,
        )
        _make_journey(
            db_session,
            train_id="3254",
            origin="NY",
            terminal="TR",
            delay_minutes=DELAY_THRESHOLD_MINUTES + 5,
            minutes_ago=20,
        )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 1
        apns.send_alert_notification.assert_called_once()

        call_args = apns.send_alert_notification.call_args
        title = call_args.args[1]
        body = call_args.args[2]
        assert "3254" in title
        assert "Delayed" in title
        assert "20 minutes" in body
        print(f"  Title: {title}")
        print(f"  Body: {body}")

    async def test_on_time_train_no_alert(self, db_session: AsyncSession):
        """An on-time train should NOT trigger an alert."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            train_id="3254",
            active_days=127,
        )
        _make_journey(
            db_session,
            train_id="3254",
            origin="NY",
            terminal="TR",
            delay_minutes=0,
            minutes_ago=20,
        )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 0
        apns.send_alert_notification.assert_not_called()

    async def test_no_journey_today_no_alert(self, db_session: AsyncSession):
        """If the train hasn't appeared today, no alert is sent."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            train_id="3254",
            active_days=127,
        )
        # No journey created for this train
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 0
        apns.send_alert_notification.assert_not_called()

    async def test_different_train_id_no_alert(self, db_session: AsyncSession):
        """A cancelled train with a different ID should NOT alert."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            train_id="3254",
            active_days=127,
        )
        _make_journey(
            db_session,
            train_id="9999",
            origin="NY",
            terminal="TR",
            is_cancelled=True,
            minutes_ago=20,
        )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 0
        apns.send_alert_notification.assert_not_called()

    async def test_active_days_skips_weekend(self, db_session: AsyncSession):
        """active_days=31 (Mon-Fri) should NOT fire on a Saturday."""
        apns = _make_apns()
        # Saturday 2026-02-21 10:00 ET
        fake_saturday = datetime(2026, 2, 21, 10, 0, 0)
        assert fake_saturday.weekday() == 5, "Sanity check: 2026-02-21 is Saturday"

        _make_device_and_sub(
            db_session,
            data_source="NJT",
            train_id="3254",
            active_days=31,  # Mon-Fri only
        )
        # Create journey with times relative to fake_saturday
        sched = fake_saturday - timedelta(minutes=20)
        journey = TrainJourney(
            train_id="3254",
            journey_date=fake_saturday.date(),
            line_code="NE",
            line_name="Northeast Corridor",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            data_source="NJT",
            scheduled_departure=sched,
            actual_departure=None,
            is_cancelled=True,
            has_complete_journey=True,
        )
        db_session.add(journey)
        await db_session.flush()

        with patch(
            "trackrat.services.alert_evaluator.now_et", return_value=fake_saturday
        ):
            count = await evaluate_route_alerts(db_session, apns)
        assert count == 0, "active_days=31 should suppress alerts on weekends"
        apns.send_alert_notification.assert_not_called()
        print("  Verified: weekend skip works with active_days bitmask")

    async def test_active_days_fires_on_weekday(self, db_session: AsyncSession):
        """active_days=31 (Mon-Fri) should fire on a Wednesday."""
        apns = _make_apns()
        # Wednesday 2026-02-18 10:00 ET
        fake_wednesday = datetime(2026, 2, 18, 10, 0, 0)
        assert fake_wednesday.weekday() == 2, "Sanity check: 2026-02-18 is Wednesday"

        _make_device_and_sub(
            db_session,
            data_source="NJT",
            train_id="3254",
            active_days=31,  # Mon-Fri only
        )
        sched = fake_wednesday - timedelta(minutes=20)
        journey = TrainJourney(
            train_id="3254",
            journey_date=fake_wednesday.date(),
            line_code="NE",
            line_name="Northeast Corridor",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            data_source="NJT",
            scheduled_departure=sched,
            actual_departure=None,
            is_cancelled=True,
            has_complete_journey=True,
        )
        db_session.add(journey)
        await db_session.flush()

        with patch(
            "trackrat.services.alert_evaluator.now_et", return_value=fake_wednesday
        ):
            count = await evaluate_route_alerts(db_session, apns)
        assert count == 1, "active_days=31 should fire on weekdays"
        apns.send_alert_notification.assert_called_once()
        print("  Verified: weekday alert fires with active_days bitmask")

    async def test_active_days_individual_day_selection(self, db_session: AsyncSession):
        """active_days with only Mon+Wed+Fri (1+4+16=21) should skip Tuesday."""
        apns = _make_apns()
        # Tuesday 2026-02-17 10:00 ET
        fake_tuesday = datetime(2026, 2, 17, 10, 0, 0)
        assert fake_tuesday.weekday() == 1, "Sanity check: 2026-02-17 is Tuesday"

        _make_device_and_sub(
            db_session,
            data_source="NJT",
            train_id="3254",
            active_days=21,  # Mon=1 + Wed=4 + Fri=16
        )
        sched = fake_tuesday - timedelta(minutes=20)
        journey = TrainJourney(
            train_id="3254",
            journey_date=fake_tuesday.date(),
            line_code="NE",
            line_name="Northeast Corridor",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            data_source="NJT",
            scheduled_departure=sched,
            actual_departure=None,
            is_cancelled=True,
            has_complete_journey=True,
        )
        db_session.add(journey)
        await db_session.flush()

        with patch(
            "trackrat.services.alert_evaluator.now_et", return_value=fake_tuesday
        ):
            count = await evaluate_route_alerts(db_session, apns)
        assert count == 0, "active_days=21 (MWF) should skip Tuesday"
        apns.send_alert_notification.assert_not_called()
        print("  Verified: individual day selection works")

    async def test_train_alert_cooldown(self, db_session: AsyncSession):
        """Train alerts respect the cooldown period."""
        apns = _make_apns()
        device, sub = _make_device_and_sub(
            db_session,
            data_source="NJT",
            train_id="3254",
            active_days=127,
        )
        sub.last_alerted_at = now_et() - timedelta(minutes=COOLDOWN_MINUTES - 5)

        _make_journey(
            db_session,
            train_id="3254",
            origin="NY",
            terminal="TR",
            is_cancelled=True,
            minutes_ago=20,
        )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 0
        apns.send_alert_notification.assert_not_called()

    async def test_train_alert_dedup(self, db_session: AsyncSession):
        """Same train alert hash should not fire twice."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            train_id="3254",
            active_days=127,
        )
        _make_journey(
            db_session,
            train_id="3254",
            origin="NY",
            terminal="TR",
            is_cancelled=True,
            minutes_ago=20,
        )
        await db_session.flush()

        # First call should send
        count1 = await evaluate_route_alerts(db_session, apns)
        assert count1 == 1

        # Reset cooldown but keep hash
        result = await db_session.execute(select(RouteAlertSubscription))
        sub = result.scalar_one()
        sub.last_alerted_at = now_et() - timedelta(minutes=COOLDOWN_MINUTES + 1)
        await db_session.flush()

        apns.send_alert_notification.reset_mock()

        # Second call should be deduped
        count2 = await evaluate_route_alerts(db_session, apns)
        assert count2 == 0
        apns.send_alert_notification.assert_not_called()

    async def test_train_alert_custom_data_includes_train_id(
        self, db_session: AsyncSession
    ):
        """Train alert notification should include train_id in custom data."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            train_id="3254",
            active_days=127,
        )
        _make_journey(
            db_session,
            train_id="3254",
            origin="NY",
            terminal="TR",
            is_cancelled=True,
            minutes_ago=20,
        )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 1

        call_kwargs = apns.send_alert_notification.call_args.kwargs
        assert "custom_data" in call_kwargs
        route_alert = call_kwargs["custom_data"]["route_alert"]
        assert route_alert["data_source"] == "NJT"
        assert route_alert["train_id"] == "3254"
        assert route_alert["line_id"] is None
        assert route_alert["from_station_code"] is None
        print(f"  Custom data: {route_alert}")


# ---------------------------------------------------------------------------
# Direction filtering
# ---------------------------------------------------------------------------

# Build a small test route for direction tests
_TEST_ROUTE = Route(
    id="test-route",
    name="Test Route",
    data_source="TEST",
    line_codes=frozenset({"TE"}),
    stations=("A", "B", "C", "D", "E"),
)


class TestFilterByDirection:
    """Unit tests for _filter_by_direction()."""

    def _journey(self, origin: str, terminal: str) -> TrainJourney:
        """Create a minimal TrainJourney with just origin/terminal."""
        now = now_et()
        return TrainJourney(
            train_id="T1",
            journey_date=now.date(),
            line_code="TE",
            line_name="Test Route",
            destination=terminal,
            origin_station_code=origin,
            terminal_station_code=terminal,
            data_source="TEST",
            scheduled_departure=now,
            has_complete_journey=True,
        )

    def test_forward_direction_keeps_forward_trains(self):
        """Direction = last station should keep only forward-traveling trains."""
        forward = self._journey("A", "E")
        reverse = self._journey("E", "A")
        mid_forward = self._journey("B", "D")

        result = _filter_by_direction([forward, reverse, mid_forward], _TEST_ROUTE, "E")
        origins = [(j.origin_station_code, j.terminal_station_code) for j in result]
        assert ("A", "E") in origins
        assert ("B", "D") in origins
        assert ("E", "A") not in origins
        print(f"  Forward filter kept {len(result)} of 3 journeys: {origins}")

    def test_reverse_direction_keeps_reverse_trains(self):
        """Direction = first station should keep only reverse-traveling trains."""
        forward = self._journey("A", "E")
        reverse = self._journey("E", "A")
        mid_reverse = self._journey("D", "B")

        result = _filter_by_direction([forward, reverse, mid_reverse], _TEST_ROUTE, "A")
        origins = [(j.origin_station_code, j.terminal_station_code) for j in result]
        assert ("E", "A") in origins
        assert ("D", "B") in origins
        assert ("A", "E") not in origins
        print(f"  Reverse filter kept {len(result)} of 3 journeys: {origins}")

    def test_short_turn_trains_included(self):
        """A train that doesn't go to the terminus but travels the right direction is kept."""
        short_forward = self._journey("A", "C")  # doesn't reach E but heads toward it
        result = _filter_by_direction([short_forward], _TEST_ROUTE, "E")
        assert len(result) == 1
        print(f"  Short-turn train A->C kept for direction E")

    def test_unknown_direction_returns_all(self):
        """If direction station is not in the route, return all journeys unfiltered."""
        j = self._journey("A", "E")
        result = _filter_by_direction([j], _TEST_ROUTE, "Z")
        assert len(result) == 1
        print(f"  Unknown direction 'Z' returned all journeys")

    def test_off_route_trains_excluded(self):
        """Trains with stations not on the route are excluded."""
        off_route = self._journey("X", "Y")
        on_route = self._journey("A", "E")
        result = _filter_by_direction([off_route, on_route], _TEST_ROUTE, "E")
        assert len(result) == 1
        assert result[0].origin_station_code == "A"
        print(f"  Off-route train excluded, on-route kept")

    def test_empty_input_returns_empty(self):
        """Empty journey list returns empty."""
        result = _filter_by_direction([], _TEST_ROUTE, "E")
        assert result == []


@pytest.mark.asyncio
class TestDirectionalAlertEvaluation:
    """Integration tests for directional line subscriptions."""

    async def test_direction_filters_line_alert_to_one_direction(
        self, db_session: AsyncSession
    ):
        """A line sub with direction=TR should only alert on NY->TR trains, not TR->NY."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            line_id="njt-nec",
            direction="TR",  # toward Trenton
        )
        # 2 delayed southbound trains (NY->TR direction)
        for i in range(2):
            _make_journey(
                db_session,
                train_id=f"south-{i}",
                origin="NY",
                terminal="TR",
                delay_minutes=DELAY_THRESHOLD_MINUTES + 5,
                minutes_ago=30 + i * 5,
            )
        # 2 on-time northbound trains (TR->NY direction — should be filtered out)
        for i in range(2):
            _make_journey(
                db_session,
                train_id=f"north-{i}",
                origin="TR",
                terminal="NY",
                delay_minutes=0,
                minutes_ago=30 + i * 5,
            )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 1, "Should alert: 2/2 southbound trains delayed (100% >= 50%)"
        apns.send_alert_notification.assert_called_once()

        call_args = apns.send_alert_notification.call_args
        title = call_args.args[1]
        body = call_args.args[2]
        assert "delayed" in title.lower(), f"Title should mention delayed: {title}"
        assert "toward" in body.lower(), f"Body should mention direction: {body}"
        print(f"  Title: {title}")
        print(f"  Body: {body}")

    async def test_no_direction_includes_both_directions(
        self, db_session: AsyncSession
    ):
        """A line sub with direction=None evaluates trains in both directions."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            device_id="dev-no-dir",
            data_source="NJT",
            line_id="njt-nec",
            direction=None,  # both directions
        )
        # 2 delayed southbound + 2 on-time northbound = 50% delayed overall
        for i in range(2):
            _make_journey(
                db_session,
                train_id=f"south-d-{i}",
                origin="NY",
                terminal="TR",
                delay_minutes=DELAY_THRESHOLD_MINUTES + 5,
                minutes_ago=30 + i * 5,
            )
        for i in range(2):
            _make_journey(
                db_session,
                train_id=f"north-d-{i}",
                origin="TR",
                terminal="NY",
                delay_minutes=0,
                minutes_ago=30 + i * 5,
            )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 1, "Should alert: 2/4 = 50% delayed (meets threshold)"

    async def test_direction_filters_prevent_false_alert(
        self, db_session: AsyncSession
    ):
        """Direction filtering should prevent alert when opposite direction is fine."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            device_id="dev-no-alert",
            data_source="NJT",
            line_id="njt-nec",
            direction="NY",  # toward NY Penn — northbound
        )
        # Southbound trains are delayed (wrong direction for this sub)
        for i in range(4):
            _make_journey(
                db_session,
                train_id=f"south-e-{i}",
                origin="NY",
                terminal="TR",
                delay_minutes=DELAY_THRESHOLD_MINUTES + 5,
                minutes_ago=30 + i * 5,
            )
        # Northbound trains are on time (the direction we're watching)
        for i in range(4):
            _make_journey(
                db_session,
                train_id=f"north-e-{i}",
                origin="TR",
                terminal="NY",
                delay_minutes=0,
                minutes_ago=30 + i * 5,
            )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 0, "Should NOT alert: northbound trains are all on time"
        apns.send_alert_notification.assert_not_called()
        print("  Verified: direction filter prevented false alert")

    async def test_direction_included_in_custom_data(self, db_session: AsyncSession):
        """APNS custom data should include the direction field."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            device_id="dev-custom",
            data_source="NJT",
            line_id="njt-nec",
            direction="TR",
        )
        # Enough delayed trains to trigger
        for i in range(3):
            _make_journey(
                db_session,
                train_id=f"south-c-{i}",
                origin="NY",
                terminal="TR",
                delay_minutes=DELAY_THRESHOLD_MINUTES + 5,
                minutes_ago=30 + i * 5,
            )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 1

        call_kwargs = apns.send_alert_notification.call_args.kwargs
        route_alert = call_kwargs["custom_data"]["route_alert"]
        assert route_alert["direction"] == "TR"
        assert route_alert["line_id"] == "njt-nec"
        print(f"  Custom data includes direction: {route_alert}")


class TestDirectionalAlertMessage:
    """Tests for direction in alert message formatting."""

    def test_build_alert_message_with_direction(self):
        """Alert message body should include 'toward <station name>' when direction is set."""
        sub = RouteAlertSubscription(
            device_id="test",
            data_source="NJT",
            line_id="njt-nec",
            direction="TR",
        )
        title, body = _build_alert_message(sub, "delay", 0, 3, 4)
        assert "75% of trains delayed" in title
        assert "toward" in body.lower()
        assert "Trenton" in body or "TR" in body
        print(f"  Title with direction: {title}")
        print(f"  Body: {body}")

    def test_build_alert_message_without_direction(self):
        """Alert message body should show route name without direction."""
        sub = RouteAlertSubscription(
            device_id="test",
            data_source="NJT",
            line_id="njt-nec",
        )
        title, body = _build_alert_message(sub, "delay", 0, 3, 4)
        assert "toward" not in body.lower()
        assert "Northeast Corridor" in body
        print(f"  Title without direction: {title}")
        print(f"  Body: {body}")

    def test_build_alert_message_custom_delay_threshold(self):
        """Alert message title shows percentage of delayed trains."""
        sub = RouteAlertSubscription(
            device_id="test",
            data_source="NJT",
            line_id="njt-nec",
        )
        title, body = _build_alert_message(sub, "delay", 0, 3, 4, delay_threshold=5)
        assert "75% of trains delayed" in title
        assert "Over the past hour" in body
        print(f"  Title: {title}")
        print(f"  Body: {body}")


class TestTimeWindow:
    """Tests for _is_within_time_window."""

    def test_no_time_window_configured(self):
        """Should return True when no time window is set."""
        sub = RouteAlertSubscription(
            device_id="test",
            data_source="NJT",
            line_id="njt-nec",
        )
        assert _is_within_time_window(sub, datetime(2026, 3, 10, 12, 0)) is True

    def test_within_normal_window(self):
        """Should return True when current time is inside the window."""
        sub = RouteAlertSubscription(
            device_id="test",
            data_source="NJT",
            line_id="njt-nec",
            active_start_minutes=360,  # 6:00 AM
            active_end_minutes=600,  # 10:00 AM
            timezone="America/New_York",
        )
        # 8:00 AM ET — must be timezone-aware so astimezone() converts correctly
        et = ZoneInfo("America/New_York")
        result = _is_within_time_window(sub, datetime(2026, 3, 10, 8, 0, tzinfo=et))
        assert result is True
        print("  Verified: 8:00 AM is within 6:00-10:00 AM window")

    def test_outside_normal_window(self):
        """Should return False when current time is outside the window."""
        sub = RouteAlertSubscription(
            device_id="test",
            data_source="NJT",
            line_id="njt-nec",
            active_start_minutes=360,  # 6:00 AM
            active_end_minutes=600,  # 10:00 AM
            timezone="America/New_York",
        )
        # 2:00 PM ET — outside 6:00-10:00 AM window
        et = ZoneInfo("America/New_York")
        result = _is_within_time_window(sub, datetime(2026, 3, 10, 14, 0, tzinfo=et))
        assert result is False
        print("  Verified: 2:00 PM is outside 6:00-10:00 AM window")

    def test_midnight_wrap_window(self):
        """Should handle windows that wrap midnight (e.g., 10 PM to 6 AM)."""
        sub = RouteAlertSubscription(
            device_id="test",
            data_source="NJT",
            line_id="njt-nec",
            active_start_minutes=1320,  # 10:00 PM
            active_end_minutes=360,  # 6:00 AM
            timezone="America/New_York",
        )
        # 11:00 PM ET — inside 10:00 PM to 6:00 AM wrap window
        et = ZoneInfo("America/New_York")
        result = _is_within_time_window(sub, datetime(2026, 3, 10, 23, 0, tzinfo=et))
        assert result is True
        print("  Verified: 11:00 PM is within 10:00 PM-6:00 AM wrap window")

    def test_invalid_timezone_returns_true(self):
        """Invalid timezone should treat as always active."""
        sub = RouteAlertSubscription(
            device_id="test",
            data_source="NJT",
            line_id="njt-nec",
            active_start_minutes=360,
            active_end_minutes=600,
            timezone="Invalid/Timezone",
        )
        assert _is_within_time_window(sub, datetime(2026, 3, 10, 14, 0)) is True
        print("  Verified: invalid timezone defaults to always active")


class TestCustomDelayThreshold:
    """Tests for custom delay threshold in _is_significantly_delayed."""

    def test_custom_threshold_5_minutes(self):
        """With threshold=5, a 6-minute delay should trigger."""
        now = now_et()
        journey = TrainJourney(
            train_id="100",
            journey_date=now.date(),
            line_code="NE",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            data_source="NJT",
            scheduled_departure=now - timedelta(minutes=30),
            actual_departure=now - timedelta(minutes=24),  # 6 min delay
        )
        assert _is_significantly_delayed(journey, threshold_minutes=5) is True
        assert _is_significantly_delayed(journey, threshold_minutes=15) is False
        print("  Verified: 6-min delay triggers at threshold=5, not at threshold=15")

    def test_custom_threshold_30_minutes(self):
        """With threshold=30, a 20-minute delay should NOT trigger."""
        now = now_et()
        journey = TrainJourney(
            train_id="101",
            journey_date=now.date(),
            line_code="NE",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            data_source="NJT",
            scheduled_departure=now - timedelta(minutes=50),
            actual_departure=now - timedelta(minutes=30),  # 20 min delay
        )
        assert _is_significantly_delayed(journey, threshold_minutes=30) is False
        assert _is_significantly_delayed(journey, threshold_minutes=15) is True
        print("  Verified: 20-min delay respects custom threshold=30")


@pytest.mark.asyncio
class TestRecoveryAlerts:
    """Tests for 'all clear' recovery notifications."""

    async def test_recovery_sent_when_conditions_clear(self, db_session: AsyncSession):
        """Recovery alert fires when a previous alert was sent and conditions normalize."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            train_id="3254",
            notify_recovery=True,
        )
        # Create a normal (non-cancelled, on-time) journey
        now = now_et()
        journey = TrainJourney(
            train_id="3254",
            journey_date=now.date(),
            line_code="NE",
            line_name="Northeast Corridor",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            data_source="NJT",
            scheduled_departure=now - timedelta(minutes=20),
            actual_departure=now - timedelta(minutes=20),  # on time
            is_cancelled=False,
            has_complete_journey=True,
        )
        db_session.add(journey)
        await db_session.flush()

        # Simulate a previous alert by setting last_alert_hash
        result = await db_session.execute(select(RouteAlertSubscription))
        sub = result.scalar_one()
        sub.last_alert_hash = "previous_alert_hash"
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 1, "Recovery alert should be sent"
        call_kwargs = apns.send_alert_notification.call_args.kwargs
        assert "Route Clear" in call_kwargs.get("title", "") or "Route Clear" in str(
            apns.send_alert_notification.call_args
        )
        print("  Verified: recovery alert sent when conditions cleared")

    async def test_no_recovery_when_not_enabled(self, db_session: AsyncSession):
        """No recovery alert when notify_recovery is False."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            train_id="3254",
            notify_recovery=False,
        )
        now = now_et()
        journey = TrainJourney(
            train_id="3254",
            journey_date=now.date(),
            line_code="NE",
            line_name="Northeast Corridor",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            data_source="NJT",
            scheduled_departure=now - timedelta(minutes=20),
            actual_departure=now - timedelta(minutes=20),
            is_cancelled=False,
            has_complete_journey=True,
        )
        db_session.add(journey)
        await db_session.flush()

        result = await db_session.execute(select(RouteAlertSubscription))
        sub = result.scalar_one()
        sub.last_alert_hash = "previous_alert_hash"
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 0, "No recovery when notify_recovery=False"
        apns.send_alert_notification.assert_not_called()
        print("  Verified: no recovery alert when disabled")

    async def test_no_recovery_without_previous_alert(self, db_session: AsyncSession):
        """No recovery alert when there was no previous alert (hash is None)."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            train_id="3254",
            notify_recovery=True,
        )
        now = now_et()
        journey = TrainJourney(
            train_id="3254",
            journey_date=now.date(),
            line_code="NE",
            line_name="Northeast Corridor",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            data_source="NJT",
            scheduled_departure=now - timedelta(minutes=20),
            actual_departure=now - timedelta(minutes=20),
            is_cancelled=False,
            has_complete_journey=True,
        )
        db_session.add(journey)
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 0, "No recovery when no previous alert was sent"
        apns.send_alert_notification.assert_not_called()
        print("  Verified: no recovery without prior alert")


@pytest.mark.asyncio
class TestCustomThresholdEvaluation:
    """Tests for per-subscription delay and service thresholds in evaluate_route_alerts."""

    async def test_custom_delay_threshold_triggers_earlier(
        self, db_session: AsyncSession
    ):
        """A subscription with delay_threshold=5 should alert on 6-min delays."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            train_id="3254",
            delay_threshold_minutes=5,
        )
        now = now_et()
        journey = TrainJourney(
            train_id="3254",
            journey_date=now.date(),
            line_code="NE",
            line_name="Northeast Corridor",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            data_source="NJT",
            scheduled_departure=now - timedelta(minutes=20),
            actual_departure=now - timedelta(minutes=14),  # 6 min delay
            is_cancelled=False,
            has_complete_journey=True,
        )
        db_session.add(journey)
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 1, "Custom threshold=5 should trigger on 6-min delay"
        print("  Verified: custom delay threshold triggers earlier")

    async def test_default_threshold_ignores_small_delay(
        self, db_session: AsyncSession
    ):
        """Default threshold (15 min) should NOT alert on 6-min delay."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            train_id="3255",
        )
        now = now_et()
        journey = TrainJourney(
            train_id="3255",
            journey_date=now.date(),
            line_code="NE",
            line_name="Northeast Corridor",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            data_source="NJT",
            scheduled_departure=now - timedelta(minutes=20),
            actual_departure=now - timedelta(minutes=14),  # 6 min delay
            is_cancelled=False,
            has_complete_journey=True,
        )
        db_session.add(journey)
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 0, "Default threshold should NOT trigger on 6-min delay"
        print("  Verified: default threshold ignores small delay")


@pytest.mark.asyncio
class TestNotifyTypeToggles:
    """Tests for per-type alert toggles: notify_cancellation and notify_delay."""

    async def test_notify_cancellation_false_skips_cancellation_alert(
        self, db_session: AsyncSession
    ):
        """With notify_cancellation=False, cancellations should not trigger alerts."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            from_station="NY",
            to_station="TR",
            notify_cancellation=False,
        )
        _make_journey(
            db_session,
            train_id="1001",
            origin="NY",
            terminal="TR",
            is_cancelled=True,
        )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert (
            count == 0
        ), "Cancellation alert should be suppressed when notify_cancellation=False"
        apns.send_alert_notification.assert_not_called()
        print("  Verified: notify_cancellation=False suppresses cancellation alerts")

    async def test_notify_cancellation_true_sends_cancellation_alert(
        self, db_session: AsyncSession
    ):
        """With notify_cancellation=True (default), cancellations trigger alerts."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            from_station="NY",
            to_station="TR",
            notify_cancellation=True,
        )
        _make_journey(
            db_session,
            train_id="1001",
            origin="NY",
            terminal="TR",
            is_cancelled=True,
        )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert (
            count == 1
        ), "Cancellation alert should fire when notify_cancellation=True"
        print("  Verified: notify_cancellation=True allows cancellation alerts")

    async def test_notify_delay_false_skips_delay_alert(self, db_session: AsyncSession):
        """With notify_delay=False, delays should not trigger alerts."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            from_station="NY",
            to_station="TR",
            notify_delay=False,
        )
        # Create enough delayed trains to exceed the 50% threshold
        for i in range(3):
            _make_journey(
                db_session,
                train_id=f"200{i}",
                origin="NY",
                terminal="TR",
                delay_minutes=20,
            )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 0, "Delay alert should be suppressed when notify_delay=False"
        apns.send_alert_notification.assert_not_called()
        print("  Verified: notify_delay=False suppresses delay alerts")

    async def test_notify_delay_true_sends_delay_alert(self, db_session: AsyncSession):
        """With notify_delay=True (default), delays above threshold trigger alerts."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            from_station="NY",
            to_station="TR",
            notify_delay=True,
        )
        for i in range(3):
            _make_journey(
                db_session,
                train_id=f"200{i}",
                origin="NY",
                terminal="TR",
                delay_minutes=20,
            )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 1, "Delay alert should fire when notify_delay=True"
        print("  Verified: notify_delay=True allows delay alerts")

    async def test_both_off_no_realtime_alerts(self, db_session: AsyncSession):
        """With both toggles off, no real-time alerts are sent (digest still would work)."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            from_station="NY",
            to_station="TR",
            notify_cancellation=False,
            notify_delay=False,
        )
        _make_journey(
            db_session,
            train_id="1001",
            origin="NY",
            terminal="TR",
            is_cancelled=True,
        )
        for i in range(3):
            _make_journey(
                db_session,
                train_id=f"200{i}",
                origin="NY",
                terminal="TR",
                delay_minutes=20,
            )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 0, "No real-time alerts when both toggles are off"
        apns.send_alert_notification.assert_not_called()
        print("  Verified: both toggles off suppresses all real-time alerts")

    async def test_recovery_skipped_when_both_off(self, db_session: AsyncSession):
        """Recovery alerts should not fire when both notify types are disabled."""
        apns = _make_apns()
        _, sub = _make_device_and_sub(
            db_session,
            data_source="NJT",
            from_station="NY",
            to_station="TR",
            notify_cancellation=False,
            notify_delay=False,
            notify_recovery=True,
        )
        # Simulate a previous alert that would trigger recovery
        sub.last_alert_hash = "previous-alert-hash"
        sub.last_alerted_at = now_et() - timedelta(minutes=60)
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 0, "Recovery should not fire when both notify types are off"
        apns.send_alert_notification.assert_not_called()
        print("  Verified: recovery skipped when both notify types are off")

    async def test_recovery_fires_when_cancellation_on(self, db_session: AsyncSession):
        """Recovery should fire if notify_cancellation is on and conditions cleared."""
        apns = _make_apns()
        _, sub = _make_device_and_sub(
            db_session,
            data_source="NJT",
            from_station="NY",
            to_station="TR",
            notify_cancellation=True,
            notify_delay=False,
            notify_recovery=True,
        )
        sub.last_alert_hash = "previous-alert-hash"
        sub.last_alerted_at = now_et() - timedelta(minutes=60)
        # No cancelled or delayed journeys — conditions have cleared
        _make_journey(
            db_session,
            train_id="3001",
            origin="NY",
            terminal="TR",
            delay_minutes=0,
        )
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert (
            count == 1
        ), "Recovery should fire when notify_cancellation=True and conditions cleared"
        print("  Verified: recovery fires with at least one notify type on")

    async def test_train_notify_cancellation_false(self, db_session: AsyncSession):
        """Train subscription with notify_cancellation=False skips cancellation alerts."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            train_id="1234",
            notify_cancellation=False,
        )
        now = now_et()
        journey = TrainJourney(
            train_id="1234",
            journey_date=now.date(),
            line_code="NE",
            line_name="Northeast Corridor",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            data_source="NJT",
            scheduled_departure=now - timedelta(minutes=30),
            actual_departure=None,
            is_cancelled=True,
            has_complete_journey=True,
        )
        db_session.add(journey)
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert (
            count == 0
        ), "Train cancellation alert suppressed when notify_cancellation=False"
        apns.send_alert_notification.assert_not_called()
        print("  Verified: train notify_cancellation=False suppresses cancellation")

    async def test_train_notify_delay_false(self, db_session: AsyncSession):
        """Train subscription with notify_delay=False skips delay alerts."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            data_source="NJT",
            train_id="5678",
            notify_delay=False,
        )
        now = now_et()
        sched = now - timedelta(minutes=30)
        journey = TrainJourney(
            train_id="5678",
            journey_date=now.date(),
            line_code="NE",
            line_name="Northeast Corridor",
            destination="Trenton",
            origin_station_code="NY",
            terminal_station_code="TR",
            data_source="NJT",
            scheduled_departure=sched,
            actual_departure=sched + timedelta(minutes=20),
            is_cancelled=False,
            has_complete_journey=True,
        )
        db_session.add(journey)
        await db_session.flush()

        count = await evaluate_route_alerts(db_session, apns)
        assert count == 0, "Train delay alert suppressed when notify_delay=False"
        apns.send_alert_notification.assert_not_called()
        print("  Verified: train notify_delay=False suppresses delay")


@pytest.mark.asyncio
class TestMorningDigestRollback:
    """Regression tests for issue #1334 — morning_digest_evaluation must
    rollback when summary generation fails so the shared session can be
    reused by subsequent subscriptions in the loop. Without rollback,
    asyncpg refuses further queries with "Can't reconnect until invalid
    transaction is rolled back."
    """

    async def test_generate_digest_summary_rolls_back_on_summary_error(
        self, db_session: AsyncSession
    ):
        """When SummaryService raises, _generate_digest_summary must call
        db.rollback() before returning None. Otherwise the shared loop
        session stays in an invalid-transaction state and every subsequent
        subscription fails."""
        mock_summary_service = AsyncMock()
        mock_summary_service.get_route_summary = AsyncMock(
            side_effect=Exception("simulated SQL failure")
        )

        rollback_calls = 0
        original_rollback = db_session.rollback

        async def spy_rollback() -> None:
            nonlocal rollback_calls
            rollback_calls += 1
            await original_rollback()

        with patch.object(db_session, "rollback", side_effect=spy_rollback):
            result = await _generate_digest_summary(
                db_session,
                mock_summary_service,
                data_source="NJT",
                line_id=None,
                direction=None,
                from_station_code="NY",
                to_station_code="TR",
                train_id=None,
            )

        assert result is None, "summary should return None on error"
        assert rollback_calls == 1, (
            f"db.rollback() must be called exactly once on summary error; "
            f"got {rollback_calls}"
        )
        print("  Verified: digest summary rolls back on error")

    async def test_digest_loop_continues_after_one_subscription_errors(
        self, db_session: AsyncSession
    ):
        """If one subscription's summary call raises, subsequent subscriptions
        in the same loop must still be evaluated successfully. This is the
        end-to-end behavior protected by the rollback fix in
        _generate_digest_summary."""
        # Choose a digest_time_minutes that matches "now" so both subs evaluate
        local_now = datetime.now(ZoneInfo("America/New_York"))
        current_minutes = local_now.hour * 60 + local_now.minute
        weekday_mask = 1 << local_now.weekday()

        _make_device_and_sub(
            db_session,
            device_id="digest-rb-fail",
            apns_token="fake-token-fail",
            data_source="NJT",
            from_station="NY",
            to_station="TR",
            digest_time_minutes=current_minutes,
            active_days=weekday_mask,
            timezone="America/New_York",
        )
        _make_device_and_sub(
            db_session,
            device_id="digest-rb-ok",
            apns_token="fake-token-ok",
            data_source="NJT",
            from_station="NP",
            to_station="TR",
            digest_time_minutes=current_minutes,
            active_days=weekday_mask,
            timezone="America/New_York",
        )
        # Commit setup before evaluation: the production fix calls
        # db.rollback() on the first sub's failure, which would otherwise
        # wipe uncommitted test fixtures and mask the real assertion.
        await db_session.commit()

        apns = _make_apns()

        # First subscription's summary call raises; second returns a usable
        # body. Both reuse the same session, so without rollback the second
        # call would fail with "invalid transaction".
        call_count = 0
        ok_result = AsyncMock()
        ok_result.body = "Service running normally."
        ok_result.headline = "On time"

        async def fake_get_route_summary(db, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise Exception("simulated SQL failure")
            return ok_result

        # SummaryService is imported inside evaluate_morning_digests, so patch
        # the source module (trackrat.services.summary).
        with patch("trackrat.services.summary.SummaryService") as MockSvc:
            MockSvc.return_value.get_route_summary = AsyncMock(
                side_effect=fake_get_route_summary
            )
            sent = await evaluate_morning_digests(db_session, apns)

        assert call_count == 2, (
            f"Both subscriptions must invoke get_route_summary; got "
            f"{call_count} call(s) — the loop bailed out after the first error"
        )
        assert sent == 1, f"Exactly one digest should send (the second sub); got {sent}"
        apns.send_alert_notification.assert_called_once()
        print("  Verified: digest loop continues after one subscription errors")

    async def test_earlier_digest_timestamp_survives_later_rollback(
        self, db_session: AsyncSession
    ):
        """If sub A's digest sends successfully and sub B's summary then
        raises, sub A's `last_digest_at` must still be persisted. Without
        per-iteration commit, sub B's rollback discards sub A's pending
        ORM assignment and the same digest re-fires on the next 5-minute
        scheduler tick — exactly what the user has already received via
        APNS once.
        """
        local_now = datetime.now(ZoneInfo("America/New_York"))
        current_minutes = local_now.hour * 60 + local_now.minute
        weekday_mask = 1 << local_now.weekday()

        # Sub A is created first and succeeds; sub B is iterated second and
        # raises. Insertion order is also iteration order because both
        # devices come back from the same selectinload query, and the
        # subscriptions are flat-iterated in device order.
        _, sub_a = _make_device_and_sub(
            db_session,
            device_id="digest-persist-ok",
            apns_token="fake-token-ok",
            data_source="NJT",
            from_station="NP",
            to_station="TR",
            digest_time_minutes=current_minutes,
            active_days=weekday_mask,
            timezone="America/New_York",
        )
        _, sub_b = _make_device_and_sub(
            db_session,
            device_id="digest-persist-fail",
            apns_token="fake-token-fail",
            data_source="NJT",
            from_station="NY",
            to_station="TR",
            digest_time_minutes=current_minutes,
            active_days=weekday_mask,
            timezone="America/New_York",
        )
        await db_session.commit()

        apns = _make_apns()

        # First summary call succeeds (sub A), second raises (sub B).
        call_count = 0
        ok_result = AsyncMock()
        ok_result.body = "Service running normally."
        ok_result.headline = "On time"

        async def fake_get_route_summary(db, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return ok_result
            raise Exception("simulated SQL failure on sub B")

        sub_a_id = sub_a.id
        sub_b_id = sub_b.id

        with patch("trackrat.services.summary.SummaryService") as MockSvc:
            MockSvc.return_value.get_route_summary = AsyncMock(
                side_effect=fake_get_route_summary
            )
            sent = await evaluate_morning_digests(db_session, apns)

        assert sent == 1, f"Exactly one digest should send (sub A); got {sent}"
        assert call_count == 2, (
            f"Both subscriptions must invoke get_route_summary; got " f"{call_count}"
        )

        # Re-read sub_a from the database in a fresh transaction to confirm
        # the timestamp was actually committed, not just left as an
        # uncommitted in-memory ORM assignment that would later be lost.
        await db_session.rollback()
        result = await db_session.execute(
            select(RouteAlertSubscription).where(RouteAlertSubscription.id == sub_a_id)
        )
        sub_a_after = result.scalar_one()
        assert sub_a_after.last_digest_at is not None, (
            "sub A's last_digest_at must be persisted to the DB even when "
            "sub B's later summary call triggered a rollback. Without "
            "per-iteration commit this is None and the digest re-fires next tick."
        )

        # Sub B never sent, so its timestamp must remain None.
        result = await db_session.execute(
            select(RouteAlertSubscription).where(RouteAlertSubscription.id == sub_b_id)
        )
        sub_b_after = result.scalar_one()
        assert (
            sub_b_after.last_digest_at is None
        ), "sub B never sent a digest; last_digest_at must remain None"
        print("  Verified: earlier digest timestamp survives later rollback")


@pytest.mark.asyncio
class TestDeadDeviceTokenPruning:
    """A permanently invalid APNS token must delete the device registration
    (issue #1794).

    APNS 410 means the app was uninstalled or push was disabled. The daily
    stale-registration sweep (#1858) never touches a device with
    subscriptions, so this is the only path that prunes one — before this fix
    every evaluation cycle re-sent to the same dead token forever, at
    ~13-minute intervals, indefinitely.

    The paired invariant matters as much as the prune itself: a TRANSIENT
    failure (5xx, timeout, network blip, unconfigured APNS) must NOT delete
    anything, or one bad minute of connectivity silently unsubscribes live
    users. Every test below therefore has a transient twin.

    These run against the real PostgreSQL session, so the `ondelete="CASCADE"`
    on RouteAlertSubscription.device_id is genuinely exercised rather than
    assumed — an ORM-only test would pass even if the DB constraint were wrong.
    """

    async def test_invalid_token_prunes_device_and_cascades_subscriptions(
        self, db_session: AsyncSession
    ):
        """410 on the route-alert path deletes the device and its subscriptions."""
        apns = _make_apns(send_returns=ApnsSendResult.INVALID_TOKEN)
        _make_device_and_sub(
            db_session,
            device_id="dead-device",
            apns_token="dead-token",
            data_source="NJT",
            from_station="NY",
            to_station="TR",
        )
        _make_journey(db_session, train_id="7001", is_cancelled=True, minutes_ago=20)
        await db_session.commit()

        count = await evaluate_route_alerts(db_session, apns)

        assert count == 0, "A rejected push must not be counted as an alert sent"
        apns.send_alert_notification.assert_called_once()

        devices = (await db_session.execute(select(DeviceToken))).scalars().all()
        assert devices == [], "Device registration must be deleted on a 410"

        subs = (
            (await db_session.execute(select(RouteAlertSubscription))).scalars().all()
        )
        assert subs == [], (
            "The DB cascade on device_id must remove the subscriptions too; "
            f"{len(subs)} orphan(s) survived"
        )
        print("  Verified: 410 pruned the device and cascaded its subscriptions")

    async def test_transient_failure_retains_device_and_subscription(
        self, db_session: AsyncSession
    ):
        """The paired invariant: a retryable failure must never prune."""
        apns = _make_apns(send_returns=ApnsSendResult.TRANSIENT_FAILURE)
        _make_device_and_sub(
            db_session,
            device_id="live-device",
            apns_token="live-token",
            data_source="NJT",
            from_station="NY",
            to_station="TR",
        )
        _make_journey(db_session, train_id="7002", is_cancelled=True, minutes_ago=20)
        await db_session.commit()

        count = await evaluate_route_alerts(db_session, apns)

        assert count == 0
        devices = (await db_session.execute(select(DeviceToken))).scalars().all()
        assert len(devices) == 1, (
            "A transient failure must leave the registration intact — "
            "otherwise a network blip unsubscribes a live user"
        )
        assert devices[0].device_id == "live-device"

        subs = (
            (await db_session.execute(select(RouteAlertSubscription))).scalars().all()
        )
        assert len(subs) == 1
        assert subs[0].last_alerted_at is None, (
            "State must not advance on a failed send, or the real alert is "
            "suppressed by the cooldown"
        )
        print("  Verified: transient failure retained device, subscription and state")

    async def test_successful_send_retains_device(self, db_session: AsyncSession):
        """Sanity anchor: the happy path must not prune anything."""
        apns = _make_apns()
        _make_device_and_sub(
            db_session,
            device_id="ok-device",
            apns_token="ok-token",
            data_source="NJT",
            from_station="NY",
            to_station="TR",
        )
        _make_journey(db_session, train_id="7003", is_cancelled=True, minutes_ago=20)
        await db_session.commit()

        count = await evaluate_route_alerts(db_session, apns)

        assert count == 1
        devices = (await db_session.execute(select(DeviceToken))).scalars().all()
        assert len(devices) == 1
        print("  Verified: successful send left the registration intact")

    async def test_invalid_token_does_not_touch_other_devices(
        self, db_session: AsyncSession
    ):
        """Only the failing registration is pruned.

        The prune is keyed on device_id rather than the token because
        `apns_token` carries no unique constraint — a token-keyed delete could
        take an unrelated device with it.
        """
        apns = AsyncMock()
        results = {
            "dead-token": ApnsSendResult.INVALID_TOKEN,
            "good-token": ApnsSendResult.SUCCESS,
        }
        apns.send_alert_notification = AsyncMock(
            side_effect=lambda token, *a, **kw: results[token]
        )

        _make_device_and_sub(
            db_session,
            device_id="dead-device",
            apns_token="dead-token",
            data_source="NJT",
            from_station="NY",
            to_station="TR",
        )
        _make_device_and_sub(
            db_session,
            device_id="good-device",
            apns_token="good-token",
            data_source="NJT",
            from_station="NY",
            to_station="TR",
        )
        _make_journey(db_session, train_id="7004", is_cancelled=True, minutes_ago=20)
        await db_session.commit()

        count = await evaluate_route_alerts(db_session, apns)

        assert count == 1, "The healthy device's alert must still be delivered"
        remaining = (await db_session.execute(select(DeviceToken))).scalars().all()
        assert [d.device_id for d in remaining] == ["good-device"]
        print("  Verified: prune is scoped to the failing device only")

    async def test_invalid_token_with_multiple_subscriptions_does_not_error(
        self, db_session: AsyncSession
    ):
        """A device with several subscriptions must not raise after pruning.

        The cascade deletes every subscription row at once. If the loop kept
        iterating that device's remaining subscriptions and wrote
        `last_alerted_at`, SQLAlchemy would flush an UPDATE matching zero rows
        and raise StaleDataError — so this test fails loudly on a regression
        rather than silently.
        """
        apns = _make_apns(send_returns=ApnsSendResult.INVALID_TOKEN)
        device = DeviceToken(device_id="multi-device", apns_token="multi-token")
        db_session.add(device)
        for from_st, to_st in (("NY", "TR"), ("NY", "NP"), ("NP", "TR")):
            db_session.add(
                RouteAlertSubscription(
                    device_id="multi-device",
                    data_source="NJT",
                    from_station_code=from_st,
                    to_station_code=to_st,
                    active_days=127,
                    notify_cancellation=True,
                    notify_delay=True,
                )
            )
        _make_journey(db_session, train_id="7005", is_cancelled=True, minutes_ago=20)
        await db_session.commit()

        count = await evaluate_route_alerts(db_session, apns)

        assert count == 0
        assert apns.send_alert_notification.await_count == 1, (
            "Evaluation must stop after the first rejection rather than "
            "re-sending to the same dead token for every remaining "
            f"subscription; got {apns.send_alert_notification.await_count} sends"
        )
        devices = (await db_session.execute(select(DeviceToken))).scalars().all()
        assert devices == []
        subs = (
            (await db_session.execute(select(RouteAlertSubscription))).scalars().all()
        )
        assert subs == [], f"{len(subs)} subscription(s) survived the cascade"
        print("  Verified: multi-subscription device pruned once, without error")

    async def test_invalid_token_on_train_subscription_prunes_device(
        self, db_session: AsyncSession
    ):
        """The train_id path prunes too — it is a separate send call site."""
        apns = _make_apns(send_returns=ApnsSendResult.INVALID_TOKEN)
        _make_device_and_sub(
            db_session,
            device_id="train-dead-device",
            apns_token="train-dead-token",
            data_source="NJT",
            train_id="7100",
        )
        _make_journey(db_session, train_id="7100", is_cancelled=True, minutes_ago=20)
        await db_session.commit()

        count = await evaluate_route_alerts(db_session, apns)

        assert count == 0
        apns.send_alert_notification.assert_called_once()
        devices = (await db_session.execute(select(DeviceToken))).scalars().all()
        assert devices == [], "train_id subscriptions must prune on a 410 as well"
        print("  Verified: train_id alert path pruned the dead registration")

    async def test_invalid_token_on_recovery_notification_prunes_device(
        self, db_session: AsyncSession
    ):
        """The recovery ('all clear') path prunes too.

        Recovery was the one send site with no `db` handle, so it is the
        easiest to leave behind — and leaving it behind would keep a dead
        token alive for any subscription that recovers.
        """
        apns = _make_apns(send_returns=ApnsSendResult.INVALID_TOKEN)
        _, sub = _make_device_and_sub(
            db_session,
            device_id="recovery-dead-device",
            apns_token="recovery-dead-token",
            data_source="NJT",
            from_station="NY",
            to_station="TR",
            notify_recovery=True,
        )
        # A previous alert must exist for recovery to be considered, and a
        # healthy on-time journey so no new alert fires.
        sub.last_alert_hash = "previous-alert-hash"
        _make_journey(db_session, train_id="7200", is_cancelled=False, minutes_ago=20)
        await db_session.commit()

        count = await evaluate_route_alerts(db_session, apns)

        assert count == 0
        apns.send_alert_notification.assert_called_once()
        devices = (await db_session.execute(select(DeviceToken))).scalars().all()
        assert devices == [], "the recovery path must prune on a 410"
        print("  Verified: recovery notification path pruned the dead registration")

    async def test_invalid_token_on_morning_digest_prunes_device(
        self, db_session: AsyncSession
    ):
        """The digest path prunes from its detached snapshot.

        This path cannot read ORM attributes — `_generate_digest_summary`
        rolls back on error, expiring every instance in the session — so the
        prune must be keyed on the snapshot's device_id via a Core statement.
        """
        now_local = datetime.now(ZoneInfo("America/New_York"))
        current_minutes = now_local.hour * 60 + now_local.minute
        weekday_mask = 1 << now_local.weekday()

        _make_device_and_sub(
            db_session,
            device_id="digest-dead-device",
            apns_token="digest-dead-token",
            data_source="NJT",
            from_station="NY",
            to_station="TR",
            digest_time_minutes=current_minutes,
            active_days=weekday_mask,
            timezone="America/New_York",
        )
        await db_session.commit()

        apns = _make_apns(send_returns=ApnsSendResult.INVALID_TOKEN)
        ok_result = AsyncMock()
        ok_result.body = "Service running normally."
        ok_result.headline = "On time"

        with patch("trackrat.services.summary.SummaryService") as MockSvc:
            MockSvc.return_value.get_route_summary = AsyncMock(return_value=ok_result)
            sent = await evaluate_morning_digests(db_session, apns)

        assert sent == 0, "A rejected digest must not count as sent"
        apns.send_alert_notification.assert_called_once()
        devices = (await db_session.execute(select(DeviceToken))).scalars().all()
        assert devices == [], "the digest path must prune on a 410"
        print("  Verified: morning digest path pruned the dead registration")

    async def test_transient_digest_failure_retains_device(
        self, db_session: AsyncSession
    ):
        """Digest transient twin: a retryable digest failure must not prune."""
        now_local = datetime.now(ZoneInfo("America/New_York"))
        current_minutes = now_local.hour * 60 + now_local.minute
        weekday_mask = 1 << now_local.weekday()

        _make_device_and_sub(
            db_session,
            device_id="digest-live-device",
            apns_token="digest-live-token",
            data_source="NJT",
            from_station="NY",
            to_station="TR",
            digest_time_minutes=current_minutes,
            active_days=weekday_mask,
            timezone="America/New_York",
        )
        await db_session.commit()

        apns = _make_apns(send_returns=ApnsSendResult.TRANSIENT_FAILURE)
        ok_result = AsyncMock()
        ok_result.body = "Service running normally."
        ok_result.headline = "On time"

        with patch("trackrat.services.summary.SummaryService") as MockSvc:
            MockSvc.return_value.get_route_summary = AsyncMock(return_value=ok_result)
            sent = await evaluate_morning_digests(db_session, apns)

        assert sent == 0
        devices = (await db_session.execute(select(DeviceToken))).scalars().all()
        assert len(devices) == 1
        subs = (
            (await db_session.execute(select(RouteAlertSubscription))).scalars().all()
        )
        assert subs[0].last_digest_at is None, (
            "A failed digest must not stamp last_digest_at, or the digest is "
            "skipped for the whole day"
        )
        print("  Verified: transient digest failure retained device and state")


@pytest.mark.asyncio
class TestPruningIsRestrictedToConclusiveFailures:
    """Pruning is destructive and irreversible, so it must fire only on a
    signal that is conclusive about *this specific token*.

    Both cases below were raised in review of #1802 and are the reason
    `_prune_dead_device` matches on `device_id` AND `apns_token`, and why
    `TOKEN_REJECTED` exists separately from `INVALID_TOKEN`.
    """

    async def test_token_rejected_does_not_prune(self, db_session: AsyncSession):
        """A permanent 400 must NOT delete anything.

        `BadDeviceToken` / `DeviceTokenNotForTopic` is exactly what a wrong
        `apns_environment` or `apns_bundle_id` returns for *every* device at
        once. Pruning on it would let a single bad config value erase every
        registration and cascade away every user's alert settings — an
        unrecoverable outage caused by a recoverable mistake.
        """
        apns = _make_apns(send_returns=ApnsSendResult.TOKEN_REJECTED)
        _make_device_and_sub(
            db_session,
            device_id="rejected-device",
            apns_token="rejected-token",
            data_source="NJT",
            from_station="NY",
            to_station="TR",
        )
        _make_journey(db_session, train_id="7301", is_cancelled=True, minutes_ago=20)
        await db_session.commit()

        count = await evaluate_route_alerts(db_session, apns)

        assert count == 0, "A rejected push is not a delivered alert"
        devices = (await db_session.execute(select(DeviceToken))).scalars().all()
        assert len(devices) == 1, (
            "A permanent 400 must not prune — it is indistinguishable from a "
            "deployment-wide APNS misconfiguration"
        )
        subs = (
            (await db_session.execute(select(RouteAlertSubscription))).scalars().all()
        )
        assert len(subs) == 1, "Subscriptions must survive a TOKEN_REJECTED"
        print("  Verified: permanent 400 did not prune the registration")

    async def test_stale_410_does_not_delete_a_re_registered_device(
        self, db_session: AsyncSession
    ):
        """A 410 for a token the device has since replaced must not delete it.

        `/devices/register` upserts a new `apns_token` onto the same
        `device_id`. If a device re-registers while an evaluation is still
        awaiting APNS, the late 410 refers to the *old* token — deleting on
        `device_id` alone would take the freshly-registered row and every
        subscription with it.
        """
        device, _ = _make_device_and_sub(
            db_session,
            device_id="rereg-device",
            apns_token="old-token",
            data_source="NJT",
            from_station="NY",
            to_station="TR",
        )
        _make_journey(db_session, train_id="7302", is_cancelled=True, minutes_ago=20)
        await db_session.commit()

        # APNS rejects the old token, but the device re-registers with a new
        # one before the result is handled — exactly the in-flight race.
        async def reject_then_rereg(token, *args, **kwargs):
            device.apns_token = "new-token"
            await db_session.flush()
            return ApnsSendResult.INVALID_TOKEN

        apns = AsyncMock()
        apns.send_alert_notification = AsyncMock(side_effect=reject_then_rereg)

        count = await evaluate_route_alerts(db_session, apns)

        assert count == 0
        devices = (await db_session.execute(select(DeviceToken))).scalars().all()
        assert (
            len(devices) == 1
        ), "The re-registered device must survive a 410 aimed at its old token"
        assert devices[0].apns_token == "new-token"
        subs = (
            (await db_session.execute(select(RouteAlertSubscription))).scalars().all()
        )
        assert len(subs) == 1, "The re-registered device keeps its subscriptions"
        print("  Verified: stale 410 left the re-registered device intact")


async def _backdate_registration(db: AsyncSession, device_id: str, days: int) -> None:
    """Set a device's last_registered_at to `days` ago (database clock)."""
    await db.execute(
        update(DeviceToken)
        .where(DeviceToken.device_id == device_id)
        .values(last_registered_at=func.now() - timedelta(days=days))
    )
    await db.commit()


@pytest.mark.asyncio
class TestPruneStaleDeviceRegistrations:
    """`prune_stale_device_registrations` (issue #1858).

    Registrations with no subscriptions are never pushed to, so the APNS 410
    path can never prune them; this sweep is their only cleanup. Runs against
    real PostgreSQL so the route_preferences ON DELETE CASCADE is exercised.
    """

    async def test_stale_subscriptionless_device_is_deleted_with_preferences(
        self, db_session: AsyncSession
    ):
        """A long-unseen device with no subscriptions goes, taking its prefs."""
        db_session.add(DeviceToken(device_id="gone-device", apns_token="gone-tok"))
        await db_session.flush()
        db_session.add(
            RoutePreference(
                device_id="gone-device",
                from_station_code="NY",
                to_station_code="TR",
                enabled_systems={"NJT": ["NE"]},
            )
        )
        await db_session.commit()
        await _backdate_registration(db_session, "gone-device", days=120)

        deleted = await prune_stale_device_registrations(db_session, 90)
        await db_session.commit()

        devices = (await db_session.execute(select(DeviceToken))).scalars().all()
        prefs = (await db_session.execute(select(RoutePreference))).scalars().all()
        print(
            f"  deleted={deleted} remaining_devices={[d.device_id for d in devices]} "
            f"remaining_prefs={len(prefs)}"
        )
        assert deleted == 1
        assert devices == [], "A 120-day-unseen device with no subscriptions is gone"
        assert prefs == [], "Its route preferences must cascade with it"

    async def test_stale_device_with_subscription_is_kept(
        self, db_session: AsyncSession
    ):
        """Devices with subscriptions are never swept, however old.

        The app does not relaunch when an alert arrives, so a user who only
        reads their alerts may not re-register for months. Their liveness is
        proven by the 410 path instead.
        """
        _make_device_and_sub(
            db_session,
            device_id="alert-only-user",
            apns_token="alert-tok",
            data_source="NJT",
            from_station="NY",
            to_station="TR",
        )
        await db_session.commit()
        await _backdate_registration(db_session, "alert-only-user", days=365)

        deleted = await prune_stale_device_registrations(db_session, 90)
        await db_session.commit()

        devices = (await db_session.execute(select(DeviceToken))).scalars().all()
        subs = (
            (await db_session.execute(select(RouteAlertSubscription))).scalars().all()
        )
        print(f"  deleted={deleted} devices={len(devices)} subs={len(subs)}")
        assert deleted == 0
        assert [d.device_id for d in devices] == ["alert-only-user"]
        assert len(subs) == 1, "The subscription must be untouched"

    async def test_only_devices_past_the_window_are_deleted(
        self, db_session: AsyncSession
    ):
        """A device seen within N days survives; one just past N does not."""
        for device_id in ("fresh-device", "inside-window", "past-window"):
            db_session.add(DeviceToken(device_id=device_id, apns_token="tok"))
        await db_session.commit()
        await _backdate_registration(db_session, "inside-window", days=89)
        await _backdate_registration(db_session, "past-window", days=91)

        deleted = await prune_stale_device_registrations(db_session, 90)
        await db_session.commit()

        remaining = sorted(
            (await db_session.execute(select(DeviceToken.device_id))).scalars().all()
        )
        print(f"  deleted={deleted} remaining={remaining}")
        assert deleted == 1
        assert remaining == ["fresh-device", "inside-window"]

    async def test_reregistration_racing_the_sweep_does_not_fail(
        self, db_engine, db_session: AsyncSession
    ):
        """A stale device that launches mid-sweep must still register.

        The sweep deletes the row but has not committed when the device's
        /devices/register arrives. A select-then-update registration sees the
        still-visible row, blocks on its lock, then updates zero rows once the
        sweep commits and fails. The upsert instead waits for the lock and
        re-inserts, so the returning device always ends up registered.
        """
        db_session.add(DeviceToken(device_id="returning", apns_token="tok"))
        await db_session.commit()
        await _backdate_registration(db_session, "returning", days=120)

        sessions = async_sessionmaker(db_engine, expire_on_commit=False)
        async with sessions() as sweep_db, sessions() as register_db:
            deleted = await prune_stale_device_registrations(sweep_db, 90)
            assert deleted == 1, "Sweep should have claimed the stale row"

            register = asyncio.create_task(
                register_device(
                    DeviceRegisterRequest(device_id="returning", apns_token="tok"),
                    db=register_db,
                )
            )
            await asyncio.sleep(0.3)
            print(f"  register blocked on sweep's row lock: {not register.done()}")
            assert not register.done(), "Registration should wait on the row lock"

            await sweep_db.commit()
            await asyncio.wait_for(register, timeout=10)

        device = (
            await db_session.execute(
                select(DeviceToken).where(DeviceToken.device_id == "returning")
            )
        ).scalar_one_or_none()
        print(f"  after race: registered={device is not None}")
        assert device is not None, "The returning device must end up registered"


class _StubSummaryResult:
    """Minimal summary response carrying a body string."""

    headline = ""
    body = "Trains running normally."


class _RecordingSummaryService:
    """Records `(from_station, to_station, data_source)` passed to get_route_summary."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str | None]] = []

    async def get_route_summary(
        self,
        db: AsyncSession,
        *,
        from_station: str,
        to_station: str,
        data_source: str | None = None,
    ) -> _StubSummaryResult:
        self.calls.append((from_station, to_station, data_source))
        return _StubSummaryResult()


@pytest.mark.asyncio
class TestDigestLineEndpointResolution:
    """Regression tests for issue #2095 — SEPTA Metro reverse-direction
    morning digests must query `reverse_stations` endpoints instead of mixing
    an outbound `stations[-1]` with an inbound terminus.
    """

    async def test_septa_metro_disjoint_terminals_reverse_direction(self):
        """A route with distinct outbound/inbound terminals passes
        `(reverse_stations[0], reverse_stations[-1])` for the reverse direction.
        """
        route = Route(
            id="septa-metro-test-disjoint",
            name="Test Trolley",
            data_source="SEPTA_METRO",
            line_codes=frozenset({"T99"}),
            stations=("SEPM_O0", "SEPM_O1", "SEPM_O2"),
            reverse_stations=("SEPM_I0", "SEPM_I1", "SEPM_I2"),
        )
        summary_service = _RecordingSummaryService()

        with patch.dict(_ROUTES_BY_ID, {route.id: route}):
            body = await _generate_digest_summary(
                None,  # type: ignore[arg-type]
                summary_service,  # type: ignore[arg-type]
                data_source="SEPTA_METRO",
                line_id=route.id,
                direction=route.reverse_stations[-1],
                from_station_code=None,
                to_station_code=None,
                train_id=None,
            )

        assert body == "Trains running normally."
        assert summary_service.calls == [("SEPM_I0", "SEPM_I2", "SEPTA_METRO")]
        assert _resolve_digest_endpoints(route, route.stations[-1]) == (
            "SEPM_O0",
            "SEPM_O2",
        )
        assert _resolve_digest_endpoints(route, None) == ("SEPM_O0", "SEPM_O2")
        print(f"  Verified disjoint terminals: {summary_service.calls}")

    async def test_septa_metro_d1_shared_terminus_uses_reverse_stations(self):
        """On SEPTA Metro D1, `SEPM15497` is both `stations[0]` and
        `reverse_stations[-1]`, while the other end differs (`SEPM1947` vs
        `SEPM1948`). Reverse digest must pass `('SEPM1948', 'SEPM15497')`,
        not `('SEPM1947', 'SEPM15497')`."""
        route = _ROUTES_BY_ID["septa-metro-d1"]
        assert route.reverse_stations, "D1 must have reverse_stations"
        assert route.stations[0] == route.reverse_stations[-1]
        assert route.stations[-1] != route.reverse_stations[0]

        summary_service = _RecordingSummaryService()
        await _generate_digest_summary(
            None,  # type: ignore[arg-type]
            summary_service,  # type: ignore[arg-type]
            data_source="SEPTA_METRO",
            line_id=route.id,
            direction=route.reverse_stations[-1],
            from_station_code=None,
            to_station_code=None,
            train_id=None,
        )
        await _generate_digest_summary(
            None,  # type: ignore[arg-type]
            summary_service,  # type: ignore[arg-type]
            data_source="SEPTA_METRO",
            line_id=route.id,
            direction=route.stations[-1],
            from_station_code=None,
            to_station_code=None,
            train_id=None,
        )

        assert summary_service.calls == [
            (route.reverse_stations[0], route.reverse_stations[-1], "SEPTA_METRO"),
            (route.stations[0], route.stations[-1], "SEPTA_METRO"),
        ]
        print(f"  Verified D1 endpoints: {summary_service.calls}")

    async def test_septa_metro_t2_reverse_handles_both_terminus_codes(self):
        """On SEPTA Metro T2, `stations[0]` (`SEPM20932`) and
        `reverse_stations[-1]` (`SEPM610`) differ. Both reverse-direction
        codes must resolve to `(reverse_stations[0], reverse_stations[-1])`."""
        route = _ROUTES_BY_ID["septa-metro-t2"]
        assert route.reverse_stations, "T2 must have reverse_stations"
        assert route.stations[0] != route.reverse_stations[-1]

        summary_service = _RecordingSummaryService()
        for direction in (
            route.reverse_stations[-1],
            route.stations[0],
            route.stations[-1],
        ):
            await _generate_digest_summary(
                None,  # type: ignore[arg-type]
                summary_service,  # type: ignore[arg-type]
                data_source="SEPTA_METRO",
                line_id=route.id,
                direction=direction,
                from_station_code=None,
                to_station_code=None,
                train_id=None,
            )

        assert summary_service.calls == [
            (route.reverse_stations[0], route.reverse_stations[-1], "SEPTA_METRO"),
            (route.reverse_stations[0], route.reverse_stations[-1], "SEPTA_METRO"),
            (route.stations[0], route.stations[-1], "SEPTA_METRO"),
        ]
        print(f"  Verified T2 endpoints: {summary_service.calls}")

    async def test_single_sequence_route_endpoints(self):
        """Single-sequence routes (no `reverse_stations`) resolve forward,
        reverse, and unspecified directions to distinct endpoints."""
        route = _ROUTES_BY_ID["njt-nec"]
        assert route.reverse_stations == ()

        summary_service = _RecordingSummaryService()
        for direction in (route.stations[-1], route.stations[0], None):
            await _generate_digest_summary(
                None,  # type: ignore[arg-type]
                summary_service,  # type: ignore[arg-type]
                data_source="NJT",
                line_id=route.id,
                direction=direction,
                from_station_code=None,
                to_station_code=None,
                train_id=None,
            )

        assert summary_service.calls == [
            (route.stations[0], route.stations[-1], "NJT"),
            (route.stations[-1], route.stations[0], "NJT"),
            (route.stations[0], route.stations[-1], "NJT"),
        ]
        print(f"  Verified NJT NEC endpoints: {summary_service.calls}")
