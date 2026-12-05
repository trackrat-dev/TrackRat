"""
Integration tests for line-scoped upcoming departures
(DepartureService.get_departures with line_codes, issue #1567 / PR #1585 review).

The web line-detail timeline's upcoming feed uses /trains/departures in line
mode. Because two lines can share terminal stations (NJT Main and Bergen
County both run Hoboken->Suffern), the `line_codes` filter scopes the board to
one line. Critically, the filter is applied to the merged departures list
*before* the limit, so a shared-terminal sibling with several earlier
departures cannot consume the limit and hide this line's next train.

Uses `skip_gtfs_merge=True` to keep the test hermetic (no GTFS static data in
the test DB); the line filter runs on the real-time list regardless.
"""

from datetime import timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.services.departure import DepartureService
from trackrat.utils.time import now_et


def _make_upcoming_journey(
    *,
    train_id: str,
    line_code: str,
    line_name: str,
    departs_in_minutes: int,
    origin: str = "HB",
    destination: str = "SF",
) -> TrainJourney:
    """NJT journey with an upcoming origin departure and a downstream stop."""
    departure = now_et() + timedelta(minutes=departs_in_minutes)
    arrival = departure + timedelta(minutes=50)
    journey = TrainJourney(
        train_id=train_id,
        journey_date=departure.date(),
        data_source="NJT",
        line_code=line_code,
        line_name=line_name,
        line_color="#00A94F",
        destination="Suffern",
        origin_station_code=origin,
        terminal_station_code=destination,
        scheduled_departure=departure,
        first_seen_at=now_et() - timedelta(minutes=30),
        last_updated_at=now_et() - timedelta(minutes=1),
        has_complete_journey=True,
        update_count=1,
        is_cancelled=False,
        is_completed=False,
        is_expired=False,
    )
    journey.stops = [
        JourneyStop(
            station_code=origin,
            station_name="Hoboken",
            scheduled_departure=departure,
            stop_sequence=0,
            has_departed_station=False,
        ),
        JourneyStop(
            station_code=destination,
            station_name="Suffern",
            scheduled_arrival=arrival,
            stop_sequence=1,
            has_departed_station=False,
        ),
    ]
    return journey


async def _seed(db_session: AsyncSession) -> None:
    """Three Bergen trains departing before a single (later) Main train.

    This is the shared-terminal shape that exposes the limit-before-filter bug:
    with a small limit and no line filter, the three earlier Bergen trains fill
    the board and the Main train is never returned.
    """
    db_session.add_all(
        [
            _make_upcoming_journey(
                train_id="BERGEN_1",
                line_code="BE",
                line_name="Bergen County Line",
                departs_in_minutes=10,
            ),
            _make_upcoming_journey(
                train_id="BERGEN_2",
                line_code="BE",
                line_name="Bergen County Line",
                departs_in_minutes=20,
            ),
            _make_upcoming_journey(
                train_id="BERGEN_3",
                line_code="BE",
                line_name="Bergen County Line",
                departs_in_minutes=30,
            ),
            _make_upcoming_journey(
                train_id="MAIN_1",
                line_code="MA",
                line_name="Main Line",
                departs_in_minutes=40,
            ),
            # Legacy mixed-case Main row (parse_njt_line_code truncation),
            # departing latest of all.
            _make_upcoming_journey(
                train_id="MAIN_2",
                line_code="Ma",
                line_name="Main Line",
                departs_in_minutes=50,
            ),
        ]
    )
    await db_session.commit()


