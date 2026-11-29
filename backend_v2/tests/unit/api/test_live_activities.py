"""Tests for the Live Activity registration endpoint.

Covers issue #1050: when train_ids collide across transit systems, the Live
Activity must carry data_source so backend push updates target the right
journey. Also issue #1928: GTFS-scheduled subway train ids exceed 30 chars,
issue #1979: trips arriving after the registration expires are refused, and
issue #2046: the token follows the run (journey_date) the client named.
"""

import asyncio
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from starlette.testclient import TestClient

from trackrat.api.live_activities import LIVE_ACTIVITY_TTL
from trackrat.models.database import (
    GTFSCalendar,
    GTFSRoute,
    GTFSStopTime,
    GTFSTrip,
    JourneyStop,
    LiveActivityToken,
    TrainJourney,
)
from trackrat.services.apns import ApnsSendResult
from trackrat.services.gtfs import GTFSService
from trackrat.services.scheduler import SchedulerService
from trackrat.utils.time import normalize_to_et, now_et


def test_register_persists_data_source(e2e_client: TestClient, sync_engine):
    """data_source on the request body must be saved on the token row."""
    resp = e2e_client.post(
        "/api/v2/live-activities/register",
        json={
            "push_token": "tok-issue-1050-amtrak",
            "activity_id": "act-1",
            "train_number": "1989",
            "origin_code": "NYP",
            "destination_code": "WAS",
            "data_source": "AMTRAK",
        },
    )
    assert resp.status_code == 200, resp.text

    Session = sessionmaker(bind=sync_engine)
    with Session() as session:
        token = session.scalar(
            select(LiveActivityToken).where(
                LiveActivityToken.push_token == "tok-issue-1050-amtrak"
            )
        )
        assert token is not None
        assert token.data_source == "AMTRAK"


def test_register_accepts_missing_data_source_for_legacy_clients(
    e2e_client: TestClient, sync_engine
):
    """Older iOS clients omit data_source entirely; we must still accept them."""
    resp = e2e_client.post(
        "/api/v2/live-activities/register",
        json={
            "push_token": "tok-legacy-client",
            "activity_id": "act-legacy",
            "train_number": "1989",
            "origin_code": "NYP",
            "destination_code": "WAS",
        },
    )
    assert resp.status_code == 200, resp.text

    Session = sessionmaker(bind=sync_engine)
    with Session() as session:
        token = session.scalar(
            select(LiveActivityToken).where(
                LiveActivityToken.push_token == "tok-legacy-client"
            )
        )
        assert token is not None
        assert token.data_source is None


def test_register_updates_existing_token_data_source(
    e2e_client: TestClient, sync_engine
):
    """Re-registering the same push_token must overwrite data_source so users
    who restart a Live Activity for a different system pick up the new value."""
    payload = {
        "push_token": "tok-reregister",
        "activity_id": "act-reregister",
        "train_number": "1989",
        "origin_code": "NYP",
        "destination_code": "WAS",
        "data_source": "AMTRAK",
    }
    assert (
        e2e_client.post("/api/v2/live-activities/register", json=payload).status_code
        == 200
    )
    payload["data_source"] = "NJT"
    assert (
        e2e_client.post("/api/v2/live-activities/register", json=payload).status_code
        == 200
    )

    Session = sessionmaker(bind=sync_engine)
    with Session() as session:
        token = session.scalar(
            select(LiveActivityToken).where(
                LiveActivityToken.push_token == "tok-reregister"
            )
        )
        assert token is not None
        assert token.data_source == "NJT"


