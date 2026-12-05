"""Real-Postgres integration tests for Metro-North cross-midnight journeys.

With MNR train_ids keyed on the public train number (PR #2079), the same
train_id ("M695") recurs every weekday and activates GTFS static backfill.
These tests verify against real PostgreSQL that:

1. A cross-midnight train (23:45 Mon -> 00:45 Tue) stays attached to Monday
   after GTFS-RT prunes pre-midnight stops, does not poison Tuesday's
   (M695, Tue) row, completes cleanly on Monday after finishing, and lets
   Tuesday night's real 695 create a fresh active (M695, Tue) row.
2. MNR static GTFS post-midnight 24:xx/25:xx trips (e.g. train 596,
   24:10:00 -> 25:11:00 on Monday's service = 00:10 Tue -> 01:11 Tue) reject
   Tuesday's +24h-shifted static match and backfill from Monday's service day.
3. A cross-midnight train missed before midnight and first seen at 00:05 Tue
   rejects Tuesday night's 23:45 schedule and attaches to Monday instead of
   poisoning (M695, Tue).
4. Static backfill time-divergence guard rejects mismatched schedules (~23h
   away) and falls back to RT-only stops when no matching service day exists.
5. Completed journeys are immutable (late ghost frames cannot mutate them or
   poison the next day) and JIT refresh (collect_journey_details) updates
   cross-midnight runs while rejecting wrong-day train_id collisions.
"""

from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from trackrat.collectors.mnr.client import MnrArrival, MNRClient
from trackrat.collectors.mnr.collector import MNRCollector
from trackrat.models.database import (
    GTFSCalendar,
    GTFSRoute,
    GTFSStopTime,
    GTFSTrip,
    TrainJourney,
)
from trackrat.services.gtfs import GTFSService
from trackrat.utils.time import ET

MON = date(2026, 11, 30)  # Monday
TUE = date(2026, 12, 1)  # Tuesday


class _StubMNRClient(MNRClient):
    """Feed stub returning caller-controlled MnrArrival snapshots (no HTTP)."""

    def __init__(self) -> None:
        super().__init__()
        self.arrivals: list[MnrArrival] = []

    async def get_all_arrivals(self) -> list[MnrArrival]:
        return list(self.arrivals)


def _et(d: date, hour: int, minute: int) -> datetime:
    return ET.localize(datetime(d.year, d.month, d.day, hour, minute, 0))


def _arrival(
    station_code: str,
    gtfs_stop_id: str,
    trip_id: str,
    train_number: str,
    arrival_et: datetime,
    *,
    route_id: str = "1",
    delay_seconds: int = 0,
    track: str | None = None,
) -> MnrArrival:
    utc_time = arrival_et.astimezone(UTC)
    return MnrArrival(
        station_code=station_code,
        gtfs_stop_id=gtfs_stop_id,
        trip_id=trip_id,
        train_number=train_number,
        route_id=route_id,
        direction_id=0,
        headsign="North White Plains",
        arrival_time=utc_time,
        departure_time=utc_time,
        delay_seconds=delay_seconds,
        track=track,
    )


async def _seed_mnr_schedule(
    db: AsyncSession,
    service_days: list[tuple[str, date]],
    trips: list[tuple[str, str, list[tuple[int, str, str]]]],
) -> None:
    """Seed real MNR GTFS static rows into Postgres.

    Args:
        service_days: List of (service_id, active_date).
        trips: List of (service_id, train_number, [(seq, station_code, HH:MM:SS)]).
    """
    GTFSService._service_id_cache.clear()
    route = GTFSRoute(
        data_source="MNR",
        route_id="1",
        route_short_name="",
        route_long_name="Hudson Line",
        route_color="0039A6",
    )
    db.add(route)
    for service_id, day in service_days:
        db.add(
            GTFSCalendar(
                data_source="MNR",
                service_id=service_id,
                monday=True,
                tuesday=True,
                wednesday=True,
                thursday=True,
                friday=True,
                saturday=True,
                sunday=True,
                start_date=day,
                end_date=day,
            )
        )
    await db.flush()

    for idx, (service_id, train_number, stops) in enumerate(trips, start=1):
        trip = GTFSTrip(
            data_source="MNR",
            trip_id=f"MNR_STATIC_{service_id}_{train_number}_{idx}",
            route_id=route.id,
            service_id=service_id,
            trip_headsign="Poughkeepsie",
            train_id=train_number,
            direction_id=0,
        )
        db.add(trip)
        await db.flush()
        for seq, station_code, hhmmss in stops:
            db.add(
                GTFSStopTime(
                    trip_id=trip.id,
                    stop_sequence=seq,
                    gtfs_stop_id=str(seq),
                    station_code=station_code,
                    arrival_time=hhmmss,
                    departure_time=hhmmss,
                )
            )
    await db.commit()


