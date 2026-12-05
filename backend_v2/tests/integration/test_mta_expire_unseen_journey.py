"""
Integration tests (real Postgres) for completion-on-expiry in the shared
GTFS-RT collectors (issue #2001, PR #2061 review).

``check_journey_completed`` only runs for trips still in the feed. Feeds drop a
trip when it reaches its terminal, so the last stored terminal estimate is often
a minute or two in the future. Since a future live estimate now outranks the
timetable, nothing would complete such a run, and the Live Activity end push
(``is_completed or is_cancelled``; ``is_expired`` is excluded on purpose) would
never fire.
``expire_unseen_journey`` completes a dropped journey whose last live estimate
is within ``UNSEEN_COMPLETION_GRACE`` of now, and only expires the rest.
"""

from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

from trackrat.collectors.mta_common import (
    UNSEEN_COMPLETION_GRACE,
    expire_unseen_journey,
)
from trackrat.collectors.subway.client import SubwayArrival, SubwayClient
from trackrat.collectors.subway.collector import (
    SubwayCollector,
    _generate_train_id,
)
from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.utils.time import ET, now_et

NOW = ET.localize(datetime(2026, 11, 29, 8, 30))
SERVICE_DATE = date(2026, 11, 29)


async def _journey(
    session: AsyncSession,
    train_id: str,
    terminal_estimate: datetime | None,
    data_source: str = "SUBWAY",
    observed: bool = True,
) -> TrainJourney:
    """A three-stop run, scheduled to finish at 08:10, 15 min late at its origin.

    The origin and middle stop carry live times already in the past and the
    terminal carries ``terminal_estimate``; ``observed=False`` leaves every stop
    with no live time at all.
    """
    journey = TrainJourney(
        train_id=train_id,
        journey_date=SERVICE_DATE,
        data_source=data_source,
        observation_type="OBSERVED",
        line_code="1",
        destination="Terminal",
        origin_station_code="S101",
        terminal_station_code="S103",
        scheduled_departure=ET.localize(datetime(2026, 11, 29, 7, 50)),
        scheduled_arrival=ET.localize(datetime(2026, 11, 29, 8, 10)),
        is_completed=False,
        is_expired=False,
        is_cancelled=False,
        api_error_count=2,
    )
    session.add(journey)
    await session.flush()
    schedule = [
        ("S101", 1, datetime(2026, 11, 29, 7, 50), datetime(2026, 11, 29, 8, 5)),
        ("S102", 2, datetime(2026, 11, 29, 8, 0), datetime(2026, 11, 29, 8, 15)),
        ("S103", 3, datetime(2026, 11, 29, 8, 10), None),
    ]
    for code, seq, sched, live in schedule:
        live_et = terminal_estimate if seq == 3 else ET.localize(live)
        if not observed:
            live_et = None
        session.add(
            JourneyStop(
                journey_id=journey.id,
                journey_date=SERVICE_DATE,
                station_code=code,
                station_name=code,
                stop_sequence=seq,
                scheduled_arrival=ET.localize(sched),
                scheduled_departure=ET.localize(sched),
                actual_arrival=live_et,
                actual_departure=live_et,
                has_departed_station=False,
            )
        )
    await session.flush()
    return journey


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case, terminal_estimate, expect_completed",
    [
        # The review's failure case: dropped on arrival, estimate 2 min ahead.
        ("dropped_at_terminal", NOW + timedelta(minutes=2), True),
        ("estimate_already_passed", NOW - timedelta(minutes=3), True),
        ("grace_boundary", NOW + UNSEEN_COMPLETION_GRACE, True),
        # Dropped mid-route (or dropped and re-added at its origin, #1982):
        # still far from its terminal, so lost rather than finished.
        (
            "dropped_mid_route",
            NOW + UNSEEN_COMPLETION_GRACE + timedelta(seconds=1),
            False,
        ),
        ("dropped_far_out", NOW + timedelta(minutes=40), False),
    ],
)
async def test_unseen_journey_completes_only_near_its_last_estimate(
    db_session: AsyncSession,
    case: str,
    terminal_estimate: datetime,
    expect_completed: bool,
):
    journey = await _journey(db_session, f"T_{case}", terminal_estimate)

    with capture_logs() as entries:
        completed = await expire_unseen_journey(db_session, journey, NOW)
    await db_session.commit()
    logged = [e for e in entries if e["event"] == "mta_journey_completed_on_expiry"]

    print(
        f"{case}: now={NOW:%H:%M:%S} terminal_estimate={terminal_estimate:%H:%M:%S} "
        f"-> completed={journey.is_completed} expired={journey.is_expired} "
        f"actual_arrival={journey.actual_arrival}"
    )
    assert completed is expect_completed
    assert journey.is_completed is expect_completed
    # Expired either way: boards and congestion skip expired rows as before.
    assert journey.is_expired is True
    if expect_completed:
        assert journey.actual_arrival == terminal_estimate
        # The fields must reach the log record: as stdlib ``extra=`` they were
        # dropped, leaving a bare event name that can't be audited per trip.
        assert len(logged) == 1, logged
        assert logged[0]["train_id"] == f"T_{case}", logged
        assert logged[0]["data_source"] == "SUBWAY", logged
        # Read back from Postgres, so rendered in UTC: compare the instant.
        assert (
            datetime.fromisoformat(logged[0]["actual_arrival"]) == terminal_estimate
        ), logged
    else:
        assert logged == [], logged


