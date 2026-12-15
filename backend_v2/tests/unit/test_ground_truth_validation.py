"""Unit tests for ground-truth-validate.py compare_route() and helper functions.

Tests the core matching logic without network access. All inputs are constructed
in-memory so these tests run fast and deterministically.
"""

import sys
import os
from datetime import UTC, datetime, timedelta, timezone
from itertools import pairwise

import pytest

from trackrat.config.route_topology import ALL_ROUTES

# Add scripts dir so we can import the validation module
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "..", "scripts"))

from importlib import import_module

# Import the script as a module (filename has hyphens, so use importlib)
gtv = import_module("ground-truth-validate")

GroundTruthArrival = gtv.GroundTruthArrival
TrackRatDeparture = gtv.TrackRatDeparture
compare_route = gtv.compare_route
format_delta = gtv.format_delta
parse_arrival_minutes = gtv.parse_arrival_minutes
parse_arrival_seconds = gtv.parse_arrival_seconds
find_stop_order_inversions = gtv.find_stop_order_inversions
check_njt_stop_order = gtv.check_njt_stop_order
fetch_trackrat_train_stop_order = gtv.fetch_trackrat_train_stop_order
compare_by_train_number = gtv.compare_by_train_number
pair_by_train_id = gtv.pair_by_train_id
_norm_train_number = gtv._norm_train_number
_septa_rr_arrival_from_entry = gtv._septa_rr_arrival_from_entry
_parse_septa_status_minutes = gtv._parse_septa_status_minutes
ZoneInfo = gtv.ZoneInfo


# --- Helpers ---

NOW = datetime(2026, 2, 22, 15, 0, 0, tzinfo=timezone.utc)


def _gt(
    minutes_offset: int = 0,
    station: str = "NWK",
    dest: str = "WTC",
    train_id: str = "",
    track: str | None = None,
) -> GroundTruthArrival:
    """Build a GroundTruthArrival with sensible defaults."""
    expected = NOW + timedelta(minutes=minutes_offset)
    return GroundTruthArrival(
        station_code=station,
        destination_code=dest,
        expected_time=expected,
        line_color="#FF6600",
        headsign=f"Train to {dest}",
        minutes_away=max(0, minutes_offset),
        train_id=train_id,
        track=track,
    )


def _tr(
    minutes_offset: int = 0,
    train_id: str = "T1",
    dest: str = "WTC",
    track: str | None = None,
    is_cancelled: bool = False,
    observation_type: str = "OBSERVED",
    line_code: str = "NEC",
) -> TrackRatDeparture:
    """Build a TrackRatDeparture with sensible defaults."""
    dep_time = NOW + timedelta(minutes=minutes_offset)
    return TrackRatDeparture(
        train_id=train_id,
        destination_code=dest,
        destination_name=f"Station {dest}",
        departure_time=dep_time,
        line_code=line_code,
        line_color="#FF6600",
        observation_type=observation_type,
        track=track,
        is_cancelled=is_cancelled,
    )


# --- Tests for format_delta ---


class TestFormatDelta:
    def test_seconds_only(self):
        assert format_delta(45) == "45s"

    def test_exact_minutes(self):
        assert format_delta(120) == "2m"

    def test_minutes_and_seconds(self):
        assert format_delta(125) == "2m 5s"

    def test_zero(self):
        assert format_delta(0) == "0s"

    def test_negative_uses_absolute(self):
        assert format_delta(-90) == "1m 30s"


# --- Tests for parse_arrival_minutes ---


class TestParseArrivalMinutes:
    def test_numeric_minutes(self):
        assert parse_arrival_minutes("14 min") == 14

    def test_arriving(self):
        assert parse_arrival_minutes("Arriving") == 0

    def test_now(self):
        assert parse_arrival_minutes("now") == 0

    def test_empty(self):
        assert parse_arrival_minutes("") is None

    def test_none(self):
        assert parse_arrival_minutes("") is None

    def test_garbage(self):
        # "unknown" contains "now" substring, so returns 0
        assert parse_arrival_minutes("unknown") == 0

    def test_truly_unrecognized(self):
        assert parse_arrival_minutes("delayed") is None

    def test_whitespace(self):
        assert parse_arrival_minutes("  5 min  ") == 5


# --- Tests for compare_route ---


class TestCompareRouteBasicMatching:
    """Test the core matching logic of compare_route."""

    def test_exact_time_match(self):
        """GT and TR at the same time should match with 0 delta."""
        gt = [_gt(minutes_offset=10)]
        tr = [_tr(minutes_offset=10)]
        result = compare_route(gt, tr, "NWK", "WTC", tolerance_minutes=3)

        assert len(result.matches) == 1
        assert result.matches[0].delta_seconds == 0
        assert len(result.missing) == 0
        assert len(result.phantoms) == 0

    def test_match_within_tolerance(self):
        """GT and TR within tolerance should match."""
        gt = [_gt(minutes_offset=10)]
        tr = [_tr(minutes_offset=12)]  # 2 minutes later
        result = compare_route(gt, tr, "NWK", "WTC", tolerance_minutes=3)

        assert len(result.matches) == 1
        assert result.matches[0].delta_seconds == 120  # 2 min = 120s
        assert len(result.missing) == 0

    def test_no_match_outside_tolerance(self):
        """GT and TR outside tolerance should not match."""
        gt = [_gt(minutes_offset=10)]
        tr = [_tr(minutes_offset=20)]  # 10 minutes later, way outside 3-min tolerance
        result = compare_route(gt, tr, "NWK", "WTC", tolerance_minutes=3)

        assert len(result.matches) == 0
        assert len(result.missing) == 1
        assert len(result.phantoms) == 1

    def test_empty_gt(self):
        """Empty GT list should produce empty result (early return, no phantom check)."""
        tr = [_tr(minutes_offset=10)]
        result = compare_route([], tr, "NWK", "WTC", tolerance_minutes=3)

        # compare_route returns early when no relevant GT, so phantoms aren't populated
        assert len(result.matches) == 0
        assert len(result.missing) == 0
        assert len(result.phantoms) == 0

    def test_empty_tr(self):
        """Empty TR list should produce all GT as missing."""
        gt = [_gt(minutes_offset=10)]
        result = compare_route(gt, [], "NWK", "WTC", tolerance_minutes=3)

        assert len(result.matches) == 0
        assert len(result.missing) == 1
        assert len(result.phantoms) == 0

    def test_empty_both(self):
        """No GT at origin should produce empty result."""
        result = compare_route([], [], "NWK", "WTC", tolerance_minutes=3)
        assert len(result.matches) == 0
        assert len(result.missing) == 0
        assert len(result.phantoms) == 0


class TestCompareRouteFiltering:
    """Test that compare_route filters GT by origin/destination."""

    def test_filters_by_origin(self):
        """GT at a different station should be ignored."""
        gt = [_gt(minutes_offset=10, station="HOB")]  # Different station
        tr = [_tr(minutes_offset=10)]
        result = compare_route(gt, tr, "NWK", "WTC", tolerance_minutes=3)

        # HOB GT is not at NWK, so no relevant GT
        assert len(result.matches) == 0
        assert len(result.missing) == 0

    def test_filters_by_destination(self):
        """GT with a different destination should be ignored."""
        gt = [_gt(minutes_offset=10, dest="HOB")]  # Different destination
        tr = [_tr(minutes_offset=10)]
        result = compare_route(gt, tr, "NWK", "WTC", tolerance_minutes=3)

        assert len(result.matches) == 0
        assert len(result.missing) == 0


class TestCompareRouteTrainIdMatching:
    """Test that train ID matching is preferred over time-only matching."""

    def test_prefers_id_match_over_closer_time(self):
        """When train IDs match, prefer that over a closer time match."""
        gt = [_gt(minutes_offset=10, train_id="1234")]
        tr = [
            _tr(minutes_offset=10, train_id="9999"),  # Exact time, wrong ID
            _tr(minutes_offset=12, train_id="1234"),  # 2min off, right ID
        ]
        result = compare_route(gt, tr, "NWK", "WTC", tolerance_minutes=3)

        assert len(result.matches) == 1
        assert result.matches[0].tr.train_id == "1234"
        assert result.matches[0].delta_seconds == 120

    def test_falls_back_to_time_when_no_id(self):
        """Without train IDs, closer time match should win."""
        gt = [_gt(minutes_offset=10)]  # No train_id
        tr = [
            _tr(minutes_offset=12, train_id="A"),  # 2 min off
            _tr(minutes_offset=10, train_id="B"),  # Exact match
        ]
        result = compare_route(gt, tr, "NWK", "WTC", tolerance_minutes=3)

        assert len(result.matches) == 1
        assert result.matches[0].tr.train_id == "B"  # Closer time wins


class TestCompareRouteMultipleTrains:
    """Test matching with multiple GT and TR entries."""

    def test_multiple_matches(self):
        """Multiple GT entries should each match a separate TR entry."""
        gt = [_gt(minutes_offset=10), _gt(minutes_offset=20)]
        tr = [
            _tr(minutes_offset=10, train_id="A"),
            _tr(minutes_offset=20, train_id="B"),
        ]
        result = compare_route(gt, tr, "NWK", "WTC", tolerance_minutes=3)

        assert len(result.matches) == 2
        assert len(result.missing) == 0
        assert len(result.phantoms) == 0

    def test_one_match_one_missing(self):
        """One GT should match, one should be missing."""
        gt = [_gt(minutes_offset=10), _gt(minutes_offset=30)]
        tr = [_tr(minutes_offset=11)]  # Only close to the first GT
        result = compare_route(gt, tr, "NWK", "WTC", tolerance_minutes=3)

        assert len(result.matches) == 1
        assert len(result.missing) == 1
        assert result.missing[0].expected_time == NOW + timedelta(minutes=30)

    def test_no_double_matching(self):
        """A TR entry should only be used once, even if close to multiple GT."""
        gt = [_gt(minutes_offset=10), _gt(minutes_offset=11)]
        tr = [_tr(minutes_offset=10)]  # Close to both GTs
        result = compare_route(gt, tr, "NWK", "WTC", tolerance_minutes=3)

        assert len(result.matches) == 1
        assert len(result.missing) == 1


class TestCompareRouteArrivingUnmatched:
    """Test the arriving_unmatched (gray zone) behavior."""

    def test_arriving_train_unmatched_is_warn(self):
        """GT with minutes_away=0 that doesn't match goes to arriving_unmatched."""
        gt = [_gt(minutes_offset=0)]  # Arriving now
        gt[0].minutes_away = 0
        tr = []  # No TR data
        result = compare_route(gt, tr, "NWK", "WTC", tolerance_minutes=3)

        assert len(result.arriving_unmatched) == 1
        assert len(result.missing) == 0

    def test_non_arriving_train_unmatched_is_missing(self):
        """GT with minutes_away > 0 that doesn't match goes to missing."""
        gt = [_gt(minutes_offset=10)]
        tr = []
        result = compare_route(gt, tr, "NWK", "WTC", tolerance_minutes=3)

        assert len(result.missing) == 1
        assert len(result.arriving_unmatched) == 0


class TestCompareRoutePhantoms:
    """Test phantom (unmatched TrackRat) detection."""

    def test_unmatched_tr_is_phantom(self):
        """TR with no matching GT should be a phantom."""
        # Need at least one relevant GT to avoid early return
        gt = [_gt(minutes_offset=5)]
        tr = [
            _tr(minutes_offset=5, train_id="match"),  # Matches GT
            _tr(minutes_offset=30, train_id="phantom"),  # No GT match -> phantom
        ]
        result = compare_route(gt, tr, "NWK", "WTC", tolerance_minutes=3)

        assert len(result.matches) == 1
        assert len(result.phantoms) == 1
        assert result.phantoms[0].train_id == "phantom"

    def test_cancelled_tr_separated_from_phantoms(self):
        """Cancelled TR entries should go to cancelled_in_tr, not phantoms."""
        # Need at least one relevant GT to avoid early return
        gt = [_gt(minutes_offset=5)]
        tr = [
            _tr(minutes_offset=5, train_id="match"),  # Matches GT
            _tr(
                minutes_offset=30, is_cancelled=True, train_id="cancelled"
            ),  # Unmatched cancelled
        ]
        result = compare_route(gt, tr, "NWK", "WTC", tolerance_minutes=3)

        assert len(result.matches) == 1
        assert len(result.phantoms) == 0
        assert len(result.cancelled_in_tr) == 1
        assert result.cancelled_in_tr[0].train_id == "cancelled"