def test_register_accepts_long_subway_gtfs_train_id(
    e2e_client: TestClient, sync_engine
):
    """Issue #1928: a scheduled subway train's id is its untruncated GTFS trip
    id (34 chars here). At varchar(30) the INSERT raised
    StringDataRightTruncationError and registration returned 500."""
    train_id = "S6X-L0S2-6-1091-S01_055500_6..S02R"
    assert len(train_id) == 34
    resp = e2e_client.post(
        "/api/v2/live-activities/register",
        json={
            "push_token": "tok-issue-1928-subway",
            "activity_id": "act-1928",
            "train_number": train_id,
            "origin_code": "S635",
            "destination_code": "S631",
            "data_source": "SUBWAY",
        },
    )
    print(f"status={resp.status_code} body={resp.text}")
    assert resp.status_code == 200, resp.text

    Session = sessionmaker(bind=sync_engine)
    with Session() as session:
        token = session.scalar(
            select(LiveActivityToken).where(
                LiveActivityToken.push_token == "tok-issue-1928-subway"
            )
        )
        assert token is not None
        assert token.train_number == train_id


def test_register_rejects_train_number_over_max_length(
    e2e_client: TestClient, sync_engine
):
    """An id wider than the column is a 422 validation error, not a DB 500,
    and nothing is stored."""
    resp = e2e_client.post(
        "/api/v2/live-activities/register",
        json={
            "push_token": "tok-too-long",
            "activity_id": "act-too-long",
            "train_number": "X" * 65,
            "origin_code": "S635",
            "destination_code": "S631",
            "data_source": "SUBWAY",
        },
    )
    print(f"status={resp.status_code} body={resp.text}")
    assert resp.status_code == 422

    Session = sessionmaker(bind=sync_engine)
    with Session() as session:
        assert (
            session.scalar(
                select(LiveActivityToken).where(
                    LiveActivityToken.push_token == "tok-too-long"
                )
            )
            is None
        )


# --- Issue #1979: refuse registrations the push job can't serve -------------


def _register_payload(push_token: str) -> dict[str, str]:
    return {
        "push_token": push_token,
        "activity_id": f"act-{push_token}",
        "train_number": "A106",
        "origin_code": "WS",
        "destination_code": "NY",
        "data_source": "AMTRAK",
    }


def _add_journey(
    sync_engine,
    destination_arrival: datetime,
    *,
    is_cancelled: bool = False,
    is_completed: bool = False,
) -> None:
    """Store today's A106 WS -> NY run, arriving at NY at destination_arrival."""
    departure = destination_arrival - timedelta(hours=3)
    journey = TrainJourney(
        train_id="A106",
        journey_date=now_et().date(),
        line_code="NE",
        destination="New York Penn Station",
        origin_station_code="WS",
        terminal_station_code="NY",
        data_source="AMTRAK",
        observation_type="SCHEDULED",
        scheduled_departure=departure,
        scheduled_arrival=destination_arrival,
        is_cancelled=is_cancelled,
        is_completed=is_completed,
    )
    journey.stops = [
        JourneyStop(
            station_code="WS",
            station_name="Washington Union Station",
            stop_sequence=1,
            scheduled_departure=departure,
        ),
        JourneyStop(
            station_code="NY",
            station_name="New York Penn Station",
            stop_sequence=2,
            scheduled_arrival=destination_arrival,
        ),
    ]
    with sessionmaker(bind=sync_engine)() as session:
        session.add(journey)
        session.commit()


def _stored_token(sync_engine, push_token: str) -> LiveActivityToken | None:
    with sessionmaker(bind=sync_engine)() as session:
        return session.scalar(
            select(LiveActivityToken).where(LiveActivityToken.push_token == push_token)
        )


def test_register_accepts_trip_arriving_inside_ttl(e2e_client: TestClient, sync_engine):
    """A trip that ends before the registration expires is registered, and the
    returned expiry is LIVE_ACTIVITY_TTL out."""
    _add_journey(sync_engine, now_et() + LIVE_ACTIVITY_TTL - timedelta(minutes=10))
    before = now_et()
    resp = e2e_client.post(
        "/api/v2/live-activities/register", json=_register_payload("tok-1979-ok")
    )
    print(f"status={resp.status_code} body={resp.text}")
    assert resp.status_code == 200, resp.text
    expires_at = datetime.fromisoformat(resp.json()["expires_at"])
    assert before + LIVE_ACTIVITY_TTL <= expires_at <= now_et() + LIVE_ACTIVITY_TTL
    assert _stored_token(sync_engine, "tok-1979-ok") is not None