@pytest.mark.asyncio
async def test_journey_with_no_live_estimate_is_only_expired(db_session: AsyncSession):
    """Rows whose stops never carried a live time cannot be judged finished."""
    journey = await _journey(db_session, "T_no_live", None, observed=False)

    completed = await expire_unseen_journey(db_session, journey, NOW)

    print(f"no_live: completed={journey.is_completed} expired={journey.is_expired}")
    assert completed is False
    assert journey.is_completed is False
    assert journey.is_expired is True


@pytest.mark.asyncio
async def test_estimate_compared_across_timezones(db_session: AsyncSession):
    """BART/Metra pass provider-local clocks; the comparison is instant-based."""
    pacific_now = NOW.astimezone(ZoneInfo("America/Los_Angeles"))
    journey = await _journey(
        db_session, "T_tz", NOW + timedelta(minutes=2), data_source="BART"
    )

    assert await expire_unseen_journey(db_session, journey, pacific_now) is True


# Every collector whose expiry pass shares mta_common.
UNSEEN_EXPIRY_COLLECTORS = ["lirr", "mnr", "subway", "bart", "mbta", "metra"]
COLLECTORS_DIR = Path(__file__).resolve().parents[2] / "src" / "trackrat" / "collectors"


@pytest.mark.parametrize("name", UNSEEN_EXPIRY_COLLECTORS)
def test_collector_expiry_passes_go_through_the_helper(name: str):
    """A raw ``is_expired = True`` in an expiry pass would skip completion and
    bring back the frozen Live Activity for that system."""
    source = (COLLECTORS_DIR / name / "collector.py").read_text()
    raw = [
        n
        for n, line in enumerate(source.splitlines(), 1)
        if "journey.is_expired = True" in line
    ]
    print(f"{name}: helper calls={source.count('expire_unseen_journey(')} raw={raw}")
    assert raw == [], f"{name}/collector.py sets is_expired directly at {raw}"
    assert "await expire_unseen_journey(session, journey, collection_start)" in source


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case, origin_offset, runtime, expect_completed",
    [
        # GS 42 St Shuttle (~2 min): flickering 2 min before origin departure.
        ("gs_before_origin", timedelta(minutes=2), timedelta(minutes=2), False),
        # FS Franklin Av Shuttle (~6 min): flickering 2 min before origin departure.
        ("fs_before_origin", timedelta(minutes=2), timedelta(minutes=6), False),
        # H Rockaway Park Shuttle (~9 min): flickering 30s before origin departure.
        ("h_before_origin", timedelta(seconds=30), timedelta(minutes=9), False),
        # Exact pre-departure boundary: 1 second before origin departure.
        ("one_sec_before_origin", timedelta(seconds=1), timedelta(minutes=2), False),
        # Exact departure boundary: origin departure has reached now.
        ("at_origin_departure", timedelta(0), timedelta(minutes=2), True),
        # Short shuttle that actually departed 1 min ago and dropped near terminal.
        ("gs_departed_near_term", timedelta(minutes=-1), timedelta(minutes=2), True),
    ],
)
async def test_pre_departure_short_run_is_not_completed_on_expiry(
    db_session: AsyncSession,
    case: str,
    origin_offset: timedelta,
    runtime: timedelta,
    expect_completed: bool,
):
    """Short trips whose entire runtime fits inside UNSEEN_COMPLETION_GRACE must
    not be completed when dropped before departing their origin (issue #2131)."""
    origin_time = NOW + origin_offset
    terminal_time = origin_time + runtime
    journey = TrainJourney(
        train_id=f"S_{case}",
        journey_date=SERVICE_DATE,
        data_source="SUBWAY",
        observation_type="OBSERVED",
        line_code="GS",
        destination="Grand Central-42 St",
        origin_station_code="S902",
        terminal_station_code="S901",
        scheduled_departure=origin_time,
        scheduled_arrival=terminal_time,
        actual_departure=origin_time,
        is_completed=False,
        is_expired=False,
        is_cancelled=False,
    )
    db_session.add(journey)
    await db_session.flush()
    for code, seq, live in [("S902", 1, origin_time), ("S901", 2, terminal_time)]:
        db_session.add(
            JourneyStop(
                journey_id=journey.id,
                journey_date=SERVICE_DATE,
                station_code=code,
                station_name=code,
                stop_sequence=seq,
                scheduled_arrival=live,
                scheduled_departure=live,
                actual_arrival=live,
                actual_departure=live,
                has_departed_station=False,
            )
        )
    await db_session.flush()

    completed = await expire_unseen_journey(db_session, journey, NOW)
    await db_session.commit()

    print(
        f"{case}: now={NOW:%H:%M:%S} origin={origin_time:%H:%M:%S} "
        f"terminal={terminal_time:%H:%M:%S} -> completed={journey.is_completed} "
        f"expired={journey.is_expired}"
    )
    assert completed is expect_completed
    assert journey.is_completed is expect_completed
    assert journey.is_expired is True
    if expect_completed:
        assert journey.actual_arrival == terminal_time
    else:
        assert journey.actual_arrival is None