class TestCompareRouteTrackValidation:
    """Test track assignment comparison."""

    def test_track_match(self):
        """Matching tracks should not flag a mismatch."""
        gt = [_gt(minutes_offset=10, track="5")]
        tr = [_tr(minutes_offset=10, track="5")]
        result = compare_route(gt, tr, "NWK", "WTC", tolerance_minutes=3)

        assert len(result.matches) == 1
        assert result.matches[0].track_mismatch is False

    def test_track_mismatch(self):
        """Different tracks should flag a mismatch."""
        gt = [_gt(minutes_offset=10, track="5")]
        tr = [_tr(minutes_offset=10, track="3")]
        result = compare_route(gt, tr, "NWK", "WTC", tolerance_minutes=3)

        assert len(result.matches) == 1
        assert result.matches[0].track_mismatch is True

    def test_gt_track_none_no_mismatch(self):
        """No GT track should not flag a mismatch even if TR has one."""
        gt = [_gt(minutes_offset=10, track=None)]
        tr = [_tr(minutes_offset=10, track="5")]
        result = compare_route(gt, tr, "NWK", "WTC", tolerance_minutes=3)

        assert len(result.matches) == 1
        assert result.matches[0].track_mismatch is False

    def test_tr_track_none_no_mismatch(self):
        """No TR track should not flag a mismatch even if GT has one."""
        gt = [_gt(minutes_offset=10, track="5")]
        tr = [_tr(minutes_offset=10, track=None)]
        result = compare_route(gt, tr, "NWK", "WTC", tolerance_minutes=3)

        assert len(result.matches) == 1
        assert result.matches[0].track_mismatch is False

    def test_both_track_none_no_mismatch(self):
        """No tracks on either side should not flag a mismatch."""
        gt = [_gt(minutes_offset=10)]
        tr = [_tr(minutes_offset=10)]
        result = compare_route(gt, tr, "NWK", "WTC", tolerance_minutes=3)

        assert len(result.matches) == 1
        assert result.matches[0].track_mismatch is False


class TestCompareRouteCancellation:
    """Test cancellation handling in matching."""

    def test_matched_cancelled_train(self):
        """A cancelled TR that matches a GT by time should still match (caught in reporting)."""
        gt = [_gt(minutes_offset=10, train_id="1234")]
        tr = [_tr(minutes_offset=10, train_id="1234", is_cancelled=True)]
        result = compare_route(gt, tr, "NWK", "WTC", tolerance_minutes=3)

        # It matches by time/ID, cancellation is reported during output
        assert len(result.matches) == 1
        assert result.matches[0].tr.is_cancelled is True

    def test_unmatched_cancelled_goes_to_cancelled_list(self):
        """An unmatched cancelled TR should go to cancelled_in_tr, not phantoms."""
        gt = [_gt(minutes_offset=10)]
        tr = [
            _tr(minutes_offset=10),  # This one matches the GT
            _tr(
                minutes_offset=30, is_cancelled=True
            ),  # This one is unmatched + cancelled
        ]
        result = compare_route(gt, tr, "NWK", "WTC", tolerance_minutes=3)

        assert len(result.matches) == 1
        assert len(result.cancelled_in_tr) == 1
        assert len(result.phantoms) == 0


class TestRunValidationLoopEmptyGroundTruth:
    """Regression coverage for #1230 silent-skip bug.

    When ground truth returns no arrivals for a direction, the validator
    previously SKIPped unconditionally — masking real-time outages on
    registered routes (e.g. Amtrak Empire NY->ALB). The fixed behavior is
    to still fetch TrackRat and emit a WARN when TR has departures the
    provider real-time feed does not.
    """

    @pytest.fixture(autouse=True)
    def reset_counters(self, monkeypatch):
        """Counters are module-level globals; reset before each test."""
        monkeypatch.setattr(gtv, "PASS_COUNT", 0)
        monkeypatch.setattr(gtv, "FAIL_COUNT", 0)
        monkeypatch.setattr(gtv, "WARN_COUNT", 0)
        monkeypatch.setattr(gtv, "SKIP_COUNT", 0)

    def _patch_single_direction(self, monkeypatch, from_st="NY", to_st="ALB"):
        """Stub the route topology so the loop processes exactly one direction."""

        class _FakeRoute:
            stations = (from_st, to_st)

        monkeypatch.setattr(
            gtv, "get_routes_for_data_source", lambda _ds: [_FakeRoute()]
        )
        monkeypatch.setattr(gtv, "get_station_name", lambda code: code)
        monkeypatch.setattr(gtv, "httpx", _StubHttpx())

    def test_empty_gt_with_tr_departures_emits_warn(self, monkeypatch):
        """GT empty but TR has departures -> WARN (was silent SKIP). #1230."""
        self._patch_single_direction(monkeypatch)
        monkeypatch.setattr(
            gtv,
            "fetch_trackrat_departures",
            lambda *_a, **_kw: [_tr(minutes_offset=10, dest="ALB")],
        )

        tested = gtv.run_validation_loop(
            gt_arrivals=[],
            data_source="AMTRAK",
            base_url="http://test",
            tolerance=2.0,
            verbose=False,
        )

        # _deduplicated_route_directions yields both forward and reverse
        # directions for each route, so a single Route -> 2 tested directions.
        assert tested == 2
        assert (
            gtv.WARN_COUNT == 2
        ), "expected WARN per direction when GT empty but TR has data"
        assert gtv.SKIP_COUNT == 0, "must not SKIP when TR has departures"
        assert gtv.FAIL_COUNT == 0

    def test_empty_gt_and_empty_tr_still_skips(self, monkeypatch):
        """Both feeds empty is a legitimate quiet window -> SKIP, not WARN."""
        self._patch_single_direction(monkeypatch)
        monkeypatch.setattr(gtv, "fetch_trackrat_departures", lambda *_a, **_kw: [])

        tested = gtv.run_validation_loop(
            gt_arrivals=[],
            data_source="AMTRAK",
            base_url="http://test",
            tolerance=2.0,
            verbose=False,
        )

        assert tested == 2
        assert gtv.SKIP_COUNT == 2
        assert gtv.WARN_COUNT == 0
        assert gtv.FAIL_COUNT == 0


class _StubHttpx:
    """Minimal httpx replacement so run_validation_loop can construct a Client()."""

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def close(self):
            pass


class TestCompareRouteToleranceBoundary:
    """Test behavior at the exact tolerance boundary."""

    def test_at_exact_tolerance_matches(self):
        """Delta exactly at tolerance should match (<=, not <)."""
        gt = [_gt(minutes_offset=10)]
        tr = [_tr(minutes_offset=13)]  # Exactly 3 min = tolerance
        result = compare_route(gt, tr, "NWK", "WTC", tolerance_minutes=3)

        assert len(result.matches) == 1
        assert result.matches[0].delta_seconds == 180

    def test_one_second_over_tolerance_fails(self):
        """Delta one second over tolerance should not match."""
        gt = [_gt(minutes_offset=10)]
        # 3 min 1 sec later
        tr_dep = _tr(minutes_offset=13)
        tr_dep.departure_time += timedelta(seconds=1)
        result = compare_route(gt, [tr_dep], "NWK", "WTC", tolerance_minutes=3)

        assert len(result.matches) == 0
        assert len(result.missing) == 1

    def test_default_tolerance_2min_matches_within_120s(self):
        """Default tolerance of 2.0 min should match trains within 120s."""
        gt = [_gt(minutes_offset=10)]
        # 1 min 50 sec later (110s) — should match with 2.0 min tolerance
        tr_dep = _tr(minutes_offset=11)
        tr_dep.departure_time += timedelta(seconds=50)
        result = compare_route(gt, [tr_dep], "NWK", "WTC", tolerance_minutes=2.0)

        assert len(result.matches) == 1
        assert result.matches[0].delta_seconds == 110

    def test_default_tolerance_2min_rejects_over_120s(self):
        """Default tolerance of 2.0 min should reject trains over 120s away."""
        gt = [_gt(minutes_offset=10)]
        # 2 min 1 sec later (121s) — should NOT match with 2.0 min tolerance
        tr_dep = _tr(minutes_offset=12)
        tr_dep.departure_time += timedelta(seconds=1)
        result = compare_route(gt, [tr_dep], "NWK", "WTC", tolerance_minutes=2.0)

        assert len(result.matches) == 0
        assert len(result.missing) == 1


# --- Issue #1703: exact trip-ID pairs must not lose a race to arrival order ---


class TestCompareRouteIdMatchOrdering:
    """An exact train_id match must never be consumed by an earlier GT arrival.

    The greedy matcher scans GT sorted ascending by expected_time and marks each
    consumed TrackRat record used. Its ID-match preference is scoped to a single
    GT iteration, so before #1703 an earlier arrival with no ID match could take
    the record that was a later arrival's exact trip-ID match, pushing that later
    arrival into `missing` while the report path still printed it at delta 0s.
    """

    def test_id_match_survives_earlier_gt_arrival(self):
        """The reported SUBWAY case: exact-ID pair at delta 0s, reported missing.

        GT A (10 min out, no trip id) sorts first and sits 60s from the only
        TrackRat record. GT B (11 min out) is that record's exact trip-ID match
        at delta 0. Greedy order hands the record to A; B must still win it.
        """
        gt_a = _gt(minutes_offset=10)  # no train_id — sorts first
        gt_b = _gt(minutes_offset=11, train_id="056800_7..N")
        tr_x = _tr(minutes_offset=11, train_id="056800_7..N")

        result = compare_route(
            [gt_a, gt_b], [tr_x], "NWK", "WTC", tolerance_minutes=2.0
        )

        assert len(result.matches) == 1, (
            f"expected exactly one match, got {len(result.matches)}: "
            f"{[(m.gt.train_id, m.tr.train_id, m.delta_seconds) for m in result.matches]}"
        )
        match = result.matches[0]
        assert (
            match.gt.train_id == "056800_7..N"
        ), f"the exact trip-ID pair must win; matched GT was {match.gt.train_id!r}"
        assert match.tr.train_id == "056800_7..N"
        assert match.delta_seconds == 0, f"expected delta 0s, got {match.delta_seconds}"

        # The ID-less arrival is the one left unmatched, not the ID-matched one.
        assert len(result.missing) == 1
        assert result.missing[0].train_id == ""
        assert result.missing[0].expected_time == NOW + timedelta(minutes=10)
        assert len(result.phantoms) == 0

    def test_id_match_wins_even_when_earlier_gt_is_closer(self):
        """Same race, but the earlier arrival is strictly closer to the record.

        Proximity must lose to an exact trip-ID match regardless of ordering.
        """
        gt_a = _gt(minutes_offset=11)  # 30s from tr_x — closer than gt_b
        gt_b = _gt(minutes_offset=12, train_id="T-B")
        tr_x = _tr(minutes_offset=12, train_id="T-B")
        # Nudge gt_a to 11:30 so it is 30s away while gt_b is 0s away.
        gt_a.expected_time += timedelta(seconds=30)

        result = compare_route(
            [gt_a, gt_b], [tr_x], "NWK", "WTC", tolerance_minutes=2.0
        )

        assert len(result.matches) == 1
        assert result.matches[0].gt.train_id == "T-B"
        assert result.matches[0].delta_seconds == 0
        assert len(result.missing) == 1
        assert result.missing[0].train_id == ""

    def test_id_pair_outside_tolerance_stays_a_failure(self):
        """An exact-ID pair beyond tolerance is genuine drift, not a match.

        TrackRat has the train but at the wrong time. Pairing it would fabricate
        a PASS and hide real drift, so it must stay missing + phantom — which is
        what the verbose report already surfaces as "Same-trip TR ... outside
        tolerance".
        """
        gt = [_gt(minutes_offset=10, train_id="T-DRIFT")]
        tr = [_tr(minutes_offset=15, train_id="T-DRIFT")]  # 5 min off, tolerance 2

        result = compare_route(gt, tr, "NWK", "WTC", tolerance_minutes=2.0)

        assert len(result.matches) == 0, "an out-of-tolerance ID pair must not match"
        assert len(result.missing) == 1
        assert result.missing[0].train_id == "T-DRIFT"
        assert len(result.phantoms) == 1
        assert result.phantoms[0].train_id == "T-DRIFT"

    def test_duplicate_tr_train_id_pairs_closest_only(self):
        """When one train_id appears twice in TrackRat, only the closest pairs."""
        gt = [_gt(minutes_offset=11, train_id="T-DUP")]
        tr = [
            _tr(minutes_offset=12, train_id="T-DUP"),  # 60s away
            _tr(minutes_offset=11, train_id="T-DUP"),  # 0s away — should win
        ]

        result = compare_route(gt, tr, "NWK", "WTC", tolerance_minutes=2.0)

        assert len(result.matches) == 1
        assert result.matches[0].delta_seconds == 0
        # The other same-id record is left over, not double-counted.
        assert len(result.phantoms) == 1
        assert result.phantoms[0].departure_time == NOW + timedelta(minutes=12)

    def test_providers_without_gt_train_id_are_unchanged(self):
        """PATH/NJT/AMTRAK match by headsign with no GT train_id — pure greedy.

        With no ID on the GT side the reservation pass is a no-op, so the
        earlier arrival still claims the single nearby record.
        """
        gt = [_gt(minutes_offset=10), _gt(minutes_offset=11)]
        tr = [_tr(minutes_offset=10, train_id="T1")]

        result = compare_route(gt, tr, "NWK", "WTC", tolerance_minutes=3)

        assert len(result.matches) == 1
        assert result.matches[0].gt.expected_time == NOW + timedelta(minutes=10)
        assert len(result.missing) == 1
        assert result.missing[0].expected_time == NOW + timedelta(minutes=11)

    def test_two_id_pairs_do_not_cross_match(self):
        """Two interleaved ID pairs must each take their own record."""
        gt = [
            _gt(minutes_offset=10, train_id="T-A"),
            _gt(minutes_offset=11, train_id="T-B"),
        ]
        tr = [
            _tr(minutes_offset=11, train_id="T-B"),
            _tr(minutes_offset=10, train_id="T-A"),
        ]

        result = compare_route(gt, tr, "NWK", "WTC", tolerance_minutes=3)

        assert len(result.matches) == 2
        pairs = {(m.gt.train_id, m.tr.train_id) for m in result.matches}
        assert pairs == {("T-A", "T-A"), ("T-B", "T-B")}, f"cross-matched: {pairs}"
        assert all(m.delta_seconds == 0 for m in result.matches)
        assert len(result.missing) == 0
        assert len(result.phantoms) == 0