async def _fetch_journeys(db: AsyncSession, train_id: str) -> list[TrainJourney]:
    result = await db.execute(
        select(TrainJourney)
        .where(
            TrainJourney.data_source == "MNR",
            TrainJourney.train_id == train_id,
        )
        .options(selectinload(TrainJourney.stops))
        .order_by(TrainJourney.journey_date)
    )
    return list(result.scalars().all())


@pytest.mark.asyncio
async def test_cross_midnight_train_does_not_poison_next_day(db_session: AsyncSession):
    """Full Mon -> Tue lifecycle for cross-midnight MNR train 695 (23:45 -> 00:45)."""
    stops_695 = [
        (1, "GCT", "23:45:00"),
        (2, "M125", "23:55:00"),
        (3, "MCRH", "24:08:00"),
        (4, "MPOK", "24:45:00"),
    ]
    await _seed_mnr_schedule(
        db_session,
        service_days=[("MON_SVC", MON), ("TUE_SVC", TUE)],
        trips=[
            ("MON_SVC", "695", stops_695),
            ("TUE_SVC", "695", stops_695),
        ],
    )

    client = _StubMNRClient()
    collector = MNRCollector(client=client)

    # 1. 23:40 Mon: train 695 discovered with full pre- and post-midnight stops.
    client.arrivals = [
        _arrival("GCT", "1", "rt_mon_695", "695", _et(MON, 23, 45), track="21"),
        _arrival("M125", "4", "rt_mon_695", "695", _et(MON, 23, 55)),
        _arrival("MCRH", "33", "rt_mon_695", "695", _et(TUE, 0, 8)),
        _arrival("MPOK", "57", "rt_mon_695", "695", _et(TUE, 0, 45)),
    ]
    with patch(
        "trackrat.collectors.mnr.collector.now_et", return_value=_et(MON, 23, 40)
    ):
        stats_1 = await collector.collect(db_session)
    print(f"Step 1 (23:40 Mon) stats={stats_1}")
    assert stats_1["discovered"] == 1
    assert stats_1["errors"] == 0

    journeys = await _fetch_journeys(db_session, "M695")
    assert [j.journey_date for j in journeys] == [MON]
    assert len(journeys[0].stops) == 4
    assert journeys[0].scheduled_departure == _et(MON, 23, 45)
    assert journeys[0].scheduled_arrival == _et(TUE, 0, 45)

    # 2. 00:05 Tue: GTFS-RT prunes passed pre-midnight stops (GCT, M125);
    # first_arrival is now 00:08 Tue (running 2 min late -> 00:10 Tue).
    # Must update (M695, Mon), NOT create (M695, Tue), and NOT expire (M695, Mon).
    client.arrivals = [
        _arrival(
            "MCRH",
            "33",
            "rt_mon_695",
            "695",
            _et(TUE, 0, 10),
            delay_seconds=120,
        ),
        _arrival(
            "MPOK",
            "57",
            "rt_mon_695",
            "695",
            _et(TUE, 0, 47),
            delay_seconds=120,
        ),
    ]
    with patch("trackrat.collectors.mnr.collector.now_et", return_value=_et(TUE, 0, 5)):
        stats_2 = await collector.collect(db_session)
    print(f"Step 2 (00:05 Tue) stats={stats_2}")
    assert stats_2["discovered"] == 0
    assert stats_2["updated"] == 1
    assert stats_2["expired"] == 0

    journeys = await _fetch_journeys(db_session, "M695")
    print(
        f"After 00:05 Tue: journeys={[(j.journey_date, j.is_completed, j.is_expired, j.api_error_count) for j in journeys]}"
    )
    assert [j.journey_date for j in journeys] == [MON]
    mon_journey = journeys[0]
    assert mon_journey.is_completed is False
    assert mon_journey.is_expired is False
    assert mon_journey.api_error_count == 0
    stops_by_code = {s.station_code: s for s in mon_journey.stops}
    assert stops_by_code["MCRH"].actual_arrival.astimezone(ET) == _et(TUE, 0, 10)
    assert stops_by_code["MPOK"].actual_arrival.astimezone(ET) == _et(TUE, 0, 47)

    # 3. 00:49, 00:53, 00:57 Tue: train 695 finished and dropped from the feed
    # (another train keeps the snapshot non-empty so omission expiry runs).
    client.arrivals = [
        _arrival("GCT", "1", "rt_other", "797", _et(TUE, 0, 55)),
        _arrival("M125", "4", "rt_other", "797", _et(TUE, 1, 5)),
    ]
    for minute in (49, 53, 57):
        with patch(
            "trackrat.collectors.mnr.collector.now_et",
            return_value=_et(TUE, 0, minute),
        ):
            stats_exp = await collector.collect(db_session)
        print(f"Step 3 (00:{minute:02d} Tue) stats={stats_exp}")

    journeys = await _fetch_journeys(db_session, "M695")
    assert [j.journey_date for j in journeys] == [MON]
    assert journeys[0].is_expired is True
    assert journeys[0].is_completed is True

    # 4. 23:30 Tue: Tuesday's REAL train 695 enters the feed. Must create a
    # fresh active (M695, Tue) row with Tuesday's static schedule.
    wed = TUE + timedelta(days=1)
    client.arrivals = [
        _arrival("GCT", "1", "rt_tue_695", "695", _et(TUE, 23, 45), track="19"),
        _arrival("M125", "4", "rt_tue_695", "695", _et(TUE, 23, 55)),
        _arrival("MCRH", "33", "rt_tue_695", "695", _et(wed, 0, 8)),
        _arrival("MPOK", "57", "rt_tue_695", "695", _et(wed, 0, 45)),
    ]
    with patch(
        "trackrat.collectors.mnr.collector.now_et", return_value=_et(TUE, 23, 30)
    ):
        stats_4 = await collector.collect(db_session)
    print(f"Step 4 (23:30 Tue) stats={stats_4}")
    assert stats_4["discovered"] == 1
    assert stats_4["errors"] == 0

    journeys = await _fetch_journeys(db_session, "M695")
    print(
        f"After 23:30 Tue: journeys={[(j.journey_date, j.is_completed, j.is_expired, j.scheduled_departure) for j in journeys]}"
    )
    assert [j.journey_date for j in journeys] == [MON, TUE]
    tue_journey = journeys[1]
    assert tue_journey.is_completed is False
    assert tue_journey.is_expired is False
    assert tue_journey.is_cancelled is False
    assert tue_journey.scheduled_departure == _et(TUE, 23, 45)
    assert tue_journey.scheduled_arrival == _et(wed, 0, 45)
    assert len(tue_journey.stops) == 4