def test_register_refuses_trip_arriving_after_ttl(e2e_client: TestClient, sync_engine):
    """Issue #1979: the WS -> NY A106 feedback case. Pushes for a trip arriving
    after the registration expires stop mid-ride, so it is a 422 with nothing
    stored."""
    _add_journey(sync_engine, now_et() + LIVE_ACTIVITY_TTL + timedelta(minutes=10))
    resp = e2e_client.post(
        "/api/v2/live-activities/register", json=_register_payload("tok-1979-late")
    )
    print(f"status={resp.status_code} body={resp.text}")
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == "arrives_after_expiry"
    assert _stored_token(sync_engine, "tok-1979-late") is None


@pytest.mark.parametrize("flag", ["is_cancelled", "is_completed"])
def test_register_accepts_cancelled_or_completed_journey(
    e2e_client: TestClient, sync_engine, flag: str
):
    """A start from stale cached data can register after the backend already
    knows the run is over. The token must be stored so the push job sends the
    end push with its reason instead of leaving the activity stale."""
    _add_journey(sync_engine, now_et() + timedelta(hours=1), **{flag: True})
    push_token = f"tok-1979-{flag}"
    resp = e2e_client.post(
        "/api/v2/live-activities/register", json=_register_payload(push_token)
    )
    print(f"{flag} status={resp.status_code} body={resp.text}")
    assert resp.status_code == 200, resp.text
    token = _stored_token(sync_engine, push_token)
    assert token is not None and token.is_active


def test_register_refuses_gtfs_only_trip_arriving_after_ttl(
    e2e_client: TestClient, sync_engine
):
    """A GTFS-only NJT train has no journey row until registration materializes
    one, so the arrival check must run on the materialized row. GTFS clock times
    are offsets from the service day's midnight and may pass 24:00, which keeps
    the trip 7h-8h out whatever hour the test runs."""
    GTFSService._service_id_cache.clear()
    now = now_et()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)

    def gtfs_clock(at: datetime) -> str:
        seconds = int((at - midnight).total_seconds())
        return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:00"

    with sessionmaker(bind=sync_engine)() as session:
        route = GTFSRoute(data_source="NJT", route_id="NEC", route_short_name="NEC")
        session.add(route)
        session.flush()
        session.add(
            GTFSCalendar(
                data_source="NJT",
                service_id="DAILY",
                monday=True,
                tuesday=True,
                wednesday=True,
                thursday=True,
                friday=True,
                saturday=True,
                sunday=True,
                start_date=now.date() - timedelta(days=1),
                end_date=now.date() + timedelta(days=1),
            )
        )
        trip = GTFSTrip(
            data_source="NJT",
            trip_id="trip-3096",
            route_id=route.id,
            service_id="DAILY",
            trip_headsign="Trenton",
            train_id="3096",
            direction_id=0,
        )
        session.add(trip)
        session.flush()
        for code, seq, at in [
            ("NY", 1, now + timedelta(hours=7)),
            ("TR", 2, now + timedelta(hours=8)),
        ]:
            session.add(
                GTFSStopTime(
                    trip_id=trip.id,
                    stop_sequence=seq,
                    gtfs_stop_id=code,
                    station_code=code,
                    arrival_time=gtfs_clock(at),
                    departure_time=gtfs_clock(at),
                )
            )
        session.commit()

    resp = e2e_client.post(
        "/api/v2/live-activities/register",
        json={
            "push_token": "tok-1979-gtfs-only",
            "activity_id": "act-1979-gtfs-only",
            "train_number": "3096",
            "origin_code": "NY",
            "destination_code": "TR",
            "data_source": "NJT",
        },
    )
    print(f"status={resp.status_code} body={resp.text}")
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == "arrives_after_expiry"
    assert _stored_token(sync_engine, "tok-1979-gtfs-only") is None
    with sessionmaker(bind=sync_engine)() as session:
        materialized = session.scalar(
            select(TrainJourney).where(TrainJourney.train_id == "3096")
        )
        assert materialized is not None, "check must have run on a materialized row"
        # A request without journey_date (older clients) materializes today's run.
        assert materialized.journey_date == now.date()