class TestPairByTrainId:
    """Direct tests for the exact-ID reservation pass."""

    def test_empty_inputs_return_empty(self):
        assert pair_by_train_id([], [], 120) == {}
        assert pair_by_train_id([_gt(minutes_offset=10, train_id="A")], [], 120) == {}
        assert pair_by_train_id([], [_tr(minutes_offset=10, train_id="A")], 120) == {}

    def test_blank_train_ids_are_ignored(self):
        """A GT or TR record with no train_id can never form a pair."""
        gt = [_gt(minutes_offset=10)]  # train_id=""
        tr = [_tr(minutes_offset=10, train_id="")]

        assert pair_by_train_id(gt, tr, 120) == {}

    def test_pairs_matching_ids_by_index(self):
        gt = [
            _gt(minutes_offset=10, train_id="A"),
            _gt(minutes_offset=20, train_id="B"),
        ]
        tr = [
            _tr(minutes_offset=20, train_id="B"),
            _tr(minutes_offset=10, train_id="A"),
        ]

        assert pair_by_train_id(gt, tr, 120) == {0: 1, 1: 0}

    def test_respects_tolerance(self):
        """Pairs beyond tolerance are not reserved."""
        gt = [_gt(minutes_offset=10, train_id="A")]
        tr = [_tr(minutes_offset=13, train_id="A")]  # 180s

        assert pair_by_train_id(gt, tr, 120) == {}
        assert pair_by_train_id(gt, tr, 180) == {0: 0}, "boundary is inclusive (<=)"

    def test_one_to_one_when_gt_side_repeats_an_id(self):
        """Two GT arrivals sharing a train_id cannot both claim one record."""
        gt = [
            _gt(minutes_offset=10, train_id="DUP"),
            _gt(minutes_offset=11, train_id="DUP"),
        ]
        tr = [_tr(minutes_offset=11, train_id="DUP")]

        paired = pair_by_train_id(gt, tr, 120)

        assert paired == {1: 0}, f"closest GT should claim the record, got {paired}"
        assert len(set(paired.values())) == len(paired), "a record was claimed twice"

    def test_repeated_id_maximizes_pair_count_before_delta(self):
        """The closest single edge must not consume the only edge for another GT."""
        gt = [
            _gt(minutes_offset=0, train_id="DUP"),
            _gt(minutes_offset=1, train_id="DUP"),
        ]
        tr = [
            _tr(minutes_offset=1, train_id="DUP"),
            _tr(minutes_offset=3, train_id="DUP"),
        ]

        assert pair_by_train_id(gt, tr, 120) == {0: 0, 1: 1}


class TestParseArrivalSeconds:
    """Test parse_arrival_seconds which prefers precise seconds over rounded minutes."""

    def test_uses_seconds_when_available(self):
        """Should use secondsToArrival for precise timing."""
        result = parse_arrival_seconds("422", "7 min")
        assert result == (422, 7)  # 422s = 7m 2s, minutes_away = 7

    def test_seconds_precision_vs_minutes_rounding(self):
        """Seconds gives sub-minute precision that minutes can't."""
        result = parse_arrival_seconds("153", "3 min")
        assert result == (153, 2)  # 153s = 2m 33s, minutes_away = 2 (not 3)

    def test_falls_back_to_minutes_when_no_seconds(self):
        """Should use arrivalTimeMessage when secondsToArrival is absent."""
        result = parse_arrival_seconds(None, "7 min")
        assert result == (420, 7)  # 7 * 60 = 420

    def test_falls_back_to_minutes_when_seconds_invalid(self):
        """Should fall back to minutes when secondsToArrival is not a number."""
        result = parse_arrival_seconds("bad", "7 min")
        assert result == (420, 7)

    def test_returns_none_when_both_unparseable(self):
        """Should return None when neither field is parseable."""
        result = parse_arrival_seconds("bad", "")
        assert result is None

    def test_zero_seconds(self):
        """Zero seconds (arriving) should work."""
        result = parse_arrival_seconds("0", "0 min")
        assert result == (0, 0)

    def test_arriving_message_fallback(self):
        """Should handle 'Arriving' message as fallback."""
        result = parse_arrival_seconds(None, "Arriving")
        assert result == (0, 0)

    def test_large_seconds_value(self):
        """Should handle large countdown values (far-future trains)."""
        result = parse_arrival_seconds("1320", "22 min")
        assert result == (1320, 22)  # 1320s = 22m


class TestCompareRouteFarFuture:
    """Test that far-future unmatched trains go to missing (reporting decides WARN vs FAIL)."""

    def test_far_future_unmatched_gt_still_goes_to_missing(self):
        """compare_route puts all unmatched non-arriving GT into missing.

        The far-future WARN vs FAIL distinction is made in run_validation_loop,
        not in compare_route. This test verifies compare_route behavior is unchanged.
        """
        gt = [_gt(minutes_offset=20)]  # 20 min away, no TR to match
        gt[0].minutes_away = 20
        result = compare_route(gt, [], "NWK", "WTC", tolerance_minutes=2.0)

        assert len(result.missing) == 1
        assert result.missing[0].minutes_away == 20

    def test_near_future_unmatched_also_goes_to_missing(self):
        """Near-future unmatched GT should also go to missing (not arriving_unmatched)."""
        gt = [_gt(minutes_offset=5)]
        gt[0].minutes_away = 5
        result = compare_route(gt, [], "NWK", "WTC", tolerance_minutes=2.0)

        assert len(result.missing) == 1
        assert result.missing[0].minutes_away == 5


# --- Tests for find_stop_order_inversions (issue #1538) ---


class TestFindStopOrderInversions:
    """Pure stop-order comparison logic: TrackRat order vs provider geographic order."""

    def test_identical_order_no_inversions(self):
        order = ["NY", "SE", "NP", "MP"]
        assert find_stop_order_inversions(order, order) == []

    def test_1530_shape_detected(self):
        """The #1530 bug: Newark Penn (NP) rendered before Secaucus (SE)."""
        tr = ["NY", "NP", "SE"]  # discovery-created SE shoved to the end in TrackRat
        njt = ["NY", "SE", "NP"]  # provider's geographic order
        assert find_stop_order_inversions(tr, njt) == [("NP", "SE")]

    def test_reverse_order_flags_each_adjacent_pair(self):
        tr = ["MP", "NP", "SE", "NY"]
        njt = ["NY", "SE", "NP", "MP"]
        # Every adjacent pair in the fully-reversed common subsequence is inverted.
        assert find_stop_order_inversions(tr, njt) == [
            ("MP", "NP"),
            ("NP", "SE"),
            ("SE", "NY"),
        ]

    def test_ignores_stations_not_in_reference(self):
        """A TrackRat-only station (not in the provider list) is ignored, not flagged."""
        tr = ["NY", "XX", "SE", "NP"]  # XX only in TrackRat
        njt = ["NY", "SE", "NP"]
        assert find_stop_order_inversions(tr, njt) == []

    def test_ignores_stations_not_in_trackrat(self):
        """A reference-only station is ignored; remaining common order is consistent."""
        tr = ["NY", "SE", "NP"]
        njt = ["NY", "SE", "EX", "NP"]  # EX only in the provider list
        assert find_stop_order_inversions(tr, njt) == []

    def test_common_subset_inversion_still_detected(self):
        tr = ["NY", "NP", "XX", "SE"]  # XX ignored; NP before SE is still an inversion
        njt = ["NY", "SE", "NP"]
        assert find_stop_order_inversions(tr, njt) == [("NP", "SE")]

    def test_empty_trackrat_order(self):
        assert find_stop_order_inversions([], ["NY", "SE", "NP"]) == []

    def test_empty_reference_order(self):
        assert find_stop_order_inversions(["NY", "SE", "NP"], []) == []

    def test_duplicate_codes_use_first_occurrence(self):
        """A repeated code keeps its first-occurrence position on both sides."""
        tr = ["NY", "SE", "SE", "NP"]  # SE duplicated in TrackRat
        njt = ["NY", "SE", "NP"]
        assert find_stop_order_inversions(tr, njt) == []

    def test_single_common_station_no_inversion(self):
        assert find_stop_order_inversions(["NY", "AA"], ["NY", "BB"]) == []


# --- Tests for check_njt_stop_order orchestration (issue #1538) ---


