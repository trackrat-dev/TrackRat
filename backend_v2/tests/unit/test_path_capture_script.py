"""Unit tests for the repo-root ``scripts/path-capture.py`` capture tool (issue #2005).

The script polls RidePATH and TrackRat side by side to find out why the second
upcoming PATH train goes missing around 08:20 ET on weekdays. It has a
hyphenated filename outside the package, so it is loaded by file path via
``importlib``. RidePATH payloads below use the live API's exact field layout
(captured 2026-11-28) and go through the collector's real parser.
"""

import importlib.util
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest

from trackrat.utils.time import ET, now_et

_SCRIPT_PATH = Path(__file__).resolve().parents[3] / "scripts" / "path-capture.py"

# Nothing listens on the discard port, so requests fail for real, without a fake.
_REFUSED_URL = "http://127.0.0.1:9"


@pytest.fixture(scope="module")
def capture():
    """Load scripts/path-capture.py as an importable module."""
    assert _SCRIPT_PATH.exists(), f"missing script: {_SCRIPT_PATH}"
    spec = importlib.util.spec_from_file_location("path_capture", _SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _message(head_sign, seconds, color, last_updated):
    return {
        "target": "",
        "secondsToArrival": str(seconds),
        "arrivalTimeMessage": f"{seconds // 60} min",
        "lineColor": color,
        "headSign": head_sign,
        "lastUpdated": last_updated.isoformat(),
    }


def _ridepath_body(last_updated):
    """Hoboken lists both of its lines ToNY; JSQ lists 33rd St and WTC trains."""
    return {
        "results": [
            {
                "consideredStation": "HOB",
                "destinations": [
                    {
                        "label": "ToNY",
                        "messages": [
                            _message("33rd Street", 380, "4D92FB", last_updated),
                            _message("World Trade Center", 920, "65C100", last_updated),
                            _message("World Trade Center", 120, "65C100", last_updated),
                        ],
                    }
                ],
            },
            {
                "consideredStation": "JSQ",
                "destinations": [
                    {
                        "label": "ToNY",
                        "messages": [
                            _message("33rd Street", 45, "FF9900", last_updated),
                            _message("World Trade Center", 807, "D93A30", last_updated),
                        ],
                    }
                ],
            },
        ]
    }


def _departure(train_id, observation, scheduled, updated=None, actual=None):
    return {
        "train_id": train_id,
        "observation_type": observation,
        "departure": {
            "scheduled_time": scheduled.isoformat(),
            "updated_time": updated.isoformat() if updated else None,
            "actual_time": actual.isoformat() if actual else None,
        },
    }


def test_all_path_line_codes_names_every_path_line(capture):
    codes = capture.all_path_line_codes().split(",")
    print(f"PATH line codes: {codes}")
    # Both the collector's line names and the GTFS route ids must be present,
    # or the cache-bypassing request would drop real-time or timetable rows.
    for code in ("HOB-WTC", "860", "JSQ-33", "861", "JSQ-33H", "NWK-WTC", "HOB-33"):
        assert code in codes, f"{code} missing from {codes}"
    assert codes == sorted(set(codes)), "codes must be unique and sorted"


def test_capture_window_resolves_on_the_et_date(capture):
    # 13:05 UTC is 08:05 ET on a November weekday.
    now = datetime.fromisoformat("2026-11-23T13:05:00+00:00")
    start, end = capture.capture_window("08:10", "08:35", now)
    print(f"window: {start.isoformat()} .. {end.isoformat()}")
    assert start == ET.localize(datetime(2026, 11, 23, 8, 10))
    assert end == ET.localize(datetime(2026, 11, 23, 8, 35))


def test_capture_window_rejects_end_before_start(capture):
    with pytest.raises(ValueError, match="must be after"):
        capture.capture_window("08:35", "08:10", now_et())


def test_origin_trains_keeps_only_the_requested_line(capture):
    from trackrat.collectors.path.ridepath_client import RidePathClient

    last_updated = now_et().replace(microsecond=0)
    arrivals = RidePathClient()._parse_response(_ridepath_body(last_updated))
    trains = capture.origin_trains(arrivals, "PHO", "PWC")
    print(f"PHO->PWC: {[t.isoformat() for t in trains]}")
    # The 33rd Street train at Hoboken is a different line and must not count.
    assert trains == [
        last_updated + timedelta(seconds=120),
        last_updated + timedelta(seconds=920),
    ]
    assert capture.origin_trains(arrivals, "PJS", "P33") == [
        last_updated + timedelta(seconds=45)
    ]
    assert capture.origin_trains(arrivals, "P33", "PJS") == []


def test_trackrat_trains_uses_ground_truth_time_precedence(capture):
    base = ET.localize(datetime(2026, 11, 23, 8, 20))
    body = {
        "departures": [
            _departure("t_gtfs", "SCHEDULED", base + timedelta(minutes=12)),
            _departure(
                "PATH_A", "OBSERVED", base, updated=base + timedelta(seconds=20)
            ),
            _departure(
                "PATH_B",
                "OBSERVED",
                base - timedelta(minutes=6),
                updated=base - timedelta(minutes=6),
                actual=base - timedelta(minutes=2),
            ),
        ]
    }
    rows = capture.trackrat_trains(body)
    for row in rows:
        print(row)
    assert rows == [
        (base - timedelta(minutes=2), "OBSERVED", "PATH_B"),  # actual wins
        (base + timedelta(seconds=20), "OBSERVED", "PATH_A"),  # then updated
        (base + timedelta(minutes=12), "SCHEDULED", "t_gtfs"),  # then scheduled
    ]
    assert capture.trackrat_trains({"error": "boom"}) == []


def test_unmatched_trains_is_one_to_one(capture):
    base = ET.localize(datetime(2026, 11, 23, 8, 20))
    ridepath = [base, base + timedelta(minutes=1)]
    # One TrackRat row within tolerance of both RidePATH trains can claim only one.
    missing = capture.unmatched_trains(ridepath, [base + timedelta(seconds=30)], 2.0)
    print(f"missing: {missing}")
    assert len(missing) == 1
    # The #2005 shape: the 08:26 train has nothing within 2 minutes.
    missing = capture.unmatched_trains(
        [base, base + timedelta(minutes=6)], [base, base + timedelta(minutes=12)], 2.0
    )
    assert missing == [base + timedelta(minutes=6)]


def test_summarize_flags_the_missing_second_train(capture):
    last_updated = now_et().replace(microsecond=0)
    first = last_updated + timedelta(seconds=120)
    body = {"departures": [_departure("PATH_PHO_worldtrad_1", "OBSERVED", first)]}
    record = {
        "captured_at": last_updated.isoformat(),
        "ridepath": _ridepath_body(last_updated),
        "trackrat": {
            "PHO-PWC": {"cached": body, "uncached": body},
            "PJS-P33": {
                "cached": {"error": "x"},
                "uncached": {"error": "ConnectError: refused"},
            },
            "P33-PJS": {"cached": {"departures": []}, "uncached": {"departures": []}},
        },
    }
    lines = capture.summarize(record, 2.0)
    print("\n".join(lines))
    second = (last_updated + timedelta(seconds=920)).strftime("%H:%M:%S")
    assert f"  PHO-PWC MISSING from TrackRat: {second}" in lines
    assert any("PATH_PHO_worldtrad_1" in line for line in lines)
    assert "  PJS-P33 TrackRat error: ConnectError: refused" in lines
    assert not any(line.startswith("  P33-PJS MISSING") for line in lines)


def test_summarize_reports_a_ridepath_failure(capture):
    record = {
        "captured_at": "t",
        "ridepath": {"error": "ConnectTimeout: "},
        "trackrat": {},
    }
    assert capture.summarize(record, 2.0) == [
        "=== t ===",
        "  RidePATH error: ConnectTimeout: ",
    ]


def test_fetch_json_records_a_failure_instead_of_raising(capture):
    with httpx.Client(timeout=2) as client:
        result = capture.fetch_json(client, f"{_REFUSED_URL}/api/v2/trains/departures")
    print(result)
    assert list(result) == ["error"]
    assert result["error"].startswith("ConnectError")


def test_poll_records_every_route_in_both_variants(capture):
    with httpx.Client(timeout=5) as client:
        record = capture.poll(client, _REFUSED_URL, capture.all_path_line_codes())
    print({k: v for k, v in record.items() if k != "ridepath"})
    assert datetime.fromisoformat(record["captured_at"]).tzinfo is not None
    # RidePATH is the real public API: a body when reachable, an error otherwise.
    assert "results" in record["ridepath"] or "error" in record["ridepath"]
    assert set(record["trackrat"]) == {"PHO-PWC", "PJS-P33", "P33-PJS"}
    for variants in record["trackrat"].values():
        assert set(variants) == {"cached", "uncached"}
        assert all("error" in body for body in variants.values())