@pytest.mark.asyncio
class TestDeparturesLineFilter:
    """DepartureService.get_departures line_codes behavioral coverage."""

    async def test_line_codes_scope_the_board(self, db_session: AsyncSession):
        await _seed(db_session)
        service = DepartureService()

        main = await service.get_departures(
            db_session,
            "HB",
            "SF",
            hide_departed=True,
            data_sources=["NJT"],
            skip_gtfs_merge=True,
            line_codes=["MA", "Ma"],
        )
        bergen = await service.get_departures(
            db_session,
            "HB",
            "SF",
            hide_departed=True,
            data_sources=["NJT"],
            skip_gtfs_merge=True,
            line_codes=["BE", "Be"],
        )

        assert {d.train_id for d in main.departures} == {"MAIN_1", "MAIN_2"}, (
            "line_codes=['MA','Ma'] must return both Main variants and exclude "
            f"Bergen; got {[d.train_id for d in main.departures]}"
        )
        assert {d.train_id for d in bergen.departures} == {
            "BERGEN_1",
            "BERGEN_2",
            "BERGEN_3",
        }, (
            "line_codes=['BE','Be'] must return only Bergen trains; got "
            f"{[d.train_id for d in bergen.departures]}"
        )

    async def test_line_filter_applied_before_limit(self, db_session: AsyncSession):
        """The reviewer's core concern (PR #1585): a shared-terminal sibling's
        earlier departures must not consume the limit and hide this line's next
        train. The filter runs before the limit, so a Main-scoped request with a
        limit of 2 still returns the (later) Main train even though three Bergen
        trains depart first."""
        await _seed(db_session)
        service = DepartureService()

        # Sanity check: without a line filter, limit=2 returns the two earliest
        # (both Bergen) — the Main train is crowded out. This is the bug the
        # line filter fixes.
        combined = await service.get_departures(
            db_session,
            "HB",
            "SF",
            limit=2,
            hide_departed=True,
            data_sources=["NJT"],
            skip_gtfs_merge=True,
        )
        assert [d.train_id for d in combined.departures] == ["BERGEN_1", "BERGEN_2"], (
            "Precondition: unfiltered limit=2 should return the two earliest "
            f"(Bergen) trains; got {[d.train_id for d in combined.departures]}"
        )

        # With the line filter, the Main train survives despite the small limit
        # because filtering happens before truncation.
        main = await service.get_departures(
            db_session,
            "HB",
            "SF",
            limit=2,
            hide_departed=True,
            data_sources=["NJT"],
            skip_gtfs_merge=True,
            line_codes=["MA", "Ma"],
        )
        assert [d.train_id for d in main.departures] == ["MAIN_1", "MAIN_2"], (
            "line_codes must be applied before the limit so the sibling line's "
            "earlier departures can't hide the Main train; got "
            f"{[d.train_id for d in main.departures]}"
        )

    async def test_omitting_line_codes_keeps_combined_board(
        self, db_session: AsyncSession
    ):
        await _seed(db_session)
        service = DepartureService()

        combined = await service.get_departures(
            db_session,
            "HB",
            "SF",
            hide_departed=True,
            data_sources=["NJT"],
            skip_gtfs_merge=True,
        )

        assert {d.train_id for d in combined.departures} == {
            "BERGEN_1",
            "BERGEN_2",
            "BERGEN_3",
            "MAIN_1",
            "MAIN_2",
        }, "Omitting line_codes must keep the combined board unchanged"