class TestCheckNjtStopOrder:
    """Orchestration: sampling, FAIL vs WARN, and PASS counting."""

    @pytest.fixture(autouse=True)
    def reset_counters(self, monkeypatch):
        monkeypatch.setattr(gtv, "PASS_COUNT", 0)
        monkeypatch.setattr(gtv, "FAIL_COUNT", 0)
        monkeypatch.setattr(gtv, "WARN_COUNT", 0)
        monkeypatch.setattr(gtv, "SKIP_COUNT", 0)
        monkeypatch.setattr(gtv, "httpx", _StubHttpx())

    def test_inversion_reported_as_fail_by_default(self, monkeypatch):
        monkeypatch.setattr(
            gtv, "fetch_njt_train_stop_orders", lambda ids: {"3701": ["NY", "SE", "NP"]}
        )
        monkeypatch.setattr(
            gtv,
            "fetch_trackrat_train_stop_order",
            lambda *_a, **_kw: ["NY", "NP", "SE"],  # SE after NP -> inversion
        )
        gt = [_gt(train_id="3701")]

        check_njt_stop_order("http://test", gt, verbose=True, warn_only=False)

        assert gtv.FAIL_COUNT == 1
        assert gtv.WARN_COUNT == 0
        assert gtv.PASS_COUNT == 0

    def test_inversion_reported_as_warn_when_flagged(self, monkeypatch):
        monkeypatch.setattr(
            gtv, "fetch_njt_train_stop_orders", lambda ids: {"3701": ["NY", "SE", "NP"]}
        )
        monkeypatch.setattr(
            gtv,
            "fetch_trackrat_train_stop_order",
            lambda *_a, **_kw: ["NY", "NP", "SE"],
        )
        gt = [_gt(train_id="3701")]

        check_njt_stop_order("http://test", gt, verbose=False, warn_only=True)

        assert gtv.WARN_COUNT == 1
        assert gtv.FAIL_COUNT == 0
        assert gtv.PASS_COUNT == 0

    def test_correct_order_is_pass(self, monkeypatch):
        monkeypatch.setattr(
            gtv, "fetch_njt_train_stop_orders", lambda ids: {"3701": ["NY", "SE", "NP"]}
        )
        monkeypatch.setattr(
            gtv,
            "fetch_trackrat_train_stop_order",
            lambda *_a, **_kw: ["NY", "SE", "NP"],
        )
        gt = [_gt(train_id="3701")]

        check_njt_stop_order("http://test", gt, verbose=False, warn_only=False)

        assert gtv.PASS_COUNT == 1
        assert gtv.FAIL_COUNT == 0
        assert gtv.WARN_COUNT == 0

    def test_no_train_ids_is_noop(self, monkeypatch):
        called = {"njt": False}

        def _should_not_call(_ids):
            called["njt"] = True
            return {}

        monkeypatch.setattr(gtv, "fetch_njt_train_stop_orders", _should_not_call)
        gt = [_gt()]  # no train_id

        check_njt_stop_order("http://test", gt, verbose=False, warn_only=False)

        assert called["njt"] is False
        assert gtv.FAIL_COUNT == 0
        assert gtv.WARN_COUNT == 0
        assert gtv.PASS_COUNT == 0

    def test_unavailable_stop_list_is_skipped_not_failed(self, monkeypatch):
        # Provider stop list unavailable for the sampled train -> omitted from map.
        monkeypatch.setattr(gtv, "fetch_njt_train_stop_orders", lambda ids: {})
        monkeypatch.setattr(
            gtv,
            "fetch_trackrat_train_stop_order",
            lambda *_a, **_kw: ["NY", "NP", "SE"],
        )
        gt = [_gt(train_id="3701")]

        check_njt_stop_order("http://test", gt, verbose=False, warn_only=False)

        assert gtv.FAIL_COUNT == 0
        assert gtv.WARN_COUNT == 0
        assert gtv.PASS_COUNT == 0

    def test_sampling_capped_by_sample_size(self, monkeypatch):
        captured = {}

        def _capture(ids):
            captured["ids"] = ids
            return {}

        monkeypatch.setattr(gtv, "fetch_njt_train_stop_orders", _capture)
        gt = [_gt(train_id=str(9000 + i)) for i in range(20)]

        check_njt_stop_order(
            "http://test", gt, verbose=False, warn_only=False, sample_size=5
        )

        assert len(captured["ids"]) == 5


# --- Tests for fetch_trackrat_train_stop_order payload parsing (issue #1538) ---


class _FakeResponse:
    """Minimal httpx.Response stand-in for parsing tests (no mocks of gtv)."""

    def __init__(self, payload: dict):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class _FakeClient:
    """httpx.Client stand-in returning a fixed TrainDetailsResponse payload."""

    def __init__(self, payload: dict):
        self._payload = payload

    def get(self, url, timeout=None):
        return _FakeResponse(self._payload)


class TestFetchTrackratTrainStopOrder:
    """The /api/v2/trains/{id} response nests stops under ``train`` (issue #1538).

    Reading them from the top level silently returns [] for every real
    response, turning the whole stop-order check into a production no-op while
    the monkeypatched orchestration tests stay green. These tests exercise the
    real parser against the actual TrainDetailsResponse shape.
    """

    def test_reads_stops_from_train_payload_in_sequence_order(self):
        # Real response shape: {"train": {"stops": [...]}}, out of order to
        # prove the sort by stop_sequence is applied.
        payload = {
            "train": {
                "stops": [
                    {"station": {"code": "NP"}, "stop_sequence": 2},
                    {"station": {"code": "NY"}, "stop_sequence": 0},
                    {"station": {"code": "SE"}, "stop_sequence": 1},
                ]
            }
        }
        order = fetch_trackrat_train_stop_order(
            _FakeClient(payload), "http://test", "3701"
        )
        assert order == ["NY", "SE", "NP"], (
            "stops must be read from train.stops and sorted by stop_sequence; "
            f"got {order}"
        )

    def test_top_level_stops_are_ignored(self):
        # A well-formed response has no top-level "stops"; the old code read
        # this and got []. Assert we do not regress to that path.
        payload = {
            "train": {
                "stops": [
                    {"station": {"code": "NY"}, "stop_sequence": 0},
                    {"station": {"code": "TR"}, "stop_sequence": 1},
                ]
            }
        }
        order = fetch_trackrat_train_stop_order(
            _FakeClient(payload), "http://test", "3701"
        )
        assert order == ["NY", "TR"]

    def test_missing_train_key_returns_empty_list(self):
        order = fetch_trackrat_train_stop_order(_FakeClient({}), "http://test", "3701")
        assert order == []


# --- Tests for _norm_train_number (issue #1575) ---


class TestNormTrainNumber:
    """SEPTA RR train numbers are unique per service day; the digit sequence
    identifies the train regardless of the inconsistent line prefix between
    SEPTA's Arrivals board and TrackRat's trip_short_name-derived id."""

    def test_strips_line_prefix(self):
        assert _norm_train_number("CHW8312") == "8312"

    def test_bare_number(self):
        assert _norm_train_number("8312") == "8312"

    def test_different_prefixes_same_number_match(self):
        # SEPTA board 'WTR8360' and TrackRat 'CHW8360' must normalize identically.
        assert _norm_train_number("WTR8360") == _norm_train_number("CHW8360") == "8360"

    def test_empty(self):
        assert _norm_train_number("") == ""

    def test_non_numeric_falls_back_to_upper(self):
        assert _norm_train_number("abc") == "ABC"

    def test_non_numeric_whitespace_stripped(self):
        assert _norm_train_number("  ab ") == "AB"

    def test_preserves_trailing_letter_suffix(self):
        """5309P and 5309 are distinct SEPTA RR runs (#2087)."""
        assert _norm_train_number("5309P") == "5309P"
        assert _norm_train_number("5309p") == "5309P"
        assert _norm_train_number("MED5309P") == "5309P"
        assert _norm_train_number("MED5309") == "5309"
        assert _norm_train_number("MED5309P") != _norm_train_number("MED5309")

    def test_strips_disambiguation_suffix(self):
        """TrackRat's _HHMM collision suffix normalizes back to the train number (#2087)."""
        assert _norm_train_number("MED5309_0928") == "5309"
        assert _norm_train_number("MED5309P_0843") == "5309P"


# --- Tests for compare_by_train_number (issue #1575) ---


class TestCompareByTrainNumber:
    """Per-station matching keyed on train number (not route topology).

    This is the core of the #1575 fix: SEPTA RR trips short-turn / through-route,
    so matching by (origin, terminal) pair yielded 0 PASS. Matching on the train
    number at one station guarantees overlap whenever both sources see the train.
    """

    def test_matches_on_number_within_tolerance(self):
        gt = [_gt(minutes_offset=10, train_id="8312")]
        tr = [_tr(minutes_offset=11, train_id="CHW8312")]  # +1min, prefix differs
        result = compare_by_train_number(gt, tr, "SEPR90004", tolerance_minutes=2.0)

        assert len(result.matches) == 1
        m = result.matches[0]
        assert m.delta_seconds == 60
        assert m.within_tolerance is True
        assert result.gt_only == []
        assert result.tr_only == []

    def test_match_outside_tolerance_flagged(self):
        gt = [_gt(minutes_offset=10, train_id="8312")]
        tr = [_tr(minutes_offset=15, train_id="8312")]  # +5 min, over 2-min tolerance
        result = compare_by_train_number(gt, tr, "S", tolerance_minutes=2.0)

        assert len(result.matches) == 1
        assert result.matches[0].delta_seconds == 300
        assert result.matches[0].within_tolerance is False

    def test_signed_delta_negative_when_tr_earlier(self):
        gt = [_gt(minutes_offset=10, train_id="8312")]
        tr = [_tr(minutes_offset=9, train_id="8312")]  # 1 min earlier
        result = compare_by_train_number(gt, tr, "S", tolerance_minutes=2.0)

        assert result.matches[0].delta_seconds == -60
        assert result.matches[0].within_tolerance is True

    def test_gt_train_not_in_trackrat_is_gt_only(self):
        """The old 0-PASS killer: a GT train TrackRat lacks is non-overlap, not FAIL."""
        gt = [_gt(minutes_offset=10, train_id="8312")]
        tr = [_tr(minutes_offset=10, train_id="9999")]
        result = compare_by_train_number(gt, tr, "S", tolerance_minutes=2.0)

        assert result.matches == []
        assert len(result.gt_only) == 1
        assert result.gt_only[0].train_id == "8312"
        assert len(result.tr_only) == 1
        assert result.tr_only[0].train_id == "9999"

    def test_trackrat_train_not_in_gt_is_tr_only(self):
        gt = [_gt(minutes_offset=10, train_id="8312")]
        tr = [
            _tr(minutes_offset=10, train_id="8312"),
            _tr(minutes_offset=20, train_id="7777"),
        ]
        result = compare_by_train_number(gt, tr, "S", tolerance_minutes=2.0)

        assert len(result.matches) == 1
        assert len(result.tr_only) == 1
        assert result.tr_only[0].train_id == "7777"

    def test_gt_without_train_number_is_gt_only(self):
        gt = [_gt(minutes_offset=10, train_id="")]
        tr = [_tr(minutes_offset=10, train_id="8312")]
        result = compare_by_train_number(gt, tr, "S", tolerance_minutes=2.0)

        assert result.matches == []
        assert len(result.gt_only) == 1
        assert len(result.tr_only) == 1  # the numbered TR nobody referenced

    def test_duplicate_tr_number_surfaces_extra_in_tr_only(self):
        gt = [_gt(minutes_offset=10, train_id="8312")]
        tr = [
            _tr(minutes_offset=10, train_id="8312", dest="A"),
            _tr(minutes_offset=12, train_id="CHW8312", dest="B"),  # same number, dup
        ]
        result = compare_by_train_number(gt, tr, "S", tolerance_minutes=2.0)

        assert len(result.matches) == 1
        assert len(result.tr_only) == 1  # the duplicate isn't silently dropped

    def test_suffixed_5309p_does_not_pair_against_5309(self):
        """Departed MED5309P at 08:51 must not pair against GT 5309 at 09:38 (#2087)."""
        gt = [_gt(minutes_offset=50, train_id="5309")]
        tr = [_tr(minutes_offset=3, train_id="MED5309P")]
        result = compare_by_train_number(gt, tr, "SEPR90406", tolerance_minutes=2.0)

        assert result.matches == []
        assert [g.train_id for g in result.gt_only] == ["5309"]
        assert [t.train_id for t in result.tr_only] == ["MED5309P"]

    def test_same_number_pairs_closest_run_not_earlier_departed_run(self):
        """With hide_departed=false, TR holds both departed 08:51 MED5309 and
        upcoming 09:38 MED5309_0928; GT 5309 at 09:38 must pair with 09:38 (#2087)."""
        gt = [_gt(minutes_offset=50, train_id="5309")]
        tr = [
            _tr(minutes_offset=3, train_id="MED5309"),
            _tr(minutes_offset=50, train_id="MED5309_0928"),
        ]
        result = compare_by_train_number(gt, tr, "SEPR90406", tolerance_minutes=2.0)

        assert len(result.matches) == 1
        assert result.matches[0].tr.train_id == "MED5309_0928"
        assert result.matches[0].delta_seconds == 0
        assert result.matches[0].within_tolerance is True
        assert [t.train_id for t in result.tr_only] == ["MED5309"]

    def test_multiple_same_number_runs_pair_in_time_order(self):
        gt = [
            _gt(minutes_offset=10, train_id="5309"),
            _gt(minutes_offset=57, train_id="5309"),
        ]
        tr = [
            _tr(minutes_offset=58, train_id="MED5309_0928"),
            _tr(minutes_offset=10, train_id="MED5309"),
        ]
        result = compare_by_train_number(gt, tr, "SEPR90406", tolerance_minutes=2.0)

        assert len(result.matches) == 2
        assert [(m.tr.train_id, m.delta_seconds) for m in result.matches] == [
            ("MED5309", 0),
            ("MED5309_0928", 60),
        ]
        assert all(m.within_tolerance for m in result.matches)
        assert result.gt_only == []
        assert result.tr_only == []

    def test_empty_gt(self):
        tr = [_tr(minutes_offset=10, train_id="8312")]
        result = compare_by_train_number([], tr, "S", tolerance_minutes=2.0)

        assert result.matches == []
        assert result.gt_only == []
        assert len(result.tr_only) == 1

    def test_empty_tr(self):
        gt = [_gt(minutes_offset=10, train_id="8312")]
        result = compare_by_train_number(gt, [], "S", tolerance_minutes=2.0)

        assert result.matches == []
        assert len(result.gt_only) == 1
        assert result.tr_only == []

    def test_station_recorded_on_result(self):
        result = compare_by_train_number([], [], "SEPR90228", tolerance_minutes=2.0)
        assert result.station == "SEPR90228"


