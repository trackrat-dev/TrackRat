"""Integration tests for the PATH JIT refresh path (issue #1930).

The Live Activity job force-refreshes a followed PATH train through
``PathCollector.collect_journey_details`` about once a minute, so for a
followed train that path, not the 4-minute collector, decides what the rider
sees. It had drifted from the collector's update pass in four ways, each of
which is pinned here against real PostgreSQL, real stored GTFS and the real
matching code:

1. it passed no GTFS segment times, so ETAs used the flat 3-minute default;
2. it matched the journey alone, so it could claim the train ahead's arrival;
3. it reset ``api_error_count`` on every refresh, so a followed train that
   left the feed never expired;
4. it ran on an empty RidePATH response, marking stops departed on the clock.

The only stand-in is the RidePATH HTTP client, replaced by a fixed list of
arrivals in the shape the real client parses them into.
"""

from collections.abc import Generator
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from trackrat.collectors.path import segment_times as path_segment_times
from trackrat.collectors.path.collector import PathCollector
from trackrat.collectors.path.ridepath_client import PathArrival
from trackrat.models.database import (
    GTFSRoute,
    GTFSStopTime,
    GTFSTrip,
    JourneyStop,
    TrainJourney,
)
from trackrat.utils.time import normalize_to_et, now_et

NWK_WTC_COLOR = "D93A30"


class _FixedArrivals:
    """RidePATH client returning one fixed snapshot of parsed arrivals."""

    def __init__(self, arrivals: list[PathArrival]) -> None:
        self.arrivals = arrivals

    async def get_all_arrivals(self) -> list[PathArrival]:
        return self.arrivals

    async def close(self) -> None:
        return None


def _wtc_bound(station_code: str, at: datetime) -> PathArrival:
    """A WTC-bound NWK-WTC train listed at ``station_code``, due at ``at``."""
    return PathArrival(
        station_code=station_code,
        headsign="World Trade Center",
        direction="ToNY",
        minutes_away=max(0, round((at - now_et()).total_seconds() / 60)),
        arrival_time=at,
        line_color=NWK_WTC_COLOR,
        last_updated=None,
    )


@pytest.fixture(autouse=True)
def _fresh_segment_cache() -> Generator[None, None, None]:
    """Segment times are cached per process; isolate each test's GTFS."""
    path_segment_times.clear_cache()
    yield
    path_segment_times.clear_cache()


async def _discover(
    db_session: AsyncSession, arrivals: list[PathArrival]
) -> list[TrainJourney]:
    """Create journeys through real discovery, as the collector would."""
    segment_times = await path_segment_times.get_segment_times(db_session)
    await PathCollector(client=_FixedArrivals([]))._discover_trains(
        db_session, arrivals, segment_times
    )
    await db_session.commit()
    journeys = (
        await db_session.scalars(
            select(TrainJourney)
            .where(TrainJourney.data_source == "PATH")
            .order_by(TrainJourney.scheduled_departure)
        )
    ).all()
    assert len(journeys) == len(
        arrivals
    ), f"expected one journey per sighting, got {[j.train_id for j in journeys]}"
    return list(journeys)


async def _refresh(
    db_session: AsyncSession, journey: TrainJourney, arrivals: list[PathArrival]
) -> dict[str, JourneyStop]:
    """Run the JIT refresh the Live Activity job runs, then read stops back."""
    await PathCollector(client=_FixedArrivals(arrivals)).collect_journey_details(
        db_session, journey
    )
    await db_session.commit()
    stops = (
        await db_session.scalars(
            select(JourneyStop).where(JourneyStop.journey_id == journey.id)
        )
    ).all()
    return {stop.station_code: stop for stop in stops}


async def _store_nwk_wtc_gtfs(db_session: AsyncSession) -> None:
    """One NWK-WTC trip whose hops are far from the flat 3-minute default.

    PNK 0, PHR 3, PJS 11, PGR 15, PEX 18, PWC 23 (minutes): PJS -> PWC is
    12 minutes, where the flat default makes it 9.
    """
    route = GTFSRoute(data_source="PATH", route_id="862", route_long_name="NWK-WTC")
    db_session.add(route)
    await db_session.flush()
    trip = GTFSTrip(
        data_source="PATH", trip_id="regular", route_id=route.id, service_id="WK"
    )
    db_session.add(trip)
    await db_session.flush()
    for sequence, (code, minute) in enumerate(
        [("PNK", 0), ("PHR", 3), ("PJS", 11), ("PGR", 15), ("PEX", 18), ("PWC", 23)],
        start=1,
    ):
        time_str = f"08:{minute:02d}:00"
        db_session.add(
            GTFSStopTime(
                trip_id=trip.id,
                stop_sequence=sequence,
                gtfs_stop_id=code,
                station_code=code,
                arrival_time=time_str,
                departure_time=time_str,
            )
        )
    await db_session.commit()


def _minutes(later: datetime | None, earlier: datetime) -> float:
    assert later is not None
    return (normalize_to_et(later) - normalize_to_et(earlier)).total_seconds() / 60


