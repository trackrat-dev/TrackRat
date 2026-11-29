"""Integration tests for issue #1701: PATH departed stops carrying future stamps.

Runs the real PATH discovery path against a live PostgreSQL session, then reads
the persisted rows back through the same ``hide_departed`` SQL the departures
board uses.

The invariant under test:

    No PATH journey stop may be persisted with ``has_departed_station=True``
    and an effective departure — ``coalesce(actual_departure,
    scheduled_departure)`` — in the future.

That coalesce is not incidental: it is literally the second branch of
``DepartureService``'s ``hide_departed`` filter, kept so a train dwelling at its
origin terminal stays boardable (issue #1422). Any row matching it while flagged
departed is simultaneously "already passed" and "boardable", which corrupts the
train's reported position (``_derive_at_station_code`` skips departed stops, so
the app reports the wrong next station) and freezes a fabricated future time
into ``actual_departure``, which ``_recompute_stop_times`` then refuses to
refine because the stop looks departed.

Scope note: this does not claim mid-route discovery produces a *correct* origin
schedule. Back-computing from a RidePATH prediction can still put a journey's
scheduled origin departure in the future, and such a row is served either way —
as an undeparted upcoming departure now, instead of a departed-but-upcoming one
before. What changes here is that the collector no longer asserts the train
passed a station it has not reached.
"""

from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from trackrat.collectors.path.collector import PathCollector
from trackrat.collectors.path.ridepath_client import PathArrival
from trackrat.models.database import JourneyStop, SegmentTransitTime, TrainJourney
from trackrat.services.departure import DepartureService
from trackrat.utils.time import normalize_to_et, now_et

# NWK-WTC route: PNK(1) -> PHR(2) -> PJS(3) -> PGR(4) -> PEX(5) -> PWC(6)
# GTFS default segment time is 3 minutes, so PNK -> PGR is 9 minutes.
NWK_WTC_COLOR = "D93A30"


def _grove_street_arrival(minutes_away: int) -> PathArrival:
    """A RidePATH prediction for a WTC-bound train approaching Grove Street."""
    return PathArrival(
        station_code="PGR",
        headsign="World Trade Center",
        direction="ToNY",
        minutes_away=minutes_away,
        arrival_time=now_et() + timedelta(minutes=minutes_away),
        line_color=NWK_WTC_COLOR,
        last_updated=None,
    )


async def _persisted_stops(
    db_session: AsyncSession, train_id: str
) -> dict[str, JourneyStop]:
    result = await db_session.scalars(
        select(JourneyStop)
        .join(TrainJourney, JourneyStop.journey_id == TrainJourney.id)
        .where(TrainJourney.train_id == train_id)
    )
    return {stop.station_code: stop for stop in result.all()}


async def _discover(db_session: AsyncSession, arrival: PathArrival) -> TrainJourney:
    collector = PathCollector()
    created = (await collector._discover_trains(db_session, [arrival], {}))[
        "new_journeys"
    ]
    assert created, "discovery should have created a journey for this arrival"
    await db_session.commit()

    journey = await db_session.scalar(
        select(TrainJourney).where(TrainJourney.data_source == "PATH")
    )
    assert journey is not None
    return journey


