"""Tests for the TrainTime crowding collector (collectors/traintime.py).

Runs are real TrainTime board entries (tests/fixtures/traintime/runs.json),
captured 2026-12-03/04 with their unused ``location`` / ``status`` / ``events``
blocks removed. The collect() tests run against real PostgreSQL.
"""

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from trackrat.collectors.traintime import (
    BOARDS,
    TrainTimeCollector,
    apply_run,
    apply_stop_forecasts,
    car_levels,
    fetch_runs,
    match_journeys,
    unknown_ratings,
)
from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.settings import get_settings
from trackrat.utils.time import ET

RUNS: dict[str, dict[str, Any]] = json.loads(
    (Path(__file__).parents[2] / "fixtures" / "traintime" / "runs.json").read_text()
)


def _run(name: str) -> dict[str, Any]:
    return json.loads(json.dumps(RUNS[name]))  # a copy each test may edit


def _et(hour: int, minute: int, second: int = 0) -> datetime:
    return ET.localize(datetime(2026, 12, 4, hour, minute, second))


def _passenger_cars(run: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        car
        for car in run["consist"]["cars"]
        if car.get("revenue") and not car.get("locomotive")
    ]


# LIRR 1978 left Penn Station 20:21 for Ronkonkoma; its 20:32 reading has the
# front cars FEW_SEATS and the rear three EMPTY.
LIRR_1978_LEVELS = [
    "FEW_SEATS",
    "MANY_SEATS",
    "FEW_SEATS",
    "FEW_SEATS",
    "MANY_SEATS",
    "MANY_SEATS",
    "MANY_SEATS",
    "EMPTY",
    "EMPTY",
    "EMPTY",
]


class _Journey:
    """The journey columns apply_run and match_journeys read, like a Row."""

    def __init__(self, **values: Any) -> None:
        self.id = values.get("id", 1)
        self.train_id = values.get("train_id")
        self.data_source = values.get("data_source", "LIRR")
        self.scheduled_departure = values.get("scheduled_departure")
        self.scheduled_arrival = values.get("scheduled_arrival")
        self.car_count = values.get("car_count")
        self.crowding = values.get("crowding")


class TestFetchRuns:
    async def test_merges_boards_skips_a_failed_one_and_sends_plain_headers(
        self,
    ) -> None:
        # Penn Station and Jamaica both list LIRR 1978; Grand Central fails.
        boards = {
            "NYK": [RUNS["lirr_1978"], RUNS["lirr_20"]],
            "JAM": [RUNS["lirr_1978"]],
        }
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            board = request.url.path.rsplit("/", 1)[-1]
            if board not in boards:
                return httpx.Response(503)
            return httpx.Response(200, json=boards[board])

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            runs, bytes_read = await fetch_runs(client)

        ids = sorted(run["train_id"] for run in runs)
        print(f"ids={ids} bytes_read={bytes_read}")
        assert ids == ["LIRR_2026-12-04_1978", "LIRR_2026-12-04_20"]
        assert bytes_read > 0
        assert [r.url.path.rsplit("/", 1)[-1] for r in requests] == list(BOARDS)
        for request in requests:
            print(f"headers={dict(request.headers)}")
            assert request.url.params["include_passed"] == "true"
            assert request.headers["user-agent"].startswith("python-httpx/")
            assert request.headers["accept-version"] == "3.0"

    async def test_non_list_board_and_malformed_entries_do_not_abort_batch(
        self,
    ) -> None:
        # 0NY returns an error dict instead of a list; NYK mixes bad entries with a valid run.
        boards: dict[str, Any] = {
            "0NY": {"error": "temporarily unavailable"},
            "NYK": [None, "not-a-dict", {"railroad": "LIRR"}, RUNS["lirr_1978"]],
            "JAM": [RUNS["lirr_20"]],
        }

        def handler(request: httpx.Request) -> httpx.Response:
            board = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(200, json=boards[board])

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            runs, _ = await fetch_runs(client)

        ids = sorted(run["train_id"] for run in runs)
        print(f"ids={ids}")
        assert ids == ["LIRR_2026-12-04_1978", "LIRR_2026-12-04_20"]


