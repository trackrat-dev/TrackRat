"""
Integration test (real Postgres, captured SEPTA payloads) for issue #2001.

A late SEPTA Regional Rail train was marked completed at its *scheduled*
terminal time and frozen while it was still running: once completed,
``_process_trip`` never updates the journey again. On 2026-11-28 train 8352 ran
~106-111 min late; TrackRat completed its West Trenton half (WTR8352) at ~18:56
with the terminal estimate at 20:07, and kept serving that stale estimate while
SEPTA's TrainView placed the train between Fern Rock and Noble.

Inputs are real (see ``tests/fixtures/septa_rr_gtfs_rt/README.md``): two
TripUpdates snapshots SEPTA served 4.5 minutes apart, and the rows for the two
trips below copied verbatim from SEPTA's published google_rail.zip:

  WTR8352  Suburban 17:50 -> West Trenton 18:54, feed +106 then +110 min at
           seq 18 (Noble). Still running: must stay live and keep updating.
  MED3554  -> Suburban 18:42, feed +14 then +13 min. Its estimated arrival
           (18:56) passed long before the capture; SEPTA keeps the finished
           half-trip in the feed. Must still complete (the control).

The clock is pinned to each snapshot's own header timestamp.
"""

from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from google.transit import gtfs_realtime_pb2
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from trackrat.collectors.septa_rr.client import SeptaRailClient
from trackrat.collectors.septa_rr.collector import SeptaRailCollector
from trackrat.models.database import TrainJourney
from trackrat.services.gtfs import GTFSService
from trackrat.utils.time import ET

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "septa_rr_gtfs_rt"
SNAPSHOTS = (
    "rtTripUpdates_20261129T010410Z.pb",  # header 20:03:53 ET
    "rtTripUpdates_20261129T010841Z.pb",  # header 20:08:23 ET
)
TRIPS = ("WTR8352_20261018_SID189800", "MED3554_20261018_SID189800")
WEST_TRENTON = "SEPR90327"
RYDAL = "SEPR90316"  # seq 19, scheduled 18:19


def _snapshot(name: str) -> tuple[datetime, dict]:
    """Parse a captured feed; return its header time (ET) and the fixture trips."""
    raw = (FIXTURE_DIR / name).read_bytes()
    header = gtfs_realtime_pb2.FeedMessage()
    header.ParseFromString(raw)
    now = datetime.fromtimestamp(header.header.timestamp, ET)
    trips = {t.trip_id: t for t in SeptaRailClient.parse_feed(raw)}
    return now, {trip_id: trips[trip_id] for trip_id in TRIPS}


async def _collect(
    collector: SeptaRailCollector, session: AsyncSession, name: str
) -> dict[str, str | None]:
    """Run collect()'s per-trip body for the fixture trips at the feed's own time."""
    now, trips = _snapshot(name)
    results: dict[str, str | None] = {}
    with patch("trackrat.collectors.septa_rr.collector.now_et", return_value=now):
        for trip_id, trip in trips.items():
            service_date, static_stops = await collector._resolve_static_schedule(
                session, trip
            )
            assert service_date is not None, f"{trip_id}: no static schedule"
            result, _ = await collector._process_trip(
                session, trip, service_date, static_stops
            )
            results[trip_id] = result
    await session.commit()
    return results


async def _journey(session: AsyncSession, train_id: str) -> TrainJourney:
    session.expire_all()
    result = await session.execute(
        select(TrainJourney)
        .where(TrainJourney.train_id == train_id)
        .options(selectinload(TrainJourney.stops))
    )
    return result.scalar_one()


def _describe(journey: TrainJourney) -> str:
    stops = sorted(journey.stops, key=lambda s: s.stop_sequence or 0)
    lines = [
        f"{journey.train_id}: completed={journey.is_completed} "
        f"update_count={journey.update_count}"
    ]
    for s in stops:
        upd = (
            f"{s.updated_arrival.astimezone(ET):%H:%M:%S}"
            if s.updated_arrival
            else "None"
        )
        lines.append(
            f"  seq={s.stop_sequence:>2} {s.station_code} "
            f"sched={s.scheduled_arrival.astimezone(ET):%H:%M} upd={upd} "
            f"departed={s.has_departed_station}"
        )
    return "\n".join(lines)


@pytest.mark.asyncio
async def test_late_train_stays_live_until_its_estimated_arrival(
    db_session: AsyncSession,
):
    gtfs = GTFSService()
    stats = await gtfs._parse_and_store_gtfs(
        db_session,
        "SEPTA_RR",
        (FIXTURE_DIR / "google_rail_trimmed.zip").read_bytes(),
        today=datetime(2026, 11, 28).date(),
    )
    await db_session.commit()
    print(f"GTFS parse stats: {stats}")

    collector = SeptaRailCollector(client=SeptaRailClient())
    try:
        first = await _collect(collector, db_session, SNAPSHOTS[0])
        wtr = await _journey(db_session, "WTR8352")
        print(f"snapshot 1 results={first}\n{_describe(wtr)}")

        stops = {s.station_code: s for s in wtr.stops}
        terminal = stops[WEST_TRENTON]
        assert first["WTR8352_20261018_SID189800"] == "discovered"
        # +6360s on the 18:54 schedule: the train is due at West Trenton 20:40.
        assert terminal.updated_arrival.astimezone(ET) == ET.localize(
            datetime(2026, 11, 28, 20, 40)
        )
        assert terminal.has_departed_station is False
        # Rydal: scheduled 18:19, estimated 20:05 — two minutes ahead of the
        # 20:03:53 snapshot, so not reached either.
        assert stops[RYDAL].has_departed_station is False
        assert wtr.is_completed is False

        med = await _journey(db_session, "MED3554")
        print(_describe(med))
        assert med.is_completed is True  # estimate 18:56, long past

        second = await _collect(collector, db_session, SNAPSHOTS[1])
        wtr = await _journey(db_session, "WTR8352")
        print(f"snapshot 2 results={second}\n{_describe(wtr)}")

        assert second["WTR8352_20261018_SID189800"] == "updated"
        assert second["MED3554_20261018_SID189800"] is None  # completed: skipped
        terminal = {s.station_code: s for s in wtr.stops}[WEST_TRENTON]
        # +6600s: the 4.5-minute-later snapshot's estimate reaches the row.
        assert terminal.updated_arrival.astimezone(ET) == ET.localize(
            datetime(2026, 11, 28, 18, 54)
        ) + timedelta(seconds=6600)
        assert wtr.is_completed is False
    finally:
        await collector.close()
