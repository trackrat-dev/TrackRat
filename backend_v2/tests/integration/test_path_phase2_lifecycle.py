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
        # gradually slipping +1m per cycle while held at the platform.
        for cycle, delay_min in enumerate((1, 2, 3, 4), start=1):
            live_dep = initial_departure + timedelta(minutes=delay_min)
            arrivals = [_nwk_wtc_arrival("PNK", live_dep, minutes_away=delay_min)]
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

        # Downstream terminal estimate moved forward with the +4m origin hold
        # (5 segments * 3m default = 15m from live origin departure).
        final_stops = await _stops_by_station(db_session, journeys[0])
        expected_terminal = initial_departure + timedelta(minutes=4 + 15)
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