class TestUnknownRatings:
    def test_real_boards_use_only_known_ratings(self) -> None:
        assert unknown_ratings(list(RUNS.values())) == []

    def test_new_rating_name_is_reported_once(self) -> None:
        run = _run("lirr_1978")
        run["consist"]["occupancy"] = "CRUSH"
        _passenger_cars(run)[0]["loading"] = "CRUSH"
        run["details"]["stops"][1]["occupancy"] = "SARDINES"
        assert unknown_ratings([run, _run("mnr_1582")]) == ["CRUSH", "SARDINES"]

    def test_malformed_runs_do_not_crash_unknown_ratings(self) -> None:
        bad_runs: list[Any] = [
            "not-a-dict",
            {"consist": None, "details": None},
            {"consist": {"cars": [None, {"loading": 123}]}, "details": {"stops": None}},
        ]
        assert unknown_ratings(bad_runs) == []


class TestMatchJourneys:
    def test_matches_by_origin_time_and_counts_unmatched(self) -> None:
        journeys = [
            _Journey(
                id=1, scheduled_departure=_et(20, 21), scheduled_arrival=_et(21, 42)
            ),
            # A Metro-North train at the same minute is not a candidate.
            _Journey(id=2, data_source="MNR", scheduled_departure=_et(20, 21)),
        ]
        matched, outcomes = match_journeys(
            [_run("lirr_1978"), _run("mnr_1582")], journeys
        )
        print(f"matched={ {k: v['train_id'] for k, v in matched.items()} } {outcomes}")
        assert {k: v["train_num"] for k, v in matched.items()} == {1: "1978"}
        assert outcomes == {"LIRR_matched": 1, "MNR_unmatched": 1}

    def test_origin_within_a_minute_still_matches(self) -> None:
        journeys = [_Journey(scheduled_departure=_et(20, 22))]
        matched, _ = match_journeys([_run("lirr_1978")], journeys)
        assert list(matched) == [1]

    def test_terminal_arrival_breaks_a_tie_at_the_origin(self) -> None:
        # Two Grand Central departures at 20:07: only one reaches New Haven 22:06.
        journeys = [
            _Journey(
                id=7,
                data_source="MNR",
                scheduled_departure=_et(20, 7),
                scheduled_arrival=_et(21, 5),
            ),
            _Journey(
                id=8,
                data_source="MNR",
                scheduled_departure=_et(20, 7),
                scheduled_arrival=_et(22, 6),
            ),
        ]
        matched, outcomes = match_journeys([_run("mnr_1582")], journeys)
        print(f"matched={list(matched)} {outcomes}")
        assert list(matched) == [8]
        assert outcomes == {"MNR_matched": 1}

    def test_unresolved_tie_matches_nothing(self) -> None:
        journeys = [
            _Journey(
                id=7,
                data_source="MNR",
                scheduled_departure=_et(20, 7),
                scheduled_arrival=_et(22, 6),
            ),
            _Journey(
                id=8,
                data_source="MNR",
                scheduled_departure=_et(20, 7),
                scheduled_arrival=_et(22, 6),
            ),
        ]
        matched, outcomes = match_journeys([_run("mnr_1582")], journeys)
        assert matched == {}
        assert outcomes == {"MNR_ambiguous": 1}

    def test_train_number_settles_trains_a_minute_apart(self) -> None:
        # Staging, 2026-12-05: M8819 (GCT 10:56 -> 12:58) and M3527 (10:57 ->
        # 12:57) each fit both runs' times, so neither got crowding. Here 1582
        # (20:07 -> 22:06) and 1584 (20:08 -> 22:05) are the same shape.
        run_1582 = _run("mnr_1582")
        run_1584 = _run("mnr_1582")
        run_1584["train_id"] = "MNR_2026-12-04_1584"
        run_1584["train_num"] = "1584"
        run_1584["details"]["stops"][0]["sched_time"] = int(_et(20, 8).timestamp())
        run_1584["details"]["stops"][-1]["sched_time"] = int(_et(22, 5).timestamp())
        journeys = [
            _Journey(
                id=8,
                train_id="M1582",
                data_source="MNR",
                scheduled_departure=_et(20, 7),
                scheduled_arrival=_et(22, 6),
            ),
            _Journey(
                id=9,
                train_id="M1584",
                data_source="MNR",
                scheduled_departure=_et(20, 8),
                scheduled_arrival=_et(22, 5),
            ),
        ]
        matched, outcomes = match_journeys([run_1582, run_1584], journeys)
        print(f"matched={ {k: v['train_num'] for k, v in matched.items()} } {outcomes}")
        assert {k: v["train_num"] for k, v in matched.items()} == {
            8: "1582",
            9: "1584",
        }
        assert outcomes == {"MNR_matched": 2}

    def test_train_number_outranks_a_known_terminal_arrival(self) -> None:
        # 1582's own journey has no terminal arrival yet; the other train's does.
        journeys = [
            _Journey(
                id=8,
                train_id="M1582",
                data_source="MNR",
                scheduled_departure=_et(20, 7),
            ),
            _Journey(
                id=9,
                train_id="M1584",
                data_source="MNR",
                scheduled_departure=_et(20, 8),
                scheduled_arrival=_et(22, 6),
            ),
        ]
        matched, outcomes = match_journeys([_run("mnr_1582")], journeys)
        print(f"matched={list(matched)} {outcomes}")
        assert list(matched) == [8]
        assert outcomes == {"MNR_matched": 1}

    def test_adjacent_departure_with_different_arrival_does_not_overwrite_match(
        self,
    ) -> None:
        # Train A (20:07 -> 22:06) is in train_journeys; Train B (20:08 -> 20:55)
        # is not yet in train_journeys. Train B is 60s from Train A's origin, so
        # checking scheduled_arrival even on a single candidate prevents Train B
        # from stealing/overwriting Journey A.
        run_a = _run("mnr_1582")
        run_b = _run("mnr_1582")
        run_b["train_id"] = "MNR_2026-12-04_9999"
        run_b["train_num"] = "9999"
        run_b["details"]["stops"][0]["sched_time"] = int(_et(20, 8).timestamp())
        run_b["details"]["stops"][-1]["sched_time"] = int(_et(20, 55).timestamp())

        journeys = [
            _Journey(
                id=8,
                data_source="MNR",
                scheduled_departure=_et(20, 7),
                scheduled_arrival=_et(22, 6),
            )
        ]
        matched, outcomes = match_journeys([run_a, run_b], journeys)
        print(f"matched={ {k: v['train_num'] for k, v in matched.items()} } {outcomes}")
        assert {k: v["train_num"] for k, v in matched.items()} == {8: "1582"}
        assert outcomes == {"MNR_matched": 1, "MNR_unmatched": 1}

    def test_two_runs_claiming_same_journey_are_both_dropped_as_ambiguous(
        self,
    ) -> None:
        run_a = _run("mnr_1582")
        run_b = _run("mnr_1582")
        run_b["train_id"] = "MNR_2026-12-04_9999"
        run_b["train_num"] = "9999"
        run_b["details"]["stops"][0]["sched_time"] = int(_et(20, 8).timestamp())

        # Journey lacks scheduled_arrival, so both 20:07 and 20:08 runs match it.
        journeys = [
            _Journey(
                id=8,
                data_source="MNR",
                scheduled_departure=_et(20, 7),
                scheduled_arrival=None,
            )
        ]
        matched, outcomes = match_journeys([run_a, run_b], journeys)
        print(f"matched={matched} {outcomes}")
        assert matched == {}
        assert outcomes == {"MNR_ambiguous": 2}

    def test_completed_run_does_not_claim_same_minute_opposite_direction_train(
        self,
    ) -> None:
        # Staging, 2026-12-08 (#2158): L769 (HEM 19:52 -> GCT 20:46) completed
        # and dropped from candidates while still on the board; L780 (GCT 19:52
        # -> HEM 20:45) kept the same minutes. 769 must not claim L780 and
        # trigger the collision guard against 780.
        run_769 = _run("lirr_1978")
        run_769["train_id"] = "LIRR_2026-12-04_769"
        run_769["train_num"] = "769"
        run_769["details"]["stops"][0]["sched_time"] = int(_et(19, 52).timestamp())
        run_769["details"]["stops"][-1]["sched_time"] = int(_et(20, 46).timestamp())

        run_780 = _run("lirr_1978")
        run_780["train_id"] = "LIRR_2026-12-04_780"
        run_780["train_num"] = "780"
        run_780["details"]["stops"][0]["sched_time"] = int(_et(19, 52).timestamp())
        run_780["details"]["stops"][-1]["sched_time"] = int(_et(20, 45).timestamp())

        # L769 is completed so only L780 is in candidates.
        journeys = [
            _Journey(
                id=80,
                train_id="L780",
                data_source="LIRR",
                scheduled_departure=_et(19, 52),
                scheduled_arrival=_et(20, 45),
            )
        ]
        matched, outcomes = match_journeys([run_769, run_780], journeys)
        print(f"matched={ {k: v['train_num'] for k, v in matched.items()} } {outcomes}")
        assert {k: v["train_num"] for k, v in matched.items()} == {80: "780"}
        assert outcomes == {"LIRR_matched": 1, "LIRR_unmatched": 1}

    def test_run_alone_does_not_claim_journey_with_different_train_id(self) -> None:
        # Even without 780 on the board, 769 must not silently write onto L780.
        run_769 = _run("lirr_1978")
        run_769["train_id"] = "LIRR_2026-12-04_769"
        run_769["train_num"] = "769"
        run_769["details"]["stops"][0]["sched_time"] = int(_et(19, 52).timestamp())
        run_769["details"]["stops"][-1]["sched_time"] = int(_et(20, 46).timestamp())

        journeys = [
            _Journey(
                id=80,
                train_id="L780",
                data_source="LIRR",
                scheduled_departure=_et(19, 52),
                scheduled_arrival=_et(20, 45),
            )
        ]
        matched, outcomes = match_journeys([run_769], journeys)
        print(f"matched={matched} {outcomes}")
        assert matched == {}
        assert outcomes == {"LIRR_unmatched": 1}

    def test_missing_train_num_falls_back_to_time_matching(self) -> None:
        run = _run("lirr_1978")
        run.pop("train_num", None)
        journeys = [
            _Journey(
                id=1,
                train_id="L1978",
                scheduled_departure=_et(20, 21),
                scheduled_arrival=_et(21, 42),
            )
        ]
        matched, outcomes = match_journeys([run], journeys)
        print(f"matched={list(matched)} {outcomes}")
        assert list(matched) == [1]
        assert outcomes == {"LIRR_matched": 1}

    def test_same_train_id_outside_time_tolerance_does_not_match(self) -> None:
        journeys = [
            _Journey(
                id=1,
                train_id="L1978",
                scheduled_departure=_et(20, 25),
                scheduled_arrival=_et(21, 42),
            )
        ]
        matched, outcomes = match_journeys([_run("lirr_1978")], journeys)
        print(f"matched={matched} {outcomes}")
        assert matched == {}
        assert outcomes == {"LIRR_unmatched": 1}

    def test_malformed_run_is_skipped_without_affecting_valid_runs(self) -> None:
        bad_runs: list[Any] = [
            {"train_id": "BAD_1", "railroad": "LIRR", "details": None},
            {
                "train_id": "BAD_2",
                "railroad": "LIRR",
                "details": {"stops": [{"code": "NYK"}, {"code": "RON"}]},
            },
        ]
        journeys = [
            _Journey(
                id=1, scheduled_departure=_et(20, 21), scheduled_arrival=_et(21, 42)
            )
        ]
        matched, outcomes = match_journeys([*bad_runs, _run("lirr_1978")], journeys)
        assert list(matched) == [1]
        assert outcomes == {"LIRR_matched": 1}