@pytest.mark.asyncio
async def test_post_midnight_24xx_static_train_backfills_from_prev_service_day(
    db_session: AsyncSession,
):
    """MNR encodes 00:05-00:15 departures (e.g. train 596) as 24:xx/25:xx on
    the previous service day. Querying Tue produces Wed 00:10 (+24h off) and
    must be rejected in favor of Mon's 24:10 -> Tue 00:10."""
    stops_596 = [
        (1, "GCT", "24:10:00"),
        (2, "M125", "24:20:00"),
        (3, "MCRH", "25:11:00"),
    ]
    await _seed_mnr_schedule(
        db_session,
        service_days=[("MON_SVC", MON), ("TUE_SVC", TUE)],
        trips=[
            ("MON_SVC", "596", stops_596),
            ("TUE_SVC", "596", stops_596),
        ],
    )

    client = _StubMNRClient()
    collector = MNRCollector(client=client)

    # First seen at 00:05 Tue with GCT already dropped from RT (testing static backfill).
    client.arrivals = [
        _arrival("M125", "4", "rt_mon_596", "596", _et(TUE, 0, 20)),
        _arrival("MCRH", "33", "rt_mon_596", "596", _et(TUE, 1, 11)),
    ]
    with patch("trackrat.collectors.mnr.collector.now_et", return_value=_et(TUE, 0, 5)):
        stats = await collector.collect(db_session)
    print(f"596 discovery stats={stats}")
    assert stats["discovered"] == 1

    journeys = await _fetch_journeys(db_session, "M596")
    assert [j.journey_date for j in journeys] == [MON]
    j = journeys[0]
    assert j.origin_station_code == "GCT"
    assert j.scheduled_departure == _et(TUE, 0, 10)
    assert j.scheduled_arrival == _et(TUE, 1, 11)
    assert [s.station_code for s in sorted(j.stops, key=lambda s: s.stop_sequence)] == [
        "GCT",
        "M125",
        "MCRH",
    ]

    # Next cycle at 00:25 Tue updates the same (M596, Mon) row without creating Tue.
    client.arrivals = [
        _arrival("MCRH", "33", "rt_mon_596", "596", _et(TUE, 1, 13), delay_seconds=120),
    ]
    with patch(
        "trackrat.collectors.mnr.collector.now_et", return_value=_et(TUE, 0, 25)
    ):
        stats_2 = await collector.collect(db_session)
    print(f"596 update stats={stats_2}")
    assert stats_2["discovered"] == 0
    assert stats_2["updated"] == 1
    assert [j.journey_date for j in await _fetch_journeys(db_session, "M596")] == [MON]