def test_register_allows_destination_missing_from_journey(
    e2e_client: TestClient, sync_engine
):
    """With no stop at the requested destination the arrival is unknown, so the
    check fails open rather than refusing a trip it cannot judge."""
    _add_journey(sync_engine, now_et() + LIVE_ACTIVITY_TTL + timedelta(hours=2))
    payload = _register_payload("tok-1979-unknown-dest") | {"destination_code": "PH"}
    resp = e2e_client.post("/api/v2/live-activities/register", json=payload)
    print(f"status={resp.status_code} body={resp.text}")
    assert resp.status_code == 200, resp.text


# --- Issue #2046: an overnight run is dated tomorrow --------------------------
#
# NJT (#1499) and Amtrak date an overnight run by its own departure. At 23:45 a
# rider starts a Live Activity for the 00:30 departure: that run is dated
# tomorrow, while today's row for the same number is the one that left at 00:30
# this morning and is already completed. Without the run's date the lookup
# picks today's row and the push job ends the activity at once as "completed".


class _RecordingApns:
    """Stands in for APNs (an external service the push job cannot reach in
    tests) and records what would have been sent to each token."""

    def __init__(self) -> None:
        self.updates: list[tuple[str, dict]] = []
        self.ends: list[tuple[str, dict]] = []

    async def send_live_activity_update(self, push_token: str, state: dict):
        self.updates.append((push_token, state))
        return ApnsSendResult.SUCCESS

    async def send_live_activity_end(self, push_token: str, state: dict):
        self.ends.append((push_token, state))
        return ApnsSendResult.SUCCESS


# (train_id, data_source, origin, destination, ride length) for each provider
# that dates overnight runs by their own departure.
OVERNIGHT_RUNS = {
    "NJT": ("3830", "NJT", "NY", "TR", timedelta(minutes=80)),
    "AMTRAK": ("A99", "AMTRAK", "NY", "WS", timedelta(hours=3, minutes=25)),
}


@pytest.fixture
def late_evening(monkeypatch) -> datetime:
    """Freeze the ET clock the register endpoint, the shared lookup and the
    push job read at 23:45 today."""
    frozen = now_et().replace(hour=23, minute=45, second=0, microsecond=0)
    for module in (
        "trackrat.api.live_activities",
        "trackrat.utils.train",
        "trackrat.services.scheduler",
    ):
        monkeypatch.setattr(f"{module}.now_et", lambda: frozen)
    return frozen


def _add_run(
    sync_engine,
    run: tuple[str, str, str, str, timedelta],
    journey_date,
    departure: datetime,
    *,
    is_completed: bool,
    last_updated_at: datetime,
) -> None:
    """Store one run of ``run``'s train number, origin -> destination."""
    train_id, data_source, origin, destination, ride = run
    journey = TrainJourney(
        train_id=train_id,
        journey_date=journey_date,
        line_code="NE",
        destination=destination,
        origin_station_code=origin,
        terminal_station_code=destination,
        data_source=data_source,
        observation_type="OBSERVED",
        scheduled_departure=departure,
        scheduled_arrival=departure + ride,
        is_completed=is_completed,
        last_updated_at=last_updated_at,
    )
    journey.stops = [
        JourneyStop(
            station_code=origin,
            station_name=origin,
            stop_sequence=1,
            scheduled_departure=departure,
            has_departed_station=is_completed,
        ),
        JourneyStop(
            station_code=destination,
            station_name=destination,
            stop_sequence=2,
            scheduled_arrival=departure + ride,
            has_departed_station=is_completed,
        ),
    ]
    with sessionmaker(bind=sync_engine)() as session:
        session.add(journey)
        session.commit()


async def _run_push_job(sync_engine, apns: _RecordingApns) -> None:
    """One tick of the real push job against the test database."""
    with patch("trackrat.services.scheduler.NJTransitClient"):
        scheduler = SchedulerService(apns_service=apns)  # type: ignore[arg-type]
    scheduler._sync_engine = sync_engine

    async def run_now(db, task_name, minimum_interval_seconds, task_func):
        await task_func()
        return True

    with patch("trackrat.services.scheduler.run_with_freshness_check", run_now):
        await scheduler.update_live_activities()