class TestCarLevels:
    def test_first_reading_sets_the_order(self) -> None:
        cars = _passenger_cars(_run("lirr_1978"))
        levels, order = car_levels(cars, None)
        print(f"levels={levels} order={order}")
        assert levels == LIRR_1978_LEVELS
        assert order == [car["number"] for car in cars]

    def test_locomotives_and_cab_cars_are_left_out(self) -> None:
        # LIRR 20 is diesel: two locomotives (518, 509) around 8 coaches.
        levels, order = car_levels(_run("lirr_20")["consist"]["cars"], None)
        print(f"levels={levels} order={order}")
        assert levels == ["EMPTY"] * 8
        assert 518 not in order and 509 not in order

    def test_reversed_list_is_turned_back_to_the_first_order(self) -> None:
        cars = _passenger_cars(_run("lirr_1978"))
        _, order = car_levels(cars, None)
        levels, kept = car_levels(cars[::-1], order)
        print(f"levels={levels}")
        assert levels == LIRR_1978_LEVELS
        assert kept == order

    def test_real_reversal_keeps_the_first_order(self) -> None:
        _, order = car_levels(_passenger_cars(_run("mnr_643_first")), None)
        levels, kept = car_levels(_passenger_cars(_run("mnr_643_reversed")), order)
        print(f"first={order} kept={kept}")
        assert kept == order == [4043, 4042, 4092, 4093, 4307, 4306]
        assert levels == ["EMPTY"] * 6

    def test_swapped_pairs_give_no_levels(self) -> None:
        # Train 657's cars 4250/4251 and 4064/4065 traded places mid-run.
        _, order = car_levels(_passenger_cars(_run("mnr_657_first")), None)
        levels, kept = car_levels(_passenger_cars(_run("mnr_657_pairs_swapped")), order)
        print(f"levels={levels} kept={kept}")
        assert levels is None
        assert kept == order

    def test_different_cars_start_a_new_order(self) -> None:
        _, order = car_levels(_passenger_cars(_run("mnr_657_first")), None)
        cars = _passenger_cars(_run("mnr_643_first"))
        levels, new_order = car_levels(cars, order)
        assert levels == ["EMPTY"] * 6
        assert new_order == [car["number"] for car in cars]

    def test_a_car_without_data_gives_no_levels(self) -> None:
        cars = _passenger_cars(_run("mnr_663"))
        levels, order = car_levels(cars, None)
        assert levels is None
        assert order == [car["number"] for car in cars]

    def test_transient_empty_cars_preserves_existing_car_order(self) -> None:
        existing_order = [4043, 4042, 4092, 4093]
        levels, kept = car_levels([], existing_order)
        assert levels is None
        assert kept == existing_order

        # Also preserves order when a car entry is malformed (missing number).
        levels_bad, kept_bad = car_levels(
            [{"revenue": True, "loading": "EMPTY"}], existing_order
        )
        assert levels_bad is None
        assert kept_bad == existing_order