@pytest.mark.asyncio
async def test_missed_before_midnight_discovery_reattaches_to_prev_day(
    db_session: AsyncSession,
):
    """If the collector missed 695 before midnight and first sees it at 00:05 Tue,
    it must reject Tuesday night's 23:45 static schedule and file the journey
    under Monday so Tuesday's (M695, Tue) slot stays clean."""
    stops_695 = [
        (1, "GCT", "23:45:00"),
        (2, "M125", "23:55:00"),
        (3, "MCRH", "24:08:00"),
        (4, "MPOK", "24:45:00"),
    ]
    await _seed_mnr_schedule(
        db_session,
        service_days=[("MON_SVC", MON), ("TUE_SVC", TUE)],
        trips=[
            ("MON_SVC", "695", stops_695),
            ("TUE_SVC", "695", stops_695),
        ],
    )

    client = _StubMNRClient()
    collector = MNRCollector(client=client)
    client.arrivals = [
        _arrival("MCRH", "33", "rt_mon_695", "695", _et(TUE, 0, 8)),
        _arrival("MPOK", "57", "rt_mon_695", "695", _et(TUE, 0, 45)),
    ]
    with patch("trackrat.collectors.mnr.collector.now_et", return_value=_et(TUE, 0, 5)):
        stats = await collector.collect(db_session)
    print(f"Missed-before-midnight stats={stats}")
    assert stats["discovered"] == 1

    journeys = await _fetch_journeys(db_session, "M695")
    assert [j.journey_date for j in journeys] == [MON]
    assert journeys[0].origin_station_code == "GCT"
    assert journeys[0].scheduled_departure == _et(MON, 23, 45)
    assert journeys[0].scheduled_arrival == _et(TUE, 0, 45)


@pytest.mark.asyncio
async def test_static_backfill_rejects_divergent_schedule(db_session: AsyncSession):
    """When the only static schedule on record is ~23h away from RT arrivals,
    static backfill must be rejected rather than merged onto the wrong run."""
    # Seed ONLY Tuesday night's 23:45 schedule (no Monday schedule exists).
    await _seed_mnr_schedule(
        db_session,
        service_days=[("TUE_SVC", TUE)],
        trips=[
            (
                "TUE_SVC",
                "695",
                [
                    (1, "GCT", "23:45:00"),
                    (2, "MCRH", "24:08:00"),
                    (3, "MPOK", "24:45:00"),
                ],
            )
        ],
    )

    client = _StubMNRClient()
    collector = MNRCollector(client=client)
    client.arrivals = [
        _arrival("MCRH", "33", "rt_mon_695", "695", _et(TUE, 0, 8)),
        _arrival("MPOK", "57", "rt_mon_695", "695", _et(TUE, 0, 45)),
    ]
    with patch("trackrat.collectors.mnr.collector.now_et", return_value=_et(TUE, 0, 5)):
        stats = await collector.collect(db_session)
    print(f"Divergent static fallback stats={stats}")
    assert stats["discovered"] == 1

    journeys = await _fetch_journeys(db_session, "M695")
    assert len(journeys) == 1
    j = journeys[0]
    stops_by_code = {s.station_code: s for s in j.stops}
    # Static backfill from Tuesday night (23:45 Tue -> 00:45 Wed) must be
    # rejected; RT-only fallback sets MCRH/MPOK to 00:08/00:45 Tue and
    # synthesizes a departed GCT 10 min before 00:08 Tue (23:58 Mon).
    assert stops_by_code["MCRH"].scheduled_arrival.astimezone(ET) == _et(TUE, 0, 8)
    assert stops_by_code["MPOK"].scheduled_arrival.astimezone(ET) == _et(TUE, 0, 45)
    assert stops_by_code["GCT"].departure_source == "synthetic_origin"
    assert j.scheduled_departure.astimezone(ET) == _et(MON, 23, 58)
    assert j.scheduled_arrival.astimezone(ET) == _et(TUE, 0, 45)