# --- Tests for _parse_trackrat_departures (issue #1575 refactor) ---


class TestParseTrackratDepartures:
    """The shared /trains/departures response parser, extracted so
    fetch_trackrat_station_departures can reuse it."""

    def test_parses_departure_shape(self):
        payload = {
            "departures": [
                {
                    "train_id": "CHW8312",
                    "destination": "Chestnut Hill West",
                    "observation_type": "OBSERVED",
                    "is_cancelled": False,
                    "line": {"code": "CHW", "color": "#006600"},
                    "arrival": {"code": "SEPR90801"},
                    "departure": {
                        "scheduled_time": "2026-02-22T15:10:00+00:00",
                        "updated_time": "2026-02-22T15:12:00+00:00",
                        "actual_time": None,
                        "track": "3",
                    },
                }
            ]
        }
        deps = gtv._parse_trackrat_departures(payload)

        assert len(deps) == 1
        d = deps[0]
        assert d.train_id == "CHW8312"
        assert d.destination_code == "SEPR90801"
        assert d.observation_type == "OBSERVED"
        assert d.track == "3"
        # Best-available time is updated (actual absent); scheduled preserved too.
        assert d.departure_time == d.updated_time
        assert d.scheduled_time is not None

    def test_skips_entries_without_any_time(self):
        payload = {"departures": [{"train_id": "X", "departure": {}}]}
        assert gtv._parse_trackrat_departures(payload) == []

    def test_empty_payload(self):
        assert gtv._parse_trackrat_departures({}) == []


# --- Tests for run_septa_rr_by_train_number classification (issue #1575) ---


class TestRunSeptaRrByTrainNumber:
    """End-to-end classification: PASS on time-agreement, FAIL only on a genuine
    time disagreement, and near-term non-overlap as WARN (never the old FAIL)."""

    @pytest.fixture(autouse=True)
    def reset_counters(self, monkeypatch):
        monkeypatch.setattr(gtv, "PASS_COUNT", 0)
        monkeypatch.setattr(gtv, "FAIL_COUNT", 0)
        monkeypatch.setattr(gtv, "WARN_COUNT", 0)
        monkeypatch.setattr(gtv, "SKIP_COUNT", 0)
        monkeypatch.setattr(gtv, "httpx", _StubHttpx())

    def test_matched_in_tolerance_is_pass(self, monkeypatch):
        gt = [_gt(minutes_offset=10, station="SEPR90004", train_id="8312")]
        monkeypatch.setattr(
            gtv,
            "fetch_trackrat_station_departures",
            lambda *_a, **_kw: [_tr(minutes_offset=11, train_id="CHW8312")],
        )

        stations = gtv.run_septa_rr_by_train_number(gt, "http://test", 2.0, False)

        assert stations == 1
        assert gtv.PASS_COUNT == 1
        assert gtv.FAIL_COUNT == 0

    def test_matched_outside_tolerance_is_fail(self, monkeypatch):
        gt = [_gt(minutes_offset=10, station="SEPR90004", train_id="8312")]
        monkeypatch.setattr(
            gtv,
            "fetch_trackrat_station_departures",
            lambda *_a, **_kw: [_tr(minutes_offset=20, train_id="8312")],
        )

        gtv.run_septa_rr_by_train_number(gt, "http://test", 2.0, False)

        assert gtv.FAIL_COUNT == 1
        assert gtv.PASS_COUNT == 0

    def test_near_term_non_overlap_is_warn_not_fail(self, monkeypatch):
        """The regression this issue is about: a near-term GT train TrackRat
        doesn't have is now WARN, not FAIL."""
        gt = [_gt(minutes_offset=5, station="SEPR90004", train_id="8312")]
        gt[0].minutes_away = 5
        monkeypatch.setattr(
            gtv, "fetch_trackrat_station_departures", lambda *_a, **_kw: []
        )

        gtv.run_septa_rr_by_train_number(
            gt, "http://test", 2.0, False, far_future_minutes=12
        )

        assert gtv.FAIL_COUNT == 0
        assert gtv.WARN_COUNT == 1

    def test_far_future_non_overlap_is_silent_non_verbose(self, monkeypatch):
        gt = [_gt(minutes_offset=40, station="SEPR90004", train_id="8312")]
        gt[0].minutes_away = 40
        monkeypatch.setattr(
            gtv, "fetch_trackrat_station_departures", lambda *_a, **_kw: []
        )

        gtv.run_septa_rr_by_train_number(
            gt, "http://test", 2.0, False, far_future_minutes=12
        )

        assert gtv.FAIL_COUNT == 0
        assert gtv.WARN_COUNT == 0

    def test_window_filters_far_future_gt_before_fetch(self, monkeypatch):
        """GT beyond the time window is dropped before a station is even fetched."""
        future = datetime.now(timezone.utc) + timedelta(minutes=200)
        gt = [
            GroundTruthArrival(
                station_code="SEPR90004",
                destination_code="",
                expected_time=future,
                line_color="",
                headsign="8312",
                minutes_away=200,
                train_id="8312",
            )
        ]
        called = {"fetch": False}

        def _fetch(*_a, **_kw):
            called["fetch"] = True
            return []

        monkeypatch.setattr(gtv, "fetch_trackrat_station_departures", _fetch)

        stations = gtv.run_septa_rr_by_train_number(
            gt, "http://test", 2.0, False, gt_window_minutes=120
        )

        assert stations == 0
        assert called["fetch"] is False

    def test_two_stations_tested_independently(self, monkeypatch):
        gt = [
            _gt(minutes_offset=10, station="SEPR90004", train_id="8312"),
            _gt(minutes_offset=10, station="SEPR90228", train_id="4256"),
        ]

        def _fetch(_client, _base, station, _ds):
            # Only the first station's train is present in TrackRat.
            if station == "SEPR90004":
                return [_tr(minutes_offset=10, train_id="8312")]
            return []

        monkeypatch.setattr(gtv, "fetch_trackrat_station_departures", _fetch)

        stations = gtv.run_septa_rr_by_train_number(gt, "http://test", 2.0, False)

        assert stations == 2
        assert gtv.PASS_COUNT == 1  # SEPR90004 matched
        assert gtv.WARN_COUNT == 1  # SEPR90228 near-term non-overlap
        assert gtv.FAIL_COUNT == 0


class TestSeptaRrArrivalFromEntry:
    """_septa_rr_arrival_from_entry: entry -> GroundTruthArrival conversion.

    Guards the #1591 fix: short-turn trains whose destination isn't in
    _SEPTA_RR_DEST_TO_CODE must be KEPT (the per-station train-number matcher
    ignores destination), while resolved terminating arrivals are still dropped.
    """

    ET = ZoneInfo("America/New_York")
    # NOW is 15:00 UTC == 10:00 ET; a 10:05 ET depart is 5 min away.
    DEPART = "2026-02-22 10:05:00"

    def _entry(self, destination: str, train_id: str = "8360") -> dict:
        return {
            "destination": destination,
            "depart_time": self.DEPART,
            "train_id": train_id,
            "track": "3",
        }

    def test_unresolved_short_turn_destination_is_kept(self):
        # "Malvern" is a real SEPTA short-turn not in _SEPTA_RR_DEST_TO_CODE.
        entry = self._entry("Malvern", train_id="9821")
        arrival = _septa_rr_arrival_from_entry(entry, "SEPR90701", NOW, self.ET)

        assert arrival is not None, "short-turn train must not be dropped"
        assert arrival.train_id == "9821"
        assert arrival.station_code == "SEPR90701"
        assert arrival.destination_code == ""  # unresolved -> empty, not dropped
        assert arrival.minutes_away == 5

    def test_resolved_terminating_arrival_is_dropped(self):
        # destination "Trenton" resolves to SEPR90701; querying that same station
        # means the train terminates here with no onward departure.
        entry = self._entry("Trenton", train_id="777")
        arrival = _septa_rr_arrival_from_entry(entry, "SEPR90701", NOW, self.ET)

        assert arrival is None

    def test_resolved_through_destination_is_kept_with_code(self):
        # destination "Trenton" (SEPR90701) queried at a different station (30th
        # Street, SEPR90004) is a normal through departure and keeps its code.
        entry = self._entry("Trenton", train_id="4256")
        arrival = _septa_rr_arrival_from_entry(entry, "SEPR90004", NOW, self.ET)

        assert arrival is not None
        assert arrival.destination_code == "SEPR90701"
        assert arrival.train_id == "4256"

    def test_unparseable_time_is_dropped(self):
        entry = {"destination": "Malvern", "depart_time": "", "train_id": "1"}
        arrival = _septa_rr_arrival_from_entry(entry, "SEPR90701", NOW, self.ET)

        assert arrival is None

    def test_late_train_applies_status_delay_to_schedule(self):
        # SEPTA's depart_time (10:01, sched+dwell) ignores the "6 min" status;
        # the real-time estimate is sched (10:00) + 6 min = 10:06. Comparing
        # against depart_time here would flag a correctly-delayed TrackRat
        # departure as a failure (the bug this fix addresses).
        entry = {
            "destination": "Malvern",
            "sched_time": "2026-02-22 10:00:00",
            "depart_time": "2026-02-22 10:01:00",
            "status": "6 min",
            "train_id": "9756",
        }
        arrival = _septa_rr_arrival_from_entry(entry, "SEPR90004", NOW, self.ET)

        assert arrival is not None
        assert arrival.expected_time == datetime(2026, 2, 22, 10, 6, tzinfo=self.ET)
        assert arrival.minutes_away == 6

    def test_on_time_train_uses_depart_time(self):
        # "On Time" (delay 0) keeps the scheduled depart_time (10:05), which
        # carries SEPTA's fixed station dwell over the raw sched_time (10:04).
        entry = {
            "destination": "Malvern",
            "sched_time": "2026-02-22 10:04:00",
            "depart_time": "2026-02-22 10:05:00",
            "status": "On Time",
            "train_id": "8360",
        }
        arrival = _septa_rr_arrival_from_entry(entry, "SEPR90004", NOW, self.ET)

        assert arrival is not None
        assert arrival.expected_time == datetime(2026, 2, 22, 10, 5, tzinfo=self.ET)
        assert arrival.minutes_away == 5

    def test_status_delay_without_schedule_falls_back_to_depart(self):
        # No sched_time to anchor the delay on -> fall back to depart_time rather
        # than dropping the entry or mis-applying the delay.
        entry = {
            "destination": "Malvern",
            "depart_time": "2026-02-22 10:05:00",
            "status": "9 min",
            "train_id": "5",
        }
        arrival = _septa_rr_arrival_from_entry(entry, "SEPR90004", NOW, self.ET)

        assert arrival is not None
        assert arrival.expected_time == datetime(2026, 2, 22, 10, 5, tzinfo=self.ET)


