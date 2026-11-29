"""Subway boards must not list timetable trains planned work has removed (#2000).

Production, 2026-11-22: with the C rerouted via the D/F, 42 St-Port Authority
showed nine SCHEDULED C rows and no OBSERVED one; with the H replaced by
shuttle buses, Broad Channel listed H trains all evening. MTA runs planned-work
service as replacement trips under ids absent from the static bundle, and
those omit the stops they skip, so the static trips they replace simply never
appear in the real-time feed. ``DepartureService._drop_subway_phantoms`` drops
the rows those trips leave behind; these tests drive it through
``get_departures`` against real GTFS and journey rows.
"""

from datetime import date, datetime, time, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from trackrat.models.database import (
    GTFSCalendar,
    GTFSRoute,
    GTFSStopTime,
    GTFSTrip,
    JourneyStop,
    ServiceAlert,
    TrainJourney,
)
from trackrat.services.departure import DepartureService
from trackrat.services.gtfs import GTFSService
from trackrat.utils.time import ET

SERVICE_DATE = date(2026, 11, 28)  # a Saturday
NOW = ET.localize(datetime.combine(SERVICE_DATE, time(19, 15)))


def _at(hh: int, mm: int) -> datetime:
    return ET.localize(datetime.combine(SERVICE_DATE, time(hh, mm)))


async def _seed_static_trips(
    db: AsyncSession, route_id: str, trips: list[tuple[str, str, str, str, str]]
) -> None:
    """Seed Saturday trips as (trip_id, from_code, dep, to_code, arr).

    Trip ids follow the supplemented bundle's real shape, so each one carries
    its origin time (hundredths of a minute past midnight) like MTA's do.
    """
    if not await db.get(GTFSCalendar, 1):
        db.add(
            GTFSCalendar(
                data_source="SUBWAY",
                service_id="Saturday",
                monday=False,
                tuesday=False,
                wednesday=False,
                thursday=False,
                friday=False,
                saturday=True,
                sunday=False,
                start_date=date(2026, 11, 1),
                end_date=date(2027, 5, 15),
            )
        )
    route = GTFSRoute(
        data_source="SUBWAY", route_id=route_id, route_short_name=route_id
    )
    db.add(route)
    await db.flush()
    for trip_id, from_code, dep, to_code, arr in trips:
        trip = GTFSTrip(
            data_source="SUBWAY",
            trip_id=trip_id,
            route_id=route.id,
            service_id="Saturday",
            trip_headsign="Uptown",
            direction_id=0,
        )
        db.add(trip)
        await db.flush()
        for seq, code, clock in ((1, from_code, dep), (2, to_code, arr)):
            db.add(
                GTFSStopTime(
                    trip_id=trip.id,
                    stop_sequence=seq,
                    gtfs_stop_id=code,
                    station_code=code,
                    arrival_time=clock,
                    departure_time=clock,
                )
            )
    await db.flush()


def _live_journey(
    train_id: str, line: str, stops: list[tuple[str, datetime]], updated: datetime
) -> TrainJourney:
    journey = TrainJourney(
        train_id=train_id,
        journey_date=SERVICE_DATE,
        data_source="SUBWAY",
        observation_type="OBSERVED",
        line_code=line,
        line_name=line,
        line_color="#0039A6",
        destination="Uptown",
        origin_station_code=stops[0][0],
        terminal_station_code=stops[-1][0],
        scheduled_departure=stops[0][1],
        first_seen_at=updated - timedelta(minutes=30),
        last_updated_at=updated,
        has_complete_journey=True,
        update_count=5,
    )
    journey.stops = [
        JourneyStop(
            station_code=code,
            station_name=code,
            stop_sequence=seq,
            scheduled_arrival=when,
            scheduled_departure=when,
            has_departed_station=False,
        )
        for seq, (code, when) in enumerate(stops, start=1)
    ]
    return journey


async def _seed_rerouted_c(db: AsyncSession, feed_updated: datetime) -> None:
    """42 St -> 59 St with the C rerouted, as on 2026-11-22.

    - ``S91_111000`` left its origin at 18:30 and is not in the feed (MTA runs
      its replacement on the D/F): a phantom.
    - ``S91_112000`` left at 18:40 and *is* running, 3 minutes late: its
      OBSERVED row is on the board, outside the merge's ±1 min fallback key.
    - ``S91_117000`` leaves its origin at 19:30, after "now": kept.
    - The rerouted replacement trip is live but never stops at 42 St.
    """
    await _seed_static_trips(
        db,
        "C",
        [
            ("L0S5-1-3038-S91_111000_C..N04R", "SA27", "19:28:00", "SA24", "19:33:00"),
            ("L0S5-1-3038-S91_112000_C..N04R", "SA27", "19:35:00", "SA24", "19:40:00"),
            ("L0S5-1-3038-S91_117000_C..N04R", "SA27", "19:50:00", "SA24", "19:55:00"),
        ],
    )
    db.add(
        _live_journey(
            "SC-twin", "C", [("SA27", _at(19, 38)), ("SA24", _at(19, 43))], feed_updated
        )
    )
    db.add(
        _live_journey(
            "SC-reroute",
            "C",
            [("SD20", _at(19, 30)), ("SF18", _at(19, 36))],
            feed_updated,
        )
    )
    await db.commit()


async def _board(db: AsyncSession, from_code: str, to_code: str) -> list[tuple]:
    GTFSService._service_id_cache.clear()
    with patch("trackrat.services.departure.now_et", return_value=NOW):
        response = await DepartureService().get_departures(
            db, from_station=from_code, to_station=to_code, data_sources=["SUBWAY"]
        )
    board = [
        (
            d.line.code,
            d.departure.scheduled_time.astimezone(ET).strftime("%H:%M"),
            d.observation_type,
        )
        for d in response.departures
    ]
    print(f"\nboard {from_code}->{to_code} at {NOW:%H:%M}: {board}")
    return board