@pytest.mark.asyncio
class TestPathDepartedStopsNeverFuture:
    """The persisted invariant, exercised through real discovery + real SQL."""

    async def test_mid_route_discovery_persists_no_future_departed_stop(
        self, db_session: AsyncSession
    ):
        """The #1701 reproduction, end to end.

        A WTC-bound train is predicted to reach Grove Street in 5 minutes.
        Working backwards over 9 minutes of cumulative segment time puts the
        origin departure at now-4, so PNK (now-4) and PHR (now-1) are genuinely
        passed — but PJS lands at now+2, two minutes before the train gets
        there. Marking PJS departed wrote a future ``actual_departure``, the one
        shape ``hide_departed``'s upcoming branch resurrects.
        """
        journey = await _discover(db_session, _grove_street_arrival(minutes_away=5))
        stops = await _persisted_stops(db_session, journey.train_id)
        now = now_et()

        assert set(stops) == {"PNK", "PHR", "PJS", "PGR", "PEX", "PWC"}

        violations = [
            (
                code,
                stop.actual_departure or stop.scheduled_departure,
            )
            for code, stop in stops.items()
            if stop.has_departed_station
            and (stop.actual_departure or stop.scheduled_departure) is not None
            and normalize_to_et(stop.actual_departure or stop.scheduled_departure)
            > normalize_to_et(now)
        ]
        assert not violations, (
            "stops flagged departed with a future effective departure survive "
            f"hide_departed's upcoming branch and read as boardable: {violations}"
        )

        # The genuinely-passed run-up is still backfilled — the guard must not
        # cost us the legitimate inference.
        assert stops["PNK"].has_departed_station is True
        assert stops["PHR"].has_departed_station is True
        assert stops["PNK"].departure_source == "inferred_from_discovery"

        # PJS is two minutes out; it stays an ordinary upcoming prediction.
        assert stops["PJS"].has_departed_station is False
        assert stops["PJS"].actual_departure is None
        assert stops["PJS"].scheduled_arrival is not None

        # Nothing at or beyond the discovery station is ever departed.
        for code in ("PGR", "PEX", "PWC"):
            assert stops[code].has_departed_station is False

    async def test_upcoming_stop_is_served_as_undeparted_not_via_the_1422_branch(
        self, db_session: AsyncSession
    ):
        """PJS is still boardable — but because it hasn't departed, truthfully.

        Before the fix this row reached the board through the #1422 escape hatch
        (flagged departed, kept because its time was upcoming). The rider sees a
        Journal Square departure either way; what changes is that the train's
        position is no longer reported one station further along than it is.
        """
        journey = await _discover(db_session, _grove_street_arrival(minutes_away=5))
        now = now_et()

        service = DepartureService()
        response = await service.get_departures(
            db=db_session,
            from_station="PJS",
            to_station="PWC",
            time_from=now,
            time_to=now + timedelta(hours=3),
            hide_departed=True,
            data_sources=["PATH"],
        )

        train_ids = {d.train_id for d in response.departures}
        assert journey.train_id in train_ids, (
            "a train two minutes from Journal Square must still be boardable there. "
            f"Returned: {train_ids}"
        )

        stops = await _persisted_stops(db_session, journey.train_id)
        assert stops["PJS"].has_departed_station is False, (
            "the row must be served because it has not departed, not because "
            "hide_departed's upcoming branch rescued a departed-flagged stop"
        )

    async def test_train_at_discovery_station_hides_its_passed_origin(
        self, db_session: AsyncSession
    ):
        """The guard must not over-decline: a real run-up still gets hidden.

        With the train AT Grove Street, the whole back-computed run-up is in the
        past. Newark is genuinely 9 minutes behind it, so a Newark board with
        ``hide_departed`` must not advertise this train.
        """
        journey = await _discover(db_session, _grove_street_arrival(minutes_away=0))
        stops = await _persisted_stops(db_session, journey.train_id)
        now = now_et()

        for code in ("PNK", "PHR", "PJS"):
            assert (
                stops[code].has_departed_station is True
            ), f"{code} is behind the train and must be marked departed"
            assert normalize_to_et(stops[code].actual_departure) < normalize_to_et(now)

        service = DepartureService()
        response = await service.get_departures(
            db=db_session,
            from_station="PNK",
            to_station="PWC",
            time_from=now - timedelta(hours=1),
            time_to=now + timedelta(hours=3),
            hide_departed=True,
            data_sources=["PATH"],
        )

        train_ids = {d.train_id for d in response.departures}
        assert journey.train_id not in train_ids, (
            "a train that left Newark 9 minutes ago must not be advertised as a "
            f"Newark departure. Returned: {train_ids}"
        )


