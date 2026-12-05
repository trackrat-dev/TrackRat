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
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from trackrat.collectors.subway.collector import _generate_train_id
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


async def _seed_skipping_d(db: AsyncSession, feed_updated: datetime) -> None:
    """Norwood -> Fort Hamilton Pkwy, as the D skipped it on 2026-11-28.

    The feed listed tonight's Coney Island-bound D trips 45-55 min before they
    started, as the static trips minus their path suffix ("121750_D..S") and
    minus the three skipped stops. None of these has left its origin at 19:15:

    - ``117000`` is listed under its full key, 3 minutes late, and stops here.
    - ``118000`` is listed under its short key and skips Fort Hamilton Pkwy.
    - ``119000`` is not listed yet.
    """
    await _seed_static_trips(
        db,
        "D",
        [
            ("L0S5-D-2042-S21_117000_D..S07R", "SD01", "19:30:00", "SB13", "20:35:00"),
            ("L0S5-D-2042-S21_118000_D..S07R", "SD01", "19:40:00", "SB13", "20:45:00"),
            ("L0S5-D-2042-S21_119000_D..S07R", "SD01", "19:50:00", "SB13", "20:55:00"),
        ],
    )
    db.add(
        _live_journey(
            _generate_train_id("117000_D..S07R", "D"),
            "D",
            [("SD01", _at(19, 33)), ("SB13", _at(20, 38))],
            feed_updated,
        )
    )
    db.add(
        _live_journey(
            _generate_train_id("118000_D..S", "D"),
            "D",
            [("SD01", _at(19, 40)), ("SB16", _at(20, 50))],
            feed_updated,
        )
    )
    await db.commit()


@pytest.mark.asyncio
async def test_listed_trip_replaces_its_timetable_row_before_it_starts(db_session):
    """A trip the feed lists is judged by the feed, started or not.

    Before this, the board also listed 19:30 (the late twin's own timetable
    row) and 19:40 (a train the feed says skips this stop), each until 5 min
    before it was due.
    """
    await _seed_skipping_d(db_session, feed_updated=NOW - timedelta(minutes=1))

    board = await _board(db_session, "SD01", "SB13")

    assert board == [("D", "19:33", "OBSERVED"), ("D", "19:50", "SCHEDULED")]


@pytest.mark.asyncio
async def test_stale_feed_keeps_listed_trips_timetable_rows(db_session):
    """Listings from a stalled collector are not evidence of anything."""
    await _seed_skipping_d(db_session, feed_updated=NOW - timedelta(minutes=20))

    board = await _board(db_session, "SD01", "SB13")

    assert [row for row in board if row[2] == "SCHEDULED"] == [
        ("D", "19:30", "SCHEDULED"),
        ("D", "19:40", "SCHEDULED"),
        ("D", "19:50", "SCHEDULED"),
    ]


@pytest.mark.asyncio
async def test_expired_listing_no_longer_replaces_its_timetable_row(db_session):
    """A trip dropped from the latest snapshot is no longer being tracked.

    The collector expires it without touching ``last_updated_at``, so inside
    the stale window it would still match its timetable row. Without the
    ``is_expired`` guard the 19:40 row stayed hidden although the feed had
    stopped listing its trip.
    """
    await _seed_skipping_d(db_session, feed_updated=NOW - timedelta(minutes=1))
    dropped = (
        await db_session.execute(
            select(TrainJourney).where(
                TrainJourney.train_id == _generate_train_id("118000_D..S", "D")
            )
        )
    ).scalar_one()
    dropped.is_expired = True
    await db_session.commit()

    board = await _board(db_session, "SD01", "SB13")

    print(f"board with 118000 expired: {board}")
    assert board == [
        ("D", "19:33", "OBSERVED"),
        ("D", "19:40", "SCHEDULED"),
        ("D", "19:50", "SCHEDULED"),
    ]


@pytest.mark.asyncio
async def test_short_key_needs_the_same_origin(db_session):
    """Two trips can share an origin time, route and direction.

    The bundle has such pairs every day, like these two 4 trips leaving New
    Lots Av and Crown Hts-Utica Av at the same second. The feed lists the
    Utica one under the short key; the New Lots one, not listed yet, stays.
    """
    await _seed_static_trips(
        db_session,
        "4",
        [
            (
                "L0S5-4-2044-S19_117500_4..N02X057",
                "S257",
                "19:35:00",
                "S401",
                "20:50:00",
            ),
            (
                "L0S5-4-2044-S19_117500_4..N06X033",
                "S250",
                "19:35:00",
                "S401",
                "20:45:00",
            ),
        ],
    )
    db_session.add(
        _live_journey(
            _generate_train_id("117500_4..N", "4"),
            "4",
            [("S250", _at(19, 35)), ("S401", _at(20, 45))],
            NOW - timedelta(minutes=1),
        )
    )
    await db_session.commit()

    assert await _board(db_session, "S257", "S401") == [("4", "19:35", "SCHEDULED")]
    assert await _board(db_session, "S250", "S401") == [("4", "19:35", "OBSERVED")]


@pytest.mark.asyncio
async def test_same_key_from_another_service_day_is_not_the_trip(db_session):
    """Trip keys recur daily; yesterday's run does not list today's."""
    await _seed_static_trips(
        db_session,
        "D",
        [("L0S5-D-2042-S21_117500_D..S07R", "SD01", "19:35:00", "SB13", "20:40:00")],
    )
    yesterday = _live_journey(
        _generate_train_id("117500_D..S", "D"),
        "D",
        [
            ("SD01", _at(19, 35) - timedelta(days=1)),
            ("SB16", _at(20, 45) - timedelta(days=1)),
        ],
        NOW - timedelta(minutes=1),
    )
    yesterday.journey_date = SERVICE_DATE - timedelta(days=1)
    db_session.add(yesterday)
    await db_session.commit()

    board = await _board(db_session, "SD01", "SB13")

    assert board == [("D", "19:35", "SCHEDULED")]


