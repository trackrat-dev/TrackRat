"""Pure helpers behind the subway planned-work phantom filter (issue #2000).

Inputs are real: trip ids from MTA's supplemented bundle and planned-work
headlines served on 2026-11-28.
"""

from datetime import date, datetime

import pytest

from trackrat.collectors.subway.collector import _generate_train_id
from trackrat.models.database import ServiceAlert
from trackrat.services.departure import (
    subway_feed_train_ids,
    subway_lines_out_of_service,
    subway_trip_origin_time,
)
from trackrat.utils.time import ET

SATURDAY = date(2026, 11, 28)


@pytest.mark.parametrize(
    "train_id, expected",
    [
        # Supplement trip (service L0S5), 077500 = 775.00 min = 12:55.
        ("SC-L0S5-1-3038-S91_077500_1..N03X053", datetime(2026, 11, 28, 12, 55)),
        # Base-pick trip with fractional minutes: 111450 = 1114.5 min.
        (
            "S7-AFA26GEN-7038-Saturday-00_111450_7..S",
            datetime(2026, 11, 28, 18, 34, 30),
        ),
        # Past midnight: 148800 = 24:48 on the service day.
        ("S7-XL0S3-7-3026-S300_148800_7..N35R", datetime(2026, 11, 29, 0, 48)),
        # Negative: left before the service day's midnight.
        ("S1-AFA26GEN-1038-Saturday-00_-00100_1..S03R", datetime(2026, 11, 27, 23, 59)),
    ],
)
def test_origin_time_is_read_from_the_trip_id(train_id, expected):
    origin = subway_trip_origin_time(train_id, SATURDAY)
    print(f"{train_id} -> {origin}")
    assert origin == ET.localize(expected)


def test_origin_time_is_none_without_an_nyct_key():
    """A row without MTA's key is never judged as started."""
    assert subway_trip_origin_time("SC-unknown", SATURDAY) is None


@pytest.mark.parametrize(
    "train_id, line, full_key, short_key",
    [
        # Tonight's Coney Island-bound D skipping Fort Hamilton Pkwy is listed
        # as "121750_D..S": the static trip without its path suffix.
        (
            "SD-L0S5-D-2042-S21_121750_D..S07R",
            "D",
            "121750_D..S07R",
            "121750_D..S",
        ),
        # A key that already lacks the suffix has no shorter form.
        ("S7-AFA26GEN-7038-Saturday-00_111450_7..S", "7", "111450_7..S", None),
        # Single-dot shuttle keys carry no ".." direction marker to cut at.
        ("SS-AFA26GEN-GS013-Saturday-00_036000_GS.N01R", "GS", "036000_GS.N01R", None),
    ],
)
def test_feed_train_ids_match_the_collector(train_id, line, full_key, short_key):
    """The ids must be the ones the subway collector gives the feed's trip."""
    full_id, short_id = subway_feed_train_ids(train_id, line)
    print(f"{train_id} [{line}] -> full={full_id} short={short_id}")
    assert full_id == _generate_train_id(full_key, line)
    assert short_id == (_generate_train_id(short_key, line) if short_key else None)


def test_feed_train_ids_are_none_without_an_nyct_key():
    """A row without MTA's key can never be matched to a live trip."""
    assert subway_feed_train_ids("SC-unknown", "C") == (None, None)


def _alert(header: str, routes: list[str]) -> ServiceAlert:
    return ServiceAlert(header_text=header, affected_route_ids=routes)


@pytest.mark.parametrize(
    "header, routes, expected",
    [
        # The [J] is the alternative, not suspended.
        (
            "[M] is suspended - Take the [J] and free shuttle buses instead",
            ["M"],
            {"M"},
        ),
        (
            "In Southeast Queens, [H] Rockaway Park Shuttle is replaced by free "
            "shuttle buses",
            ["H"],
            {"H"},
        ),
        ("Overnight [3] is suspended", ["3"], {"3"}),
        ("[C] is suspended - take [A][F]", ["C"], {"C"}),
        # Segments, reroutes, skips and frequency changes are not whole-line.
        ("No [G] between Hoyt-Schermerhorn Sts and Church Av", ["G"], set()),
        ("[A] is suspended between 168 St and 207 St", ["A"], set()),
        (
            "In Brooklyn and Manhattan, [C] service is rerouted via [D] and [F]",
            ["C"],
            set(),
        ),
        ("Downtown [1] skips 125 St", ["1"], set()),
        # A direction is not the whole line: the other one still runs.
        ("Southbound [Q] is suspended", ["Q"], set()),
        ("Manhattan-bound [J] is suspended - take [M] instead", ["J"], set()),
        ("Downtown [1] is suspended overnight", ["1"], set()),
        (
            "Coney Island-bound [D] is replaced by free shuttle buses",
            ["D"],
            set(),
        ),
        # ...but a direction naming an earlier line does not qualify the next.
        ("Take Uptown [A] trains. [C] is suspended", ["A", "C"], {"C"}),
        ("[Q] runs every 10 minutes", ["Q"], set()),
        # The headline must name a line the alert also tags.
        (
            "[M] is suspended - Take the [J] and free shuttle buses instead",
            ["J"],
            set(),
        ),
    ],
)
def test_lines_out_of_service(header, routes, expected):
    lines = subway_lines_out_of_service(_alert(header, routes))
    print(f"{header!r} tagged {routes} -> {lines}")
    assert lines == expected


@pytest.mark.parametrize(
    "periods, epoch, expected",
    [
        ([{"start": 100, "end": 200}], 100, True),  # start is inclusive
        ([{"start": 100, "end": 200}], 200, False),  # end is exclusive
        ([{"start": 100, "end": 200}], 99, False),
        ([{"start": 100, "end": None}], 10**10, True),  # open end never closes
        ([{"start": None, "end": 200}], 150, False),  # no start: never active
        ([{"start": 0, "end": 50}, {"start": 100, "end": 200}], 150, True),
        ([], 150, False),
        (None, 150, False),
    ],
)
def test_service_alert_is_active_at(periods, epoch, expected):
    alert = ServiceAlert(active_periods=periods)
    print(f"periods={periods} epoch={epoch} -> {alert.is_active_at(epoch)}")
    assert alert.is_active_at(epoch) is expected