@pytest.mark.parametrize("provider", sorted(OVERNIGHT_RUNS))
def test_push_job_follows_tonights_overnight_run_not_this_mornings(
    e2e_client: TestClient, sync_engine, late_evening: datetime, provider: str
):
    """Issue #2046. A token carrying tomorrow's journey_date gets an update for
    tonight's run, never the end push this morning's completed run would send.
    A legacy token (no journey_date) for the same train keeps the 2-day window,
    which still resolves to this morning's run: unchanged behavior."""
    run = OVERNIGHT_RUNS[provider]
    train_id, data_source, origin, destination, _ = run
    today = late_evening.date()
    tomorrow = today + timedelta(days=1)
    midnight = late_evening.replace(hour=0, minute=0)
    _add_run(
        sync_engine,
        run,
        today,
        midnight + timedelta(minutes=30),
        is_completed=True,
        last_updated_at=midnight + timedelta(hours=3),
    )
    _add_run(
        sync_engine,
        run,
        tomorrow,
        midnight + timedelta(days=1, minutes=30),
        is_completed=False,
        last_updated_at=late_evening,
    )

    base = {
        "train_number": train_id,
        "origin_code": origin,
        "destination_code": destination,
        "data_source": data_source,
    }
    dated = e2e_client.post(
        "/api/v2/live-activities/register",
        json=base
        | {
            "push_token": f"tok-2046-{provider}-dated",
            "activity_id": "act-dated",
            "journey_date": tomorrow.isoformat(),
        },
    )
    legacy = e2e_client.post(
        "/api/v2/live-activities/register",
        json=base
        | {"push_token": f"tok-2046-{provider}-legacy", "activity_id": "act-legacy"},
    )
    print(f"dated: {dated.status_code} {dated.text}")
    print(f"legacy: {legacy.status_code} {legacy.text}")
    assert dated.status_code == 200 and legacy.status_code == 200
    assert _stored_token(sync_engine, f"tok-2046-{provider}-dated").journey_date == (
        tomorrow
    )
    assert _stored_token(sync_engine, f"tok-2046-{provider}-legacy").journey_date is (
        None
    )

    apns = _RecordingApns()
    asyncio.run(_run_push_job(sync_engine, apns))
    print(f"updates={[t for t, _ in apns.updates]} ends={apns.ends}")

    assert [t for t, _ in apns.updates] == [f"tok-2046-{provider}-dated"]
    assert apns.updates[0][1]["hasTrainDeparted"] is False
    assert [(t, s["endReason"]) for t, s in apns.ends] == [
        (f"tok-2046-{provider}-legacy", "completed")
    ]
    assert _stored_token(sync_engine, f"tok-2046-{provider}-dated").is_active


def test_register_judges_arrival_on_the_dated_run(
    e2e_client: TestClient, sync_engine, late_evening: datetime
):
    """The 6h arrival check must judge the run the client named. Tonight's
    00:30 run reaching its destination at 06:30 is past the 05:45 expiry and
    is refused, although this morning's completed run of the same number would
    have been accepted (a legacy request still is)."""
    run = ("3830", "NJT", "NY", "TR", timedelta(hours=6))
    today = late_evening.date()
    midnight = late_evening.replace(hour=0, minute=0)
    _add_run(
        sync_engine,
        run,
        today,
        midnight + timedelta(minutes=30),
        is_completed=True,
        last_updated_at=midnight + timedelta(hours=7),
    )
    _add_run(
        sync_engine,
        run,
        today + timedelta(days=1),
        midnight + timedelta(days=1, minutes=30),
        is_completed=False,
        last_updated_at=late_evening,
    )
    payload = {
        "push_token": "tok-2046-late",
        "activity_id": "act-2046-late",
        "train_number": "3830",
        "origin_code": "NY",
        "destination_code": "TR",
        "data_source": "NJT",
    }
    dated = e2e_client.post(
        "/api/v2/live-activities/register",
        json=payload | {"journey_date": (today + timedelta(days=1)).isoformat()},
    )
    print(f"dated: {dated.status_code} {dated.text}")
    assert dated.status_code == 422, dated.text
    assert dated.json()["detail"] == "arrives_after_expiry"
    assert _stored_token(sync_engine, "tok-2046-late") is None

    legacy = e2e_client.post("/api/v2/live-activities/register", json=payload)
    print(f"legacy: {legacy.status_code} {legacy.text}")
    assert legacy.status_code == 200, legacy.text