@pytest.mark.asyncio
async def test_mid_route_backfilled_origin_still_completes_near_terminal(
    db_session: AsyncSession,
):
    """A mid-route journey whose earlier stops were static-backfilled
    (has_departed_station=True, no actual times) still counts as started when
    all remaining live stops are ahead of now."""
    journey = TrainJourney(
        train_id="T_mid_route_backfilled",
        journey_date=SERVICE_DATE,
        data_source="LIRR",
        observation_type="OBSERVED",
        line_code="LIRR-1",
        destination="Terminal",
        origin_station_code="NY",
        terminal_station_code="TERM",
        scheduled_departure=NOW - timedelta(minutes=30),
        scheduled_arrival=NOW + timedelta(minutes=3),
        is_completed=False,
        is_expired=False,
        is_cancelled=False,
    )
    db_session.add(journey)
    await db_session.flush()
    db_session.add_all(
        [
            JourneyStop(
                journey_id=journey.id,
                journey_date=SERVICE_DATE,
                station_code="NY",
                station_name="Penn Station",
                stop_sequence=1,
                scheduled_arrival=NOW - timedelta(minutes=30),
                scheduled_departure=NOW - timedelta(minutes=30),
                actual_arrival=None,
                actual_departure=None,
                has_departed_station=True,
            ),
            JourneyStop(
                journey_id=journey.id,
                journey_date=SERVICE_DATE,
                station_code="PENULT",
                station_name="Penultimate",
                stop_sequence=2,
                scheduled_arrival=NOW + timedelta(minutes=1),
                scheduled_departure=NOW + timedelta(minutes=1),
                actual_arrival=NOW + timedelta(minutes=1),
                actual_departure=NOW + timedelta(minutes=1),
                has_departed_station=False,
            ),
            JourneyStop(
                journey_id=journey.id,
                journey_date=SERVICE_DATE,
                station_code="TERM",
                station_name="Terminal",
                stop_sequence=3,
                scheduled_arrival=NOW + timedelta(minutes=3),
                scheduled_departure=NOW + timedelta(minutes=3),
                actual_arrival=NOW + timedelta(minutes=3),
                actual_departure=NOW + timedelta(minutes=3),
                has_departed_station=False,
            ),
        ]
    )
    await db_session.flush()

    completed = await expire_unseen_journey(db_session, journey, NOW)
    await db_session.commit()

    print(
        f"mid_route_backfilled: completed={journey.is_completed} "
        f"expired={journey.is_expired} actual_arrival={journey.actual_arrival}"
    )
    assert completed is True
    assert journey.is_completed is True
    assert journey.is_expired is True
    assert journey.actual_arrival == NOW + timedelta(minutes=3)