class TestParseSeptaStatusMinutes:
    """_parse_septa_status_minutes: SEPTA Arrivals `status` -> minutes late."""

    def test_on_time_is_zero(self):
        assert _parse_septa_status_minutes("On Time") == 0

    def test_on_time_case_insensitive(self):
        assert _parse_septa_status_minutes("on time") == 0

    def test_minutes_late(self):
        assert _parse_septa_status_minutes("6 min") == 6

    def test_double_digit_minutes(self):
        assert _parse_septa_status_minutes("14 min") == 14

    def test_whitespace_tolerant(self):
        assert _parse_septa_status_minutes("  3 min  ") == 3

    def test_empty_is_none(self):
        assert _parse_septa_status_minutes("") is None

    def test_unknown_status_is_none(self):
        # "Suspended" / "Canceled" carry no usable delay -> None (not 0).
        assert _parse_septa_status_minutes("Suspended") is None


class TestProbeLineDeparturesLineCodeFilter:
    """Line-coverage probe must attribute departures to the probed line's own
    ``line_codes``, so a live *sibling* line on a shared segment can't mask a
    line that has actually gone dark (codex review on PR #1597).

    Example: NJT Bergen County's busiest segment (MZ->SF) is also on the Main
    Line, so ``data_sources=NJT`` alone returns Main Line trains even when
    Bergen County is empty.
    """

    STATIONS = ["A", "B", "C", "D"]

    @pytest.fixture(autouse=True)
    def reset_counters(self, monkeypatch):
        # The probe now emits log_fail() on a line-filter contract violation,
        # and these are module-level globals that would otherwise leak between
        # tests and make FAIL_COUNT assertions order-dependent.
        monkeypatch.setattr(gtv, "PASS_COUNT", 0)
        monkeypatch.setattr(gtv, "FAIL_COUNT", 0)
        monkeypatch.setattr(gtv, "WARN_COUNT", 0)
        monkeypatch.setattr(gtv, "SKIP_COUNT", 0)

    def _patch_fetch(self, monkeypatch, segment_deps):
        """Patch fetch_trackrat_departures to return per-(origin,dest) deps.

        Returns the call log so tests can assert what line scope was requested.
        """
        calls: list[dict] = []

        def fake_fetch(client, base_url, origin, dest, source, lines=None):
            calls.append({"origin": origin, "dest": dest, "lines": lines})
            return list(segment_deps.get((origin, dest), []))

        monkeypatch.setattr(gtv, "fetch_trackrat_departures", fake_fetch)
        return calls

    def test_sibling_line_alone_reports_empty(self, monkeypatch):
        # Every segment returns ONLY a sibling ("NE") train; the probed line is
        # "NC". With the filter, no segment counts -> line correctly empty.
        sibling = [_tr(train_id="main", line_code="NE")]
        seg = {(a, b): sibling for a in self.STATIONS for b in self.STATIONS if a != b}
        self._patch_fetch(monkeypatch, seg)
        deps, _direction, _errors = gtv._probe_line_departures(
            None, "http://x", "NJT", self.STATIONS, frozenset({"NC"})
        )
        assert deps == [], "sibling-only segment must not mark the line as live"

    def test_own_line_on_later_segment_is_found(self, monkeypatch):
        # Busiest segment (C->D) has only a sibling; the probed line's real
        # train sits on a later candidate (A->B). Probe must skip the masked
        # segment and surface the genuine one.
        seg = {
            ("C", "D"): [_tr(train_id="main", line_code="NE")],
            ("D", "C"): [_tr(train_id="main", line_code="NE")],
            ("A", "B"): [_tr(train_id="bergen", line_code="NC")],
        }
        self._patch_fetch(monkeypatch, seg)
        deps, direction, _errors = gtv._probe_line_departures(
            None, "http://x", "NJT", self.STATIONS, frozenset({"NC"})
        )
        assert [d.train_id for d in deps] == ["bergen"]
        assert all(d.line_code == "NC" for d in deps)
        assert direction == "A->B"

    def test_mixed_segment_keeps_only_own_line(self, monkeypatch):
        # A segment carrying both lines returns non-empty, but only the probed
        # line's departures are retained.
        seg = {
            ("C", "D"): [
                _tr(train_id="main", line_code="NE"),
                _tr(train_id="bergen", line_code="NC"),
            ],
        }
        self._patch_fetch(monkeypatch, seg)
        deps, direction, _errors = gtv._probe_line_departures(
            None, "http://x", "NJT", self.STATIONS, frozenset({"NC"})
        )
        assert [d.train_id for d in deps] == ["bergen"]
        assert direction == "C->D"

    def test_empty_line_codes_falls_back_to_any_train(self, monkeypatch):
        # LIRR terminal variants have no line_codes (resolved geometrically);
        # filtering by an empty set would drop every train, so the probe must
        # keep the unfiltered any-train behavior.
        seg = {("C", "D"): [_tr(train_id="main", line_code="NE")]}
        calls = self._patch_fetch(monkeypatch, seg)
        deps, direction, errors = gtv._probe_line_departures(
            None, "http://x", "LIRR", self.STATIONS, frozenset()
        )
        assert [d.train_id for d in deps] == ["main"]
        assert direction == "C->D"
        # No line scope exists for these routes, so no `lines` param may be
        # sent (an empty set would otherwise scope to nothing) and the
        # contract check must not fire on the unrelated line it returns.
        assert all(c["lines"] is None for c in calls)
        assert errors == []


class TestProbeLineDeparturesObservedPreference:
    """Real-time lines must not short-circuit on off-peak SCHEDULED rows (#2133).

    Peak-direction subway express routes (6X, 7X, Z) are ordered Manhattan ->
    outer borough, so the first probe ``(stations[-2], stations[-1])`` checks
    the outbound PM-peak direction. During AM peak, outbound still returns
    later-day ``SCHEDULED`` rows from the 26h GTFS merge, while the reverse
    direction carries live ``OBSERVED`` trains.
    """

    STATIONS = ["S726", "S710", "S702", "S701"]

    @staticmethod
    def _patch_fetch(monkeypatch, segment_deps):
        calls: list[tuple[str, str]] = []

        def fake_fetch(client, base_url, origin, dest, source, lines=None):
            calls.append((origin, dest))
            return list(segment_deps.get((origin, dest), []))

        monkeypatch.setattr(gtv, "fetch_trackrat_departures", fake_fetch)
        return calls

    def test_peak_direction_line_probes_reverse_for_observed(self, monkeypatch):
        seg = {
            ("S702", "S701"): [
                _tr(train_id="pm_sched", line_code="7X", observation_type="SCHEDULED")
            ],
            ("S701", "S702"): [
                _tr(train_id="am_live", line_code="7X", observation_type="OBSERVED")
            ],
        }
        calls = self._patch_fetch(monkeypatch, seg)

        deps, direction, errors = gtv._probe_line_departures(
            None, "http://x", "SUBWAY", self.STATIONS, frozenset({"7X"})
        )

        print(
            f"calls={calls} direction={direction} "
            f"deps={[(d.train_id, d.observation_type) for d in deps]}"
        )
        assert [d.train_id for d in deps] == ["am_live"]
        assert direction == "S701->S702"
        assert errors == []
        assert calls == [("S702", "S701"), ("S701", "S702")]

    def test_observed_on_later_candidate_beats_earlier_scheduled_only(
        self, monkeypatch
    ):
        seg = {
            ("S702", "S701"): [
                _tr(train_id="pm_sched", line_code="7X", observation_type="SCHEDULED")
            ],
            ("S726", "S710"): [
                _tr(train_id="inner_live", line_code="7X", observation_type="OBSERVED")
            ],
        }
        calls = self._patch_fetch(monkeypatch, seg)

        deps, direction, errors = gtv._probe_line_departures(
            None, "http://x", "SUBWAY", self.STATIONS, frozenset({"7X"})
        )

        print(
            f"calls={calls} direction={direction} "
            f"deps={[(d.train_id, d.observation_type) for d in deps]}"
        )
        assert [d.train_id for d in deps] == ["inner_live"]
        assert direction == "S726->S710"
        assert errors == []
        assert calls == [("S702", "S701"), ("S701", "S702"), ("S726", "S710")]

    def test_falls_back_to_first_scheduled_when_no_segment_is_observed(
        self, monkeypatch
    ):
        seg = {
            ("S702", "S701"): [
                _tr(
                    train_id="first_sched",
                    line_code="7X",
                    observation_type="SCHEDULED",
                )
            ],
            ("S726", "S710"): [
                _tr(
                    train_id="later_sched",
                    line_code="7X",
                    observation_type="SCHEDULED",
                )
            ],
        }
        calls = self._patch_fetch(monkeypatch, seg)

        deps, direction, errors = gtv._probe_line_departures(
            None, "http://x", "SUBWAY", self.STATIONS, frozenset({"7X"})
        )

        print(
            f"calls={calls} direction={direction} "
            f"deps={[(d.train_id, d.observation_type) for d in deps]}"
        )
        assert [d.train_id for d in deps] == ["first_sched"]
        assert direction == "S702->S701"
        assert errors == []

    def test_schedule_only_line_short_circuits_on_first_scheduled_response(
        self, monkeypatch
    ):
        # SEPTA Metro Market-Frankford (SEPTA-L1) is schedule-only; probing
        # additional segments looking for OBSERVED rows would waste HTTP calls.
        line_codes = frozenset({"SEPTA-L1"})
        assert not gtv.expects_real_time_departures("SEPTA_METRO", line_codes)
        seg = {
            ("S702", "S701"): [
                _tr(
                    train_id="l1_sched",
                    line_code="SEPTA-L1",
                    observation_type="SCHEDULED",
                )
            ],
            ("S701", "S702"): [
                _tr(
                    train_id="l1_obs",
                    line_code="SEPTA-L1",
                    observation_type="OBSERVED",
                )
            ],
        }
        calls = self._patch_fetch(monkeypatch, seg)

        deps, direction, errors = gtv._probe_line_departures(
            None, "http://x", "SEPTA_METRO", self.STATIONS, line_codes
        )

        print(
            f"calls={calls} direction={direction} "
            f"deps={[(d.train_id, d.observation_type) for d in deps]}"
        )
        assert [d.train_id for d in deps] == ["l1_sched"]
        assert direction == "S702->S701"
        assert errors == []
        assert calls == [("S702", "S701")]


class TestCoverageProbeScope:
    """``coverage_probe_scope`` must let the sweep see Port Jervis service (#1999).

    Production departures tag every Port Jervis train ``MA`` or ``BE`` (e.g.
    2026-11-28 HB->PO: ``79 BE``, ``0081 MA``); ``PJ`` never appears, so probing
    with the topology's ``lines=PJ`` reported the line permanently empty.
    """

    @staticmethod
    def _njt_route(route_id):
        routes = {r.id: r for r in gtv.get_routes_for_data_source("NJT")}
        assert route_id in routes, f"{route_id} missing from NJT topology"
        return routes[route_id]

    def test_port_jervis_probes_suffern_west_with_main_and_bergen_codes(self):
        route = self._njt_route("njt-port-jervis")
        stations, codes = gtv.coverage_probe_scope(route)
        print(f"probe stations={stations} codes={sorted(codes)}")
        assert stations == ["SF", "XG", "TC", "RM", "CW", "CB", "MD", "OS", "PO"]
        assert codes == frozenset({"PJ", "MA", "BE"})

    @pytest.mark.parametrize("route_id", sorted(gtv.COVERAGE_PROBE_SCOPES))
    def test_scoped_probe_segments_are_exclusive_to_the_route(self, route_id):
        # The widened codes belong to sibling lines, so a probed segment that a
        # sibling also serves would let a live sibling mask a dark line.
        route = next((r for r in ALL_ROUTES if r.id == route_id), None)
        assert route, f"{route_id} missing from route_topology"
        routes = gtv.get_routes_for_data_source(route.data_source)
        stations, _codes = gtv.coverage_probe_scope(route)
        shared = [
            (a, b, other.id)
            for a, b in pairwise(stations)
            for other in routes
            if other.id != route_id and other.contains_segment(a, b)
        ]
        print(f"{route_id} probe stations={stations} shared segments={shared}")
        assert shared == []

    def test_unscoped_route_is_unchanged(self):
        route = self._njt_route("njt-main")
        stations, codes = gtv.coverage_probe_scope(route)
        assert stations == list(route.stations)
        assert codes == route.line_codes

    def test_sweep_finds_running_port_jervis_line(self, monkeypatch):
        # Production-shaped board: OS->PO carries Bergen-coded train 79 and the
        # trunk carries Main Line trains. The scoped probe must find 79 and never
        # look at the shared trunk.
        calls: list[tuple[str, str, frozenset | None]] = []

        def fake_fetch(client, base_url, origin, dest, source, lines=None):
            calls.append((origin, dest, lines))
            if (origin, dest) == ("OS", "PO"):
                return [_tr(train_id="79", dest="PO", line_code="BE")]
            return [_tr(train_id="main", line_code="MA")]

        monkeypatch.setattr(gtv, "fetch_trackrat_departures", fake_fetch)
        stations, codes = gtv.coverage_probe_scope(self._njt_route("njt-port-jervis"))
        deps, direction, errors = gtv._probe_line_departures(
            None, "http://x", "NJT", stations, codes
        )
        print(f"calls={calls} direction={direction} deps={[d.train_id for d in deps]}")
        assert [d.train_id for d in deps] == ["79"]
        assert direction == "OS->PO"
        assert errors == []
        assert calls == [("OS", "PO", codes)]


