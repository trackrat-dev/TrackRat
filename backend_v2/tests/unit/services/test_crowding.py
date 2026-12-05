"""Tests for the shared crowding scale and rider-facing cue (services/crowding.py).

Car ratings come from real Metro-North consists captured from TrainTime on
2026-12-03, listed front car first.
"""

from datetime import datetime, timedelta

import pytest

from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.services.crowding import (
    LIVE_MAX_AGE,
    crowding_cue,
    is_newer_reading,
    live_reading,
    quieter_section,
    record_departure_crowding,
)
from trackrat.utils.time import ET

NOW = ET.localize(datetime(2026, 12, 3, 17, 30))

# Train 649 leaving Grand Central: front third FEW_SEATS, rear third MANY_SEATS.
TRAIN_649 = ["FEW_SEATS"] * 3 + ["MANY_SEATS"] * 3
# Train 668: every third is EMPTY or MANY_SEATS, never a full level apart.
TRAIN_668 = ["EMPTY", "MANY_SEATS", "MANY_SEATS", "EMPTY", "EMPTY", "EMPTY"]


class TestQuieterSection:
    def test_names_rear_when_a_full_level_quieter(self) -> None:
        result = quieter_section(TRAIN_649)
        print(f"train 649 cars={TRAIN_649} -> {result}")
        assert result == "rear"

    def test_names_nothing_when_sections_differ_by_less_than_a_level(self) -> None:
        result = quieter_section(TRAIN_668)
        print(f"train 668 cars={TRAIN_668} -> {result}")
        assert result is None

    def test_names_nothing_when_two_thirds_tie_for_quietest(self) -> None:
        cars = ["FULL", "FULL", "EMPTY", "EMPTY", "EMPTY", "EMPTY"]
        result = quieter_section(cars)
        print(f"cars={cars} -> {result}")
        assert result is None

    def test_names_middle(self) -> None:
        cars = ["STANDING", "STANDING", "MANY_SEATS", "MANY_SEATS", "FULL", "FULL"]
        assert quieter_section(cars) == "middle"

    def test_eight_car_train_splits_three_two_three(self) -> None:
        # Cars 0-2 front, 3-4 middle, 5-7 rear: only the two middle cars are
        # empty, so the middle is named.
        cars = ["FEW_SEATS"] * 3 + ["EMPTY"] * 2 + ["FEW_SEATS"] * 3
        assert quieter_section(cars) == "middle"

    @pytest.mark.parametrize("cars", [[], ["EMPTY"], ["EMPTY", "FULL"]])
    def test_trains_shorter_than_three_cars_have_no_sections(
        self, cars: list[str]
    ) -> None:
        assert quieter_section(cars) is None


def test_live_reading_without_car_levels_has_no_section() -> None:
    reading = live_reading("FEW_SEATS", NOW, None)
    print(f"reading={reading}")
    assert reading == {
        "observed_at": NOW.isoformat(),
        "level": "FEW_SEATS",
        "quieter_section": None,
    }


def test_is_newer_reading_only_for_a_later_time() -> None:
    stored = live_reading("FEW_SEATS", NOW, None)
    assert is_newer_reading(None, NOW)
    assert is_newer_reading(stored, NOW + timedelta(seconds=1))
    assert not is_newer_reading(stored, NOW)
    assert not is_newer_reading(stored, NOW - timedelta(minutes=1))


def _stops() -> list[JourneyStop]:
    """Katonah -> Bedford Hills -> Mount Kisco, departed Katonah at 17:10."""
    katonah = JourneyStop(
        station_code="MKAT",
        stop_sequence=1,
        actual_departure=NOW - timedelta(minutes=20),
    )
    bedford_hills = JourneyStop(
        station_code="MBEH",
        stop_sequence=2,
        actual_arrival=NOW - timedelta(minutes=17),
        actual_departure=NOW - timedelta(minutes=16),
    )
    mount_kisco = JourneyStop(station_code="MMTK", stop_sequence=3)
    return [mount_kisco, katonah, bedford_hills]  # unsorted on purpose