def test_register_materializes_gtfs_only_run_on_its_journey_date(
    e2e_client: TestClient, sync_engine, late_evening: datetime
):
    """A GTFS-only overnight train has no journey row until registration
    materializes one. It must be built for the date the client sent (tomorrow's
    service day, where the 00:30 trip runs), not for today's, whose 00:30 trip
    left this morning."""
    GTFSService._service_id_cache.clear()
    today = late_evening.date()
    tomorrow = today + timedelta(days=1)
    with sessionmaker(bind=sync_engine)() as session:
        route = GTFSRoute(data_source="NJT", route_id="NEC", route_short_name="NEC")
        session.add(route)
        session.flush()
        session.add(
            GTFSCalendar(
                data_source="NJT",
                service_id="DAILY",
                monday=True,
                tuesday=True,
                wednesday=True,
                thursday=True,
                friday=True,
                saturday=True,
                sunday=True,
                start_date=today - timedelta(days=1),
                end_date=tomorrow + timedelta(days=1),
            )
        )
        trip = GTFSTrip(
            data_source="NJT",
            trip_id="trip-3830",
            route_id=route.id,
            service_id="DAILY",
            trip_headsign="Trenton",
            train_id="3830",
            direction_id=0,
        )
        session.add(trip)
        session.flush()
        for code, seq, clock in [("NY", 1, "00:30:00"), ("TR", 2, "01:50:00")]:
            session.add(
                GTFSStopTime(
                    trip_id=trip.id,
                    stop_sequence=seq,
                    gtfs_stop_id=code,
                    station_code=code,
                    arrival_time=clock,
                    departure_time=clock,
                )
            )
        session.commit()

    resp = e2e_client.post(
        "/api/v2/live-activities/register",
        json={
            "push_token": "tok-2046-gtfs",
            "activity_id": "act-2046-gtfs",
            "train_number": "3830",
            "origin_code": "NY",
            "destination_code": "TR",
            "data_source": "NJT",
            "journey_date": tomorrow.isoformat(),
        },
    )
    print(f"status={resp.status_code} body={resp.text}")
    assert resp.status_code == 200, resp.text
    with sessionmaker(bind=sync_engine)() as session:
        rows = session.scalars(
            select(TrainJourney).where(TrainJourney.train_id == "3830")
        ).all()
        print([(r.journey_date, r.scheduled_departure) for r in rows])
        assert [r.journey_date for r in rows] == [tomorrow]
        assert normalize_to_et(rows[0].scheduled_departure) == late_evening.replace(
            hour=0, minute=30
        ) + timedelta(days=1)


def test_reregister_replaces_journey_date(e2e_client: TestClient, sync_engine):
    """Re-registering a push token for another run stores the new run's date,
    and a request without one clears it back to the legacy lookup."""
    payload = _register_payload("tok-2046-rereg")
    tomorrow = now_et().date() + timedelta(days=1)
    for journey_date, expected in [
        (now_et().date().isoformat(), now_et().date()),
        (tomorrow.isoformat(), tomorrow),
        (None, None),
    ]:
        body = (
            payload
            if journey_date is None
            else payload | {"journey_date": journey_date}
        )
        resp = e2e_client.post("/api/v2/live-activities/register", json=body)
        print(f"journey_date={journey_date}: {resp.status_code} {resp.text}")
        assert resp.status_code == 200, resp.text
        assert _stored_token(sync_engine, "tok-2046-rereg").journey_date == expected