async def _seed_njt_main_bergen_gtfs(db_session: AsyncSession, service_date) -> None:
    """Seed NJT GTFS with combined MNBN/MNBNP routes plus Pascack Valley (PASC).

    Mirrors NJT's real rail_data.zip where Main Line and Bergen County Line
    share route_short_name="MNBN" (and Port Jervis "MNBNP") with no "BE" route:
    - 1251: MNBN outbound via Bergen (HB -> SE -> RF -> PL -> RW -> SF)
    - 1252: MNBN inbound via Bergen (SF -> RW -> PL -> RF -> SE -> HB)
    - 1253: MNBN later outbound via Bergen (HB -> SE -> RF -> RW -> SF)
    - 1151: MNBN outbound via Main (HB -> SE -> PS -> RN -> RW -> SF)
    - 1153: MNBN later outbound via Main (HB -> SE -> PS -> RW -> SF)
    - 51:   MNBNP Port Jervis outbound via Bergen (HB -> SE -> RF -> RW -> SF -> PO)
    - 1601: PASC Pascack Valley outbound (HB -> SE -> SV)
    """
    from trackrat.models.database import (
        GTFSCalendarDate,
        GTFSRoute,
        GTFSStopTime,
        GTFSTrip,
    )

    mnbn = GTFSRoute(
        data_source="NJT",
        route_id="5",
        route_short_name="MNBN",
        route_long_name="Main/Bergen County Line",
        route_color="FFD411",
    )
    mnbnp = GTFSRoute(
        data_source="NJT",
        route_id="6",
        route_short_name="MNBNP",
        route_long_name="Port Jervis Line",
        route_color="F7F7F7",
    )
    pasc = GTFSRoute(
        data_source="NJT",
        route_id="13",
        route_short_name="PASC",
        route_long_name="Pascack Valley Line",
        route_color="90278E",
    )
    db_session.add_all([mnbn, mnbnp, pasc])
    await db_session.flush()

    db_session.add(
        GTFSCalendarDate(
            data_source="NJT",
            service_id="SVC1",
            date=service_date,
            exception_type=1,
        )
    )

    trips_spec = [
        (
            mnbn.id,
            "gtfs-1251",
            "1251",
            "SUFFERN",
            0,
            [
                ("HB", "10:00:00"),
                ("SE", "10:10:00"),
                ("RF", "10:18:00"),
                ("PL", "10:25:00"),
                ("RW", "10:35:00"),
                ("SF", "10:55:00"),
            ],
        ),
        (
            mnbn.id,
            "gtfs-1252",
            "1252",
            "HOBOKEN",
            1,
            [
                ("SF", "10:05:00"),
                ("RW", "10:25:00"),
                ("PL", "10:35:00"),
                ("RF", "10:42:00"),
                ("SE", "10:50:00"),
                ("HB", "11:00:00"),
            ],
        ),
        (
            mnbn.id,
            "gtfs-1253",
            "1253",
            "SUFFERN",
            0,
            [
                ("HB", "12:00:00"),
                ("SE", "12:10:00"),
                ("RF", "12:18:00"),
                ("RW", "12:35:00"),
                ("SF", "12:55:00"),
            ],
        ),
        (
            mnbn.id,
            "gtfs-1151",
            "1151",
            "SUFFERN",
            0,
            [
                ("HB", "10:15:00"),
                ("SE", "10:25:00"),
                ("PS", "10:35:00"),
                ("RN", "10:45:00"),
                ("RW", "10:55:00"),
                ("SF", "11:15:00"),
            ],
        ),
        (
            mnbn.id,
            "gtfs-1153",
            "1153",
            "SUFFERN",
            0,
            [
                ("HB", "12:15:00"),
                ("SE", "12:25:00"),
                ("PS", "12:35:00"),
                ("RW", "12:55:00"),
                ("SF", "13:15:00"),
            ],
        ),
        (
            mnbnp.id,
            "gtfs-51",
            "51",
            "PORT JERVIS",
            0,
            [
                ("HB", "11:00:00"),
                ("SE", "11:10:00"),
                ("RF", "11:18:00"),
                ("RW", "11:35:00"),
                ("SF", "11:55:00"),
                ("PO", "13:05:00"),
            ],
        ),
        (
            pasc.id,
            "gtfs-1601",
            "1601",
            "SPRING VALLEY",
            0,
            [
                ("HB", "10:30:00"),
                ("SE", "10:40:00"),
                ("SV", "11:30:00"),
            ],
        ),
    ]

    for route_id, trip_id, train_id, headsign, direction_id, stops in trips_spec:
        trip = GTFSTrip(
            data_source="NJT",
            trip_id=trip_id,
            route_id=route_id,
            service_id="SVC1",
            trip_headsign=headsign,
            train_id=train_id,
            direction_id=direction_id,
        )
        db_session.add(trip)
        await db_session.flush()
        db_session.add_all(
            [
                GTFSStopTime(
                    trip_id=trip.id,
                    stop_sequence=seq,
                    gtfs_stop_id=code,
                    station_code=code,
                    arrival_time=ts,
                    departure_time=ts,
                )
                for seq, (code, ts) in enumerate(stops, start=1)
            ]
        )
    await db_session.flush()