class _RecordingClient:
    """httpx.Client stand-in that records the params of each GET."""

    def __init__(self, payload: dict | None = None):
        self._payload = payload if payload is not None else {"departures": []}
        self.calls: list[dict] = []

    def get(self, url, params=None, timeout=None):
        self.calls.append({"url": url, "params": dict(params or {})})
        return _FakeResponse(self._payload)


class TestFetchTrackratDeparturesLinesParam:
    """`fetch_trackrat_departures` must be able to scope a request server-side.

    Issue #1629: the coverage probe filtered by line only *after* receiving a
    limited response, so sibling lines on a shared segment could consume the
    whole payload. The fix requires the request itself to carry the API's
    `lines` filter, which DepartureService applies before the result limit.
    """

    def test_lines_param_is_sent_comma_joined_and_sorted(self):
        client = _RecordingClient()
        gtv.fetch_trackrat_departures(
            client, "http://x", "MZ", "SF", "NJT", lines=frozenset({"Ma", "MA"})
        )
        params = client.calls[0]["params"]
        # Sorted so the emitted URL is deterministic across runs; both case
        # variants must be sent because the server matches line codes raw.
        assert params["lines"] == "MA,Ma"

    def test_multi_code_path_style_line_sends_every_code(self):
        # PATH routes pair a human code with a numeric GTFS id; sending only
        # one would filter out trains stored under the other.
        client = _RecordingClient()
        gtv.fetch_trackrat_departures(
            client, "http://x", "JSQ", "33S", "PATH", lines=frozenset({"HOB-33", "859"})
        )
        assert client.calls[0]["params"]["lines"] == "859,HOB-33"

    def test_lines_param_omitted_when_not_requested(self):
        client = _RecordingClient()
        gtv.fetch_trackrat_departures(client, "http://x", "NY", "TR", "NJT")
        params = client.calls[0]["params"]
        assert "lines" not in params, "unscoped callers must not send an empty filter"
        # The rest of the contract is unchanged.
        assert params["from"] == "NY"
        assert params["to"] == "TR"
        assert params["data_sources"] == "NJT"

    def test_empty_line_set_sends_no_filter(self):
        # frozenset() means "this route has no line tags"; sending lines=""
        # would be a filter that matches nothing.
        client = _RecordingClient()
        gtv.fetch_trackrat_departures(
            client, "http://x", "NY", "TR", "LIRR", lines=frozenset()
        )
        assert "lines" not in client.calls[0]["params"]


# --- Tests for scoped_line_violations (#1629 filter-contract check) ---


def _departures_payload(*line_codes: str | None) -> dict:
    """A /trains/departures response body carrying one row per line code.

    Shaped exactly as the endpoint serializes it (``models/api.py``) so the rows
    under test come out of the real ``_parse_trackrat_departures``, not a
    hand-built list — the parse is where ``line.code`` becomes ``line_code``, and
    that mapping is half of what the contract check depends on. ``None`` omits
    the ``line`` object entirely, which is how a blank code actually arises.
    """
    departures = []
    for i, code in enumerate(line_codes):
        row = {
            "train_id": f"T{i}",
            "destination": "Suffern",
            "observation_type": "OBSERVED",
            "departure": {
                "code": "HB",
                "name": "Hoboken",
                "scheduled_time": (NOW + timedelta(minutes=i)).isoformat(),
                "track": None,
            },
            "arrival": {
                "code": "SF",
                "name": "Suffern",
                "scheduled_time": (NOW + timedelta(minutes=50 + i)).isoformat(),
            },
        }
        if code is not None:
            row["line"] = {"code": code, "name": f"Line {code}", "color": "#00A94F"}
        departures.append(row)
    return {"departures": departures}


class TestScopedLineViolations:
    """A scoped response may only carry rows on the requested lines.

    ``DepartureService`` keeps a departure when ``d.line.code in line_codes``, so
    anything else in the body is a server-side filter bug. The sweep must FAIL on
    it rather than filter it away in Python, because a leaked sibling would
    otherwise make a dark line look alive.
    """

    def test_honored_filter_reports_nothing(self):
        deps = gtv._parse_trackrat_departures(_departures_payload("NC", "NC"))
        assert len(deps) == 2, "fixture must survive the real parse"
        assert gtv.scoped_line_violations(deps, frozenset({"NC"})) == []

    def test_sibling_line_is_a_violation(self):
        deps = gtv._parse_trackrat_departures(_departures_payload("NC", "NE"))
        assert gtv.scoped_line_violations(deps, frozenset({"NC"})) == ["NE"]

    def test_every_offending_code_is_reported_once_and_sorted(self):
        # Diagnostics go straight into the FAIL detail line, so the output must
        # be deterministic and must not repeat a code per offending row.
        deps = gtv._parse_trackrat_departures(
            _departures_payload("NE", "ME", "NE", "NC")
        )
        assert gtv.scoped_line_violations(deps, frozenset({"NC"})) == ["ME", "NE"]

    def test_multi_code_line_accepts_every_equivalent_code(self):
        # NJT case variants ("MA"/"Ma") and PATH name/id pairs are one line;
        # neither spelling may be reported as a foreign line.
        deps = gtv._parse_trackrat_departures(_departures_payload("MA", "Ma"))
        assert gtv.scoped_line_violations(deps, frozenset({"MA", "Ma"})) == []

    def test_blank_line_code_is_a_contract_violation(self):
        # LineInfo.code is declared min_length=1, so the endpoint cannot validly
        # serialize a blank one. Dropping such a row silently would downgrade a
        # schema breach to an empty-line WARN, which exits 0 without
        # --fail-empty; #1671 review.
        deps = gtv._parse_trackrat_departures(_departures_payload(None))
        assert deps and deps[0].line_code == "", "the parse must yield a blank code"
        assert gtv.scoped_line_violations(deps, frozenset({"NC"})) == [
            gtv.BLANK_LINE_CODE
        ]

    def test_blank_is_reported_alongside_a_wrong_code(self):
        deps = gtv._parse_trackrat_departures(_departures_payload("NE", None, "NC"))
        assert gtv.scoped_line_violations(deps, frozenset({"NC"})) == [
            gtv.BLANK_LINE_CODE,
            "NE",
        ]

    def test_empty_response_has_no_violations(self):
        # A genuinely dark line is a coverage question, never a contract failure.
        assert gtv.scoped_line_violations([], frozenset({"NC"})) == []


# --- Issue #1797: which ID the two sides hold, and which one gets printed ---


class TestRealMtaIdShapesPair:
    """The MTA shapes from the report, through the real collector generators.

    The issue proposed normalizing ``GO201_26_717`` against ``L717``, on the
    reading that the two sides hold different formats. They do not: the GT
    fetchers pass the *collectors'* own ``_generate_train_id`` into
    ``_fetch_gtfsrt_ground_truth``, so both sides already hold ``L717``. These
    tests use the real generators on the real trip-ID shapes to pin that, since
    a synthetic ``L717``/``GO201_26_717`` pair would pass trivially while
    telling you nothing about the ``_METS`` variant.
    """

    def test_lirr_trip_id_yields_the_rider_facing_id(self):
        from trackrat.collectors.lirr.collector import _generate_train_id

        assert _generate_train_id("GO201_26_717") == "L717"

    def test_lirr_suffixed_variant_keeps_the_train_number(self):
        """``_METS`` variants must resolve to 425, not the 2931 beside it.

        The issue called this out as the case a synthetic fixture would miss,
        and it is genuinely the one that could go wrong — the train number is
        the third segment, and there are two more numeric segments after it.
        """
        from trackrat.collectors.lirr.collector import _generate_train_id

        assert _generate_train_id("GO201_26_425_2931_METS") == "L425"

    def test_both_sides_hold_the_same_id_so_pairing_fires(self):
        """End-to-end on the reported pair, two minutes apart.

        Ground truth at 06:50, TrackRat at 06:52 — the exact shape reported as
        one train appearing both missing and phantom. Inside tolerance they
        pair; the pairing layer was never the problem.
        """
        from trackrat.collectors.lirr.collector import _generate_train_id

        train_id = _generate_train_id("GO201_26_717")
        gt = [_gt(minutes_offset=10, train_id=train_id)]
        tr = [_tr(minutes_offset=12, train_id=train_id)]

        assert pair_by_train_id(gt, tr, 120) == {0: 0}

    def test_a_genuinely_absent_train_still_finds_nothing(self):
        """The acceptance criterion that keeps the fix honest.

        Pairing must not become so eager that a train TrackRat really does not
        have quietly acquires a partner. A different train number on the
        TrackRat side yields no pair, so the GT arrival still reports missing.
        """
        from trackrat.collectors.lirr.collector import _generate_train_id

        gt = [_gt(minutes_offset=10, train_id=_generate_train_id("GO201_26_717"))]
        tr = [_tr(minutes_offset=10, train_id=_generate_train_id("GO201_26_811"))]

        assert pair_by_train_id(gt, tr, 120) == {}


class TestAmtrakIdsIntersect:
    """The provider that really had no ID pairing at all.

    ``fetch_amtrak_ground_truth`` built ``str(train.trainNum)`` -> ``"2150"``
    while the collector produces ``"A2150"``, so
    ``gt_by_id.keys() & tr_by_id.keys()`` was empty on every Amtrak run: the
    ``id_match`` preference was dead code and the same-trip missing-report path
    never fired. Both sides now go through the collector's generator.
    """

    def test_collector_id_carries_the_prefix(self):
        from trackrat.collectors.amtrak.journey import _generate_train_id

        assert _generate_train_id("2150") == "A2150"

    def test_instance_suffix_is_dropped(self):
        """``"2150-4"`` is one train running as a second consist, not train 4."""
        from trackrat.collectors.amtrak.journey import _generate_train_id

        assert _generate_train_id("2150-4") == "A2150"

    def test_ground_truth_and_trackrat_ids_now_pair(self):
        from trackrat.collectors.amtrak.journey import _generate_train_id

        gt = [_gt(minutes_offset=10, train_id=_generate_train_id("2150"))]
        tr = [_tr(minutes_offset=11, train_id="A2150")]

        assert pair_by_train_id(gt, tr, 120) == {0: 0}

    def test_the_bare_number_would_not_have_paired(self):
        """Pins the defect itself, so a revert is caught rather than absorbed."""
        gt = [_gt(minutes_offset=10, train_id="2150")]
        tr = [_tr(minutes_offset=10, train_id="A2150")]

        assert pair_by_train_id(gt, tr, 120) == {}, (
            "the unprefixed GT id paired anyway — this test no longer describes "
            "the bug it is guarding"
        )