@pytest.mark.asyncio
class TestPathUpdatePathAgainstRealDatabase:
    """The update-path sites, driven through a real session and real analyzer.

    The unit tests for these sites use the mock-session pattern this collector's
    suite is built on, which pins each branch's policy cheaply but cannot show
    what the written values do once they are persisted and read back. These
    tests close that gap: real PostgreSQL, real ``TransitAnalyzer``, values read
    back out of the database, and a second collector pass so the effect of a
    stamp on the *next* cycle is observable — which is where a fabricated
    timestamp does its damage.
    """

    async def _update(
        self,
        db_session: AsyncSession,
        journey: TrainJourney,
        arrivals: list[PathArrival],
    ) -> list[JourneyStop]:
        collector = PathCollector()
        stops = await collector._get_journey_stops(db_session, journey)
        await collector._update_stops_from_arrivals(
            db_session, journey, stops, arrivals
        )
        await db_session.commit()
        return stops

    @staticmethod
    def _grove_street_observed_now() -> PathArrival:
        """PGR is scheduled at now+5 and observed at now — a train running ahead.

        Five minutes is exactly the matching tolerance, so this is the widest
        gap the collector will still accept as the same train, and the one that
        leaves an earlier stop (PJS at now+2) still future-scheduled while a
        later one is confirmed passed.
        """
        return PathArrival(
            station_code="PGR",
            headsign="World Trade Center",
            direction="ToNY",
            minutes_away=0,
            arrival_time=now_et(),
            line_color=NWK_WTC_COLOR,
            last_updated=None,
        )

    async def test_sequential_consistency_persists_no_future_stamp(
        self, db_session: AsyncSession
    ):
        """The post-loop latch must not write PJS's future schedule to the DB."""
        journey = await _discover(db_session, _grove_street_arrival(minutes_away=5))

        before = await _persisted_stops(db_session, journey.train_id)
        assert before["PJS"].has_departed_station is False
        assert normalize_to_et(before["PJS"].scheduled_arrival) > normalize_to_et(
            now_et()
        ), "precondition: PJS is still scheduled in the future"

        await self._update(db_session, journey, [self._grove_street_observed_now()])

        after = await _persisted_stops(db_session, journey.train_id)
        now = now_et()

        assert after["PGR"].has_departed_station is True, "PGR was observed at now"
        assert (
            after["PJS"].has_departed_station is True
        ), "PJS must stay sequentially consistent with PGR"
        assert after["PJS"].departure_source == "sequential_consistency"
        assert normalize_to_et(after["PJS"].actual_departure) <= normalize_to_et(now), (
            f"PJS persisted {after['PJS'].actual_departure}, in the future, while "
            f"flagged departed — the row hide_departed's upcoming branch revives"
        )

        violations = {
            code: stop.actual_departure or stop.scheduled_departure
            for code, stop in after.items()
            if stop.has_departed_station
            and (stop.actual_departure or stop.scheduled_departure) is not None
            and normalize_to_et(stop.actual_departure or stop.scheduled_departure)
            > normalize_to_et(now)
        }
        assert not violations, f"future-stamped departed stops persisted: {violations}"

    async def test_clamped_stamp_does_not_drag_the_next_passs_predictions(
        self, db_session: AsyncSession
    ):
        """A synthesized stamp must not come back as an observation next cycle.

        ``_compute_averaged_origin_departure`` weights the origin at 10.0
        against ~0.1 for a stop nine minutes out, so a synthetic stamp that
        counted as an observation would outvote the real data and shift every
        remaining ETA. The clamped rows are marked ``scheduled_fallback``, so
        the second pass below must still predict from PGR's actual observation.
        """
        journey = await _discover(db_session, _grove_street_arrival(minutes_away=5))
        await self._update(db_session, journey, [self._grove_street_observed_now()])

        after_first = await _persisted_stops(db_session, journey.train_id)
        for code in ("PNK", "PHR", "PJS"):
            assert after_first[code].arrival_source == "scheduled_fallback", (
                f"{code} carries a collector-synthesized time and must not be "
                f"eligible to vote in origin averaging"
            )
        assert after_first["PGR"].arrival_source == "api_observed"

        # Second pass: PEX is observed 3 minutes out, the only real observation.
        pex_observed = now_et() + timedelta(minutes=3)
        await self._update(
            db_session,
            journey,
            [
                PathArrival(
                    station_code="PEX",
                    headsign="World Trade Center",
                    direction="ToNY",
                    minutes_away=3,
                    arrival_time=pex_observed,
                    line_color=NWK_WTC_COLOR,
                    last_updated=None,
                )
            ],
        )

        after_second = await _persisted_stops(db_session, journey.train_id)

        # PEX at now+3 sits 12 minutes from the origin, so the implied origin is
        # now-9. PWC is 3 minutes further on and must be predicted from that,
        # i.e. ~now+6 — not dragged toward the clamped now-stamps behind it.
        pwc_predicted = after_second["PWC"].updated_arrival
        assert pwc_predicted is not None
        drift_minutes = (
            normalize_to_et(pwc_predicted) - normalize_to_et(pex_observed)
        ).total_seconds() / 60
        assert 2 <= drift_minutes <= 4, (
            f"WTC was predicted {drift_minutes:.1f} min after the Exchange Place "
            f"observation; a 3-minute segment means the average was skewed by the "
            f"synthesized stamps rather than driven by the observation"
        )

    async def test_out_of_order_repair_persists_a_past_time(
        self, db_session: AsyncSession
    ):
        """The ordering repair's fallback must also land in the past.

        Two departed stops are forced out of order with the earlier one carrying
        a future schedule, so the repair cannot use that schedule and has to
        fall back to the following stop's time.
        """
        journey = await _discover(db_session, _grove_street_arrival(minutes_away=0))
        now = now_et()

        stops = await _persisted_stops(db_session, journey.train_id)
        phr = stops["PHR"]

        # PHR is departed but stamped later than PJS, and its schedule is future.
        phr.actual_arrival = now + timedelta(minutes=10)
        phr.actual_departure = now + timedelta(minutes=10)
        phr.scheduled_arrival = now + timedelta(minutes=6)
        await db_session.commit()

        collector = PathCollector()
        ordered = await collector._get_journey_stops(db_session, journey)
        collector._validate_and_fix_stop_times(ordered, journey.train_id)
        await db_session.commit()

        repaired = await _persisted_stops(db_session, journey.train_id)
        assert normalize_to_et(repaired["PHR"].actual_arrival) <= normalize_to_et(
            now
        ), f"PHR was repaired to {repaired['PHR'].actual_arrival}, still in the future"
        assert normalize_to_et(repaired["PHR"].actual_arrival) <= normalize_to_et(
            repaired["PJS"].actual_arrival
        ), "the repair must restore ascending order, which is its whole purpose"


