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
    subway_lines_closing_stops,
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


def _alert(
    header: str, routes: list[str], stop_ids: list[str] | None = None
) -> ServiceAlert:
    return ServiceAlert(
        header_text=header,
        affected_route_ids=routes,
        affected_stop_ids=stop_ids or [],
    )


@pytest.mark.parametrize(
    "header, routes, expected",
    [
        # The [J] is the alternative, not suspended.
        (
            "[M] is suspended - Take the [J] and free shuttle buses instead",
            ["M"],
            {"M"},
        ),
        # Trailing alternative clauses mentioning "between" must not mask the
        # whole-line suspension in the first clause (#2096).
        (
            "[M] is suspended; free shuttle buses run between Myrtle Av and Delancey St",
            ["M"],
            {"M"},
        ),
        (
            "[B] is suspended - take the [D] between Atlantic Av and Brighton Beach",
            ["B", "D"],
            {"B"},
        ),
        (
            "[M] is suspended. Free shuttle buses run between Myrtle Av and Delancey St",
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
        ("[B] and [D] are suspended", ["B", "D"], {"B", "D"}),
        # Whole-line "No [X] trains/service" phrasing (#2096).
        ("No [C] trains", ["C"], {"C"}),
        ("No [W] service", ["W"], {"W"}),
        (
            "Overnight, no [C] trains; take [A] between 168 St and Euclid Av",
            ["C", "A"],
            {"C"},
        ),
        # Segments, stations, boroughs, reroutes, skips and frequency changes
        # are not whole-line.
        ("No [G] between Hoyt-Schermerhorn Sts and Church Av", ["G"], set()),
        ("No [A] trains between 168 St and 207 St", ["A"], set()),
        ("No [7] trains at Flushing-Main St", ["7"], set()),
        ("No [A] service at 207 St", ["A"], set()),
        ("No [A] trains in Manhattan", ["A"], set()),
        ("No [A] trains to Far Rockaway", ["A"], set()),
        ("No [6] express trains", ["6"], set()),
        ("[A] is suspended between 168 St and 207 St", ["A"], set()),
        ("[SI] is suspended between St. George and Tottenville", ["SI"], set()),
        (
            "In Brooklyn and Manhattan, [C] service is rerouted via [D] and [F]",
            ["C"],
            set(),
        ),
        ("Downtown [1] skips 125 St", ["1"], set()),
        # A direction is not the whole line: the other one still runs.
        ("Southbound [Q] is suspended", ["Q"], set()),
        ("Southbound [Q] and [B] are suspended", ["Q", "B"], set()),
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
    "header, routes, stop_ids, expected_lines, expected_stops",
    [
        (
            "No [A] between 168 St and Inwood-207 St",
            ["A"],
            ["A02", "A03", "A09"],
            {"A"},
            {"SA02", "SA03", "SA09"},
        ),
        (
            "No [7] at Flushing-Main St",
            ["7"],
            ["701"],
            {"7"},
            {"S701"},
        ),
        # Directional GTFS stop IDs are normalized to parent TrackRat codes.
        (
            "Downtown [1] skips 125 St",
            ["1"],
            ["116S"],
            {"1"},
            {"S116"},
        ),
        (
            "Downtown [4][5][6] skip 86 St",
            ["4", "5", "6"],
            ["626"],
            {"4", "5", "6"},
            {"S626"},
        ),
        # Rerouted-via lines ([D], [F], [R]) are not misattributed.
        (
            "In Brooklyn and Manhattan, [C] service is rerouted via [D] and [F]",
            ["C", "D", "F"],
            ["A27"],
            {"C"},
            {"SA27"},
        ),
        (
            "96 St-bound [Q] via [R], DeKalb to Canal",
            ["Q", "R"],
            ["Q01"],
            {"Q"},
            {"SQ01"},
        ),
        # Alternative "take [A] via [F]" must not flag [A].
        (
            "[C] is suspended, take [A] via [F]",
            ["C", "A"],
            ["A27"],
            {"C"},
            {"SA27"},
        ),
        (
            "[A] trains do not stop at 207 St",
            ["A"],
            ["A02"],
            {"A"},
            {"SA02"},
        ),
        # Non-closure advisories never suppress stops.
        ("[Q] runs every 10 minutes", ["Q"], ["Q01"], set(), set()),
        ("[A] runs local in Manhattan", ["A"], ["A27"], set(), set()),
        ("No [6] express trains", ["6"], ["626"], set(), set()),
        # Empty or unmapped affected_stop_ids suppress nothing.
        ("No [A] between 168 St and Inwood-207 St", ["A"], [], set(), set()),
        ("No [A] between 168 St and Inwood-207 St", ["A"], ["UNKNOWN"], set(), set()),
    ],
)
def test_lines_closing_stops(header, routes, stop_ids, expected_lines, expected_stops):
    lines, stops = subway_lines_closing_stops(_alert(header, routes, stop_ids))
    print(f"{header!r} routes={routes} stops={stop_ids} -> ({lines}, {stops})")
    assert lines == expected_lines
    assert stops == expected_stops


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