class TestGtLabelPrintsThePairedField:
    """The display defect that cost the investigation in the first place.

    Every GT report line printed ``headsign``, which ``_fetch_gtfsrt_ground_truth``
    sets to the raw ``trip_id``, while the TrackRat-side lines printed
    ``train_id``. Two halves of one report naming the same train differently is
    indistinguishable, by eye, from a format mismatch in the pairing layer.
    """

    def test_leads_with_the_train_id(self):
        gt = _gt(minutes_offset=5, train_id="L717")
        gt.headsign = "GO201_26_717"

        label = gtv.gt_label(gt)

        assert label.startswith("L717"), (
            f"label is {label!r}; it must lead with the field pair_by_train_id "
            "keys on, or a GT line and a TrackRat line for one train still read "
            "as two different trains"
        )

    def test_keeps_the_raw_trip_id_visible(self):
        """The trip_id is what you grep the feed with — don't throw it away."""
        gt = _gt(minutes_offset=5, train_id="L717")
        gt.headsign = "GO201_26_717"

        assert "GO201_26_717" in gtv.gt_label(gt)

    def test_falls_back_to_headsign_when_there_is_no_id(self):
        """PATH and WMATA ground truth expose no comparable ID at all.

        For those the headsign is the only human-readable handle there is, so
        the line must keep reading as it does today.
        """
        gt = _gt(minutes_offset=5)
        gt.headsign = "Newark"

        assert gtv.gt_label(gt) == "Newark"

    def test_does_not_repeat_itself(self):
        gt = _gt(minutes_offset=5, train_id="A2150")
        gt.headsign = "A2150"

        assert gtv.gt_label(gt) == "A2150"

    def test_the_reported_output_is_now_comparable(self):
        """The two lines from the issue, side by side.

        Before: ``Train "GO201_26_717"`` against ``TrackRat train L717``.
        After: both name L717, so a reader sees a two-minute delta rather than
        an apparent format mismatch.
        """
        gt = _gt(minutes_offset=5, train_id="L717")
        gt.headsign = "GO201_26_717"
        tr = _tr(minutes_offset=7, train_id="L717")

        gt_line = f'Train "{gtv.gt_label(gt)}" not found in TrackRat'
        tr_line = f"TrackRat train {tr.train_id} has no ground truth match"

        assert "L717" in gt_line and "L717" in tr_line


class TestAmtrakGroundTruthProvider:
    """Amtraker's /v3/trains also lists VIA Rail and Brightline trains. #1866
    mapped VIA's station codes (TRTO, OAKV, ...) onto Amtrak's Canadian stops,
    so without a provider filter every VIA corridor train became Amtrak ground
    truth that TrackRat never collects, reported as a missing train."""

    @staticmethod
    def _seeded_client(trains_by_num):
        """A real AmtrakClient holding a just-fetched feed in its cache, so the
        fetch runs end to end without a network call."""
        from trackrat.collectors.amtrak.client import AmtrakClient

        client = AmtrakClient()
        client._cache = trains_by_num
        client._cache_time = datetime.now()
        return client

    def test_only_amtrak_operated_trains_become_ground_truth(self):
        from unittest.mock import patch

        from tests.factories.amtrak import (
            create_amtrak_station_data,
            create_amtrak_train_data,
        )

        soon = datetime.now(timezone.utc) + timedelta(minutes=20)
        later = soon + timedelta(minutes=30)

        def corridor(train_num, first, second):
            return create_amtrak_train_data(
                train_num=train_num,
                stations=[
                    create_amtrak_station_data(
                        name=first, code=first, sch_dep=soon.isoformat()
                    ),
                    create_amtrak_station_data(
                        name=second, code=second, sch_arr=later.isoformat()
                    ),
                ],
            )

        maple_leaf = corridor("63", "TRTO", "OAKV")  # Amtrak-operated
        via = corridor("v45", "TRTO", "OAKV").model_copy(update={"provider": "Via"})

        client = self._seeded_client({"63": [maple_leaf], "v45": [via]})
        with patch("trackrat.collectors.amtrak.client.AmtrakClient", lambda: client):
            arrivals = gtv.fetch_amtrak_ground_truth()

        ids = sorted({a.train_id for a in arrivals})
        print(f"ground-truth train ids: {ids}")
        assert ids == ["A63"], f"VIA v45 must be excluded, got {ids}"


class TestGtfsrtDuplicateStopUpdates:
    """A repeated stop_time_update must not become a second GT row (issue #1994).

    The 7 train's ``050700_7..N`` at S726 appeared twice in the Subway feed on
    five daily reports. Each copy became a ground-truth row; one paired with
    TrackRat's same trip at Δ0s and the other was reported missing. These
    tests drive the real ``_fetch_gtfsrt_ground_truth`` with the real Subway
    model and train-id generator; only the feed client is replaced, since the
    live MTA feed cannot be made to repeat a trip on demand.
    """

    TRIP_ID = "050700_7..N"

    @staticmethod
    def _arrival(trip_id: str, station: str, minutes: int):
        from trackrat.collectors.subway.client import SubwayArrival

        when = datetime.now(UTC) + timedelta(minutes=minutes)
        return SubwayArrival(
            station_code=station,
            gtfs_stop_id=f"{station[1:]}N",
            trip_id=trip_id,
            route_id="7",
            direction_id=1,
            headsign="Flushing-Main St",
            arrival_time=when,
            departure_time=when,
            delay_seconds=0,
            track=None,
            nyct_train_id=None,
            is_assigned=True,
        )

    def _fetch(self, feed: list):
        from trackrat.collectors.subway.collector import (
            _generate_train_id as subway_train_id,
        )

        class FeedClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get_all_arrivals(self):
                return feed, {"7"}

        rows = gtv._fetch_gtfsrt_ground_truth(
            FeedClient, lambda arr: subway_train_id(arr.trip_id, arr.route_id)
        )
        for row in rows:
            print(
                f"GT row: {row.train_id} {row.station_code} -> {row.destination_code}"
            )
        return rows

    def test_repeated_stop_update_yields_one_row(self):
        feed = [
            self._arrival(self.TRIP_ID, "S726", 10),
            self._arrival(self.TRIP_ID, "S726", 10),
            self._arrival(self.TRIP_ID, "S701", 50),
        ]
        rows = self._fetch(feed)
        at_s726 = [r for r in rows if r.station_code == "S726"]
        assert len(at_s726) == 1, f"expected one S726 row, got {len(at_s726)}"
        assert at_s726[0].destination_code == "S701"

    def test_deduplicated_row_pairs_and_nothing_is_left_missing(self):
        """The reported symptom, end to end: no unpaired GT row remains."""
        feed = [
            self._arrival(self.TRIP_ID, "S726", 10),
            self._arrival(self.TRIP_ID, "S726", 10),
            self._arrival(self.TRIP_ID, "S701", 50),
        ]
        gt = [r for r in self._fetch(feed) if r.station_code == "S726"]
        tr = [
            TrackRatDeparture(
                train_id=gt[0].train_id,
                destination_code="S701",
                destination_name="Flushing-Main St",
                departure_time=gt[0].expected_time,
                line_code="7",
                line_color="#B933AD",
                observation_type="OBSERVED",
            )
        ]
        pairs = pair_by_train_id(gt, tr, 120)
        print(f"pairs={pairs}")
        assert pairs == {0: 0}
        assert len(pairs) == len(gt), "every GT row must pair; none reported missing"

    def test_same_trip_at_different_stations_is_kept(self):
        """Dedup keys on (trip, station), so a trip's other stops survive."""
        feed = [
            self._arrival(self.TRIP_ID, "S726", 10),
            self._arrival(self.TRIP_ID, "S725", 12),
            self._arrival(self.TRIP_ID, "S701", 50),
        ]
        stations = sorted(r.station_code for r in self._fetch(feed))
        assert stations == ["S701", "S725", "S726"]

    def test_distinct_trips_at_one_station_are_kept(self):
        feed = [
            self._arrival(self.TRIP_ID, "S726", 10),
            self._arrival("051200_7..N", "S726", 15),
            self._arrival(self.TRIP_ID, "S701", 50),
            self._arrival("051200_7..N", "S701", 55),
        ]
        at_s726 = [r for r in self._fetch(feed) if r.station_code == "S726"]
        assert len(at_s726) == 2
        assert len({r.train_id for r in at_s726}) == 2


class TestRunAllProvidersCounters:
    """#2177: under --all each provider's SUMMARY and its 'no ground-truth data'
    guard must see only that provider's results, while the counters left behind
    (which drive the exit code) hold the grand total across every provider."""

    @pytest.fixture(autouse=True)
    def reset_counters(self, monkeypatch):
        monkeypatch.setattr(gtv, "PASS_COUNT", 0)
        monkeypatch.setattr(gtv, "FAIL_COUNT", 0)
        monkeypatch.setattr(gtv, "WARN_COUNT", 0)
        monkeypatch.setattr(gtv, "SKIP_COUNT", 0)

    @staticmethod
    def _failing_runner(*_args, **_kwargs):
        gtv.log_pass("a matched train")
        gtv.log_fail("a missing train")
        gtv.print_summary(1)

    @staticmethod
    def _clean_runner(*_args, **_kwargs):
        gtv.log_pass("a matched train")
        gtv.log_pass("another matched train")
        gtv.log_skip("a skipped direction")
        gtv.print_summary(1)

    def test_later_provider_summary_reports_only_its_own_counts(self, capsys):
        gtv.run_all_providers(
            {"FIRST": self._failing_runner, "SECOND": self._clean_runner},
            "http://unused",
            2.0,
        )
        out = capsys.readouterr().out
        print(out)
        summaries = out.split("========== SUMMARY ==========")
        assert len(summaries) == 3, f"expected two per-provider summaries:\n{out}"
        second = summaries[2].split("========== GRAND TOTAL")[0]
        assert (
            "PASS\x1b[0m: 2" in second
        ), f"SECOND summary should show its own 2 passes:\n{second}"
        assert (
            "FAIL\x1b[0m: 0" in second
        ), f"SECOND summary inherited FIRST's failure:\n{second}"
        assert (
            "ALL PASSED" in second
        ), f"SECOND printed FAILED for FIRST's failure:\n{second}"

    def test_counters_hold_grand_total_and_grand_summary_names_failures(self, capsys):
        gtv.run_all_providers(
            {"FIRST": self._failing_runner, "SECOND": self._clean_runner},
            "http://unused",
            2.0,
        )
        out = capsys.readouterr().out
        print(out)
        assert (gtv.PASS_COUNT, gtv.FAIL_COUNT, gtv.WARN_COUNT, gtv.SKIP_COUNT) == (
            3,
            1,
            0,
            1,
        )
        grand = out.split("========== GRAND TOTAL ==========")[1]
        assert "FIRST      PASS: 1  FAIL: 1  WARN: 0  SKIP: 0" in grand
        assert "SECOND     PASS: 2  FAIL: 0  WARN: 0  SKIP: 1" in grand
        assert "ALL        PASS: 3  FAIL: 1  WARN: 0  SKIP: 1" in grand
        assert "(1 failure: FIRST)" in grand

    def test_runner_receives_args_and_kwargs(self):
        calls = []
        gtv.run_all_providers(
            {"ONLY": lambda *a, **kw: calls.append((a, kw))},
            "http://base",
            1.5,
            verbose=True,
            gt_window=90,
            far_future=10,
        )
        assert calls == [
            (("http://base", 1.5), {"verbose": True, "gt_window": 90, "far_future": 10})
        ]

    def test_earlier_failure_does_not_suppress_empty_feed_warning(
        self, monkeypatch, capsys
    ):
        """run_path_validation warns on an empty RidePATH feed only when FAIL_COUNT
        is 0; an earlier provider's failure must not silence it."""
        monkeypatch.setattr(gtv, "httpx", _StubHttpx())
        monkeypatch.setattr(gtv, "fetch_ridepath_arrivals", lambda _client: ([], None))
        gtv.run_all_providers(
            {"FIRST": self._failing_runner, "PATH": gtv.run_path_validation},
            "http://unused",
            2.0,
        )
        out = capsys.readouterr().out
        print(out)
        assert (
            "No arrivals from RidePATH API" in out
        ), f"PATH empty-feed WARN was suppressed:\n{out}"
        assert (gtv.FAIL_COUNT, gtv.WARN_COUNT) == (1, 1)

    def test_all_passed_grand_summary(self, capsys):
        gtv.run_all_providers({"ONLY": self._clean_runner}, "http://unused", 2.0)
        out = capsys.readouterr().out
        print(out)
        assert "ALL PASSED" in out.split("========== GRAND TOTAL ==========")[1]
        assert gtv.FAIL_COUNT == 0