@pytest.mark.asyncio
class TestPathJitRefreshMatchesCollector:
    """A followed train must be updated exactly as the collector updates it."""

    async def test_refresh_predicts_with_gtfs_segment_times(
        self, db_session: AsyncSession
    ):
        """Seen 2 min from Journal Square, the train reaches WTC 12 min later.

        With the flat default, the refresh back-calculated the origin from
        2 x 3 minutes and predicted WTC 9 minutes after Journal Square, 3
        minutes early, on every refresh between collector cycles.
        """
        await _store_nwk_wtc_gtfs(db_session)
        pjs_due = now_et() + timedelta(minutes=2)
        (journey,) = await _discover(db_session, [_wtc_bound("PJS", pjs_due)])

        stops = await _refresh(db_session, journey, [_wtc_bound("PJS", pjs_due)])

        wtc_after_pjs = _minutes(stops["PWC"].updated_arrival, pjs_due)
        print(
            f"PJS due {pjs_due:%H:%M:%S}; PWC predicted "
            f"{stops['PWC'].updated_arrival}, {wtc_after_pjs:.2f} min later"
        )
        assert stops["PJS"].arrival_source == "api_observed"
        assert abs(wtc_after_pjs - 12) < 0.05, (
            f"WTC predicted {wtc_after_pjs:.2f} min after Journal Square; GTFS "
            f"says 12. 9 means the refresh used the flat 3-minute default."
        )

    async def test_refresh_does_not_claim_the_train_ahead(
        self, db_session: AsyncSession
    ):
        """Two trains 4 min apart, both late at Grove St: each keeps its own.

        The trains leave Newark at now+1 and now+5, so Grove St is projected at
        now+10 and now+14 (no GTFS stored: flat 3-minute hops). RidePATH lists
        them at Grove St at now+13 (3 late) and now+18 (4 late). Matched alone,
        the second train's now+14 projection is nearer the first train's
        now+13 than its own now+18.
        """
        now = now_et()
        first, second = await _discover(
            db_session,
            [
                _wtc_bound("PNK", now + timedelta(minutes=1)),
                _wtc_bound("PNK", now + timedelta(minutes=5)),
            ],
        )
        first_at_grove = now + timedelta(minutes=13)
        second_at_grove = now + timedelta(minutes=18)

        stops = await _refresh(
            db_session,
            second,
            [_wtc_bound("PGR", first_at_grove), _wtc_bound("PGR", second_at_grove)],
        )

        grove = stops["PGR"]
        print(
            f"second train ({second.train_id}) PGR actual_arrival="
            f"{grove.actual_arrival}; own sighting {second_at_grove:%H:%M:%S}, "
            f"train ahead {first_at_grove:%H:%M:%S}"
        )
        assert grove.actual_arrival is not None
        assert (
            abs(_minutes(grove.actual_arrival, second_at_grove)) < 0.01
        ), "the followed train claimed the train ahead's Grove St arrival"

    async def test_refresh_without_a_sighting_keeps_the_strikes(
        self, db_session: AsyncSession
    ):
        """Only a sighting clears strikes; a refresh that saw nothing keeps them.

        Resetting on every refresh meant a followed train that had left the
        feed never reached the collector's three-strike expiry.
        """
        now = now_et()
        (journey,) = await _discover(
            db_session, [_wtc_bound("PNK", now - timedelta(minutes=8))]
        )
        journey.api_error_count = 2
        await db_session.commit()

        # Only a Newark-bound train is listed: nothing for this journey.
        other = PathArrival(
            station_code="PJS",
            headsign="Newark",
            direction="ToNJ",
            minutes_away=3,
            arrival_time=now + timedelta(minutes=3),
            line_color=NWK_WTC_COLOR,
            last_updated=None,
        )
        await _refresh(db_session, journey, [other])
        await db_session.refresh(journey)
        print(f"after unmatched refresh: api_error_count={journey.api_error_count}")
        assert journey.api_error_count == 2

        # A sighting of the train itself at an upcoming stop clears them.
        # (At now-8m origin, PJS at +6m has already crossed the 2-min grace
        # period on the prior refresh; PGR at +9m is the next un-departed stop.)
        pgr = journey.scheduled_departure + timedelta(minutes=9)
        await _refresh(db_session, journey, [_wtc_bound("PGR", pgr)])
        await db_session.refresh(journey)
        print(f"after matched refresh: api_error_count={journey.api_error_count}")
        assert journey.api_error_count == 0

    async def test_empty_response_changes_nothing(self, db_session: AsyncSession):
        """An empty RidePATH response is a no-data cycle, as in ``collect``.

        The train left Newark 8 minutes ago, so Harrison (now-5) is past its
        projection plus the 2-minute grace. Running the update on zero arrivals
        marked it departed on the clock.
        """
        now = now_et()
        (journey,) = await _discover(
            db_session, [_wtc_bound("PNK", now - timedelta(minutes=8))]
        )
        before = journey.last_updated_at

        stops = await _refresh(db_session, journey, [])
        await db_session.refresh(journey)

        print(
            f"PHR departed={stops['PHR'].has_departed_station} "
            f"source={stops['PHR'].departure_source}"
        )
        assert stops["PHR"].has_departed_station is False
        assert journey.last_updated_at == before
