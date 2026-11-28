"""Tests for the Live Activity registration endpoint.

Covers issue #1050: when train_ids collide across transit systems, the Live
Activity must carry data_source so backend push updates target the right
journey. Also issue #1928: GTFS-scheduled subway train ids exceed 30 chars,
and issue #1979: trips the push job can't serve are refused.
"""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from starlette.testclient import TestClient

from trackrat.api.live_activities import LIVE_ACTIVITY_TTL
from trackrat.models.database import JourneyStop, LiveActivityToken, TrainJourney
from trackrat.utils.time import now_et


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


@pytest.mark.parametrize(
    ("arrival_offset", "flags", "expected_reason"),
    [
        (LIVE_ACTIVITY_TTL + timedelta(minutes=10), {}, "arrives_after_expiry"),
        (timedelta(hours=1), {"is_cancelled": True}, "cancelled"),
        (timedelta(hours=-1), {"is_completed": True}, "completed"),
    ],
)
def test_register_refuses_untrackable_journey(
    e2e_client: TestClient,
    sync_engine,
    arrival_offset: timedelta,
    flags: dict[str, bool],
    expected_reason: str,
):
    """Issue #1979: the WS -> NY A106 feedback case. Pushes for a trip arriving
    after the registration expires stop mid-ride, and a cancelled or completed
    run has nothing to push, so all three are a 422 with nothing stored."""
    _add_journey(sync_engine, now_et() + arrival_offset, **flags)
    push_token = f"tok-1979-{expected_reason}"
    resp = e2e_client.post(
        "/api/v2/live-activities/register", json=_register_payload(push_token)
    )
    print(f"flags={flags} status={resp.status_code} body={resp.text}")
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == expected_reason
    assert _stored_token(sync_engine, push_token) is None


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
