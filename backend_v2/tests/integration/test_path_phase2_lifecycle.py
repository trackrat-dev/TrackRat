"""Integration tests for issue #2091: PATH collector Phase 2 lifecycle.

Runs the real PATH collector (Phase 1 discovery + Phase 2 updates) against a
live PostgreSQL session without mocks, using NWK-WTC (route 862, red #d93a30:
PNK -> PHR -> PJS -> PGR -> PEX -> PWC, 6 stops / 5 hops * 3 min = 15 min
default — same stop sequence 24/7 regardless of weekend via-Hoboken routing):

1. Origin stop visibility: a train listed only at its origin station past its
   discovery ``scheduled_departure`` matches its origin stop in Phase 2, updates
   ``updated_departure`` (leaving ``updated_arrival=None``), propagates the hold
   downstream, does not strike out via ``path_journey_expired_no_arrivals``, and
   does not spawn duplicate journeys.
2. Delayed train past ``scheduled_arrival + 2 min``: a train delayed +6 min
   mid-route (even after departing an observed origin stop) pushes its terminal
   ``updated_arrival`` into the future, is NOT marked ``is_completed=True`` at
   ``scheduled_arrival + 2 min`` (including across a brief 1-cycle RidePATH
   omission), and does NOT spawn a duplicate journey when RidePATH continues
   reporting it.
3. Reobservation after expiry (#1489): an expired non-completed PATH journey
   clears ``is_expired`` and ``api_error_count`` when RidePATH reports it again,
   while a genuinely completed journey stays completed.
"""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from trackrat.collectors.path.collector import PathCollector
from trackrat.collectors.path.ridepath_client import PathArrival
from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.utils.time import normalize_to_et, now_et

NWK_WTC_COLOR = "D93A30"


def _nwk_wtc_arrival(
    station_code: str, arrival_time: datetime, minutes_away: int = 1
) -> PathArrival:
    """A RidePATH prediction for a World Trade Center-bound NWK-WTC train."""
    return PathArrival(
        station_code=station_code,
        headsign="World Trade Center",
        direction="ToNY",
        minutes_away=minutes_away,
        arrival_time=arrival_time,
        line_color=NWK_WTC_COLOR,
        last_updated=None,
    )


async def _path_journeys(db_session: AsyncSession) -> list[TrainJourney]:
    result = await db_session.scalars(
        select(TrainJourney)
        .where(TrainJourney.data_source == "PATH")
        .order_by(TrainJourney.scheduled_departure)
    )
    return list(result.all())


async def _stops_by_station(
    db_session: AsyncSession, journey: TrainJourney
) -> dict[str, JourneyStop]:
    stops = (
        await db_session.scalars(
            select(JourneyStop)
            .where(JourneyStop.journey_id == journey.id)
            .order_by(JourneyStop.stop_sequence)
        )
    ).all()
    return {stop.station_code: stop for stop in stops}