class _StubSubwayClient(SubwayClient):
    """Feed stub returning caller-controlled SubwayArrival snapshots (no HTTP)."""

    def __init__(self) -> None:
        super().__init__()
        self.arrivals: list[SubwayArrival] = []
        self.feeds: set[str] = set()

    async def get_all_arrivals(self) -> tuple[list[SubwayArrival], set[str]]:
        return list(self.arrivals), set(self.feeds)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "route_id, feed_key, stops_spec",
    [
        (
            "GS",
            "1234567S",
            [
                ("S902", "902S", timedelta(minutes=2)),
                ("S901", "901S", timedelta(minutes=4)),
            ],
        ),
        (
            "FS",
            "ACE",
            [
                ("SS01", "S01S", timedelta(minutes=2)),
                ("SS03", "S03S", timedelta(minutes=4)),
                ("SS04", "S04S", timedelta(minutes=6)),
                ("SD26", "D26S", timedelta(minutes=8)),
            ],
        ),
    ],
)
async def test_subway_shuttle_origin_flicker_recovers_on_next_cycle(
    db_session: AsyncSession,
    route_id: str,
    feed_key: str,
    stops_spec: list[tuple[str, str, timedelta]],
):
    """End-to-end SubwayCollector cycle test for issue #2131:

    A 2-6 min GS/FS shuttle flickering out of the NYCT snapshot for one cycle
    2 minutes before origin departure must be expired without setting
    ``is_completed = True``, recover cleanly on the next cycle, and still
    complete once it disappears after departing its origin.
    """
    client = _StubSubwayClient()
    client.feeds = {feed_key}
    collector = SubwayCollector(client=client)

    base = now_et()
    trip_id = f"050000_{route_id}..S01R"
    train_id = _generate_train_id(trip_id, route_id)

    def _shuttle_arrivals(shift: timedelta = timedelta(0)) -> list[SubwayArrival]:
        return [
            SubwayArrival(
                station_code=station_code,
                gtfs_stop_id=gtfs_stop_id,
                trip_id=trip_id,
                route_id=route_id,
                direction_id=1,
                headsign=None,
                arrival_time=base + offset + shift,
                departure_time=base + offset + shift,
                delay_seconds=0,
                track=None,
                nyct_train_id=None,
                is_assigned=True,
            )
            for station_code, gtfs_stop_id, offset in stops_spec
        ]

    # Keeps the same feed non-empty during the shuttle's omission cycle so
    # SubwayCollector runs its full-replacement expiry pass for this feed.
    anchor_arrival = SubwayArrival(
        station_code="S127" if feed_key == "1234567S" else "SA45",
        gtfs_stop_id="127S" if feed_key == "1234567S" else "A45S",
        trip_id=f"050500_ANCHOR_{feed_key}..S01R",
        route_id="1" if feed_key == "1234567S" else "A",
        direction_id=1,
        headsign=None,
        arrival_time=base + timedelta(minutes=30),
        departure_time=base + timedelta(minutes=30),
        delay_seconds=0,
        track=None,
        nyct_train_id=None,
        is_assigned=True,
    )

    async def _load_shuttle() -> TrainJourney:
        row = await db_session.scalar(
            select(TrainJourney).where(
                TrainJourney.data_source == "SUBWAY",
                TrainJourney.train_id == train_id,
            )
        )
        assert row is not None
        return row

    # Cycle 1: Shuttle discovered 2 minutes before origin departure.
    client.arrivals = [*_shuttle_arrivals(), anchor_arrival]
    stats1 = await collector.collect(db_session)
    journey = await _load_shuttle()
    print(
        f"{route_id} cycle 1 (discovered): stats={stats1} "
        f"expired={journey.is_expired} completed={journey.is_completed}"
    )
    assert journey.is_expired is False
    assert journey.is_completed is False

    # Cycle 2: Shuttle flickers out of the snapshot while waiting at origin.
    # Two consecutive missed snapshots are required to expire a Subway trip
    # (#2130); expiry must NOT mark it completed before origin departure (#2131).
    journey.last_updated_at = base - timedelta(seconds=30)
    await db_session.commit()
    client.arrivals = [anchor_arrival]
    stats2a = await collector.collect(db_session)
    await db_session.refresh(journey)
    assert stats2a["expired"] == 0
    assert journey.is_expired is False
    assert journey.is_completed is False

    stats2 = await collector.collect(db_session)
    await db_session.refresh(journey)
    print(
        f"{route_id} cycle 2 (origin flicker): stats={stats2} "
        f"expired={journey.is_expired} completed={journey.is_completed}"
    )
    assert stats2["expired"] == 1
    assert journey.is_expired is True
    assert journey.is_completed is False

    # Cycle 3: Shuttle reappears in the next snapshot and recovers cleanly.
    client.arrivals = [*_shuttle_arrivals(), anchor_arrival]
    stats3 = await collector.collect(db_session)
    await db_session.refresh(journey)
    print(
        f"{route_id} cycle 3 (recovered): stats={stats3} "
        f"expired={journey.is_expired} completed={journey.is_completed}"
    )
    assert stats3["updated"] >= 1
    assert journey.is_expired is False
    assert journey.is_completed is False

    # Cycle 4: Once origin departure has passed and the shuttle drops near its
    # terminal for two consecutive cycles, expiry still completes the run so
    # Live Activities end.
    departed_shift = -timedelta(minutes=3)
    client.arrivals = [*_shuttle_arrivals(shift=departed_shift), anchor_arrival]
    await collector.collect(db_session)
    await db_session.refresh(journey)
    journey.last_updated_at = base - timedelta(seconds=30)
    await db_session.commit()

    client.arrivals = [anchor_arrival]
    await collector.collect(db_session)
    stats4 = await collector.collect(db_session)
    await db_session.refresh(journey)
    print(
        f"{route_id} cycle 4 (departed + dropped near terminal): stats={stats4} "
        f"expired={journey.is_expired} completed={journey.is_completed}"
    )
    assert journey.is_expired is True
    assert journey.is_completed is True