class TestApplyRun:
    def test_new_journey_gets_car_count_and_live_reading(self) -> None:
        values = apply_run(_Journey(), _run("lirr_1978"))
        print(f"values={values}")
        assert values["car_count"] == 10
        crowding = values["crowding"]
        assert crowding["level"] == "MANY_SEATS"
        assert crowding["quieter_section"] == "rear"
        assert crowding["observed_at"] == "2026-12-05T01:32:03+00:00"
        assert len(crowding["car_order"]) == 10

    def test_unchanged_values_are_not_returned(self) -> None:
        run = _run("lirr_1978")
        stored = apply_run(_Journey(), run)
        journey = _Journey(car_count=stored["car_count"], crowding=stored["crowding"])
        assert apply_run(journey, run) == {}

    def test_older_reading_does_not_replace_a_newer_one(self) -> None:
        run = _run("lirr_1978")
        stored = apply_run(_Journey(), run)["crowding"]
        run["consist"]["occupancy_timestamp"] -= 60
        run["consist"]["occupancy"] = "FULL"
        assert apply_run(_Journey(car_count=10, crowding=stored), run) == {}

    def test_run_without_a_reading_gives_only_the_car_count(self) -> None:
        assert apply_run(_Journey(), _run("mnr_663")) == {"car_count": 8}