@pytest.mark.asyncio
class TestOriginStopPhase2Visibility:
    """A train listed only at its origin must not strike out or duplicate (#2091)."""

    async def test_train_listed_only_at_origin_for_4_cycles_does_not_expire(
        self, db_session: AsyncSession
    ):
        """Train held at PNK past scheduled_departure stays active across 4+ cycles.

        Before #2091, origin stops had ``scheduled_arrival=None`` and were
        invisible to Phase 2, so 3 consecutive cycles past ``scheduled_departure``
        set ``is_expired=True`` (``path_journey_expired_no_arrivals``) even while
        RidePATH was actively listing the train at PNK.
        """
        collector = PathCollector()
        now = now_et()
        initial_departure = now - timedelta(minutes=1)

        # Cycle 0: train discovered at origin PNK, already 1 min past its anchor.
        await collector._discover_trains(
            db_session, [_nwk_wtc_arrival("PNK", initial_departure, minutes_away=0)], {}
        )
        await db_session.commit()

        journeys = await _path_journeys(db_session)
        assert len(journeys) == 1
        original_id = journeys[0].train_id

        # 4 consecutive cycles where RidePATH only lists the train at its origin,
        # held past its discovery anchor (now-1m) with a live countdown slipping
        # from now+1m to now+4m (+2m..+5m relative to initial_departure).
        for cycle, delay_min in enumerate((2, 3, 4, 5), start=1):
            live_dep = initial_departure + timedelta(minutes=delay_min)
            arrivals = [_nwk_wtc_arrival("PNK", live_dep, minutes_away=delay_min - 1)]
            disc_stats = await collector._discover_trains(db_session, arrivals, {})
            upd_stats = await collector._update_journeys(db_session, arrivals, {})
            await db_session.commit()

            journeys = await _path_journeys(db_session)
            journey = journeys[0]
            stops = await _stops_by_station(db_session, journey)
            print(
                f"cycle {cycle}: journeys={len(journeys)} "
                f"new={disc_stats['new_journeys']} upd={upd_stats} "
                f"is_expired={journey.is_expired} errors={journey.api_error_count} "
                f"pnk_upd_dep={stops['PNK'].updated_departure} "
                f"pwc_upd_arr={stops['PWC'].updated_arrival}"
            )

            assert len(journeys) == 1, f"duplicate journey spawned on cycle {cycle}"
            assert journey.train_id == original_id
            assert (
                journey.is_expired is False
            ), f"train listed at origin PNK struck out on cycle {cycle}"
            assert journey.is_completed is False
            assert journey.api_error_count == 0
            assert stops["PNK"].arrival_source == "api_observed"
            assert stops["PNK"].updated_arrival is None
            assert (
                abs(
                    (
                        normalize_to_et(stops["PNK"].updated_departure)
                        - normalize_to_et(live_dep)
                    ).total_seconds()
                )
                < 1
            )

        # Downstream terminal estimate moved forward with the +5m origin hold
        # (5 segments * 3m default = 15m from live origin departure).
        final_stops = await _stops_by_station(db_session, journeys[0])
        expected_terminal = initial_departure + timedelta(minutes=5 + 15)
        assert (
            abs(
                (
                    normalize_to_et(final_stops["PWC"].updated_arrival)
                    - normalize_to_et(expected_terminal)
                ).total_seconds()
            )
            < 2
        )


