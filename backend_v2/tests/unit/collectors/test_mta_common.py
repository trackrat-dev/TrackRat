"""Tests for MTA common utilities (departure inference, journey metadata, completion)."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from trackrat.collectors.mta_common import (
    LIRR_ORIGIN_TERMINALS,
    MNR_ORIGIN_TERMINALS,
    NYCT_ORIGIN_LEAD_TOLERANCE,
    ORIGIN_TRAVEL_BUFFER,
    build_complete_stops,
    check_journey_completed,
    group_candidate_trips_by_overlap,
    infer_direction_from_terminals,
    infer_missing_origin,
    infer_subway_origin,
    nyct_trip_begins_at_first_stop,
    origin_actual_departure,
    select_matching_trip,
    set_stop_track,
    synthetic_origin_departure,
    update_journey_metadata,
    update_stop_departure_status,
)
from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.utils.time import ET


def _make_stop(
    station_code: str,
    stop_sequence: int,
    scheduled_arrival: datetime,
    actual_departure: datetime | None = None,
    actual_arrival: datetime | None = None,
    has_departed_station: bool = False,
    departure_source: str | None = None,
) -> MagicMock:
    """Create a mock JourneyStop with all required fields."""
    stop = MagicMock(spec=JourneyStop)
    stop.station_code = station_code
    stop.stop_sequence = stop_sequence
    stop.scheduled_arrival = scheduled_arrival
    stop.actual_departure = actual_departure
    stop.actual_arrival = actual_arrival
    stop.has_departed_station = has_departed_station
    stop.departure_source = departure_source
    return stop


class TestUpdateStopDepartureStatus:
    """Tests for update_stop_departure_status()."""

    def test_stop_with_actual_departure_in_past_is_marked_departed(self):
        """Path A: stop has actual_departure in the past -> departed."""
        now = datetime.now(timezone.utc)
        past = now - timedelta(minutes=10)

        stop = _make_stop("GCT", 1, past, actual_departure=past)
        update_stop_departure_status([stop], now)

        assert stop.has_departed_station is True
        assert stop.departure_source == "time_inference"

    def test_stop_with_actual_arrival_in_past_is_marked_departed(self):
        """Path A fallback: stop has actual_arrival (no departure) in the past."""
        now = datetime.now(timezone.utc)
        past = now - timedelta(minutes=10)

        stop = _make_stop("GCT", 1, past, actual_arrival=past)
        update_stop_departure_status([stop], now)

        assert stop.has_departed_station is True

    def test_stop_with_actual_departure_in_future_is_not_departed(self):
        """Path A: stop with actual_departure in the future is not departed."""
        now = datetime.now(timezone.utc)
        future = now + timedelta(minutes=30)

        stop = _make_stop("GCT", 1, future, actual_departure=future)
        update_stop_departure_status([stop], now)

        assert stop.has_departed_station is False

    def test_stop_with_scheduled_time_past_grace_period_is_departed(self):
        """Path B: no actuals, scheduled time + 2min grace < now -> departed."""
        now = datetime.now(timezone.utc)
        past = now - timedelta(minutes=10)

        stop = _make_stop("GCT", 1, scheduled_arrival=past)
        update_stop_departure_status([stop], now)

        assert stop.has_departed_station is True
        assert stop.departure_source == "time_inference"

    def test_stop_with_scheduled_time_within_grace_period_is_not_departed(self):
        """Path B: scheduled time + grace < now is false -> not departed."""
        now = datetime.now(timezone.utc)
        recent = now - timedelta(seconds=30)

        stop = _make_stop("GCT", 1, scheduled_arrival=recent)
        update_stop_departure_status([stop], now)

        assert stop.has_departed_station is False

    def test_future_live_estimate_beats_passed_schedule(self):
        """Issue #2001: a late train's live estimate, not its timetable, decides
        whether a stop is reached. SEPTA 8352 ran ~106 min late; its West
        Trenton terminal (scheduled 18:54, estimated 20:40) was flagged departed
        at 18:56 and the journey completed and froze while the train ran on."""
        now = ET.localize(datetime(2026, 11, 28, 20, 3, 53))
        passed = JourneyStop(
            station_code="SEPR90315",  # Noble: estimate 20:03, just passed
            stop_sequence=18,
            scheduled_arrival=ET.localize(datetime(2026, 11, 28, 18, 17)),
            actual_arrival=ET.localize(datetime(2026, 11, 28, 20, 3)),
            has_departed_station=False,
        )
        terminal = JourneyStop(
            station_code="SEPR90327",  # West Trenton: estimate 20:40
            stop_sequence=30,
            scheduled_arrival=ET.localize(datetime(2026, 11, 28, 18, 54)),
            actual_arrival=ET.localize(datetime(2026, 11, 28, 20, 40)),
            has_departed_station=False,
        )
        journey = TrainJourney(train_id="WTR8352", is_completed=False)

        update_stop_departure_status([passed, terminal], now)
        check_journey_completed(journey, [passed, terminal])

        print(
            f"now={now:%H:%M:%S} noble departed={passed.has_departed_station} "
            f"terminal departed={terminal.has_departed_station} "
            f"completed={journey.is_completed}"
        )
        assert passed.has_departed_station is True
        assert terminal.has_departed_station is False
        assert journey.is_completed is False

        # Once the estimate itself has passed, the run completes as before.
        later = ET.localize(datetime(2026, 11, 28, 20, 41))
        update_stop_departure_status([passed, terminal], later)
        check_journey_completed(journey, [passed, terminal])
        assert terminal.has_departed_station is True
        assert journey.is_completed is True

    def test_timetable_only_stop_waits_behind_an_unreached_stop(self):
        """Issue #2001 review: a stop the feed omits (skip-stop / short-turn) is
        backfilled from static with no live time. It must not read as departed
        on schedule while an earlier stop's live estimate is still ahead, or a
        late train whose omitted stop is the terminal still completes early."""
        now = ET.localize(datetime(2026, 11, 29, 8, 30))
        last_live = JourneyStop(
            station_code="S102",  # estimate 08:35, not reached yet
            stop_sequence=2,
            scheduled_arrival=ET.localize(datetime(2026, 11, 29, 8, 0)),
            actual_arrival=ET.localize(datetime(2026, 11, 29, 8, 35)),
            has_departed_station=False,
        )
        omitted_terminal = JourneyStop(
            station_code="S103",  # timetable only, scheduled 08:10
            stop_sequence=3,
            scheduled_arrival=ET.localize(datetime(2026, 11, 29, 8, 10)),
            has_departed_station=False,
        )
        journey = TrainJourney(train_id="LATE", is_completed=False)

        update_stop_departure_status([last_live, omitted_terminal], now)
        check_journey_completed(journey, [last_live, omitted_terminal])
        print(
            f"now={now:%H:%M} terminal departed={omitted_terminal.has_departed_station} "
            f"completed={journey.is_completed}"
        )
        assert omitted_terminal.has_departed_station is False
        assert journey.is_completed is False

        # Once the train is past the last stop it was seen at, the omitted
        # terminal's (long-passed) schedule applies again and the run completes.
        later = ET.localize(datetime(2026, 11, 29, 8, 36))
        update_stop_departure_status([last_live, omitted_terminal], later)
        check_journey_completed(journey, [last_live, omitted_terminal])
        assert omitted_terminal.has_departed_station is True
        assert journey.is_completed is True

    def test_sequential_consistency_fills_earlier_stops(self):
        """Path C: if stop 3 is departed, stops 1 and 2 must be too."""
        now = datetime.now(timezone.utc)
        past = now - timedelta(minutes=30)

        stop1 = _make_stop("A", 1, scheduled_arrival=past)
        stop2 = _make_stop("B", 2, scheduled_arrival=past)
        stop3 = _make_stop("C", 3, scheduled_arrival=past, actual_departure=past)

        # Stop 3 has actual_departure in the past, but stops 1 and 2 have no actuals.
        # However, stops 1 and 2 also have scheduled_arrival in the past,
        # so Path B should mark them as departed directly.
        # For a purer test, set scheduled_arrival in the future for stops 1 and 2.
        stop1.scheduled_arrival = now + timedelta(minutes=10)
        stop1.actual_departure = None
        stop1.actual_arrival = None
        stop2.scheduled_arrival = now + timedelta(minutes=10)
        stop2.actual_departure = None
        stop2.actual_arrival = None

        update_stop_departure_status([stop1, stop2, stop3], now)

        assert stop3.has_departed_station is True  # Path A
        assert stop1.has_departed_station is True  # Path C (sequential consistency)
        assert stop2.has_departed_station is True  # Path C (sequential consistency)
        assert stop1.departure_source == "sequential_consistency"
        assert stop2.departure_source == "sequential_consistency"

    def test_sequential_consistency_sets_actual_times_from_schedule(self):
        """Path C: sequential fill uses scheduled_arrival for missing actual times."""
        now = datetime.now(timezone.utc)
        past = now - timedelta(minutes=30)
        scheduled = now - timedelta(minutes=20)

        stop1 = _make_stop("A", 1, scheduled_arrival=scheduled)
        stop1.actual_departure = None
        stop1.actual_arrival = None
        stop1.scheduled_arrival = now + timedelta(
            minutes=10
        )  # Future, so Path B won't trigger

        stop2 = _make_stop("B", 2, scheduled_arrival=past, actual_departure=past)

        update_stop_departure_status([stop1, stop2], now)

        assert stop1.has_departed_station is True
        assert stop1.actual_departure == stop1.scheduled_arrival
        assert stop1.actual_arrival == stop1.scheduled_arrival

    def test_empty_stops_list_does_not_raise(self):
        """Empty list should be handled gracefully."""
        now = datetime.now(timezone.utc)
        update_stop_departure_status([], now)  # Should not raise

    def test_stops_without_stop_sequence_are_handled(self):
        """Stops with stop_sequence=None should not break the function."""
        now = datetime.now(timezone.utc)
        past = now - timedelta(minutes=10)

        stop = _make_stop("GCT", 1, past, actual_departure=past)
        stop.stop_sequence = None

        update_stop_departure_status([stop], now)

        assert stop.has_departed_station is True

    def test_preserves_existing_departure_source(self):
        """Should not overwrite departure_source if already set."""
        now = datetime.now(timezone.utc)
        past = now - timedelta(minutes=10)

        stop = _make_stop("GCT", 1, past, actual_departure=past)
        stop.departure_source = "api_explicit"

        update_stop_departure_status([stop], now)

        assert stop.has_departed_station is True
        assert stop.departure_source == "api_explicit"

    def test_multi_stop_journey_realistic(self):
        """Realistic MNR journey: GCT -> 125th -> Croton with mixed states."""
        now = datetime.now(timezone.utc)

        stop_gct = _make_stop(
            "GCT",
            1,
            scheduled_arrival=now - timedelta(minutes=60),
            actual_departure=now - timedelta(minutes=58),
        )
        stop_125 = _make_stop(
            "M125",
            2,
            scheduled_arrival=now - timedelta(minutes=50),
            actual_arrival=now - timedelta(minutes=48),
        )
        stop_croton = _make_stop(
            "MCRH",
            3,
            scheduled_arrival=now + timedelta(minutes=20),
        )

        update_stop_departure_status([stop_gct, stop_125, stop_croton], now)

        assert stop_gct.has_departed_station is True  # Path A: actual_departure in past
        assert stop_125.has_departed_station is True  # Path A: actual_arrival in past
        assert stop_croton.has_departed_station is False  # Future scheduled, no actuals


class TestSetStopTrack:
    """Tests for set_stop_track() — the MTA-wide track assignment helper."""

    def _make_track_stop(
        self, station_code: str = "GCT", track: str | None = None
    ) -> MagicMock:
        stop = MagicMock(spec=JourneyStop)
        stop.station_code = station_code
        stop.track = track
        stop.track_assigned_at = None
        return stop

    def test_first_assignment_sets_track_and_timestamp(self):
        """None -> value: stamps track_assigned_at and updates track."""
        stop = self._make_track_stop(track=None)
        now = datetime.now(timezone.utc)

        set_stop_track(stop, "301", "LIRR", "L1664", now)

        assert stop.track == "301"
        assert stop.track_assigned_at == now

    def test_transition_keeps_existing_timestamp(self):
        """value -> value: does NOT overwrite track_assigned_at."""
        stop = self._make_track_stop(track="301")
        original_timestamp = datetime.now(timezone.utc) - timedelta(minutes=5)
        stop.track_assigned_at = original_timestamp
        now = datetime.now(timezone.utc)

        set_stop_track(stop, "302", "LIRR", "L1664", now)

        assert stop.track == "302"
        assert stop.track_assigned_at == original_timestamp  # unchanged

    def test_no_change_when_track_matches(self):
        """Same value is a no-op — no log spam, no timestamp reset."""
        stop = self._make_track_stop(track="301")
        stop.track_assigned_at = (
            None  # would normally be set, but verify it stays as-is
        )
        now = datetime.now(timezone.utc)

        set_stop_track(stop, "301", "LIRR", "L1664", now)

        assert stop.track == "301"
        assert stop.track_assigned_at is None  # not touched

    def test_none_or_empty_is_noop(self):
        """Falsy new_track does nothing (never clears an existing track)."""
        stop = self._make_track_stop(track="301")
        now = datetime.now(timezone.utc)

        set_stop_track(stop, None, "LIRR", "L1664", now)
        assert stop.track == "301"

        set_stop_track(stop, "", "LIRR", "L1664", now)
        assert stop.track == "301"

    def test_transition_emits_log(self):
        """Every real transition logs journey_stop_track_changed, with its fields.

        ``capture_logs`` sets and restores its own structlog config, so this
        does not depend on what earlier tests left configured.
        """
        from structlog.testing import capture_logs

        stop = self._make_track_stop(track=None)

        with capture_logs() as entries:
            set_stop_track(stop, "301", "LIRR", "L1664", datetime.now(timezone.utc))

        changed = [e for e in entries if e["event"] == "journey_stop_track_changed"]
        assert len(changed) == 1, f"Expected one track-change log; got: {entries}"
        assert changed[0]["train_id"] == "L1664", changed
        assert changed[0]["data_source"] == "LIRR", changed
        assert changed[0]["old_track"] is None, changed
        assert changed[0]["new_track"] == "301", changed


class TestUpdateJourneyMetadata:
    """Tests for update_journey_metadata()."""

    def test_sets_last_updated_at(self):
        """Should set last_updated_at to now."""
        now = datetime.now(timezone.utc)
        journey = MagicMock(spec=TrainJourney)
        journey.update_count = 0

        update_journey_metadata(journey, now)

        assert journey.last_updated_at == now

    def test_increments_update_count(self):
        """Should increment update_count."""
        now = datetime.now(timezone.utc)
        journey = MagicMock(spec=TrainJourney)
        journey.update_count = 5

        update_journey_metadata(journey, now)

        assert journey.update_count == 6

    def test_initializes_update_count_from_none(self):
        """Should handle None update_count (first update)."""
        now = datetime.now(timezone.utc)
        journey = MagicMock(spec=TrainJourney)
        journey.update_count = None

        update_journey_metadata(journey, now)

        assert journey.update_count == 1

    def test_refreshes_stops_count_when_stops_are_provided(self):
        """Should keep journey metadata aligned with the current stop collection."""
        now = datetime.now(timezone.utc)
        journey = MagicMock(spec=TrainJourney)
        journey.update_count = 0
        journey.stops_count = 99

        update_journey_metadata(journey, now, [MagicMock(), MagicMock()])

        assert journey.stops_count == 2

    def test_clears_expired_and_resets_error_count_on_live_journey(self):
        """Reobserving an active journey clears transient expiry and strikes."""
        now = datetime.now(timezone.utc)
        journey = MagicMock(spec=TrainJourney)
        journey.update_count = 2
        journey.is_completed = False
        journey.is_cancelled = False
        journey.is_expired = True
        journey.api_error_count = 3

        update_journey_metadata(journey, now)

        assert journey.is_expired is False
        assert journey.api_error_count == 0

    def test_preserves_expired_and_error_count_on_completed_journey(self):
        """Completed rows (including completion-on-expiry) stay final on ghost frames."""
        now = datetime.now(timezone.utc)
        journey = MagicMock(spec=TrainJourney)
        journey.update_count = 2
        journey.is_completed = True
        journey.is_cancelled = False
        journey.is_expired = True
        journey.api_error_count = 3

        update_journey_metadata(journey, now)

        assert journey.is_expired is True
        assert journey.api_error_count == 3

    def test_preserves_expired_and_error_count_on_cancelled_journey(self):
        """Cancelled rows stay final on reobservation."""
        now = datetime.now(timezone.utc)
        journey = MagicMock(spec=TrainJourney)
        journey.update_count = 2
        journey.is_completed = False
        journey.is_cancelled = True
        journey.is_expired = True
        journey.api_error_count = 3

        update_journey_metadata(journey, now)

        assert journey.is_expired is True
        assert journey.api_error_count == 3


class TestSelectMatchingTrip:
    """Tests for GTFS-RT exact/fuzzy trip selection."""

    def test_grouping_preserves_candidate_extra_stops(self):
        """Candidate trip grouping must keep stops outside the stored journey."""
        now = datetime.now(timezone.utc)
        arrivals = [
            _make_arrival("JAM", now, trip_id="new_trip"),
            _make_arrival("NY", now + timedelta(minutes=10), trip_id="new_trip"),
            _make_arrival("ATL", now + timedelta(minutes=20), trip_id="new_trip"),
            _make_arrival("GCT", now, trip_id="other_trip"),
        ]

        matching_trips = group_candidate_trips_by_overlap(arrivals, {"JAM", "NY"})

        assert set(matching_trips) == {"new_trip"}
        assert [a.station_code for a in matching_trips["new_trip"]] == [
            "JAM",
            "NY",
            "ATL",
        ]

    def test_rejects_fuzzy_match_with_extra_candidate_stop(self):
        """Fuzzy fallback must see and reject added route-variant stops."""
        now = datetime.now(timezone.utc)
        journey = MagicMock(spec=TrainJourney)
        journey.train_id = "L999"
        journey.scheduled_departure = now

        arrivals = [
            _make_arrival("JAM", now + timedelta(seconds=30), trip_id="new_trip"),
            _make_arrival("NY", now + timedelta(minutes=10), trip_id="new_trip"),
            _make_arrival("ATL", now + timedelta(minutes=20), trip_id="new_trip"),
        ]
        matching_trips = group_candidate_trips_by_overlap(arrivals, {"JAM", "NY"})

        result = select_matching_trip(
            matching_trips,
            journey,
            {"JAM", "NY"},
            lambda _trip_id: "L123",
            "LIRR",
        )

        assert result is None

    def test_exact_match_allows_partial_live_stop_set(self):
        """Exact trip-id matches can refresh even when RT omits passed stops."""
        now = datetime.now(timezone.utc)
        journey = MagicMock(spec=TrainJourney)
        journey.train_id = "L123"
        journey.scheduled_departure = now

        candidate = [
            _make_arrival("JAM", now + timedelta(minutes=5)),
            _make_arrival("NY", now + timedelta(minutes=20)),
        ]
        matching_trips = {"trip_123": candidate}

        result = select_matching_trip(
            matching_trips,
            journey,
            {"GCT", "JAM", "NY"},
            lambda trip_id: "L123" if trip_id == "trip_123" else "L999",
            "LIRR",
        )

        assert [arrival.station_code for arrival in result or []] == ["JAM", "NY"]

    def test_exact_match_ignores_extra_live_stops_when_updating(self):
        """Exact matches should not widen the stored journey during updates."""
        now = datetime.now(timezone.utc)
        journey = MagicMock(spec=TrainJourney)
        journey.train_id = "L123"
        journey.scheduled_departure = now

        candidate = [
            _make_arrival("JAM", now + timedelta(minutes=5)),
            _make_arrival("NY", now + timedelta(minutes=20)),
            _make_arrival("ATL", now + timedelta(minutes=35)),
        ]
        matching_trips = {"trip_123": candidate}

        result = select_matching_trip(
            matching_trips,
            journey,
            {"JAM", "NY"},
            lambda trip_id: "L123" if trip_id == "trip_123" else "L999",
            "LIRR",
        )

        assert [arrival.station_code for arrival in result or []] == ["JAM", "NY"]

    def test_rejects_fuzzy_match_with_different_stop_set(self):
        """Fuzzy trip-id fallback must not mutate a journey for another variant."""
        now = datetime.now(timezone.utc)
        journey = MagicMock(spec=TrainJourney)
        journey.train_id = "L999"
        journey.scheduled_departure = now

        candidate = [
            _make_arrival("JAM", now + timedelta(seconds=30)),
            _make_arrival("ATL", now + timedelta(minutes=10)),
        ]
        matching_trips = {"new_trip": candidate}

        result = select_matching_trip(
            matching_trips,
            journey,
            {"JAM", "NY"},
            lambda _trip_id: "L123",
            "LIRR",
        )

        assert result is None

    def test_accepts_fuzzy_match_with_same_stop_set(self):
        """Fuzzy fallback remains available for true trip-id reassignment."""
        now = datetime.now(timezone.utc)
        journey = MagicMock(spec=TrainJourney)
        journey.train_id = "L999"
        journey.scheduled_departure = now

        candidate = [
            _make_arrival("JAM", now + timedelta(seconds=30)),
            _make_arrival("NY", now + timedelta(minutes=10)),
        ]
        matching_trips = {"new_trip": candidate}

        result = select_matching_trip(
            matching_trips,
            journey,
            {"JAM", "NY"},
            lambda _trip_id: "L123",
            "LIRR",
        )

        assert result is candidate


class TestOriginActualDeparture:
    """Tests for origin_actual_departure().

    The journey's departure belongs to its origin stop, the way its final
    arrival belongs to its terminal one. GTFS-RT prunes stops a trip has already
    passed, so a trip first seen mid-route has a static-backfilled origin with
    no observation at all — and the first stop the feed still lists is not a
    stand-in for one, because `scheduled_departure` is taken from the origin.
    """

    def test_returns_the_origin_stops_departure(self):
        now = datetime.now(timezone.utc)
        origin = _make_stop("S142", 1, now, actual_departure=now)
        second = _make_stop("S132", 2, now + timedelta(minutes=8))

        assert origin_actual_departure([origin, second]) == now

    def test_falls_back_to_the_origin_arrival_when_no_departure_was_sent(self):
        """GTFS-RT often carries only one of the two times. An observed arrival
        still proves the train was there."""
        now = datetime.now(timezone.utc)
        origin = _make_stop("S142", 1, now, actual_arrival=now)

        assert origin_actual_departure([origin]) == now

    def test_returns_none_when_the_origin_was_only_backfilled(self):
        """The regression: South Ferry came from the static schedule and was
        never observed, so the real departure is unknown. Returning the first
        visible stop instead pairs an origin `scheduled_departure` with a
        downstream `actual_departure`, and every consumer that subtracts the two
        reads the running time from the origin as delay — most consequentially
        `alert_evaluator._is_significantly_delayed`.
        """
        now = datetime.now(timezone.utc)
        backfilled_origin = _make_stop("S142", 1, now - timedelta(minutes=8))
        backfilled_origin.has_departed_station = True
        observed = _make_stop("S132", 2, now, actual_arrival=now)

        assert origin_actual_departure([backfilled_origin, observed]) is None

    def test_origin_is_chosen_by_sequence_not_list_order(self):
        now = datetime.now(timezone.utc)
        origin = _make_stop("S142", 1, now, actual_departure=now)
        later = _make_stop(
            "S132",
            2,
            now + timedelta(minutes=8),
            actual_departure=now + timedelta(minutes=8),
        )

        assert origin_actual_departure([later, origin]) == now

    def test_unsequenced_stops_are_ignored(self):
        """Schedule-only rows can carry a null stop_sequence; they must not be
        mistaken for the origin (the mirror of check_journey_completed's guard).
        """
        now = datetime.now(timezone.utc)
        unsequenced = _make_stop("S999", 1, now, actual_departure=now)
        unsequenced.stop_sequence = None
        origin = _make_stop("S142", 2, now, actual_departure=now + timedelta(minutes=1))

        assert origin_actual_departure([unsequenced, origin]) == now + timedelta(
            minutes=1
        )

    def test_returns_none_for_no_stops(self):
        assert origin_actual_departure([]) is None


class TestCheckJourneyCompleted:
    """Tests for check_journey_completed()."""

    def test_marks_completed_when_terminal_stop_departed(self):
        """Journey is completed when terminal stop has departed."""
        now = datetime.now(timezone.utc)
        past = now - timedelta(minutes=10)

        journey = MagicMock(spec=TrainJourney)
        journey.is_completed = False

        stop1 = _make_stop("GCT", 1, past, actual_departure=past)
        stop1.has_departed_station = True
        stop2 = _make_stop("MPOK", 2, past, actual_arrival=past)
        stop2.has_departed_station = True

        check_journey_completed(journey, [stop1, stop2])

        assert journey.is_completed is True
        assert journey.actual_arrival == past

    def test_not_completed_when_terminal_stop_not_departed(self):
        """Journey is not completed when terminal stop hasn't departed."""
        now = datetime.now(timezone.utc)
        past = now - timedelta(minutes=10)
        future = now + timedelta(minutes=20)

        journey = MagicMock(spec=TrainJourney)
        journey.is_completed = False

        stop1 = _make_stop("GCT", 1, past)
        stop1.has_departed_station = True
        stop2 = _make_stop("MPOK", 2, future)
        stop2.has_departed_station = False

        check_journey_completed(journey, [stop1, stop2])

        assert journey.is_completed is False

    def test_empty_stops_does_not_raise(self):
        """Empty stops list should be handled gracefully."""
        journey = MagicMock(spec=TrainJourney)
        journey.is_completed = False

        check_journey_completed(journey, [])

        assert journey.is_completed is False

    def test_does_not_revert_completed_journey(self):
        """Should not change is_completed if already True."""
        now = datetime.now(timezone.utc)

        journey = MagicMock(spec=TrainJourney)
        journey.is_completed = True

        stop = _make_stop("GCT", 1, now)
        stop.has_departed_station = False

        check_journey_completed(journey, [stop])

        # Should still be True (not reverted)
        assert journey.is_completed is True

    def test_uses_scheduled_arrival_as_fallback(self):
        """Should use scheduled_arrival when actual_arrival is None."""
        now = datetime.now(timezone.utc)
        past = now - timedelta(minutes=10)

        journey = MagicMock(spec=TrainJourney)
        journey.is_completed = False

        stop = _make_stop("MPOK", 1, scheduled_arrival=past)
        stop.has_departed_station = True
        stop.actual_arrival = None

        check_journey_completed(journey, [stop])

        assert journey.is_completed is True
        assert journey.actual_arrival == past

    def test_finds_terminal_by_max_stop_sequence(self):
        """Terminal stop is the one with highest stop_sequence, not last in list."""
        now = datetime.now(timezone.utc)
        past = now - timedelta(minutes=10)

        journey = MagicMock(spec=TrainJourney)
        journey.is_completed = False

        # Stops out of order in list
        stop_terminal = _make_stop("MPOK", 5, past, actual_arrival=past)
        stop_terminal.has_departed_station = True
        stop_mid = _make_stop("MCRH", 3, past)
        stop_mid.has_departed_station = True

        check_journey_completed(journey, [stop_mid, stop_terminal])

        assert journey.is_completed is True


def _make_arrival(
    station_code: str,
    arrival_time: datetime,
    departure_time: datetime | None = None,
    delay_seconds: int = 0,
    track: str | None = None,
    trip_id: str = "trip",
) -> MagicMock:
    """Create a mock GTFS-RT arrival (LirrArrival/MnrArrival compatible)."""
    arr = MagicMock()
    arr.trip_id = trip_id
    arr.station_code = station_code
    arr.arrival_time = arrival_time
    arr.departure_time = departure_time
    arr.delay_seconds = delay_seconds
    arr.track = track
    return arr


def _make_static_stop(
    station_code: str,
    stop_sequence: int,
    arrival_time: datetime,
    departure_time: datetime | None = None,
) -> dict:
    """Create a static stop dict matching GTFSService.get_static_stop_times() output."""
    return {
        "station_code": station_code,
        "stop_sequence": stop_sequence,
        "arrival_time": arrival_time,
        "departure_time": departure_time or arrival_time,
    }


class TestBuildCompleteStops:
    """Tests for build_complete_stops()."""

    def test_backfills_missing_origin_stop(self):
        """LIRR RT feed drops origin (GCT) from outbound trips.
        Static has GCT->WDD->JAM, RT only has WDD->JAM.
        Result should include GCT as a departed stop with scheduled times."""
        base = datetime(2026, 2, 6, 8, 0, 0, tzinfo=timezone.utc)

        static_stops = [
            _make_static_stop("GCT", 1, base, base + timedelta(minutes=1)),
            _make_static_stop("WDD", 2, base + timedelta(minutes=10)),
            _make_static_stop("JAM", 3, base + timedelta(minutes=20)),
        ]

        rt_arrivals = [
            _make_arrival(
                "WDD", base + timedelta(minutes=10), delay_seconds=60, track="3"
            ),
            _make_arrival("JAM", base + timedelta(minutes=20), delay_seconds=60),
        ]

        merged, origin, terminal = build_complete_stops(rt_arrivals, static_stops)

        assert origin == "GCT"
        assert terminal == "JAM"
        assert len(merged) == 3

        # GCT: backfilled from static, marked as departed
        gct = merged[0]
        assert gct["station_code"] == "GCT"
        assert gct["stop_sequence"] == 1
        assert gct["scheduled_arrival"] == base
        assert gct["actual_arrival"] is None
        assert gct["actual_departure"] is None
        assert gct["track"] is None
        assert gct["has_departed"] is True

        # WDD: has RT data — actual_arrival is the predicted time (no delay added)
        wdd = merged[1]
        assert wdd["station_code"] == "WDD"
        assert wdd["stop_sequence"] == 2
        assert wdd["scheduled_arrival"] == base + timedelta(minutes=10)
        assert wdd["actual_arrival"] == base + timedelta(minutes=10)
        assert wdd["track"] == "3"
        assert wdd["has_departed"] is False

    def test_noop_merge_when_rt_has_all_stops(self):
        """When RT already has all stops (MNR typical case), merge is a no-op.
        All stops should use RT data, none marked as already departed."""
        base = datetime(2026, 2, 6, 8, 0, 0, tzinfo=timezone.utc)

        static_stops = [
            _make_static_stop("GCT", 1, base),
            _make_static_stop("M125", 2, base + timedelta(minutes=5)),
            _make_static_stop("MCRH", 3, base + timedelta(minutes=30)),
        ]

        rt_arrivals = [
            _make_arrival("GCT", base, delay_seconds=0, track="21"),
            _make_arrival("M125", base + timedelta(minutes=5), delay_seconds=30),
            _make_arrival("MCRH", base + timedelta(minutes=30), delay_seconds=30),
        ]

        merged, origin, terminal = build_complete_stops(rt_arrivals, static_stops)

        assert origin == "GCT"
        assert terminal == "MCRH"
        assert len(merged) == 3

        # All stops should have RT actual data, none departed
        for stop in merged:
            assert stop["actual_arrival"] is not None
            assert stop["has_departed"] is False

        # GCT should have track from RT
        assert merged[0]["track"] == "21"

    def test_multiple_missing_origin_stops(self):
        """When RT is missing multiple stops at the beginning.
        Static: A->B->C->D, RT: C->D. A and B should be marked departed."""
        base = datetime(2026, 2, 6, 8, 0, 0, tzinfo=timezone.utc)

        static_stops = [
            _make_static_stop("A", 1, base),
            _make_static_stop("B", 2, base + timedelta(minutes=5)),
            _make_static_stop("C", 3, base + timedelta(minutes=10)),
            _make_static_stop("D", 4, base + timedelta(minutes=15)),
        ]

        rt_arrivals = [
            _make_arrival("C", base + timedelta(minutes=10)),
            _make_arrival("D", base + timedelta(minutes=15)),
        ]

        merged, origin, terminal = build_complete_stops(rt_arrivals, static_stops)

        assert origin == "A"
        assert terminal == "D"
        assert len(merged) == 4
        assert merged[0]["has_departed"] is True  # A
        assert merged[1]["has_departed"] is True  # B
        assert merged[2]["has_departed"] is False  # C (has RT)
        assert merged[3]["has_departed"] is False  # D (has RT)

    def test_rt_stop_not_in_static_appended(self):
        """Safety fallback: RT has a stop not in static schedule.
        Should be appended and logged as a warning."""
        base = datetime(2026, 2, 6, 8, 0, 0, tzinfo=timezone.utc)

        static_stops = [
            _make_static_stop("GCT", 1, base),
            _make_static_stop("JAM", 2, base + timedelta(minutes=20)),
        ]

        rt_arrivals = [
            _make_arrival("JAM", base + timedelta(minutes=20)),
            _make_arrival("UNKNOWN", base + timedelta(minutes=25), track="5"),
        ]

        merged, origin, terminal = build_complete_stops(rt_arrivals, static_stops)

        assert origin == "GCT"
        assert terminal == "JAM"
        assert len(merged) == 3  # GCT + JAM + UNKNOWN appended

        unknown = merged[2]
        assert unknown["station_code"] == "UNKNOWN"
        assert unknown["track"] == "5"

    def test_stop_sequence_from_static(self):
        """Merged stops should use stop_sequence from static, not RT order."""
        base = datetime(2026, 2, 6, 8, 0, 0, tzinfo=timezone.utc)

        static_stops = [
            _make_static_stop("GCT", 10, base),
            _make_static_stop("WDD", 20, base + timedelta(minutes=10)),
            _make_static_stop("JAM", 30, base + timedelta(minutes=20)),
        ]

        rt_arrivals = [
            _make_arrival("WDD", base + timedelta(minutes=10)),
            _make_arrival("JAM", base + timedelta(minutes=20)),
        ]

        merged, _, _ = build_complete_stops(rt_arrivals, static_stops)

        assert merged[0]["stop_sequence"] == 10  # GCT from static
        assert merged[1]["stop_sequence"] == 20  # WDD from static
        assert merged[2]["stop_sequence"] == 30  # JAM from static

    def test_actual_times_use_predicted_rt_times(self):
        """GTFS-RT arrival_time/departure_time are already predicted times.
        actual_arrival/departure should use them directly, not add delay."""
        base = datetime(2026, 2, 6, 8, 0, 0, tzinfo=timezone.utc)
        delay = 120  # 2 minutes

        static_stops = [
            _make_static_stop("WDD", 1, base),
        ]

        rt_arrivals = [
            _make_arrival(
                "WDD",
                base,
                departure_time=base + timedelta(minutes=1),
                delay_seconds=delay,
            ),
        ]

        merged, _, _ = build_complete_stops(rt_arrivals, static_stops)

        wdd = merged[0]
        assert wdd["actual_arrival"] == base
        assert wdd["actual_departure"] == base + timedelta(minutes=1)

    def test_all_unmapped_static_stops_returns_empty_list(self):
        """When all static stops have station_code=None (unmapped GTFS stops),
        build_complete_stops should return an empty merged list so the caller
        falls through to origin inference."""
        base = datetime(2026, 2, 6, 8, 0, 0, tzinfo=timezone.utc)

        # Simulate static stops with no internal station code mapping
        static_stops = [
            {
                "station_code": None,
                "stop_sequence": 1,
                "arrival_time": base,
                "departure_time": base,
            },
            {
                "station_code": None,
                "stop_sequence": 2,
                "arrival_time": base + timedelta(minutes=10),
                "departure_time": base + timedelta(minutes=10),
            },
        ]

        rt_arrivals = [
            _make_arrival("WDD", base + timedelta(minutes=10)),
            _make_arrival("JAM", base + timedelta(minutes=20)),
        ]

        merged, origin, terminal = build_complete_stops(rt_arrivals, static_stops)

        # Empty list — caller should treat this the same as no static data
        assert merged == []
        assert origin == "WDD"
        assert terminal == "JAM"

    def test_duplicate_station_code_in_static_deduped(self):
        """When static schedule maps multiple GTFS stops to the same internal
        station_code, build_complete_stops should deduplicate them.
        This prevents unique_journey_stop constraint violations."""
        base = datetime(2026, 2, 6, 8, 0, 0, tzinfo=timezone.utc)

        # Static has the same station "M125" at two different stop_sequences
        # (e.g., different GTFS platform IDs mapped to the same station_code)
        static_stops = [
            _make_static_stop("GCT", 1, base),
            _make_static_stop("M125", 2, base + timedelta(minutes=5)),
            _make_static_stop("M125", 3, base + timedelta(minutes=6)),
            _make_static_stop("MCRH", 4, base + timedelta(minutes=30)),
        ]

        rt_arrivals = [
            _make_arrival("GCT", base, track="21"),
            _make_arrival("M125", base + timedelta(minutes=5), track="1"),
            _make_arrival("MCRH", base + timedelta(minutes=30)),
        ]

        merged, origin, terminal = build_complete_stops(rt_arrivals, static_stops)

        assert origin == "GCT"
        assert terminal == "MCRH"
        # Should be 3 stops, not 4 — duplicate M125 removed
        assert len(merged) == 3
        station_codes = [s["station_code"] for s in merged]
        assert station_codes == ["GCT", "M125", "MCRH"]

        # M125 should have the RT data (not the static-only backfill)
        m125 = merged[1]
        assert m125["actual_arrival"] == base + timedelta(minutes=5)
        assert m125["track"] == "1"

    def test_duplicate_station_code_prefers_rt_data(self):
        """When deduplicating, the entry with real-time data should be kept
        over the static-only backfill entry."""
        base = datetime(2026, 2, 6, 8, 0, 0, tzinfo=timezone.utc)

        # Static has station "B" twice: once before the first RT stop (will be
        # backfilled as departed) and once after (will match RT data via pop)
        static_stops = [
            _make_static_stop("B", 1, base),
            _make_static_stop("A", 2, base + timedelta(minutes=5)),
            _make_static_stop("B", 3, base + timedelta(minutes=10)),
        ]

        # RT only has A and B — B matches the second static occurrence
        # because rt_by_station.pop() matches the first static "B"
        rt_arrivals = [
            _make_arrival("A", base + timedelta(minutes=5)),
            _make_arrival("B", base + timedelta(minutes=10), track="2"),
        ]

        merged, origin, terminal = build_complete_stops(rt_arrivals, static_stops)

        # Should deduplicate B — keep the one with RT data
        assert len(merged) == 2
        station_codes = [s["station_code"] for s in merged]
        assert station_codes == ["B", "A"]

        # First B entry (from pop) should have RT data
        b_stop = merged[0]
        assert b_stop["actual_arrival"] is not None
        assert b_stop["track"] == "2"

    def test_rt_stop_with_no_departure_time(self):
        """RT stop with departure_time=None should set actual_departure=None."""
        base = datetime(2026, 2, 6, 8, 0, 0, tzinfo=timezone.utc)

        static_stops = [
            _make_static_stop("JAM", 1, base),
        ]

        rt_arrivals = [
            _make_arrival("JAM", base, departure_time=None, delay_seconds=30),
        ]

        merged, _, _ = build_complete_stops(rt_arrivals, static_stops)

        assert merged[0]["actual_departure"] is None
        assert merged[0]["actual_arrival"] == base


class TestInferMissingOrigin:
    """Tests for infer_missing_origin()."""

    def test_lirr_outbound_non_terminal_returns_penn_station(self):
        """Outbound LIRR train whose first stop is Woodside (not a terminal)
        should infer Penn Station (NY) as the origin."""
        result = infer_missing_origin("WDD", direction_id=0, data_source="LIRR")
        assert result == "NY"

    def test_lirr_outbound_jamaica_returns_penn_station(self):
        """Outbound train first seen at Jamaica (not a terminal) should
        infer Penn Station."""
        result = infer_missing_origin("JAM", direction_id=0, data_source="LIRR")
        assert result == "NY"

    def test_lirr_outbound_penn_station_returns_none(self):
        """Outbound train whose first stop IS Penn Station needs no inference."""
        result = infer_missing_origin("NY", direction_id=0, data_source="LIRR")
        assert result is None

    def test_lirr_outbound_atlantic_terminal_returns_none(self):
        """First stop is Atlantic Terminal — already a terminal, no inference."""
        result = infer_missing_origin("LAT", direction_id=0, data_source="LIRR")
        assert result is None

    def test_lirr_outbound_grand_central_returns_none(self):
        """First stop is Grand Central Madison — already a terminal, no inference."""
        result = infer_missing_origin("GCT", direction_id=0, data_source="LIRR")
        assert result is None

    def test_lirr_outbound_hunterspoint_returns_none(self):
        """First stop is Hunterspoint Avenue — already a terminal, no inference."""
        result = infer_missing_origin("HPA", direction_id=0, data_source="LIRR")
        assert result is None

    def test_lirr_inbound_returns_none(self):
        """Inbound trains (direction_id=1) never need origin inference."""
        result = infer_missing_origin("BTA", direction_id=1, data_source="LIRR")
        assert result is None

    def test_mnr_outbound_non_terminal_returns_grand_central(self):
        """Outbound MNR train whose first stop is not GCT should infer GCT."""
        result = infer_missing_origin("M125", direction_id=0, data_source="MNR")
        assert result == "GCT"

    def test_mnr_outbound_grand_central_returns_none(self):
        """MNR train starting at GCT needs no inference."""
        result = infer_missing_origin("GCT", direction_id=0, data_source="MNR")
        assert result is None

    def test_mnr_inbound_returns_none(self):
        """Inbound MNR trains never need origin inference."""
        result = infer_missing_origin("MCRH", direction_id=1, data_source="MNR")
        assert result is None

    def test_unknown_data_source_returns_none(self):
        """Unknown data source should return None (no inference config)."""
        result = infer_missing_origin("FOO", direction_id=0, data_source="NJT")
        assert result is None

    def test_lirr_terminals_include_all_four(self):
        """Verify LIRR_ORIGIN_TERMINALS has the expected terminal stations."""
        assert LIRR_ORIGIN_TERMINALS == frozenset({"NY", "LAT", "GCT", "HPA"})

    def test_mnr_terminals_only_grand_central(self):
        """Verify MNR_ORIGIN_TERMINALS is just GCT."""
        assert MNR_ORIGIN_TERMINALS == frozenset({"GCT"})

    def test_origin_travel_buffer_is_ten_minutes(self):
        """Verify the travel buffer constant is 10 minutes."""
        assert ORIGIN_TRAVEL_BUFFER == timedelta(minutes=10)


class TestInferSubwayOrigin:
    """Tests for infer_subway_origin().

    Uses route topology to determine the origin terminal for a subway trip.
    The origin is the opposite terminal from the train's destination (last
    visible stop). This is direction-agnostic and works regardless of how
    the topology stations are ordered.
    """

    def test_train_heading_to_flushing_origin_is_hudson_yards(self):
        """7 line train heading to Flushing (S701, last station in topology).
        Origin should be 34 St-Hudson Yards (S726, first station in topology)."""
        result = infer_subway_origin(
            "7", terminal_station="S701", first_arrival_station="S725"
        )
        assert result == "S726", f"Expected S726 (34 St-Hudson Yards), got {result}"

    def test_train_heading_to_hudson_yards_origin_is_flushing(self):
        """7 line train heading to 34 St-Hudson Yards (S726, first station).
        Origin should be Flushing-Main St (S701, last station)."""
        result = infer_subway_origin(
            "7", terminal_station="S726", first_arrival_station="S702"
        )
        assert result == "S701", f"Expected S701 (Flushing-Main St), got {result}"

    def test_first_stop_is_terminal_returns_none(self):
        """No inference when first visible stop is a terminal (origin wasn't dropped)."""
        result = infer_subway_origin(
            "7", terminal_station="S701", first_arrival_station="S726"
        )
        assert (
            result is None
        ), "Should return None when first stop is already a terminal"

    def test_first_stop_is_other_terminal_returns_none(self):
        """No inference when first visible stop is the other terminal."""
        result = infer_subway_origin(
            "7", terminal_station="S726", first_arrival_station="S701"
        )
        assert (
            result is None
        ), "Should return None when first stop is already a terminal"

    def test_unknown_line_code_returns_none(self):
        """Unknown line code should return None (no route in topology)."""
        result = infer_subway_origin(
            "ZZ", terminal_station="S999", first_arrival_station="S127"
        )
        assert result is None, "Should return None for unknown line code"

    def test_mid_route_terminal_returns_none(self):
        """When destination is not a topology terminal, can't determine origin."""
        result = infer_subway_origin(
            "7", terminal_station="S710", first_arrival_station="S725"
        )
        assert result is None, "Should return None when terminal is mid-route"

    def test_l_line_eastbound_origin_is_8_av(self):
        """L train heading to Canarsie (SL29, first in topology).
        Origin should be 8 Av (SL01, last in topology).
        This verifies the direction-agnostic approach works for routes
        where topology ordering is reversed from direction convention."""
        result = infer_subway_origin(
            "L", terminal_station="SL29", first_arrival_station="SL22"
        )
        assert result == "SL01", f"Expected SL01 (8 Av), got {result}"

    def test_l_line_westbound_origin_is_canarsie(self):
        """L train heading to 8 Av (SL01, last in topology).
        Origin should be Canarsie (SL29, first in topology)."""
        result = infer_subway_origin(
            "L", terminal_station="SL01", first_arrival_station="SL05"
        )
        assert result == "SL29", f"Expected SL29 (Canarsie), got {result}"

    def test_works_for_multiple_lines(self):
        """Verify origin inference works across different subway lines."""
        # 1 line: train heading to Van Cortlandt Park (S101)
        result_1 = infer_subway_origin(
            "1", terminal_station="S101", first_arrival_station="S103"
        )
        assert (
            result_1 == "S142"
        ), f"1 line: expected S142 (South Ferry), got {result_1}"

        # A line: train heading to Inwood-207 St (SA02)
        result_a = infer_subway_origin(
            "A", terminal_station="SA02", first_arrival_station="SA24"
        )
        assert (
            result_a == "SH11"
        ), f"A line: expected SH11 (Far Rockaway), got {result_a}"


class TestNyctTripBeginsAtFirstStop:
    """Tests for nyct_trip_begins_at_first_stop().

    Guards issue #1704. The temporal guard cannot tell a trip whose origin the
    feed dropped from a short-turn trip that genuinely starts mid-route — both
    put the synthesized departure in the past. The NYCT trip_id carries the
    trip's own origin departure, which does separate them. Validated against a
    captured feed sample in
    tests/unit/collectors/subway/test_trip_id_encoding.py.
    """

    FIRST_STOP = datetime(2026, 8, 2, 12, 55, 0, tzinfo=timezone.utc)

    def test_origin_coinciding_with_first_stop_means_the_trip_starts_there(self):
        """The captured-sample signature of a mid-route origin: the encoded
        time and the first visible stop's time are the same."""
        assert (
            nyct_trip_begins_at_first_stop(self.FIRST_STOP, self.FIRST_STOP) is True
        ), "A trip whose encoded origin is its first visible stop starts there"

    def test_origin_a_travel_segment_earlier_means_a_stop_was_dropped(self):
        """The inference this feature exists for: the trip started somewhere
        the feed no longer shows."""
        origin = self.FIRST_STOP - timedelta(minutes=8)
        assert nyct_trip_begins_at_first_stop(origin, self.FIRST_STOP) is False

    def test_missing_encoding_defers_to_the_caller(self):
        """No id, no opinion — the caller's temporal guard decides alone, which
        is the pre-#1704 behaviour."""
        assert nyct_trip_begins_at_first_stop(None, self.FIRST_STOP) is False

    def test_boundary_is_the_lead_tolerance(self):
        """Exactly at the tolerance the trip still counts as starting there;
        one second past it does not. Pins a real comparison rather than
        anything that happens to be near a minute."""
        at_tolerance = self.FIRST_STOP - NYCT_ORIGIN_LEAD_TOLERANCE
        past_tolerance = at_tolerance - timedelta(seconds=1)

        assert nyct_trip_begins_at_first_stop(at_tolerance, self.FIRST_STOP) is True
        assert nyct_trip_begins_at_first_stop(past_tolerance, self.FIRST_STOP) is False

    def test_origin_after_the_first_stop_still_declines(self):
        """The comparison is one-sided. An encoded origin *later* than the
        first visible stop is even further from the dropped-stop premise, and
        the captured sample contains such trips (feed and schedule disagreeing
        on a mid-route origin), so an absolute-difference check would wrongly
        accept them."""
        origin = self.FIRST_STOP + timedelta(minutes=3)
        assert nyct_trip_begins_at_first_stop(origin, self.FIRST_STOP) is True

    def test_tolerance_is_one_minute(self):
        """The constant is load-bearing: the captured sample separates the two
        populations at exactly-0 versus 1.5-minutes-and-up."""
        assert NYCT_ORIGIN_LEAD_TOLERANCE == timedelta(minutes=1)

    def test_compares_across_timezones(self):
        """The decoded origin is Eastern and feed arrivals are UTC, so the two
        arguments routinely carry different tzinfo."""
        origin_et = self.FIRST_STOP.astimezone(ET)
        assert nyct_trip_begins_at_first_stop(origin_et, self.FIRST_STOP) is True


class TestSyntheticOriginDeparture:
    """Tests for synthetic_origin_departure().

    Guards issue #1689. An origin is only inferred because GTFS-RT drops stops
    the train has already passed, so the synthesized departure must lie in the
    past. When the first visible arrival is further away than the travel
    buffer, the train has not reached it yet — nothing was dropped, and the
    trip genuinely begins there because a service change truncated the line.
    Returning a time in that case makes the collector fabricate a boardable
    departure at a terminal the train never calls at.
    """

    NOW = datetime(2026, 8, 1, 12, 0, 0, tzinfo=timezone.utc)

    def test_imminent_arrival_yields_a_past_departure(self):
        """The normal case: next stop is 2 minutes out, so the train left the
        terminal 8 minutes ago."""
        result = synthetic_origin_departure(
            self.NOW + timedelta(minutes=2), now=self.NOW
        )
        assert result == self.NOW - timedelta(minutes=8), (
            "A train two minutes from its next stop has already left the "
            f"terminal; got {result}"
        )
        assert result is not None and result < self.NOW

    def test_arrival_beyond_the_buffer_is_rejected(self):
        """Issue #1689: the 1 train's first visible stop was 14 St, 18 minutes
        out, while the topology terminal is South Ferry. The train had not
        reached 14 St, so South Ferry was never dropped — it was not served."""
        result = synthetic_origin_departure(
            self.NOW + timedelta(minutes=18), now=self.NOW
        )
        assert result is None, (
            "An origin departure 8 minutes in the future contradicts the "
            f"already-passed premise and must be rejected; got {result}"
        )

    def test_departure_exactly_at_now_is_rejected(self):
        """Boundary: the comparison is strict, so a departure landing exactly on
        `now` is not in the past and is rejected."""
        result = synthetic_origin_departure(
            self.NOW + ORIGIN_TRAVEL_BUFFER, now=self.NOW
        )
        assert result is None, f"Expected None at the boundary, got {result}"

    def test_one_second_before_now_is_accepted(self):
        """The other side of the same boundary, so the test above pins a strict
        comparison rather than passing for any nearby value."""
        arrival = self.NOW + ORIGIN_TRAVEL_BUFFER - timedelta(seconds=1)
        result = synthetic_origin_departure(arrival, now=self.NOW)
        assert result == self.NOW - timedelta(
            seconds=1
        ), f"A departure one second in the past is a valid inference; got {result}"

    def test_already_passed_arrival_yields_a_past_departure(self):
        """A first visible arrival already in the past (feed lag) is firmly
        within the premise."""
        result = synthetic_origin_departure(
            self.NOW - timedelta(minutes=3), now=self.NOW
        )
        assert result == self.NOW - timedelta(minutes=13)

    def test_result_is_always_the_arrival_minus_the_buffer(self):
        """The accepted value is not clamped or otherwise reshaped — it is the
        arrival minus ORIGIN_TRAVEL_BUFFER, which is what the collector stamps
        onto the synthetic stop."""
        arrival = self.NOW - timedelta(minutes=1)
        assert synthetic_origin_departure(arrival, now=self.NOW) == (
            arrival - ORIGIN_TRAVEL_BUFFER
        )


class TestInferDirectionFromTerminals:
    """Tests for infer_direction_from_terminals()."""

    def test_mnr_last_stop_gct_returns_inbound(self):
        """MNR trip ending at GCT is inbound (direction_id=1)."""
        result = infer_direction_from_terminals("GCT", "MNR")
        assert (
            result == 1
        ), f"Expected inbound (1) for MNR trip ending at GCT, got {result}"

    def test_mnr_last_stop_non_terminal_returns_outbound(self):
        """MNR trip ending at a non-terminal station is outbound (direction_id=0)."""
        result = infer_direction_from_terminals("MCRH", "MNR")
        assert (
            result == 0
        ), f"Expected outbound (0) for MNR trip ending at MCRH, got {result}"

    def test_unknown_data_source_returns_outbound(self):
        """Unknown data source should default to outbound (0)."""
        result = infer_direction_from_terminals("GCT", "NJT")
        assert (
            result == 0
        ), f"Expected outbound (0) for unknown data source, got {result}"

    def test_lirr_last_stop_penn_returns_inbound(self):
        """LIRR trip ending at Penn Station is inbound (direction_id=1)."""
        result = infer_direction_from_terminals("NY", "LIRR")
        assert (
            result == 1
        ), f"Expected inbound (1) for LIRR trip ending at NY, got {result}"

    def test_lirr_last_stop_non_terminal_returns_outbound(self):
        """LIRR trip ending at a non-terminal station is outbound (direction_id=0)."""
        result = infer_direction_from_terminals("BPG", "LIRR")
        assert (
            result == 0
        ), f"Expected outbound (0) for LIRR trip ending at BPG, got {result}"
