"""Static validation of the hardcoded ROUTES table in scripts/e2e-api-test.sh,
plus the planned-work excuse for transfer trip searches (end of file).

The E2E suite probes a hand-maintained list of station pairs. Nothing checked
that list against the station config, so a stale or mistyped code sat in it
until someone ran the suite against a deployment and read the failure — the
route reports "0 trains" either way, whether the backend is broken or the pair
is simply wrong (issue #1795).

These tests parse the real array out of the real script (no copy of it lives
here) and assert the invariants the script's own comments state. They run
offline: every check is against committed config, so they say nothing about
whether an agency currently *serves* a valid pair. That distinction is the
point — #1795 was a valid, correctly-spelled pair that SEPTA had stopped
serving, which only a live probe (the line-coverage sweep) can see.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from trackrat.config.route_topology import (
    find_route_for_segment,
    get_routes_for_data_source,
    is_directionally_reachable,
    models_directions_separately,
)
from trackrat.config.stations import STATION_NAMES
from trackrat.config.stations.lirr import LIRR_ROUTES
from trackrat.config.stations.mnr import MNR_ROUTES
from trackrat.config.stations.subway import SUBWAY_GTFS_STOP_TO_INTERNAL_MAP

E2E_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "e2e-api-test.sh"

# Documented at e2e-api-test.sh:334 —
#   "label|from|to|data_source|ml_station|flags|lines"
FIELD_NAMES = ("label", "from", "to", "data_source", "ml_station", "flags", "lines")

# e2e-api-test.sh:336-337. Any other letter is a silent no-op in the script,
# so a typo here would quietly stop skipping a route it meant to skip.
VALID_FLAGS = set("ws")

# The ROUTES `lines` notes in e2e-api-test.sh: sources that can produce a
# `planned_work` service-alert row. A `lines` value on any other source can never
# match the planned-work index, so it is dead weight that reads as though the
# row were excusable. Only these sources may carry `lines`.
SOURCES_THAT_CAN_EMIT_PLANNED_WORK = {"NJT", "SUBWAY", "LIRR", "MNR"}


def _parse_routes() -> list[tuple[int, str]]:
    """Extract the ROUTES=( ... ) entries, with their 1-based line numbers.

    Returns (line_number, raw_entry) so a failure names the line to edit.
    """
    lines = E2E_SCRIPT.read_text().splitlines()

    start = next(
        (i for i, ln in enumerate(lines) if ln.strip() == "ROUTES=("),
        None,
    )
    assert start is not None, f"No 'ROUTES=(' array found in {E2E_SCRIPT}"

    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i].strip() == ")"),
        None,
    )
    assert end is not None, "ROUTES=( array is not terminated by a ')' line"

    entries: list[tuple[int, str]] = []
    for offset in range(start + 1, end):
        stripped = lines[offset].strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = re.fullmatch(r'"([^"]*)"', stripped)
        assert match, (
            f"{E2E_SCRIPT.name}:{offset + 1}: route entry is not a single "
            f"double-quoted string: {stripped!r}"
        )
        entries.append((offset + 1, match.group(1)))

    assert entries, "Parsed zero route entries — the parser is broken"
    return entries


ROUTES = _parse_routes()


def _fields(entry: str) -> dict[str, str]:
    """Split an entry into named fields, padding the optional trailing ones.

    The script does the same via `IFS='|' read -r ... ` plus `${flags:-}` /
    `${lines:-}` defaults (e2e-api-test.sh:548-550), so a 6-field row is
    equivalent to a 7-field row with an empty `lines`.
    """
    parts = entry.split("|")
    parts += [""] * (len(FIELD_NAMES) - len(parts))
    # strict=False mirrors the shell: `read -r` drops any field past the last
    # named one rather than erroring. An over-long row is caught by
    # test_entry_has_a_well_formed_field_layout instead.
    return dict(zip(FIELD_NAMES, parts, strict=False))


def _ids(entries: list[tuple[int, str]]) -> list[str]:
    return [f"L{line}:{entry.split('|')[0]}" for line, entry in entries]


@pytest.mark.parametrize("line_no,entry", ROUTES, ids=_ids(ROUTES))
def test_entry_has_a_well_formed_field_layout(line_no: int, entry: str) -> None:
    """Every entry splits into 6 or 7 fields with the required ones populated.

    Too few fields silently shifts every later field left — a 5-field row would
    put the ml_station code into `flags`, which the script then ignores.
    """
    parts = entry.split("|")
    assert 6 <= len(parts) <= len(FIELD_NAMES), (
        f"e2e-api-test.sh:{line_no}: expected 6 or 7 '|'-separated fields "
        f"({'|'.join(FIELD_NAMES)}), got {len(parts)}: {entry!r}"
    )

    fields = _fields(entry)
    for required in ("label", "from", "to", "data_source"):
        assert fields[
            required
        ], f"e2e-api-test.sh:{line_no}: field '{required}' is empty in {entry!r}"

    assert fields["from"] != fields["to"], (
        f"e2e-api-test.sh:{line_no}: from and to are the same station "
        f"({fields['from']}) — this pair can never return a departure"
    )


@pytest.mark.parametrize("line_no,entry", ROUTES, ids=_ids(ROUTES))
def test_station_codes_resolve_in_the_station_config(line_no: int, entry: str) -> None:
    """from/to/ml_station must be codes the backend actually knows.

    An unknown code is indistinguishable from an outage in the suite's output:
    the departures query returns an empty board and the route reports
    "0 trains", pointing the reader at the backend rather than at this file.
    """
    fields = _fields(entry)

    for field in ("from", "to", "ml_station"):
        code = fields[field]
        if not code:
            continue  # ml_station is legitimately empty on most rows
        assert code in STATION_NAMES, (
            f"e2e-api-test.sh:{line_no}: {field}='{code}' "
            f"({fields['label']}) is not a known station code. "
            f"Station codes live in trackrat.config.stations; note the SEPTA "
            f"modules are generated by scripts/generate_septa_data.py."
        )


@pytest.mark.parametrize("line_no,entry", ROUTES, ids=_ids(ROUTES))
def test_pair_endpoints_share_a_route(line_no: int, entry: str) -> None:
    """Both endpoints must lie on one common line, reachable in one direction.

    Catches a pair wired across two lines that share no through service — the
    other way a hand-edited entry produces a permanent, misleading "0 trains".

    Every source in the table has topology today (SEPTA's is built dynamically
    from its station config rather than declared as literals), so a missing
    route is treated as a failure rather than skipped: an entry the topology
    cannot place is one the suite cannot meaningfully probe.

    `find_route_for_segment` alone is not sufficient. It resolves via
    `Route.contains_segment`, which tests membership of `_station_set` — the
    *union* of `stations` and `reverse_stations` (route_topology.py:50-54) — so
    it answers "both codes appear somewhere on this line", not "one train runs
    from the first to the second". SEPTA_METRO is the one data source that
    models directions separately, and its trolley curbs carry a distinct code
    per direction, so a pair mixing an outbound curb with an inbound one would
    resolve to a route and still never be served.
    `is_directionally_reachable` closes that: it requires both codes in the
    *same* sequence in the right order, and returns True unconditionally for
    every non-directional source, so it costs nothing elsewhere.
    """
    fields = _fields(entry)
    source, frm, to = fields["data_source"], fields["from"], fields["to"]

    if frm not in STATION_NAMES or to not in STATION_NAMES:
        pytest.skip("covered by test_station_codes_resolve_in_the_station_config")

    route = find_route_for_segment(source, frm, to)
    assert route is not None, (
        f"e2e-api-test.sh:{line_no}: {fields['label']} pairs "
        f"{frm} ({STATION_NAMES[frm]}) with {to} ({STATION_NAMES[to]}) on "
        f"{source}, but route_topology has no single route carrying both. "
        f"A pair with no common line can never return a through departure."
    )

    assert is_directionally_reachable(source, frm, to), (
        f"e2e-api-test.sh:{line_no}: {fields['label']} pairs "
        f"{frm} ({STATION_NAMES[frm]}) with {to} ({STATION_NAMES[to]}) on "
        f"{source}. Both codes lie on {route.name}, but no single direction of "
        f"it runs {frm} -> {to} — they are opposite-direction codes for the "
        f"same corridor. The probe would report 0 trains forever. Use the two "
        f"codes that share one direction's sequence, or swap from/to."
    )


@pytest.mark.parametrize("line_no,entry", ROUTES, ids=_ids(ROUTES))
def test_flags_are_recognized(line_no: int, entry: str) -> None:
    """`flags` may only contain documented letters.

    An unrecognized letter is silently ignored by the script, so a typo'd 'W'
    means a weekday-only route runs — and fails — every weekend.
    """
    flags = _fields(entry)["flags"]
    unknown = set(flags) - VALID_FLAGS
    assert not unknown, (
        f"e2e-api-test.sh:{line_no}: unrecognized flag(s) {sorted(unknown)} in "
        f"flags='{flags}'. Valid flags are 'w' (weekday-only) and 's' "
        f"(schedule-only); anything else is silently ignored by the script."
    )


@pytest.mark.parametrize("line_no,entry", ROUTES, ids=_ids(ROUTES))
def test_lines_only_set_where_planned_work_alerts_exist(
    line_no: int, entry: str
) -> None:
    """`lines` must be empty unless the source can emit a planned_work alert.

    planned_work_note() downgrades an empty board to WARN only when every listed
    line has an active planned-work row (e2e-api-test.sh:240-252). Sources that
    never emit `planned_work` can never satisfy that, so a value here cannot
    excuse anything — it only reads as though the row were excusable. This is
    exactly the trap #1795 hit from the other side: SEPTA is unconditionally
    strict, so a real agency service change read as a backend failure.
    """
    fields = _fields(entry)
    source, lines = fields["data_source"], fields["lines"]

    if not lines:
        return

    assert source in SOURCES_THAT_CAN_EMIT_PLANNED_WORK, (
        f"e2e-api-test.sh:{line_no}: {fields['label']} sets lines='{lines}' on "
        f"{source}, whose alerts are never typed 'planned_work'. The value can "
        f"never match the planned-work index, so it cannot downgrade a 0-train "
        f"board to WARN. Leave it empty (see e2e-api-test.sh:350-365)."
    )


def test_directional_guard_rejects_a_cross_direction_pair() -> None:
    """Pin that the reachability check in test_pair_endpoints_share_a_route bites.

    Every SEPTA_METRO entry in the table today is directionally reachable, so
    that assertion passes whether or not it is doing any work — and a guard that
    can only ever pass is indistinguishable from one that was never added.

    SEPM20876 / SEPM20879 are the two curbs of Baltimore Av & 42nd St on Route
    34 (config/stations/septa_metro.py), the repository's standing example of
    direction-specific codes: the first appears only in the outbound sequence,
    the second only in the inbound one. This asserts the exact gap the check
    closes — `find_route_for_segment` resolves the pair to a route, while
    `is_directionally_reachable` refuses it. If SEPTA's generated config ever
    stops modelling directions separately, this fails loudly rather than
    leaving a silently vacuous assertion behind.
    """
    outbound_curb, inbound_curb = "SEPM20876", "SEPM20879"

    assert models_directions_separately("SEPTA_METRO"), (
        "SEPTA_METRO no longer models directions separately, so the "
        "reachability check in test_pair_endpoints_share_a_route is now a "
        "no-op for every source. Re-derive whether it is still worth keeping."
    )

    route = find_route_for_segment("SEPTA_METRO", outbound_curb, inbound_curb)
    assert route is not None, (
        f"{outbound_curb}/{inbound_curb} no longer resolve to a shared route, "
        f"so this pair no longer demonstrates the gap between union membership "
        f"and directional reachability. Pick another cross-direction pair."
    )

    assert not is_directionally_reachable("SEPTA_METRO", outbound_curb, inbound_curb), (
        f"{outbound_curb} -> {inbound_curb} resolved to {route.name} AND read "
        f"as directionally reachable. They are opposite curbs of one corner, so "
        f"no train runs between them; if this passes, the added assertion "
        f"cannot catch a cross-direction entry."
    )


def test_parser_sees_every_quoted_entry_in_the_array() -> None:
    """Guard the parser itself against silently matching nothing.

    Every other test in this module is parametrized over _parse_routes(), so a
    parser that returned an empty or truncated list would turn the whole file
    green while checking nothing.

    The anchor is the newline-delimited "\\nROUTES=(\\n" rather than a bare
    "ROUTES=(", which is a *substring* of the unrelated `FAILED_ROUTES=()`
    declared ~300 lines earlier — splitting on that matches the wrong array and
    only agrees by luck, exactly the silent lie this guard exists to catch.
    """
    text = E2E_SCRIPT.read_text()
    assert text.count("\nROUTES=(\n") == 1, (
        "Expected exactly one 'ROUTES=(' array declaration on its own line; "
        "the anchor this guard splits on is no longer unambiguous."
    )
    body = text.split("\nROUTES=(\n", 1)[1].split("\n)", 1)[0]
    quoted = re.findall(r'^\s*"([^"]*)"\s*$', body, flags=re.MULTILINE)

    assert len(ROUTES) == len(quoted), (
        f"Parser found {len(ROUTES)} entries but the ROUTES array contains "
        f"{len(quoted)} quoted lines — the parser is dropping entries."
    )
    assert len(ROUTES) >= 40, (
        f"Only {len(ROUTES)} route entries parsed; the array has historically "
        f"held ~49. A sharp drop means the parser or the array shape changed."
    )


# ── Planned-work excuses for transfer trip searches (issue #1884) ───────────
#
# A transfer itinerary is excused only when one of its required legs has every
# line that can serve it suspended. The pieces live in the script as a Python
# heredoc (the alert indexer) and two shell functions; these tests run the real
# text of each, extracted from the script, against fixture inputs.


def _indexer_source() -> str:
    """The alert-indexer heredoc, verbatim."""
    text = E2E_SCRIPT.read_text()
    match = re.search(r"<<'PY'[^\n]*\n(.*?)\nPY\n", text, flags=re.DOTALL)
    assert match, "No <<'PY' heredoc found in the script — the indexer moved"
    return match.group(1)


def _shell_function(name: str) -> str:
    """A top-level shell function definition, from `name() {` to its `}`."""
    match = re.search(
        rf"^{name}\(\) \{{\n.*?^\}}$", E2E_SCRIPT.read_text(), re.DOTALL | re.MULTILINE
    )
    assert match, f"No top-level '{name}() {{' function in {E2E_SCRIPT.name}"
    return match.group(0)


def _index_rows(tmp_path: Path, alerts: list[dict]) -> list[list[str]]:
    """Run the indexer on `alerts`; return its TSV rows, split into columns."""
    alerts_file, tsv = tmp_path / "alerts.json", tmp_path / "planned_work.tsv"
    alerts_file.write_text(json.dumps({"alerts": alerts}))
    script = tmp_path / "indexer.py"
    script.write_text(_indexer_source())
    subprocess.run(
        [sys.executable, "-I", str(script), str(alerts_file), str(tsv)], check=True
    )
    rows = [line.split("\t") for line in tsv.read_text().splitlines()]
    print("indexed rows:", *rows, sep="\n  ")
    assert all(len(r) == 5 for r in rows), f"expected 5 TSV columns: {rows}"
    return rows


def _run_indexer(tmp_path: Path, alerts: list[dict]) -> dict[tuple[str, str], str]:
    """Run the indexer on `alerts`; return {(route_id, headline): suspended}."""
    return {
        (route, headline): suspended
        for _, route, headline, suspended, _ in _index_rows(tmp_path, alerts)
    }


def _subway_alert(
    header_text: str, *routes: str, stop_ids: list[str] | None = None
) -> dict:
    # No active_periods: the indexer treats the alert as in force now.
    alert = {
        "alert_type": "planned_work",
        "data_source": "SUBWAY",
        "header_text": header_text,
        "affected_route_ids": list(routes),
    }
    if stop_ids is not None:
        alert["affected_stop_ids"] = stop_ids
    return alert


# Two clauses, each suspending a different line; the [6] one starts past the
# 120-character headline cut, so it is only visible in the full header_text.
TWO_LINE_SUSPENSION = (
    "No [4] between Grand Central-42 St, Manhattan and Utica Av/New Lots Av, "
    "Brooklyn. Take the [5] or [2] instead for service along the route. "
    "No [6] between Grand Central-42 St and Brooklyn Bridge-City Hall"
)


@pytest.mark.parametrize(
    "header_text,route,expected",
    [
        # Suspensions, in every wording seen on production 2026-10-11.
        ("No [L] between Lorimer St, Brooklyn and 8 Av, Manhattan", "L", "1"),
        (
            "In Upper Manhattan, no [1] between 137 St-City College and "
            "168 St-Washington Hts",
            "1",
            "1",
        ),
        ("Overnight [3] is suspended", "3", "1"),
        # One station closed, not the line.
        ("In the Bronx, no [1] at Van Cortlandt Park-242 St", "1", "0"),
        # Ordinary planned work: never a suspension.
        ("In the Bronx, Woodlawn-bound [4] skips Burnside Av", "4", "0"),
        (
            "In Manhattan, [4] runs local in both directions between 125 St "
            "and Grand Central-42 St",
            "4",
            "0",
        ),
        ("[5] runs every 20 minutes and local in both directions", "5", "0"),
        # Another line's suspension clause must not mark this row.
        ("No [4] between Grand Central-42 St and Utica Av. [5] runs local", "5", "0"),
        # Known limit: bracket text that differs from the route id ([SIR] for
        # SI) is not recognized. A miss keeps the check at FAIL, never hides one.
        ("No [SIR] between St George and Tottenville", "SI", "0"),
    ],
)
def test_indexer_marks_only_suspensions_of_the_rows_own_line(
    tmp_path: Path, header_text: str, route: str, expected: str
) -> None:
    index = _run_indexer(tmp_path, [_subway_alert(header_text, route)])
    assert index == {(route, header_text[:120]): expected}, (
        f"route {route!r} in {header_text!r}: expected suspended={expected}, "
        f"indexed {index}"
    )


def test_indexer_classifies_each_line_of_a_multi_clause_alert(tmp_path: Path) -> None:
    """Both lines of a two-clause alert are suspended, including the late one."""
    assert TWO_LINE_SUSPENSION.index("No [6]") > 120, "fixture no longer tests the cut"

    index = _run_indexer(tmp_path, [_subway_alert(TWO_LINE_SUSPENSION, "4", "6")])

    headline = TWO_LINE_SUSPENSION[:120]
    assert index == {("4", headline): "1", ("6", headline): "1"}, (
        "The [6] clause sits past the 120-char headline; classifying the "
        f"truncated text would miss it. Indexed: {index}"
    )


@pytest.mark.parametrize(
    "alert,expected",
    [
        # The #1978 alert, as MTA publishes it: the stop entity is the parent id.
        (
            _subway_alert(
                "In Queens, no [7] at Flushing-Main St", "7", stop_ids=["701"]
            ),
            {"7": "S701"},
        ),
        # Only the row whose own line is closed at the stop gets the stops.
        (
            _subway_alert(
                "In Manhattan, no [4] at 86 St. [5] runs local",
                "4",
                "5",
                stop_ids=["626"],
            ),
            {"4": "S626", "5": ""},
        ),
        # Two lines closed at different stations in one alert: the stop list
        # does not say whose stop is whose, so neither row claims one.
        (
            _subway_alert(
                "In Manhattan, no [4] at 86 St and no [6] at 125 St",
                "4",
                "6",
                stop_ids=["626", "621"],
            ),
            {"4": "", "6": ""},
        ),
        # A segment suspension lists every stop it covers; those are not
        # station closures, and suspension is already marked in its own column.
        (
            _subway_alert(
                "No [L] between Lorimer St and 8 Av", "L", stop_ids=["L10", "L01"]
            ),
            {"L": ""},
        ),
        # An API that predates affected_stop_ids leaves the column empty.
        (_subway_alert("In Queens, no [7] at Flushing-Main St", "7"), {"7": ""}),
        # Outside the subway the "S" + stop id station-code rule does not hold.
        (
            {
                **_subway_alert("No [9] at Port Washington", "9", stop_ids=["141"]),
                "data_source": "LIRR",
            },
            {"9": ""},
        ),
    ],
)
def test_indexer_lists_stations_closed_to_the_rows_own_line(
    tmp_path: Path, alert: dict, expected: dict[str, str]
) -> None:
    rows = _index_rows(tmp_path, [alert])
    closed = {route: closed_stops for _, route, _, _, closed_stops in rows}
    assert closed == expected, f"{alert['header_text']!r}: closed_stops {closed}"


def test_subway_station_codes_are_s_plus_gtfs_parent_stop_id() -> None:
    """The indexer turns an alert's stop ids into station codes by prefixing "S".

    That only matches trip-search pair codes while every subway station code is
    exactly "S" + its GTFS parent stop id.
    """
    mismatched = {
        stop_id: code
        for stop_id, code in SUBWAY_GTFS_STOP_TO_INTERNAL_MAP.items()
        if code != f"S{stop_id}"
    }
    print(f"{len(SUBWAY_GTFS_STOP_TO_INTERNAL_MAP)} subway stops checked")
    assert not mismatched, f"station codes not 'S' + stop id: {mismatched}"


def _legs_note(tmp_path: Path, rows: list[tuple[str, ...]], *args: str):
    """Call a note function from the script with a fixture planned_work.tsv.

    `args` is the function name followed by its arguments. Returns (exit code,
    stdout).
    """
    (tmp_path / "planned_work.tsv").write_text(
        "".join("\t".join(r) + "\n" for r in rows)
    )
    text = E2E_SCRIPT.read_text()
    gate = [
        re.search(rf"^{name}=.*$", text, re.MULTILINE)
        for name in ("CLOSURE_GATED_SOURCES", "CLOSURE_HEADLINE_RE")
    ]
    assert all(gate), "closure-gate assignments not found"
    program = "\n".join(
        [
            f"TMPDIR='{tmp_path}'",
            *(m.group(0) for m in gate),
            _shell_function("planned_work_note"),
            _shell_function("required_legs_note"),
            '"$@"',
        ]
    )
    result = subprocess.run(
        ["bash", "-c", program, "bash", *args], capture_output=True, text=True
    )
    print(f"{' '.join(args)} -> rc={result.returncode} out={result.stdout!r}")
    assert not result.stderr, f"shell error: {result.stderr}"
    return result.returncode, result.stdout.strip()


L_SUSPENDED = ("SUBWAY", "L", "No [L] between Lorimer St and 8 Av", "1")
Q_SUSPENDED = ("SUBWAY", "Q", "No [Q] between Prospect Park and Coney Island", "1")
FOUR_LOCAL = ("SUBWAY", "4", "[4] runs local between 125 St and Grand Central", "0")
FIVE_LOCAL = ("SUBWAY", "5", "[5] runs local between 125 St and Grand Central", "0")


def test_required_legs_excused_when_one_leg_is_fully_suspended(tmp_path: Path) -> None:
    rc, out = _legs_note(
        tmp_path, [FOUR_LOCAL, L_SUSPENDED], "required_legs_note", "SUBWAY", "L;4,5"
    )
    assert (rc, out) == (0, L_SUSPENDED[2])


def test_required_legs_not_excused_while_another_line_serves_the_leg(
    tmp_path: Path,
) -> None:
    """Coney Island is reached by D, F, N and Q; a Q suspension leaves three."""
    rc, out = _legs_note(
        tmp_path, [Q_SUSPENDED], "required_legs_note", "SUBWAY", "A;D,F,N,Q"
    )
    assert (rc, out) == (1, "")


def test_required_legs_ignore_planned_work_that_is_not_a_suspension(
    tmp_path: Path,
) -> None:
    """Every line of the 4/5 leg has planned work, but none is suspended."""
    rc, out = _legs_note(
        tmp_path, [FOUR_LOCAL, FIVE_LOCAL], "required_legs_note", "SUBWAY", "L;4,5"
    )
    assert (rc, out) == (1, "")


def test_required_legs_match_only_the_given_source(tmp_path: Path) -> None:
    rc, _ = _legs_note(tmp_path, [L_SUSPENDED], "required_legs_note", "NJT", "L")
    assert rc == 1


def test_required_legs_empty_never_excuses(tmp_path: Path) -> None:
    rc, _ = _legs_note(tmp_path, [L_SUSPENDED], "required_legs_note", "SUBWAY", "")
    assert rc == 1


# "no [X] at <stop>" rows, as the indexer writes them (issue #2008).
SEVEN_AT_FLUSHING = (
    "SUBWAY",
    "7",
    "In Queens, no [7] at Flushing-Main St",
    "0",
    "S701",
)
SEVEN_AT_WILLETS = (
    "SUBWAY",
    "7",
    "In Queens, no [7] at Mets-Willets Point",
    "0",
    "S702",
)
N_AT_CONEY_ISLAND = (
    "SUBWAY",
    "N",
    "In Brooklyn, no [N] at Coney Island-Stillwell Av",
    "0",
    "SD43",
)


@pytest.mark.parametrize("endpoints", ["S701 SR01", "SR01 S701"])
def test_required_legs_excused_when_the_pairs_own_endpoint_is_closed(
    tmp_path: Path, endpoints: str
) -> None:
    """#1978: only the 7 reaches Flushing, so closing it there empties the pair.

    Both search directions pass the same leg groups, so the endpoint may be
    either the origin or the destination.
    """
    rc, out = _legs_note(
        tmp_path,
        [SEVEN_AT_FLUSHING],
        "required_legs_note",
        "SUBWAY",
        "7;N,W",
        endpoints,
    )
    assert (rc, out) == (0, SEVEN_AT_FLUSHING[2])


def test_required_legs_not_excused_when_another_station_is_closed(
    tmp_path: Path,
) -> None:
    """Willets Point closed leaves Flushing↔Astoria a ridable trip."""
    rc, out = _legs_note(
        tmp_path,
        [SEVEN_AT_WILLETS],
        "required_legs_note",
        "SUBWAY",
        "7;N,W",
        "S701 SR01",
    )
    assert (rc, out) == (1, "")


def test_required_legs_not_excused_while_other_lines_serve_the_closed_endpoint(
    tmp_path: Path,
) -> None:
    """The N closed at Coney Island leaves the D, F and Q to reach it."""
    rc, out = _legs_note(
        tmp_path,
        [N_AT_CONEY_ISLAND],
        "required_legs_note",
        "SUBWAY",
        "A;D,F,N,Q",
        "SA02 SD43",
    )
    assert (rc, out) == (1, "")


def test_lines_rule_still_accepts_any_planned_work(tmp_path: Path) -> None:
    """The ROUTES `lines` rule (issue #1771) is unchanged by the suspension mode."""
    rc, out = _legs_note(
        tmp_path, [FOUR_LOCAL, FIVE_LOCAL], "planned_work_note", "SUBWAY", "4,5"
    )
    assert (rc, out) == (0, FOUR_LOCAL[2])


def _trip_bidi_calls() -> list[tuple[int, list[str]]]:
    """Every `trip_bidi "…" …` call, as (line number, quoted args).

    Includes indented calls: a pair whose leg groups vary by day is called from
    both branches of an `if`, and each branch must be checked.
    """
    calls = []
    for no, line in enumerate(E2E_SCRIPT.read_text().splitlines(), start=1):
        if line.lstrip().startswith("trip_bidi "):
            calls.append((no, re.findall(r'"([^"]*)"', line)))
    assert len(calls) >= 20, f"Only {len(calls)} trip_bidi calls parsed"
    return calls


TRIP_CALLS_WITH_LEGS = [(no, args) for no, args in _trip_bidi_calls() if len(args) > 7]
SUBWAY_LINE_CODES = {
    code for route in get_routes_for_data_source("SUBWAY") for code in route.line_codes
}
LEG_GROUPS_RE = re.compile(r"[^;,]+(,[^;,]+)*(;[^;,]+(,[^;,]+)*)*")


def test_every_subway_transfer_pair_has_leg_groups() -> None:
    """Without leg groups, a weekend suspension fails the deploy gate (#1884)."""
    missing = [
        f"e2e-api-test.sh:{no}: {args[0]}"
        for no, args in _trip_bidi_calls()
        if args[0].startswith("SUBWAY")
        and args[3] == "transfer"
        and (len(args) < 8 or not args[7])
    ]
    assert not missing, "Subway transfer pairs without leg groups:\n" + "\n".join(
        missing
    )


@pytest.mark.parametrize(
    "line_no,args",
    TRIP_CALLS_WITH_LEGS,
    ids=[f"L{no}:{args[0]}" for no, args in TRIP_CALLS_WITH_LEGS],
)
def test_leg_groups_are_well_formed_subway_line_codes(
    line_no: int, args: list[str]
) -> None:
    label, source, legs = args[0], args[5], args[7]
    assert source == "SUBWAY", (
        f"e2e-api-test.sh:{line_no}: {label} sets leg groups with source "
        f"{source!r}; only SUBWAY alerts carry the `No [X] between` wording "
        f"the suspension classifier recognizes"
    )
    assert LEG_GROUPS_RE.fullmatch(legs), (
        f"e2e-api-test.sh:{line_no}: {label} legs={legs!r} is not "
        f"';'-separated groups of ','-separated line codes"
    )
    codes = set(re.split("[;,]", legs))
    unknown = codes - SUBWAY_LINE_CODES
    assert not unknown, (
        f"e2e-api-test.sh:{line_no}: {label} legs={legs!r} names "
        f"{sorted(unknown)}, which are not SUBWAY line codes in route_topology; "
        f"no alert row can ever match them, so that leg can never be excused"
    )


# ── Weekday-only pairs in trip search (#1970) ───────────────────────
# The ROUTES `w` flag skipped PATH HOB-WTC departures on weekends, but the
# trip-search call over the same pair restated nothing, so every Saturday
# reported "0 trips" plus an ASYMMETRY FAIL for a line that doesn't run.

TRIP_BIDI_STUBS = """
BOLD=""; NC=""; DOW_NAME="Saturday"; API="http://api"; TODAY="2026-11-26"
API_CODE=200; TIMETABLE='[{}]'
api() {
  echo "$1" >> "$TMPDIR/api_calls.txt"
  printf '{"departures": %s}' "$TIMETABLE" > "$TMPDIR/resp.json"
  echo "$API_CODE"
}
station_system() { :; }
is_source_disabled() { return 1; }
skip() { echo "SKIP $*"; }
fail() { echo "FAIL $*"; }
trip_test() { echo "TRIP $2->$3"; return 0; }
"""


def _api_calls(tmp_path: Path) -> list[str]:
    """URLs the stubbed `api` was asked for, in order."""
    calls = tmp_path / "api_calls.txt"
    return calls.read_text().splitlines() if calls.exists() else []


def _run_bash(tmp_path: Path, routes: list[str], body: str) -> tuple[int, str]:
    """Run `body` with ROUTES set to `routes` and the real helper functions."""
    array = " ".join(f'"{r}"' for r in routes)
    script = tmp_path / "harness.sh"
    script.write_text(
        f'TMPDIR="{tmp_path}"\nROUTES=({array})\n{TRIP_BIDI_STUBS}\n'
        f"{_shell_function('has_timetable_today')}\n"
        f"{_shell_function('weekday_service_gap')}\n"
        f"{_shell_function('is_weekday_only_pair')}\n"
        f"{_shell_function('trip_bidi')}\n{body}\n"
    )
    proc = subprocess.run(["bash", str(script)], capture_output=True, text=True)
    print(f"rc={proc.returncode}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
    assert not proc.stderr, f"bash wrote to stderr: {proc.stderr}"
    return proc.returncode, proc.stdout


FIXTURE_ROUTES = ["Weekday|AA|BB|PATH||w", "Daily|AA|CC|PATH||", "Sched|DD|EE|PATCO||s"]


@pytest.mark.parametrize(
    "from_code,to_code,expected",
    [
        ("AA", "BB", 0),  # listed direction
        ("BB", "AA", 0),  # reverse direction of a weekday-only pair
        ("AA", "CC", 1),  # listed, but not weekday-only
        ("DD", "EE", 1),  # other flag only
        ("AA", "EE", 1),  # endpoints from two different rows
        ("ZZ", "YY", 1),  # not listed at all
    ],
)
def test_is_weekday_only_pair(
    tmp_path: Path, from_code: str, to_code: str, expected: int
) -> None:
    rc, out = _run_bash(
        tmp_path, FIXTURE_ROUTES, f"is_weekday_only_pair {from_code} {to_code}"
    )
    assert rc == expected, f"{from_code}->{to_code}: rc={rc}, want {expected}"
    # A match prints the row's source: trip_bidi probes that source's timetable.
    assert out.strip() == ("PATH" if expected == 0 else ""), out


@pytest.mark.parametrize("is_weekend,searched", [("true", False), ("false", True)])
def test_trip_bidi_skips_weekday_only_pair_only_on_weekends(
    tmp_path: Path, is_weekend: str, searched: bool
) -> None:
    _, out = _run_bash(
        tmp_path,
        FIXTURE_ROUTES,
        f'IS_WEEKEND={is_weekend}\ntrip_bidi "Pair" "BB" "AA" "direct"',
    )
    assert ("TRIP BB->AA" in out) == searched, out
    assert ("TRIP AA->BB" in out) == searched, out
    assert ("SKIP Pair (weekday-only, today is Saturday)" in out) != searched, out
    assert "FAIL" not in out, out


def test_trip_bidi_skips_weekday_only_pair_on_a_weekday_holiday(
    tmp_path: Path,
) -> None:
    """Thanksgiving (#2017): a Thursday, but the timetable runs no trips."""
    _, out = _run_bash(
        tmp_path,
        FIXTURE_ROUTES,
        'IS_WEEKEND=false\nTIMETABLE=\'[]\'\ntrip_bidi "Pair" "BB" "AA" "direct"',
    )
    assert "TRIP" not in out, out
    assert "SKIP Pair (weekday-only, no timetabled trips today)" in out, out
    calls = _api_calls(tmp_path)
    assert len(calls) == 1, calls
    assert "from=BB&to=AA&" in calls[0] and "data_sources=PATH&" in calls[0], (
        "The probe must ask about the searched pair, on the w row's source; "
        f"got {calls[0]}"
    )


def test_trip_bidi_never_probes_the_timetable_for_daily_pairs(
    tmp_path: Path,
) -> None:
    _, out = _run_bash(
        tmp_path,
        FIXTURE_ROUTES,
        'IS_WEEKEND=false\ntrip_bidi "Pair" "AA" "CC" "direct"',
    )
    assert "TRIP AA->CC" in out and "TRIP CC->AA" in out, out
    assert _api_calls(tmp_path) == [], "A daily pair has no reason to be probed"


def test_trip_bidi_still_searches_daily_pairs_on_weekends(tmp_path: Path) -> None:
    _, out = _run_bash(
        tmp_path,
        FIXTURE_ROUTES,
        'IS_WEEKEND=true\ntrip_bidi "Pair" "AA" "CC" "direct"',
    )
    assert "TRIP AA->CC" in out and "TRIP CC->AA" in out, out
    assert "SKIP" not in out, out


def test_path_hoboken_wtc_trip_search_is_weekday_only_in_the_real_script(
    tmp_path: Path,
) -> None:
    """The #1970 pair, against the real ROUTES array and trip_bidi call."""
    calls = [
        args for _, args in _trip_bidi_calls() if {args[1], args[2]} == {"PHO", "PWC"}
    ]
    assert calls, "No PATH Hoboken↔WTC trip_bidi call found"
    real_routes = [entry for _, entry in ROUTES]
    for args in calls:
        rc, _ = _run_bash(
            tmp_path, real_routes, f'is_weekday_only_pair "{args[1]}" "{args[2]}"'
        )
        assert rc == 0, f"{args[0]} would still be searched on weekends"


# ── Weekday holidays come from the backend's timetable (issue #2017) ────────
#
# Thanksgiving 2026 is a Thursday, so the clock said "weekday" and NJT HB->DV /
# NP->HG FAILed with 0 trains while NJT ran its holiday schedule. The script now
# asks the backend's GTFS timetable whether the pair runs today
# (`/trains/departures?schedule_only=true`) instead of keeping a holiday list.


@pytest.mark.parametrize(
    "api_code,timetable,expected_rc",
    [
        ("200", "[{}]", 0),  # timetable runs trips on the pair today
        ("200", "[]", 1),  # no trips today: holiday (or weekend) schedule
        ("500", "[]", 0),  # failed lookup counts as service: test it as usual
        ("000", "[]", 0),  # unreachable: same
    ],
)
def test_has_timetable_today(
    tmp_path: Path, api_code: str, timetable: str, expected_rc: int
) -> None:
    rc, _ = _run_bash(
        tmp_path,
        [],
        f"API_CODE={api_code}\nTIMETABLE='{timetable}'\n"
        "has_timetable_today HB DV NJT",
    )
    assert rc == expected_rc, f"HTTP {api_code} with {timetable}: rc={rc}"


def test_has_timetable_today_asks_for_todays_full_timetable(tmp_path: Path) -> None:
    """schedule_only + today's date is what makes departed trains count.

    Without schedule_only the backend serves the live board, which after the
    last train of the day is empty on any weekday and would skip the route.
    """
    _run_bash(tmp_path, [], "has_timetable_today SR01 SR20 SUBWAY W")
    assert _api_calls(tmp_path) == [
        "http://api/trains/departures?from=SR01&to=SR20&date=2026-11-26"
        "&schedule_only=true&limit=1&data_sources=SUBWAY&lines=W"
    ]


@pytest.mark.parametrize(
    "is_weekend,timetable,expected_rc,expected_out,probed",
    [
        ("true", "[{}]", 0, "today is Saturday", False),
        ("false", "[]", 0, "no timetabled trips today", True),
        ("false", "[{}]", 1, "", True),
    ],
)
def test_weekday_service_gap(
    tmp_path: Path,
    is_weekend: str,
    timetable: str,
    expected_rc: int,
    expected_out: str,
    probed: bool,
) -> None:
    rc, out = _run_bash(
        tmp_path,
        [],
        f"IS_WEEKEND={is_weekend}\nTIMETABLE='{timetable}'\n"
        "weekday_service_gap HB DV NJT",
    )
    assert rc == expected_rc, f"rc={rc}, want {expected_rc}"
    assert out.strip() == expected_out, out
    # Weekends need no request: the clock already answers.
    assert bool(_api_calls(tmp_path)) == probed, _api_calls(tmp_path)


def test_route_loop_skips_weekday_only_routes_via_weekday_service_gap() -> None:
    """The departures loop is where #2017 FAILed; it must use the shared check."""
    assert re.search(
        r'\[\[ "\$flags" == \*w\* \]\] && '
        r'gap=\$\(weekday_service_gap "\$from" "\$to" "\$source"\)',
        E2E_SCRIPT.read_text(),
    ), "The route loop no longer skips w routes through weekday_service_gap"


def test_w_train_probe_pair_is_served_by_the_w() -> None:
    """The Astoria leg lists the W only when its timetable runs W trains today.

    The probe pair must lie on a SUBWAY route carrying the W, or the probe
    would read 0 every day and drop the W from the leg group permanently.
    """
    call = re.search(
        r'weekday_service_gap "(\w+)" "(\w+)" "SUBWAY" "W"', E2E_SCRIPT.read_text()
    )
    assert call, "No W-train weekday_service_gap probe found"
    frm, to = call.groups()
    serving = [
        r.name
        for r in get_routes_for_data_source("SUBWAY")
        if "W" in r.line_codes and r.contains_segment(frm, to)
    ]
    print(f"W probe {frm}->{to} lies on: {serving}")
    assert serving, f"No SUBWAY route with line code W serves {frm}->{to}"


# ── Day of week is Eastern, not the container clock (issue #1998) ───────────
#
# CI runs in UTC, where the date rolls over at 19:00/20:00 ET: Sunday evening
# read as Monday and tested weekday-only routes that have no service. The
# real date block is run under clocks far east and far west of ET; a
# container-clock implementation disagrees with ET under at least one of
# them at every hour (Kiritimati is ET+19h, Pago Pago is ET-6h).


def _date_block() -> str:
    """The script's `et_date` helper through its `DOW_NAME=` line, verbatim."""
    match = re.search(
        r"^et_date\(\) \{.*?^DOW_NAME=[^\n]*$",
        E2E_SCRIPT.read_text(),
        re.DOTALL | re.MULTILINE,
    )
    assert match, f"No et_date() ... DOW_NAME= block in {E2E_SCRIPT.name}"
    return match.group(0)


def _eastern_day() -> tuple[str, str, str]:
    from trackrat.utils.time import now_et

    now = now_et()
    return now.strftime("%Y-%m-%d"), str(now.isoweekday()), now.strftime("%A")


@pytest.mark.parametrize(
    "container_tz", ["UTC", "Pacific/Kiritimati", "Pacific/Pago_Pago"]
)
def test_today_and_day_of_week_follow_eastern_time(container_tz: str) -> None:
    program = f'{_date_block()}\necho "$TODAY|$DOW|$DOW_NAME|$IS_WEEKEND"'
    before = _eastern_day()
    proc = subprocess.run(
        ["bash", "-c", program],
        capture_output=True,
        text=True,
        env={"TZ": container_tz, "PATH": "/usr/bin:/bin", "LC_ALL": "C"},
    )
    after = _eastern_day()
    print(f"TZ={container_tz} stdout={proc.stdout!r} stderr={proc.stderr!r}")
    print(f"Eastern before={before} after={after}")

    assert proc.returncode == 0 and not proc.stderr, proc.stderr
    today, dow, dow_name, is_weekend = proc.stdout.strip().split("|")
    # Accept either sample so a run straddling ET midnight can't flake.
    assert (today, dow, dow_name) in {before, after}, (
        f"Under container TZ={container_tz} the script computed "
        f"{(today, dow, dow_name)}, but the Eastern day is {before}"
    )
    assert is_weekend == ("true" if int(dow) >= 6 else "false")


# --- NJT 0-SCHEDULED evening check (issue #2003) ---------------------------
#
# After 20:00 ET an NJT pair with only OBSERVED trains left passes when
# tomorrow's GTFS board has no departure before 02:00 ET. That decision
# rests on count_departures_before_et_hour, run here on departures-response
# JSON shaped like the API's (ET-localized ISO times with offset).


def _count_before(tmp_path: Path, times: list[str | None], day: str, hour: int):
    board = tmp_path / "board.json"
    board.write_text(
        json.dumps(
            {"departures": [{"departure": {"scheduled_time": t}} for t in times]}
        )
    )
    program = "\n".join([_shell_function("count_departures_before_et_hour"), '"$@"'])
    result = subprocess.run(
        ["bash", "-c", program, "bash", "count_departures_before_et_hour"]
        + [str(board), day, str(hour)],
        capture_output=True,
        text=True,
    )
    print(f"times={times} day={day} hour={hour} -> {result.stdout!r}")
    assert not result.stderr, f"shell error: {result.stderr}"
    return int(result.stdout.strip())


@pytest.mark.parametrize(
    "times,expected",
    [
        # A pair whose service starts at 05:xx: no post-midnight trains.
        (["2026-11-24T05:12:00-05:00", "2026-11-24T06:40:00-05:00"], 0),
        # Post-midnight service: 00:24 and 01:59 count, 02:00 does not.
        (
            [
                "2026-11-24T00:24:00-05:00",
                "2026-11-24T01:59:00-05:00",
                "2026-11-24T02:00:00-05:00",
            ],
            2,
        ),
        # A UTC timestamp is converted: 06:30Z is 01:30 ET (EST).
        (["2026-11-24T06:30:00+00:00"], 1),
        # Tomorrow's 24:xx GTFS trips land on the day after; not counted.
        (["2026-11-25T00:15:00-05:00"], 0),
        # Rows without a scheduled time are ignored, not a crash.
        ([None, "2026-11-24T00:05:00-05:00"], 1),
        # An empty board (no NJT service tomorrow) counts zero.
        ([], 0),
    ],
)
def test_count_departures_before_et_hour(
    tmp_path: Path, times: list[str | None], expected: int
) -> None:
    assert _count_before(tmp_path, times, "2026-11-24", 2) == expected


def test_count_departures_before_et_hour_across_dst(tmp_path: Path) -> None:
    """In EDT the UTC offset is -4: 05:30Z is 01:30 ET, 06:30Z is 02:30 ET."""
    times = ["2026-07-15T05:30:00+00:00", "2026-07-15T06:30:00+00:00"]
    assert _count_before(tmp_path, times, "2026-07-15", 2) == 1


def test_count_departures_before_et_hour_matches_the_check_call_site() -> None:
    """The NJT branch must call the helper on tomorrow's board with hour 2.

    The 02:00 cut mirrors the departures query window (today's midnight + 26
    h); a different hour here would excuse or fail the wrong trains.
    """
    text = E2E_SCRIPT.read_text()
    call = re.search(
        r'count_departures_before_et_hour "\$TMPDIR/resp\.json" "\$tomorrow" (\d+)',
        text,
    )
    assert call, "NJT 0-SCHEDULED branch no longer calls the helper"
    assert call.group(1) == "2", f"hour argument is {call.group(1)}, expected 2"


# ── LIRR / MNR `lines` use MTA's numeric alert route ids (issue #1994) ──────

MTA_RAILROAD_ROUTES = {"LIRR": LIRR_ROUTES, "MNR": MNR_ROUTES}
# e2e-api-test.sh MAX_ALERT_LINES: a pair served by more routes is a trunk.
MAX_ALERT_LINES = 3


def _alert_route_ids_serving(source: str, origin: str, dest: str) -> list[str]:
    """GTFS route ids of every topology route stopping at both stations."""
    by_line_code = {
        code: rid for rid, (code, _, _) in MTA_RAILROAD_ROUTES[source].items()
    }
    ids = set()
    for route in get_routes_for_data_source(source):
        if origin in route.stations and dest in route.stations:
            for code in route.line_codes:
                assert code in by_line_code, (
                    f"{route.id} line code {code} has no GTFS route id in "
                    f"{source}_ROUTES, so its alerts cannot be keyed"
                )
                ids.add(by_line_code[code])
    return sorted(ids, key=int)


MTA_RAILROAD_ROUTE_ROWS = [
    (no, e) for no, e in ROUTES if _fields(e)["data_source"] in MTA_RAILROAD_ROUTES
]


@pytest.mark.parametrize(
    "line_no,entry", MTA_RAILROAD_ROUTE_ROWS, ids=_ids(MTA_RAILROAD_ROUTE_ROWS)
)
def test_mta_railroad_lines_list_every_serving_route_id(
    line_no: int, entry: str
) -> None:
    """`lines` must be exactly the alert ids of every route serving the pair.

    planned_work_note excuses an empty board only when EVERY listed line has
    planned work, so a missing route id would excuse the pair while another
    branch still serves it, and a stray one would make it inexcusable. Trunks
    served by more than MAX_ALERT_LINES routes stay empty.
    """
    fields = _fields(entry)
    expected = _alert_route_ids_serving(
        fields["data_source"], fields["from"], fields["to"]
    )
    if len(expected) > MAX_ALERT_LINES:
        expected = []
    actual = fields["lines"].split(",") if fields["lines"] else []
    print(f"{fields['label']}: lines={actual} serving route ids={expected}")
    assert actual == expected, (
        f"e2e-api-test.sh:{line_no}: {fields['label']} lists lines={actual}; the "
        f"routes serving {fields['from']}->{fields['to']} have alert ids {expected}"
    )


def test_every_mta_railroad_row_is_checked() -> None:
    assert len(MTA_RAILROAD_ROUTE_ROWS) >= 10, MTA_RAILROAD_ROUTE_ROWS


# Headlines from production /api/v2/alerts/service (2026-11-22).
LIRR_SYSTEM_NOTICE = "Alcohol is not allowed on LIRR trains or at stations"
LIRR_BUS_SUBSTITUTION = "Buses replace trains between Great Neck and Port Washington"


def test_lirr_bus_substitution_excuses_its_branch(tmp_path: Path) -> None:
    """The #1960/#1961 case: Port Washington under a bus substitution."""
    rc, out = _legs_note(
        tmp_path,
        [("LIRR", "9", LIRR_BUS_SUBSTITUTION, "0")],
        "planned_work_note",
        "LIRR",
        "9",
    )
    assert (rc, out) == (0, LIRR_BUS_SUBSTITUTION)


def test_lirr_system_wide_notice_never_excuses(tmp_path: Path) -> None:
    """MTA lists every route id on system notices; none is a closure."""
    rows = [("LIRR", rid, LIRR_SYSTEM_NOTICE, "0") for rid in LIRR_ROUTES]
    for lines in ("9", "1,5", "4,13"):
        rc, _ = _legs_note(tmp_path, rows, "planned_work_note", "LIRR", lines)
        assert rc == 1, f"system notice excused LIRR lines {lines}"


def test_mnr_bus_substitution_on_one_route_does_not_excuse_another(
    tmp_path: Path,
) -> None:
    rows = [("MNR", "6", "Buses replace trains between Bridgeport and Waterbury", "0")]
    assert _legs_note(tmp_path, rows, "planned_work_note", "MNR", "6")[0] == 0
    assert _legs_note(tmp_path, rows, "planned_work_note", "MNR", "3")[0] == 1


def test_subway_planned_work_is_not_closure_gated(tmp_path: Path) -> None:
    """The gate is source-scoped; subway keeps the any-planned-work rule."""
    rows = [("SUBWAY", "4", "[4] runs local between 125 St and Grand Central", "0")]
    assert _legs_note(tmp_path, rows, "planned_work_note", "SUBWAY", "4")[0] == 0


# --- Empty-board "ran recently" WARN is evening-only (issue #2003) ----------
#
# The script's real `0 trains` branch is run in bash with the hour, source and
# recent-departures response controlled. Before SCHEDULE_QUIET_FROM_HOUR the
# GTFS merge keeps a working board non-empty, so an empty one must FAIL even
# when trains ran recently: recent-departures is a separate query and would
# otherwise mask a departures regression that empties every board.


def _empty_board_branch() -> str:
    """The `if pw_note=$(planned_work_note ...` ... `fi` block, verbatim."""
    match = re.search(
        r"^    if pw_note=\$\(planned_work_note .*?^    fi$",
        E2E_SCRIPT.read_text(),
        re.DOTALL | re.MULTILINE,
    )
    assert match, f"No empty-board branch in {E2E_SCRIPT.name}"
    return match.group(0)


def _run_empty_board_branch(
    tmp_path: Path, source: str, hour: int, recent: list[dict]
) -> tuple[str, list[str]]:
    (tmp_path / "recent.json").write_text(json.dumps({"departures": recent}))
    program = "\n".join(
        [
            'TMPDIR="$1"; API=http://api; source="$2"; from=A; to=B; lines=""',
            "label=test; FAILED_ROUTES=(); RAN_RECENTLY_WINDOW_MINUTES=240",
            _shell_assignment("SCHEDULE_QUIET_FROM_HOUR"),
            "planned_work_note() { return 1; }",
            f"current_et_hour() {{ echo {hour}; }}",
            'api() { echo "$1" >> "$TMPDIR/calls.txt";'
            ' cp "$TMPDIR/recent.json" "$TMPDIR/resp.json"; echo 200; }',
            'warn() { echo "WARN $1"; }',
            'fail() { echo "FAIL $1"; }',
            _empty_board_branch(),
        ]
    )
    result = subprocess.run(
        ["bash", "-c", program, "bash", str(tmp_path), source],
        capture_output=True,
        text=True,
    )
    calls_file = tmp_path / "calls.txt"
    calls = calls_file.read_text().split() if calls_file.exists() else []
    print(f"source={source} hour={hour} recent={recent}")
    print(f"stdout={result.stdout!r} stderr={result.stderr!r} api_calls={calls}")
    assert not result.stderr, f"shell error: {result.stderr}"
    return result.stdout.strip(), calls


def _shell_assignment(name: str) -> str:
    match = re.search(rf"^{name}=\S+$", E2E_SCRIPT.read_text(), re.MULTILINE)
    assert match, f"No top-level {name}= in {E2E_SCRIPT.name}"
    return match.group(0)


@pytest.mark.parametrize(
    "source,hour,recent,expected",
    [
        # Evening, a train ran recently: the service day is over.
        ("AMTRAK", 20, [{"is_cancelled": False}], "WARN"),
        ("NJT", 23, [{"is_cancelled": False}], "WARN"),
        # Mid-day and early morning stay strict even though trains ran.
        ("AMTRAK", 14, [{"is_cancelled": False}], "FAIL"),
        ("NJT", 1, [{"is_cancelled": False}], "FAIL"),
        # The subway runs all night: an empty board is never end of service.
        ("SUBWAY", 22, [{"is_cancelled": False}], "FAIL"),
        # Only cancelled trains, or none at all, did not run.
        ("NJT", 21, [{"is_cancelled": True}], "FAIL"),
        ("NJT", 21, [], "FAIL"),
    ],
)
def test_empty_board_ran_recently_warn_is_evening_only(
    tmp_path: Path, source: str, hour: int, recent: list[dict], expected: str
) -> None:
    out, calls = _run_empty_board_branch(tmp_path, source, hour, recent)
    assert out.startswith(expected), f"expected {expected}, got {out!r}"
    if hour < 20 or source == "SUBWAY":
        assert not calls, f"recent-departures queried outside the gate: {calls}"
    else:
        assert any("/trains/recent-departures?" in c for c in calls), calls


# --- Phase 2 interpreter (#2200) ---
#
# route_topology imports trackrat.config.* (and, through the package, settings.py's
# pydantic), so under bare system python3 the random-route picker failed to import
# and Phase 2 was silently skipped. backend_python runs it in backend_v2's Poetry
# virtualenv when poetry is available, else falls back to bare python3.

REPO_ROOT = E2E_SCRIPT.parents[1]
POETRY = shutil.which("poetry")
# Prints which interpreter ran and whether the picker's import resolves there.
PROBE = (
    "import sys\n"
    "try:\n"
    "    import trackrat.config.route_topology as rt\n"
    "    n = len(rt.get_routes_for_data_source('NJT'))\n"
    "except ImportError as e:\n"
    "    n = repr(e)\n"
    "print(sys.prefix)\n"
    "print(n)"
)


def _bare_python_bin(tmp_path: Path) -> Path:
    """A PATH dir whose only python3 is the base (non-venv) interpreter."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    base = Path(sys.base_prefix) / "bin" / "python3"
    assert base.exists(), f"base interpreter missing: {base}"
    (bin_dir / "python3").symlink_to(base)
    return bin_dir


def _run_backend_python(repo_root: Path, path: str) -> tuple[int, list[str]]:
    script = f'REPO_ROOT="{repo_root}"\n{_shell_function("backend_python")}\n'
    script += f"backend_python -c {shlex.quote(PROBE)}\n"
    env = {"PATH": path, "HOME": os.environ.get("HOME", "/tmp")}
    proc = subprocess.run(
        ["/bin/bash", "-c", script], capture_output=True, text=True, env=env
    )
    print(f"PATH={path}\nrc={proc.returncode}\nstdout:\n{proc.stdout}")
    print(f"stderr:\n{proc.stderr}")
    return proc.returncode, proc.stdout.splitlines()


@pytest.mark.skipif(POETRY is None, reason="poetry not on PATH")
def test_backend_python_runs_the_picker_in_the_poetry_venv(tmp_path: Path) -> None:
    """With poetry available, route_topology imports even though the only bare
    python3 on PATH cannot see the backend."""
    bare = _bare_python_bin(tmp_path)
    rc, out = _run_backend_python(REPO_ROOT, f"{bare}:{Path(POETRY).parent}")
    assert rc == 0
    prefix, njt_routes = out[-2], out[-1]
    assert prefix != sys.base_prefix, "ran bare python3, not the Poetry venv"
    assert njt_routes.isdigit() and int(njt_routes) > 0, njt_routes


def test_backend_python_falls_back_to_python3_without_poetry(tmp_path: Path) -> None:
    """No poetry on PATH: the bare python3 runs, and the import error surfaces so
    the caller's fail-soft 'Skipping random routes' branch is taken."""
    bare = _bare_python_bin(tmp_path)
    rc, out = _run_backend_python(REPO_ROOT, str(bare))
    assert rc == 0
    assert out[-2] == sys.base_prefix, f"expected bare python3, ran {out[-2]}"
    assert "ModuleNotFoundError" in out[-1], out[-1]


@pytest.mark.skipif(POETRY is None, reason="poetry not on PATH")
def test_backend_python_falls_back_when_the_venv_cannot_import_trackrat(
    tmp_path: Path,
) -> None:
    """poetry present but no backend project at REPO_ROOT: the probe fails and
    bare python3 runs instead of poetry erroring out."""
    bare = _bare_python_bin(tmp_path)
    rc, out = _run_backend_python(tmp_path, f"{bare}:{Path(POETRY).parent}")
    assert rc == 0
    assert out[-2] == sys.base_prefix, f"expected bare python3, ran {out[-2]}"


def test_random_route_picker_runs_through_backend_python() -> None:
    """The Phase 2 call site uses backend_python, not bare python3."""
    text = E2E_SCRIPT.read_text()
    picker = re.search(r"^  if (\S+) -c \"\nimport random, importlib\.util", text, re.M)
    assert picker, "Phase 2 random-route picker call site not found"
    assert picker.group(1) == "backend_python", picker.group(0)