@pytest.mark.asyncio
class TestDelayedTrainDoesNotCompleteOrDuplicate:
    """A +6 min delayed train must not complete prematurely or spawn duplicates (#2091)."""

    async def test_delayed_train_past_scheduled_arrival_plus_2m_stays_active_and_unique(
        self, db_session: AsyncSession
    ):
        """Train delayed +6 min past its scheduled terminal time keeps its single journey.

        NWK-WTC has 6 stops (5 hops * 3 min default = 15 min):
          PNK(0) -> PHR(3) -> PJS(6) -> PGR(9) -> PEX(12) -> PWC(15)

        Anchored at ``now - 17m30s``, ``PEX.scheduled_arrival`` is ``now - 5m30s``
        and ``PWC.scheduled_arrival`` is ``now - 2m30s`` (already past
        ``scheduled_arrival + 2m = now - 30s``). After accumulating a +6 min delay
        (+4m at PWC, then +6m at PEX leaving PWC unmatched), ``PWC.updated_arrival``
        is ``now + 3m30s``. Neither a live update at PEX nor a transient 1-cycle
        RidePATH omission may mark the journey complete or mint a duplicate.
        """
        collector = PathCollector()
        now = now_et()
        origin_anchor = now - timedelta(minutes=17, seconds=30)

        # Cycle 0: discovered at origin PNK, then mark PNK departed with
        # arrival_source="api_observed" so we also verify a departed origin's
        # weight=10.0 never crushes downstream delay updates.
        await collector._discover_trains(
            db_session, [_nwk_wtc_arrival("PNK", origin_anchor, minutes_away=0)], {}
        )
        await db_session.commit()

        journeys = await _path_journeys(db_session)
        assert len(journeys) == 1
        journey = journeys[0]
        original_id = journey.train_id

        stops = await _stops_by_station(db_session, journey)
        stops["PNK"].arrival_source = "api_observed"
        stops["PNK"].actual_arrival = origin_anchor
        stops["PNK"].actual_departure = origin_anchor
        stops["PNK"].has_departed_station = True
        await db_session.commit()

        # Step 1: train accumulates +4m delay (PWC reported at now+1m30s,
        # which shifts PEX.updated_arrival to now-1m30s — still inside the 2m
        # grace window — and PWC.updated_arrival to now+1m30s).
        step1_pwc = origin_anchor + timedelta(minutes=15 + 4)  # now + 1m30s
        arrivals_step1 = [_nwk_wtc_arrival("PWC", step1_pwc, minutes_away=2)]
        await collector._discover_trains(db_session, arrivals_step1, {})
        await collector._update_journeys(db_session, arrivals_step1, {})
        await db_session.commit()

        journeys = await _path_journeys(db_session)
        stops1 = await _stops_by_station(db_session, journeys[0])
        print(
            f"step1 (+4m): journeys={len(journeys)} "
            f"completed={journeys[0].is_completed} "
            f"pex_upd={stops1['PEX'].updated_arrival} "
            f"pwc_upd={stops1['PWC'].updated_arrival}"
        )
        assert len(journeys) == 1
        assert journeys[0].train_id == original_id
        assert journeys[0].is_completed is False
        assert stops1["PEX"].has_departed_station is False
        assert stops1["PWC"].has_departed_station is False
        assert normalize_to_et(stops1["PWC"].updated_arrival) > normalize_to_et(now)

        # Step 2: delay grows to +6m — RidePATH lists ONLY PEX at now+30s
        # (6 min past PEX.scheduled_arrival=now-5m30s, 2 min past Step 1's
        # updated estimate), leaving terminal PWC unmatched. Phase 1 must match
        # the existing journey, Phase 2 must propagate +6m to PWC (now+3m30s),
        # and sequential grace-period inference must halt at PEX.
        step2_pex = origin_anchor + timedelta(minutes=12 + 6)  # now + 30s
        expected_pwc = origin_anchor + timedelta(minutes=15 + 6)  # now + 3m30s
        arrivals_step2 = [_nwk_wtc_arrival("PEX", step2_pex, minutes_away=1)]
        disc2 = await collector._discover_trains(db_session, arrivals_step2, {})
        await collector._update_journeys(db_session, arrivals_step2, {})
        await db_session.commit()

        journeys = await _path_journeys(db_session)
        stops2 = await _stops_by_station(db_session, journeys[0])
        print(
            f"step2 (+6m at PEX): journeys={len(journeys)} new={disc2['new_journeys']} "
            f"completed={journeys[0].is_completed} "
            f"pex_upd={stops2['PEX'].updated_arrival} "
            f"pwc_upd={stops2['PWC'].updated_arrival}"
        )
        assert (
            len(journeys) == 1
        ), "Phase 1 must not spawn a duplicate for a +6m delayed train"
        assert journeys[0].train_id == original_id
        assert journeys[0].is_completed is False
        assert journeys[0].api_error_count == 0
        assert stops2["PEX"].has_departed_station is False
        assert stops2["PWC"].has_departed_station is False
        assert (
            abs(
                (
                    normalize_to_et(stops2["PWC"].updated_arrival)
                    - normalize_to_et(expected_pwc)
                ).total_seconds()
            )
            < 2
        )

        # Step 3: RidePATH's 2-train cap hides the train for one cycle (arrivals=[]).
        # Even though PWC.scheduled_arrival + 2m (now-30s) < now, PWC.updated_arrival
        # is still in the future (now+3m30s), so the journey must NOT complete!
        await collector._update_journeys(db_session, [], {})
        await db_session.commit()

        journeys = await _path_journeys(db_session)
        stops3 = await _stops_by_station(db_session, journeys[0])
        print(
            f"step3 (omission): completed={journeys[0].is_completed} "
            f"pwc_departed={stops3['PWC'].has_departed_station}"
        )
        assert journeys[0].is_completed is False, (
            "journey completed prematurely off frozen scheduled_arrival + 2m "
            "while updated_arrival was still in the future"
        )
        assert stops3["PWC"].has_departed_station is False

        # Step 4: RidePATH reports the train again at PEX (+6m) — still 1 journey!
        disc4 = await collector._discover_trains(db_session, arrivals_step2, {})
        await collector._update_journeys(db_session, arrivals_step2, {})
        await db_session.commit()

        journeys = await _path_journeys(db_session)
        assert len(journeys) == 1
        assert disc4["new_journeys"] == 0
        assert journeys[0].train_id == original_id
        assert journeys[0].is_completed is False
        assert journeys[0].api_error_count == 0