@pytest.mark.asyncio
async def test_completed_journey_immutable_and_jit_rejects_wrong_day(
    db_session: AsyncSession,
):
    """Completed journeys ignore late ghost frames, and JIT refresh updates
    in-window cross-midnight runs while rejecting wrong-day train_id matches."""
    stops_695 = [
        (1, "GCT", "23:45:00"),
        (2, "MCRH", "24:08:00"),
        (3, "MPOK", "24:45:00"),
    ]
    await _seed_mnr_schedule(
        db_session,
        service_days=[("MON_SVC", MON), ("TUE_SVC", TUE)],
        trips=[
            ("MON_SVC", "695", stops_695),
            ("TUE_SVC", "695", stops_695),
        ],
    )

    client = _StubMNRClient()
    collector = MNRCollector(client=client)

    # Discover (M695, Mon) at 23:40 Mon.
    client.arrivals = [
        _arrival("GCT", "1", "rt_mon_695", "695", _et(MON, 23, 45)),
        _arrival("MCRH", "33", "rt_mon_695", "695", _et(TUE, 0, 8)),
        _arrival("MPOK", "57", "rt_mon_695", "695", _et(TUE, 0, 45)),
    ]
    with patch(
        "trackrat.collectors.mnr.collector.now_et", return_value=_et(MON, 23, 40)
    ):
        await collector.collect(db_session)

    mon_journey = (await _fetch_journeys(db_session, "M695"))[0]

    # JIT refresh across midnight (00:05 Tue) MUST update Monday's journey.
    client.arrivals = [
        _arrival("MCRH", "33", "rt_mon_695", "695", _et(TUE, 0, 12), delay_seconds=240),
        _arrival("MPOK", "57", "rt_mon_695", "695", _et(TUE, 0, 49), delay_seconds=240),
    ]
    with patch("trackrat.collectors.mnr.collector.now_et", return_value=_et(TUE, 0, 5)):
        await collector.collect_journey_details(db_session, mon_journey)
        await db_session.commit()
    mon_journey = (await _fetch_journeys(db_session, "M695"))[0]
    assert mon_journey.actual_arrival.astimezone(ET) == _et(TUE, 0, 49)

    # JIT refresh with TUESDAY NIGHT'S train 695 (~24h later) MUST NOT overwrite
    # Monday's journey even though train_id == "M695" matches.
    wed = TUE + timedelta(days=1)
    client.arrivals = [
        _arrival("GCT", "1", "rt_tue_695", "695", _et(TUE, 23, 45)),
        _arrival("MCRH", "33", "rt_tue_695", "695", _et(wed, 0, 8)),
        _arrival("MPOK", "57", "rt_tue_695", "695", _et(wed, 0, 45)),
    ]
    with patch(
        "trackrat.collectors.mnr.collector.now_et", return_value=_et(TUE, 23, 30)
    ):
        await collector.collect_journey_details(db_session, mon_journey)
        await db_session.commit()
    mon_journey = (await _fetch_journeys(db_session, "M695"))[0]
    print(f"After wrong-day JIT: actual_arrival={mon_journey.actual_arrival}")
    assert mon_journey.actual_arrival.astimezone(ET) == _et(TUE, 0, 49)

    # Mark (M695, Mon) completed, then send a late ghost frame at 01:05 Tue.
    # Must neither mutate (M695, Mon) nor create a poisoned (M695, Tue).
    mon_journey.is_completed = True
    await db_session.commit()

    client.arrivals = [
        _arrival("MPOK", "57", "rt_mon_695", "695", _et(TUE, 1, 2)),
    ]
    with patch("trackrat.collectors.mnr.collector.now_et", return_value=_et(TUE, 1, 5)):
        ghost_stats = await collector.collect(db_session)
    print(f"Ghost frame stats={ghost_stats}")
    assert ghost_stats["discovered"] == 0
    assert ghost_stats["updated"] == 0
    journeys = await _fetch_journeys(db_session, "M695")
    assert [j.journey_date for j in journeys] == [MON]
    assert journeys[0].actual_arrival.astimezone(ET) == _et(TUE, 0, 49)