class TestApplyStopForecasts:
    def test_forecasts_land_on_stops_with_the_same_scheduled_time(self) -> None:
        stops = [
            # Penn Station GTFS departure is 20:22, 60s after details.stops[0] (20:21).
            JourneyStop(station_code="NY", scheduled_departure=_et(20, 22)),
            JourneyStop(station_code="WDD", scheduled_arrival=_et(20, 33)),
            JourneyStop(station_code="MIN", scheduled_departure=_et(20, 58, 20)),
            # Ronkonkoma's forecast is NO_DATA, so it stays empty.
            JourneyStop(station_code="RON", scheduled_arrival=_et(21, 42)),
            # 20:40 matches no TrainTime stop.
            JourneyStop(station_code="XXX", scheduled_departure=_et(20, 40)),
        ]
        count = apply_stop_forecasts(stops, _run("lirr_1978"))
        forecasts = {stop.station_code: stop.crowding_forecast for stop in stops}
        print(f"count={count} forecasts={forecasts}")
        assert forecasts == {
            "NY": "MANY_SEATS",
            "WDD": "MANY_SEATS",
            "MIN": "EMPTY",
            "RON": None,
            "XXX": None,
        }
        assert count == 3


async def _add_lirr_1978(
    session: AsyncSession,
    *,
    train_id: str = "L1978",
    is_expired: bool = False,
    is_cancelled: bool = False,
    is_completed: bool = False,
) -> TrainJourney:
    """LIRR 1978 as the GTFS-RT collector stores it: departed Penn 20:22:20."""
    journey = TrainJourney(
        train_id=train_id,
        journey_date=date(2026, 12, 4),
        data_source="LIRR",
        observation_type="OBSERVED",
        line_code="RK",
        destination="Ronkonkoma",
        origin_station_code="NY",
        terminal_station_code="RON",
        scheduled_departure=_et(20, 21),
        scheduled_arrival=_et(21, 42),
        is_expired=is_expired,
        is_cancelled=is_cancelled,
        is_completed=is_completed,
    )
    session.add(journey)
    for sequence, (code, scheduled, departed) in enumerate(
        [
            ("NY", _et(20, 21), _et(20, 22, 20)),
            ("WDD", _et(20, 33), None),
            ("JAM", _et(20, 44), None),
            ("MIN", _et(20, 58), None),
        ]
    ):
        journey.stops.append(
            JourneyStop(
                station_code=code,
                station_name=code,
                stop_sequence=sequence,
                scheduled_departure=scheduled,
                scheduled_arrival=scheduled,
                actual_departure=departed,
            )
        )
    await session.commit()
    return journey