@pytest.mark.asyncio
class TestExpiredJourneyReactivation:
    """Reobserving an expired PATH journey clears is_expired (#1489, #2091)."""

    async def test_expired_journey_clears_is_expired_when_reobserved(
        self, db_session: AsyncSession
    ):
        """A train that struck out after 3 dry cycles reactivates when RidePATH lists it again."""
        collector = PathCollector()
        now = now_et()
        departure = now - timedelta(minutes=1)

        await collector._discover_trains(
            db_session, [_nwk_wtc_arrival("PNK", departure, minutes_away=0)], {}
        )
        await db_session.commit()

        # 3 dry cycles past scheduled_departure expire the journey.
        for _ in range(3):
            await collector._update_journeys(db_session, [], {})
            await db_session.commit()

        journeys = await _path_journeys(db_session)
        assert len(journeys) == 1
        assert journeys[0].is_expired is True
        assert journeys[0].api_error_count == 3
        original_id = journeys[0].train_id

        # Train reappears at Harrison (3 min from PNK -> same back-calculated origin).
        phr_arrival = _nwk_wtc_arrival(
            "PHR", departure + timedelta(minutes=3), minutes_away=2
        )
        await collector._discover_trains(db_session, [phr_arrival], {})
        await collector._update_journeys(db_session, [phr_arrival], {})
        await db_session.commit()

        journeys = await _path_journeys(db_session)
        assert len(journeys) == 1
        assert journeys[0].train_id == original_id
        assert journeys[0].is_expired is False
        assert journeys[0].api_error_count == 0
        stops = await _stops_by_station(db_session, journeys[0])
        assert stops["PHR"].arrival_source == "api_observed"

    async def test_completed_journey_is_not_reactivated_on_duplicate_train_id(
        self, db_session: AsyncSession
    ):
        """A genuinely completed journey stays completed and is never un-expired."""
        collector = PathCollector()
        now = now_et()
        departure = now - timedelta(minutes=30)

        await collector._discover_trains(
            db_session, [_nwk_wtc_arrival("PNK", departure, minutes_away=0)], {}
        )
        await db_session.commit()

        # All stops are >2 min past expected time -> completes on dry cycle.
        await collector._update_journeys(db_session, [], {})
        await db_session.commit()

        journeys = await _path_journeys(db_session)
        assert len(journeys) == 1
        assert journeys[0].is_completed is True

        # Re-seeing the exact same train_id must not un-complete or duplicate it.
        stats = await collector._discover_trains(
            db_session, [_nwk_wtc_arrival("PNK", departure, minutes_away=0)], {}
        )
        await db_session.commit()

        journeys = await _path_journeys(db_session)
        assert stats["new_journeys"] == 0
        assert len(journeys) == 1
        assert journeys[0].is_completed is True