class TestRecordDepartureCrowding:
    def test_reading_between_stops_lands_on_stop_just_left(self) -> None:
        stops = _stops()
        record_departure_crowding(stops, "FEW_SEATS", NOW - timedelta(minutes=18))
        levels = {s.station_code: s.crowding_observed for s in stops}
        print(f"levels={levels}")
        assert levels == {"MKAT": "FEW_SEATS", "MBEH": None, "MMTK": None}

    def test_later_reading_lands_on_latest_departed_stop(self) -> None:
        stops = _stops()
        record_departure_crowding(stops, "MANY_SEATS", NOW)
        levels = {s.station_code: s.crowding_observed for s in stops}
        print(f"levels={levels}")
        assert levels == {"MKAT": None, "MBEH": "MANY_SEATS", "MMTK": None}

    def test_first_reading_after_departure_is_kept(self) -> None:
        stops = _stops()
        record_departure_crowding(stops, "FEW_SEATS", NOW - timedelta(minutes=19))
        record_departure_crowding(stops, "EMPTY", NOW - timedelta(minutes=18))
        katonah = next(s for s in stops if s.station_code == "MKAT")
        assert katonah.crowding_observed == "FEW_SEATS"

    def test_reading_during_dwell_is_not_recorded(self) -> None:
        # At Bedford Hills between its arrival (-17) and departure (-16).
        stops = _stops()
        record_departure_crowding(
            stops, "FULL", NOW - timedelta(minutes=16, seconds=30)
        )
        levels = {s.station_code: s.crowding_observed for s in stops}
        print(f"levels={levels}")
        assert set(levels.values()) == {None}

    def test_reading_before_any_departure_is_not_recorded(self) -> None:
        stops = _stops()
        record_departure_crowding(stops, "FULL", NOW - timedelta(minutes=30))
        assert {s.crowding_observed for s in stops} == {None}


class TestCrowdingCue:
    def _journey(self, observed_at: datetime | None) -> TrainJourney:
        journey = TrainJourney(train_id="M282868", data_source="MNR")
        if observed_at is not None:
            journey.crowding = live_reading("FEW_SEATS", observed_at, TRAIN_649)
        return journey

    def test_fresh_live_reading_wins_over_forecast(self) -> None:
        stop = JourneyStop(station_code="MKAT", crowding_forecast="EMPTY")
        cue = crowding_cue(self._journey(NOW - timedelta(minutes=2)), stop, NOW)
        print(f"cue={cue}")
        assert cue is not None
        assert cue.source == "live"
        assert cue.level == "FEW_SEATS"
        assert cue.quieter_section == "rear"
        assert cue.summary == "Few seats left · more room in the back"

    def test_stale_live_reading_falls_back_to_forecast(self) -> None:
        stop = JourneyStop(station_code="MKAT", crowding_forecast="MANY_SEATS")
        journey = self._journey(NOW - LIVE_MAX_AGE - timedelta(seconds=1))
        cue = crowding_cue(journey, stop, NOW)
        print(f"cue={cue}")
        assert cue is not None
        assert cue.source == "forecast"
        assert cue.observed_at is None
        assert cue.summary == "Expected: plenty of seats"

    def test_reading_exactly_at_max_age_is_still_live(self) -> None:
        cue = crowding_cue(self._journey(NOW - LIVE_MAX_AGE), None, NOW)
        assert cue is not None and cue.source == "live"

    def test_nothing_known_gives_no_cue(self) -> None:
        stop = JourneyStop(station_code="MKAT")
        assert crowding_cue(self._journey(None), stop, NOW) is None

    def test_stale_reading_and_no_stop_gives_no_cue(self) -> None:
        journey = self._journey(NOW - timedelta(hours=1))
        assert crowding_cue(journey, None, NOW) is None

    def test_cue_survives_json_round_trip_of_stored_reading(self) -> None:
        # The reading is stored in a JSON column, so observed_at comes back as
        # an ISO string with its offset.
        journey = self._journey(NOW - timedelta(minutes=1))
        assert isinstance(journey.crowding["observed_at"], str)
        cue = crowding_cue(journey, None, NOW)
        assert cue is not None
        assert cue.observed_at == NOW - timedelta(minutes=1)
        assert cue.model_dump(mode="json")["observed_at"] == "2026-12-03T17:29:00-05:00"

    def test_cancelled_train_gets_no_cue(self) -> None:
        journey = self._journey(NOW - timedelta(minutes=1))
        journey.is_cancelled = True
        stop = JourneyStop(station_code="MKAT", crowding_forecast="MANY_SEATS")
        assert crowding_cue(journey, stop, NOW) is None

    def test_completed_train_gets_no_cue_even_after_live_reading_ages_out(self) -> None:
        stop = JourneyStop(station_code="MKAT", crowding_forecast="MANY_SEATS")
        fresh = self._journey(NOW - timedelta(minutes=1))
        fresh.is_completed = True
        assert crowding_cue(fresh, stop, NOW) is None

        stale = self._journey(NOW - LIVE_MAX_AGE - timedelta(minutes=5))
        stale.is_completed = True
        assert crowding_cue(stale, stop, NOW) is None