class TestCollect:
    async def test_stores_crowding_on_the_matching_journey(
        self, db_session: AsyncSession
    ) -> None:
        journey_id = (await _add_lirr_1978(db_session)).id
        runs = [_run("lirr_1978"), _run("mnr_1582")]

        stats = await TrainTimeCollector().collect(db_session, runs)
        print(f"stats={stats}")
        assert stats == {
            "runs": 2,
            "unknown_ratings": [],
            "LIRR_matched": 1,
            "MNR_unmatched": 1,
            "changed_journeys": 1,
            "new_live_readings": 1,
            "stop_forecasts": 4,
        }

        db_session.expire_all()
        stored = await db_session.get(TrainJourney, journey_id)
        assert stored is not None
        print(f"car_count={stored.car_count} crowding={stored.crowding}")
        assert stored.car_count == 10
        assert stored.crowding["level"] == "MANY_SEATS"
        assert stored.crowding["quieter_section"] == "rear"
        stops = {
            stop.station_code: (stop.crowding_forecast, stop.crowding_observed)
            for stop in await db_session.scalars(
                select(JourneyStop).where(JourneyStop.journey_id == journey_id)
            )
        }
        print(f"stops={stops}")
        # The 20:32 reading came after leaving Penn, before reaching Woodside.
        assert stops == {
            "NY": ("MANY_SEATS", "MANY_SEATS"),
            "WDD": ("MANY_SEATS", None),
            "JAM": ("MANY_SEATS", None),
            "MIN": ("EMPTY", None),
        }

    async def test_repeat_poll_changes_nothing(self, db_session: AsyncSession) -> None:
        await _add_lirr_1978(db_session)
        await TrainTimeCollector().collect(db_session, [_run("lirr_1978")])
        stats = await TrainTimeCollector().collect(db_session, [_run("lirr_1978")])
        print(f"stats={stats}")
        assert stats["changed_journeys"] == 0
        assert stats["new_live_readings"] == 0

    async def test_disabled_source_is_skipped(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        journey_id = (await _add_lirr_1978(db_session)).id
        monkeypatch.setenv("TRACKRAT_DISABLED_DATA_SOURCES", "LIRR")
        get_settings.cache_clear()
        try:
            stats = await TrainTimeCollector().collect(db_session, [_run("lirr_1978")])
        finally:
            monkeypatch.delenv("TRACKRAT_DISABLED_DATA_SOURCES")
            get_settings.cache_clear()
        print(f"stats={stats}")
        assert stats == {"runs": 0, "unknown_ratings": []}
        db_session.expire_all()
        stored = await db_session.get(TrainJourney, journey_id)
        assert stored is not None and stored.crowding is None

    async def test_traintime_disable_flag_skips_collection(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        journey_id = (await _add_lirr_1978(db_session)).id
        monkeypatch.setenv("TRACKRAT_DISABLED_DATA_SOURCES", "TRAINTIME")
        get_settings.cache_clear()
        try:
            stats = await TrainTimeCollector().collect(db_session, [_run("lirr_1978")])
        finally:
            monkeypatch.delenv("TRACKRAT_DISABLED_DATA_SOURCES")
            get_settings.cache_clear()
        assert stats == {"runs": 0, "unknown_ratings": []}
        db_session.expire_all()
        stored = await db_session.get(TrainJourney, journey_id)
        assert stored is not None and stored.crowding is None

    async def test_expired_cancelled_and_completed_journeys_are_excluded(
        self, db_session: AsyncSession
    ) -> None:
        active_id = (await _add_lirr_1978(db_session, train_id="L1978")).id
        expired_id = (
            await _add_lirr_1978(db_session, train_id="L1978_EXP", is_expired=True)
        ).id
        cancelled_id = (
            await _add_lirr_1978(db_session, train_id="L1978_CANC", is_cancelled=True)
        ).id
        completed_id = (
            await _add_lirr_1978(db_session, train_id="L1978_DONE", is_completed=True)
        ).id

        stats = await TrainTimeCollector().collect(db_session, [_run("lirr_1978")])
        print(f"stats={stats}")
        assert stats["LIRR_matched"] == 1
        assert stats.get("LIRR_ambiguous", 0) == 0

        db_session.expire_all()
        active = await db_session.get(TrainJourney, active_id)
        assert active is not None and active.car_count == 10
        for inactive_id in (expired_id, cancelled_id, completed_id):
            inactive = await db_session.get(TrainJourney, inactive_id)
            assert inactive is not None and inactive.crowding is None

    async def test_malformed_run_does_not_abort_valid_batch(
        self, db_session: AsyncSession
    ) -> None:
        journey_id = (await _add_lirr_1978(db_session)).id
        malformed_runs: list[dict[str, Any]] = [
            {"train_id": "BAD_DATE", "railroad": "LIRR", "run_date": "not-a-date"},
            {"train_id": "NO_DETAILS", "railroad": "LIRR", "run_date": "2026-12-04"},
            {
                "train_id": "BAD_STOP_TIME",
                "railroad": "LIRR",
                "run_date": "2026-12-04",
                "details": {"stops": [{"sched_time": "nope"}]},
            },
        ]
        stats = await TrainTimeCollector().collect(
            db_session, [*malformed_runs, _run("lirr_1978")]
        )
        print(f"stats={stats}")
        assert stats["LIRR_matched"] == 1
        assert stats["changed_journeys"] == 1
        db_session.expire_all()
        stored = await db_session.get(TrainJourney, journey_id)
        assert stored is not None and stored.car_count == 10

    async def test_completed_same_minute_train_does_not_block_active_train(
        self, db_session: AsyncSession
    ) -> None:
        active_id = (await _add_lirr_1978(db_session, train_id="L1978")).id
        completed_id = (
            await _add_lirr_1978(db_session, train_id="L1979", is_completed=True)
        ).id

        run_1978 = _run("lirr_1978")
        run_1979 = _run("lirr_1978")
        run_1979["train_id"] = "LIRR_2026-12-04_1979"
        run_1979["train_num"] = "1979"

        stats = await TrainTimeCollector().collect(db_session, [run_1979, run_1978])
        print(f"stats={stats}")
        assert stats["LIRR_matched"] == 1
        assert stats["LIRR_unmatched"] == 1
        assert stats.get("LIRR_ambiguous", 0) == 0

        db_session.expire_all()
        active = await db_session.get(TrainJourney, active_id)
        completed = await db_session.get(TrainJourney, completed_id)
        assert active is not None and active.car_count == 10
        assert active.crowding is not None
        assert completed is not None and completed.crowding is None

    async def test_reading_from_another_day_matches_nothing(
        self, db_session: AsyncSession
    ) -> None:
        await _add_lirr_1978(db_session)
        run = _run("lirr_1978")
        for stop in run["details"]["stops"]:
            stop["sched_time"] += int(timedelta(days=1).total_seconds())
        stats = await TrainTimeCollector().collect(db_session, [run])
        print(f"stats={stats}")
        assert stats["LIRR_unmatched"] == 1
        assert stats["changed_journeys"] == 0