class _FixedArrivals:
    """Minimal RidePATH client stand-in returning a fixed arrival snapshot."""

    def __init__(self, arrivals: list[PathArrival]) -> None:
        self.arrivals = arrivals

    async def get_all_arrivals(self) -> list[PathArrival]:
        return self.arrivals

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
class TestDepartedOriginDoesNotHijackDownstreamETAs:
    """A departed origin stop must not claim the next train's arrival during JIT (#2091)."""

    async def test_jit_refresh_does_not_rematch_departed_origin_onto_next_train(
        self, db_session: AsyncSession
    ):
        """Train A departed at T0; Train B appears at T0+4m before Phase 1 discovers B.

        Live Activity runs JIT ``collect_journey_details`` every ~1 min without
        running Phase 1 discovery first. On a 4-minute headway (< 5 min match
        tolerance), Train B's origin listing (T0+4m) sits inside the tolerance
        window of Train A's already-departed origin (T0). Excluding departed
        stops from both ``_assign_arrivals_to_journeys`` and Pass 1 stops Train
        A's origin from claiming T0+4m and hijacking downstream ETAs with its
        weight-10.0 origin vote.
        """
        now = now_et()
        train_a_dep = now - timedelta(minutes=1)
        train_b_dep = train_a_dep + timedelta(minutes=4)  # 4-min headway (<= 5m tol)
        train_a_phr = train_a_dep + timedelta(minutes=3)  # on time at PHR (now+2m)
        expected_pwc = train_a_dep + timedelta(minutes=15)  # 5 hops * 3m default

        # Only Train A exists in the DB (Train B hasn't been discovered yet).
        await PathCollector(client=_FixedArrivals([]))._discover_trains(
            db_session, [_nwk_wtc_arrival("PNK", train_a_dep, minutes_away=0)], {}
        )
        await db_session.commit()

        journeys = await _path_journeys(db_session)
        assert len(journeys) == 1
        train_a = journeys[0]

        # Train A has departed PNK at train_a_dep.
        initial_stops = await _stops_by_station(db_session, train_a)
        initial_stops["PNK"].has_departed_station = True
        initial_stops["PNK"].actual_departure = train_a_dep
        initial_stops["PNK"].updated_departure = train_a_dep
        initial_stops["PNK"].arrival_source = "api_observed"
        initial_stops["PNK"].actual_arrival = train_a_dep
        await db_session.commit()

        # JIT refresh sees Train B at PNK (T0+4m) and Train A mid-route at PHR (T0+3m).
        jit_arrivals = [
            _nwk_wtc_arrival("PNK", train_b_dep, minutes_away=3),
            _nwk_wtc_arrival("PHR", train_a_phr, minutes_away=2),
        ]
        await PathCollector(
            client=_FixedArrivals(jit_arrivals)
        ).collect_journey_details(db_session, train_a)
        await db_session.commit()

        stops = await _stops_by_station(db_session, train_a)
        print(
            f"PNK dep={stops['PNK'].actual_departure} upd_dep={stops['PNK'].updated_departure} "
            f"act_arr={stops['PNK'].actual_arrival}; "
            f"PHR source={stops['PHR'].arrival_source} upd={stops['PHR'].updated_arrival}; "
            f"PWC upd={stops['PWC'].updated_arrival} expected={expected_pwc}"
        )

        # Departed origin must stay untouched at T0 (never overwritten with Train B's T0+4m).
        assert stops["PNK"].has_departed_station is True
        assert (
            abs(
                (
                    normalize_to_et(stops["PNK"].updated_departure)
                    - normalize_to_et(train_a_dep)
                ).total_seconds()
            )
            < 1
        )
        assert (
            abs(
                (
                    normalize_to_et(stops["PNK"].actual_arrival)
                    - normalize_to_et(train_a_dep)
                ).total_seconds()
            )
            < 1
        )

        # Active mid-route stop matched Train A's real arrival, and downstream
        # terminal ETA stayed anchored to T0 (not shifted +4m onto Train B).
        assert stops["PHR"].arrival_source == "api_observed"
        assert (
            abs(
                (
                    normalize_to_et(stops["PWC"].updated_arrival)
                    - normalize_to_et(expected_pwc)
                ).total_seconds()
            )
            < 2
        )