@pytest.mark.asyncio
async def test_started_trip_missing_from_live_feed_is_dropped(db_session):
    """Only the running twin and the not-yet-started trip remain.

    Before #2000 this board also listed 19:28 (a trip not running) and 19:35
    (the running twin's own timetable row, double-listed beside it).
    """
    await _seed_rerouted_c(db_session, feed_updated=NOW - timedelta(minutes=1))

    board = await _board(db_session, "SA27", "SA24")

    assert board == [("C", "19:38", "OBSERVED"), ("C", "19:50", "SCHEDULED")]


@pytest.mark.asyncio
async def test_stale_feed_keeps_the_timetable(db_session):
    """A collector outage is not evidence the trips stopped running.

    With the newest C collection 20 minutes old the line is not live, so the
    board degrades to the timetable exactly as it did before #2000.
    """
    await _seed_rerouted_c(db_session, feed_updated=NOW - timedelta(minutes=20))

    board = await _board(db_session, "SA27", "SA24")

    assert [row for row in board if row[2] == "SCHEDULED"] == [
        ("C", "19:28", "SCHEDULED"),
        ("C", "19:35", "SCHEDULED"),
        ("C", "19:50", "SCHEDULED"),
    ]


async def _seed_bused_h(db: AsyncSession, alert: ServiceAlert) -> None:
    """Broad Channel -> Rockaway Park, with no H journey in the live feed."""
    await _seed_static_trips(
        db,
        "H",
        [
            (
                "BFA26GEN-H026-Saturday-00_116000_H..S21R",
                "SH04",
                "19:40:00",
                "SH15",
                "19:50:00",
            ),
            (
                "BFA26GEN-H026-Saturday-00_119000_H..S21R",
                "SH04",
                "20:10:00",
                "SH15",
                "20:20:00",
            ),
        ],
    )
    db.add(alert)
    await db.commit()


def _h_alert(**overrides) -> ServiceAlert:
    fields = {
        "alert_id": "lmm:planned_work:35775",
        "data_source": "SUBWAY",
        "alert_type": "planned_work",
        "affected_route_ids": ["H"],
        "header_text": (
            "In Southeast Queens, [H] Rockaway Park Shuttle is replaced by free "
            "shuttle buses"
        ),
        "active_periods": [
            {"start": int(_at(18, 0).timestamp()), "end": int(_at(20, 0).timestamp())}
        ],
        "is_active": True,
    }
    fields.update(overrides)
    return ServiceAlert(**fields)


@pytest.mark.asyncio
async def test_line_out_of_service_drops_rows_inside_the_alert(db_session):
    """The 19:40 H falls inside the bus replacement; the 20:10 H does not."""
    await _seed_bused_h(db_session, _h_alert())

    board = await _board(db_session, "SH04", "SH15")

    assert board == [("H", "20:10", "SCHEDULED")]


@pytest.mark.asyncio
async def test_partial_suspension_headline_keeps_a_dark_line(db_session):
    """A headline naming a segment is not a whole-line suspension.

    The feed has no H journey, but "between" means the alert may not cover
    this station, so the timetable stays.
    """
    await _seed_bused_h(
        db_session,
        _h_alert(header_text="[H] is suspended between Broad Channel and Beach 90 St"),
    )

    board = await _board(db_session, "SH04", "SH15")

    assert board == [("H", "19:40", "SCHEDULED"), ("H", "20:10", "SCHEDULED")]


@pytest.mark.asyncio
async def test_resolved_alert_keeps_a_dark_line(db_session):
    """An alert the collector has marked inactive suppresses nothing."""
    await _seed_bused_h(db_session, _h_alert(is_active=False))

    board = await _board(db_session, "SH04", "SH15")

    assert board == [("H", "19:40", "SCHEDULED"), ("H", "20:10", "SCHEDULED")]


@pytest.mark.asyncio
async def test_live_line_ignores_out_of_service_headline(db_session):
    """A line running in the feed is judged by the feed, not by the headline.

    With an H journey live, the 19:40 H (origin 19:20, after "now") has not
    started and stays despite the bus-replacement alert.
    """
    await _seed_bused_h(db_session, _h_alert())
    db_session.add(
        _live_journey(
            "SH-live",
            "H",
            [("SH01", _at(19, 20)), ("SH03", _at(19, 26))],
            NOW - timedelta(minutes=1),
        )
    )
    await db_session.commit()

    board = await _board(db_session, "SH04", "SH15")

    assert board == [("H", "19:40", "SCHEDULED"), ("H", "20:10", "SCHEDULED")]


@pytest.mark.asyncio
async def test_completed_trip_does_not_keep_a_line_live(db_session):
    """The line's last train finishing a minute ago is not live service.

    It keeps the stamp from the cycle that completed it, so without the
    ``is_completed`` guard the H would count as live and the 19:40 H, not yet
    started, would survive the bus-replacement alert.
    """
    await _seed_bused_h(db_session, _h_alert())
    finished = _live_journey(
        "SH-done",
        "H",
        [("SH01", _at(18, 50)), ("SH03", _at(18, 56))],
        NOW - timedelta(minutes=1),
    )
    finished.is_completed = True
    db_session.add(finished)
    await db_session.commit()

    board = await _board(db_session, "SH04", "SH15")

    assert board == [("H", "20:10", "SCHEDULED")]