@pytest.mark.asyncio
async def test_unprefixed_sir_row_is_matched_by_its_own_trip_id(db_session):
    """SIR's static ids start with "S", so its rows carry no "S{route}-" prefix.

    The origin check must still find the static trip: here a Tottenville-bound
    trip the feed lists under its short key, cut back to Arthur Kill.
    """
    await _seed_static_trips(
        db_session,
        "SI",
        [
            (
                "SIR-FA2017-SI017-Saturday-00_117500_SI..S03R",
                "SS31",
                "19:35:00",
                "SS09",
                "20:20:00",
            )
        ],
    )
    db_session.add(
        _live_journey(
            _generate_train_id("117500_SI..S", "SI"),
            "SI",
            [("SS31", _at(19, 35)), ("SS11", _at(20, 15))],
            NOW - timedelta(minutes=1),
        )
    )
    await db_session.commit()

    board = await _board(db_session, "SS31", "SS09")

    assert board == []


@pytest.mark.asyncio
async def test_drop_subway_phantoms_scopes_sql_queries(db_session):
    """Issue #2084: _drop_subway_phantoms must scope live journeys to
    candidate_lines, use DISTINCT ON (trip_id) for short-key origin lookup, and
    project only needed ServiceAlert columns."""
    from sqlalchemy import event

    # Seed a D trip (short-key matched, with an unmapped leading stop before SD01)
    # and an H trip (dark line with an active bus-replacement alert), plus an
    # unrelated live 1-train journey that must not be queried.
    await _seed_static_trips(
        db_session,
        "D",
        [("L0S5-D-2042-S21_118000_D..S07R", "SD01", "19:40:00", "SB13", "20:45:00")],
    )
    d_trip = (
        await db_session.execute(
            select(GTFSTrip).where(GTFSTrip.trip_id == "L0S5-D-2042-S21_118000_D..S07R")
        )
    ).scalar_one()
    # Add an unmapped stop at stop_sequence=0 and extra trailing stops to confirm
    # DISTINCT ON + station_code IS NOT NULL picks SD01 as the static origin.
    db_session.add_all(
        [
            GTFSStopTime(
                trip_id=d_trip.id,
                stop_sequence=0,
                gtfs_stop_id="UNMAPPED",
                station_code=None,
                arrival_time="19:35:00",
                departure_time="19:35:00",
            ),
            GTFSStopTime(
                trip_id=d_trip.id,
                stop_sequence=3,
                gtfs_stop_id="SB16",
                station_code="SB16",
                arrival_time="20:50:00",
                departure_time="20:50:00",
            ),
        ]
    )
    # Seed H on the same board station SD01? Use separate boards for D (short-key)
    # and H (out-of-service alert) while capturing all executed SQL.
    await _seed_bused_h(
        db_session,
        _h_alert(description_text="Large description payload not needed"),
    )
    db_session.add(
        _live_journey(
            _generate_train_id("118000_D..S", "D"),
            "D",
            [("SD01", _at(19, 40)), ("SB16", _at(20, 50))],
            NOW - timedelta(minutes=1),
        )
    )
    db_session.add(
        _live_journey(
            "S1-unrelated",
            "1",
            [("S101", _at(19, 30)), ("S142", _at(20, 20))],
            NOW - timedelta(minutes=1),
        )
    )
    await db_session.commit()

    executed_sql: list[str] = []

    def _capture_sql(_conn, _cursor, statement, _parameters, _context, _executemany):
        executed_sql.append(statement)

    sync_engine = db_session.bind.sync_engine
    event.listen(sync_engine, "before_cursor_execute", _capture_sql)
    try:
        # Board 1: D short-key trip (verifies line_code IN + DISTINCT ON)
        d_board = await _board(db_session, "SD01", "SB13")
        # Board 2: H dark line (verifies ServiceAlert column projection)
        h_board = await _board(db_session, "SH04", "SH15")
    finally:
        event.remove(sync_engine, "before_cursor_execute", _capture_sql)

    assert d_board == []
    assert h_board == [("H", "20:10", "SCHEDULED")]

    live_queries = [
        sql
        for sql in executed_sql
        if "FROM train_journeys" in sql
        and "JOIN journey_stops" not in sql
        and "train_journeys.origin_station_code" in sql
    ]
    assert live_queries, "Expected _drop_subway_phantoms live TrainJourney query"
    assert all(
        "train_journeys.line_code IN" in sql for sql in live_queries
    ), f"Live journey query must scope to candidate_lines: {live_queries}"

    origin_queries = [
        sql
        for sql in executed_sql
        if "FROM gtfs_trips JOIN gtfs_stop_times" in sql
        and "gtfs_trips.trip_id IN" in sql
    ]
    assert origin_queries, "Expected short-key static origin lookup query"
    assert any(
        "DISTINCT ON (gtfs_trips.trip_id)" in sql
        and "gtfs_stop_times.station_code IS NOT NULL" in sql
        for sql in origin_queries
    ), f"Origin lookup must use DISTINCT ON with non-null station_code: {origin_queries}"

    alert_queries = [sql for sql in executed_sql if "FROM service_alerts" in sql]
    assert alert_queries, "Expected ServiceAlert planned_work query for dark line H"
    for sql in alert_queries:
        assert "service_alerts.affected_route_ids" in sql
        assert "service_alerts.header_text" in sql
        assert "service_alerts.active_periods" in sql
        assert "service_alerts.description_text" not in sql
        assert "service_alerts.affected_stop_ids" not in sql