def _newark_departure(minutes_away: int) -> PathArrival:
    """A RidePATH countdown for a WTC-bound train at its Newark origin."""
    return PathArrival(
        station_code="PNK",
        headsign="World Trade Center",
        direction="ToNY",
        minutes_away=minutes_away,
        arrival_time=now_et() + timedelta(minutes=minutes_away),
        line_color=NWK_WTC_COLOR,
        last_updated=None,
    )


@pytest.mark.asyncio
class TestPathOriginDepartureStamp:
    """A departed train's origin is stamped with its own departure (#2043).

    The origin stop has no ``scheduled_arrival``, so it never matches a RidePATH
    arrival and is only ever marked departed by the sequential-consistency
    latch once a later stop departs. That latch fell back to ``now``; the
    ordering repair then saw the origin later than the next stop and moved it
    onto the next stop's time. Boards and train details showed the departure
    one segment late, and the first segment measured 0 s and was dropped from
    ``segment_transit_times``.
    """

    async def test_origin_departure_is_one_segment_before_the_next_stop(
        self, db_session: AsyncSession
    ):
        """Seen leaving Newark, then at Harrison: Newark departed 3 min earlier.

        The default segment time is 3 minutes (no GTFS in the test database).
        The train was listed at PNK 6 minutes ago and RidePATH now has it at
        Harrison 2 minutes ago, so it left Newark at now-5 — Harrison's
        observation minus one segment — not at Harrison's own now-2.
        """
        journey = await _discover(db_session, _newark_departure(minutes_away=-6))
        assert journey.origin_station_code == "PNK"

        harrison_seen = now_et() - timedelta(minutes=2)
        collector = PathCollector()
        stops = await collector._get_journey_stops(db_session, journey)
        await collector._update_stops_from_arrivals(
            db_session,
            journey,
            stops,
            [
                PathArrival(
                    station_code="PHR",
                    headsign="World Trade Center",
                    direction="ToNY",
                    minutes_away=0,
                    arrival_time=harrison_seen,
                    line_color=NWK_WTC_COLOR,
                    last_updated=None,
                )
            ],
        )
        await db_session.commit()

        persisted = await _persisted_stops(db_session, journey.train_id)
        origin, harrison = persisted["PNK"], persisted["PHR"]
        print(
            f"PNK departed={origin.has_departed_station} "
            f"actual_departure={origin.actual_departure} "
            f"source={origin.departure_source}; "
            f"PHR actual_arrival={harrison.actual_arrival}"
        )

        assert harrison.arrival_source == "api_observed"
        assert origin.has_departed_station is True
        assert origin.departure_source == "sequential_consistency"
        gap_minutes = (
            normalize_to_et(harrison.actual_arrival)
            - normalize_to_et(origin.actual_departure)
        ).total_seconds() / 60
        assert abs(gap_minutes - 3) < 0.05, (
            f"Newark departure is {gap_minutes:.2f} min before the Harrison "
            f"observation; one 3-minute segment was expected. 0 means the origin "
            f"was stamped with the next stop's time (#2043)."
        )

        segments = (
            await db_session.scalars(
                select(SegmentTransitTime).where(
                    SegmentTransitTime.journey_id == journey.id
                )
            )
        ).all()
        by_pair = {(s.from_station_code, s.to_station_code): s for s in segments}
        print(f"segments recorded: {sorted(by_pair)}")
        assert ("PNK", "PHR") in by_pair, (
            "the first segment must reach segment_transit_times instead of being "
            "rejected as a 0-second hop"
        )
        assert by_pair[("PNK", "PHR")].actual_minutes == 3

    async def test_out_of_order_repair_never_leaves_the_stop_later_than_the_next(
        self, db_session: AsyncSession
    ):
        """A past projection that is still later than the next stop is not used.

        PHR is departed with a stamp after PJS's, and its own projection is in
        the past but also after PJS. Writing that projection would keep the two
        out of order; the repair must fall back to PJS's time.
        """
        journey = await _discover(db_session, _grove_street_arrival(minutes_away=0))
        now = now_et()

        stops = await _persisted_stops(db_session, journey.train_id)
        pjs_time = normalize_to_et(stops["PJS"].actual_arrival)
        stops["PHR"].actual_arrival = now
        stops["PHR"].actual_departure = now
        stops["PHR"].scheduled_arrival = pjs_time + timedelta(minutes=1)
        assert stops["PHR"].scheduled_arrival <= now, "precondition: past projection"
        await db_session.commit()

        collector = PathCollector()
        ordered = await collector._get_journey_stops(db_session, journey)
        collector._validate_and_fix_stop_times(ordered, journey.train_id)
        await db_session.commit()

        repaired = await _persisted_stops(db_session, journey.train_id)
        print(
            f"PHR repaired to {repaired['PHR'].actual_arrival}, "
            f"PJS at {repaired['PJS'].actual_arrival}"
        )
        assert normalize_to_et(repaired["PHR"].actual_arrival) <= normalize_to_et(
            repaired["PJS"].actual_arrival
        ), "the repair must restore ascending order"