@pytest.mark.asyncio
class TestNjtBergenGtfsLineFilter:
    """NJT GTFS combines Main and Bergen County onto MNBN/MNBNP ('MA').

    Regression tests for issue #2093: lines=BE / lines=BE,Be must return
    Bergen County GTFS trips (labeled 'BE') on future dates, schedule_only
    queries, and same-day GTFS merge, while excluding Main Line trains on
    shared trunk segments (and vice versa for lines=MA).
    """

    async def test_bergen_only_pair_future_and_schedule_only(
        self, db_session: AsyncSession
    ) -> None:
        from datetime import date, datetime, time
        from unittest.mock import patch

        from trackrat.services.gtfs import GTFSService
        from trackrat.utils.time import ET

        GTFSService._service_id_cache.clear()
        target_date = date(2026, 11, 10)
        await _seed_njt_main_bergen_gtfs(db_session, target_date)
        service = DepartureService()

        # Future date (now is the day before)
        day_before = ET.localize(datetime.combine(date(2026, 11, 9), time(12, 0)))
        with patch("trackrat.services.departure.now_et", return_value=day_before):
            outbound = await service.get_departures(
                db_session,
                "HB",
                "RF",
                date=target_date,
                data_sources=["NJT"],
                line_codes=["BE", "Be"],
            )
            inbound = await service.get_departures(
                db_session,
                "RF",
                "HB",
                date=target_date,
                data_sources=["NJT"],
                line_codes=["BE", "Be"],
            )

        out_summary = [
            (d.train_id, d.line.code, d.line.name) for d in outbound.departures
        ]
        in_summary = [
            (d.train_id, d.line.code, d.line.name) for d in inbound.departures
        ]
        print(f"future HB->RF lines=BE,Be: {out_summary}")
        print(f"future RF->HB lines=BE,Be: {in_summary}")
        assert out_summary == [
            ("1251", "BE", "Bergen County Line"),
            ("51", "BE", "Port Jervis Line"),
            ("1253", "BE", "Bergen County Line"),
        ]
        assert in_summary == [("1252", "BE", "Bergen County Line")]

        # schedule_only=True on the service date itself (even late at night)
        same_night = ET.localize(datetime.combine(target_date, time(22, 0)))
        with patch("trackrat.services.departure.now_et", return_value=same_night):
            sched_only = await service.get_departures(
                db_session,
                "HB",
                "RF",
                date=target_date,
                data_sources=["NJT"],
                line_codes=["BE", "Be"],
                schedule_only=True,
            )

        sched_summary = [(d.train_id, d.line.code) for d in sched_only.departures]
        print(f"schedule_only HB->RF lines=BE,Be: {sched_summary}")
        assert sched_summary == [("1251", "BE"), ("51", "BE"), ("1253", "BE")]

    async def test_shared_trunk_separates_bergen_and_main_and_supports_multi_line(
        self, db_session: AsyncSession
    ) -> None:
        from datetime import date, datetime, time
        from unittest.mock import patch

        from trackrat.services.gtfs import GTFSService
        from trackrat.utils.time import ET

        GTFSService._service_id_cache.clear()
        target_date = date(2026, 11, 11)
        await _seed_njt_main_bergen_gtfs(db_session, target_date)
        service = DepartureService()

        day_before = ET.localize(datetime.combine(date(2026, 11, 10), time(12, 0)))
        with patch("trackrat.services.departure.now_et", return_value=day_before):
            bergen_trunk = await service.get_departures(
                db_session,
                "HB",
                "SF",
                date=target_date,
                data_sources=["NJT"],
                line_codes=["BE", "Be"],
            )
            main_trunk = await service.get_departures(
                db_session,
                "HB",
                "SF",
                date=target_date,
                data_sources=["NJT"],
                line_codes=["MA", "Ma"],
            )
            both_trunk = await service.get_departures(
                db_session,
                "HB",
                "SF",
                date=target_date,
                data_sources=["NJT"],
                line_codes=["MA", "BE"],
            )
            unfiltered_trunk = await service.get_departures(
                db_session,
                "HB",
                "SF",
                date=target_date,
                data_sources=["NJT"],
            )
            bergen_plus_pv = await service.get_departures(
                db_session,
                "HB",
                "SE",
                date=target_date,
                data_sources=["NJT"],
                line_codes=["BE", "PV"],
            )
            main_plus_pv = await service.get_departures(
                db_session,
                "HB",
                "SE",
                date=target_date,
                data_sources=["NJT"],
                line_codes=["MA", "PV"],
            )

        be_rows = [(d.train_id, d.line.code) for d in bergen_trunk.departures]
        ma_rows = [(d.train_id, d.line.code) for d in main_trunk.departures]
        both_rows = [(d.train_id, d.line.code) for d in both_trunk.departures]
        unfiltered_rows = [
            (d.train_id, d.line.code) for d in unfiltered_trunk.departures
        ]
        be_pv_rows = [(d.train_id, d.line.code) for d in bergen_plus_pv.departures]
        ma_pv_rows = [(d.train_id, d.line.code) for d in main_plus_pv.departures]
        print(f"HB->SF lines=BE,Be: {be_rows}")
        print(f"HB->SF lines=MA,Ma: {ma_rows}")
        print(f"HB->SF lines=MA,BE: {both_rows}")
        print(f"HB->SF unfiltered:  {unfiltered_rows}")
        print(f"HB->SE lines=BE,PV: {be_pv_rows}")
        print(f"HB->SE lines=MA,PV: {ma_pv_rows}")

        assert be_rows == [("1251", "BE"), ("51", "BE"), ("1253", "BE")]
        assert ma_rows == [("1151", "MA"), ("1153", "MA")]
        expected_all_trunk = [
            ("1251", "BE"),
            ("1151", "MA"),
            ("51", "BE"),
            ("1253", "BE"),
            ("1153", "MA"),
        ]
        assert both_rows == expected_all_trunk
        assert unfiltered_rows == expected_all_trunk
        assert be_pv_rows == [
            ("1251", "BE"),
            ("1601", "PV"),
            ("51", "BE"),
            ("1253", "BE"),
        ]
        assert ma_pv_rows == [
            ("1151", "MA"),
            ("1601", "PV"),
            ("1153", "MA"),
        ]

    async def test_same_day_gtfs_merge_backfills_and_dedups_bergen_trains(
        self, db_session: AsyncSession
    ) -> None:
        from datetime import date, datetime, time
        from unittest.mock import patch

        from trackrat.services.gtfs import GTFSService
        from trackrat.utils.time import ET

        GTFSService._service_id_cache.clear()
        today = date(2026, 11, 12)
        fixed_now = ET.localize(datetime.combine(today, time(9, 30)))
        await _seed_njt_main_bergen_gtfs(db_session, today)

        # Seed real-time OBSERVED 1251 (Bergen, 10:00) and 1151 (Main, 10:15).
        # Later Bergen trains 51 (11:00) and 1253 (12:00), and later Main train
        # 1153 (12:15), exist ONLY in GTFS.
        for train_id, line_code, line_name, dep_time in [
            (
                "1251",
                "BE",
                "Bergen County Line",
                ET.localize(datetime(2026, 11, 12, 10, 0)),
            ),
            ("1151", "MA", "Main Line", ET.localize(datetime(2026, 11, 12, 10, 15))),
        ]:
            journey = TrainJourney(
                train_id=train_id,
                journey_date=today,
                data_source="NJT",
                line_code=line_code,
                line_name=line_name,
                line_color="#98A8BF" if line_code == "BE" else "#FFD411",
                destination="Suffern",
                origin_station_code="HB",
                terminal_station_code="SF",
                scheduled_departure=dep_time,
                first_seen_at=fixed_now - timedelta(minutes=15),
                last_updated_at=fixed_now - timedelta(minutes=1),
                observation_type="OBSERVED",
                has_complete_journey=True,
                update_count=1,
                is_cancelled=False,
                is_completed=False,
                is_expired=False,
            )
            journey.stops = [
                JourneyStop(
                    station_code="HB",
                    station_name="Hoboken",
                    scheduled_departure=dep_time,
                    stop_sequence=0,
                    has_departed_station=False,
                ),
                JourneyStop(
                    station_code="SF",
                    station_name="Suffern",
                    scheduled_arrival=dep_time + timedelta(minutes=55),
                    stop_sequence=1,
                    has_departed_station=False,
                ),
            ]
            db_session.add(journey)
        await db_session.flush()

        service = DepartureService()
        with (
            patch("trackrat.services.departure.now_et", return_value=fixed_now),
            patch("trackrat.services.gtfs.now_et", return_value=fixed_now),
        ):
            bergen_board = await service.get_departures(
                db_session,
                "HB",
                "SF",
                date=today,
                hide_departed=True,
                data_sources=["NJT"],
                line_codes=["BE", "Be"],
                skip_gtfs_merge=False,
            )
            rf_board = await service.get_departures(
                db_session,
                "HB",
                "RF",
                date=today,
                hide_departed=True,
                data_sources=["NJT"],
                line_codes=["BE", "Be"],
                skip_gtfs_merge=False,
            )

        hb_sf = [
            (d.train_id, d.line.code, d.observation_type)
            for d in bergen_board.departures
        ]
        hb_rf = [
            (d.train_id, d.line.code, d.observation_type) for d in rf_board.departures
        ]
        print(f"same-day merged HB->SF lines=BE,Be: {hb_sf}")
        print(f"same-day merged HB->RF lines=BE,Be: {hb_rf}")

        # 1251 deduplicates to the OBSERVED DB row; 51 and 1253 backfill from
        # GTFS as SCHEDULED 'BE'; Main Line 1151 and 1153 are excluded.
        assert hb_sf == [
            ("1251", "BE", "OBSERVED"),
            ("51", "BE", "SCHEDULED"),
            ("1253", "BE", "SCHEDULED"),
        ]
        # HB->RF has no DB rows stopping at RF; GTFS backfills all future Bergen trains
        # (1251 at 10:00 is 30 min away > NJT stale cutoff, plus 51 and 1253).
        assert hb_rf == [
            ("1251", "BE", "SCHEDULED"),
            ("51", "BE", "SCHEDULED"),
            ("1253", "BE", "SCHEDULED"),
        ]

    async def test_gtfs_train_details_labels_bergen_vs_main_trips(
        self, db_session: AsyncSession
    ) -> None:
        from datetime import date

        from trackrat.services.gtfs import GTFSService

        GTFSService._service_id_cache.clear()
        target_date = date(2026, 11, 13)
        await _seed_njt_main_bergen_gtfs(db_session, target_date)
        gtfs_service = GTFSService()

        bergen_details = await gtfs_service.get_train_details(
            db_session, "1251", target_date, "NJT"
        )
        pj_bergen_details = await gtfs_service.get_train_details(
            db_session, "51", target_date, "NJT"
        )
        main_details = await gtfs_service.get_train_details(
            db_session, "1151", target_date, "NJT"
        )

        assert bergen_details is not None
        assert pj_bergen_details is not None
        assert main_details is not None
        print(
            f"details: 1251={bergen_details.line}, "
            f"51={pj_bergen_details.line}, 1151={main_details.line}"
        )
        assert (bergen_details.line.code, bergen_details.line.name) == (
            "BE",
            "Bergen County Line",
        )
        assert (pj_bergen_details.line.code, pj_bergen_details.line.name) == (
            "BE",
            "Port Jervis Line",
        )
        assert (main_details.line.code, main_details.line.name) == (
            "MA",
            "Main/Bergen County Line",
        )
