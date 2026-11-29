#!/usr/bin/env python3
"""Capture RidePATH arrivals and TrackRat PATH departures side by side (issue #2005).

Ground truth fails every weekday at ~08:20 ET with the second upcoming PATH
train missing from TrackRat. A single ground-truth sample cannot say whether
that train was never created, created late, created then expired, or created
and hidden, so this polls both sides every ``--interval`` seconds across the
window and writes one JSON line per poll:

    {"captured_at": ..., "ridepath": <raw RidePATH body>,
     "trackrat": {"PHO-PWC": {"cached": <body>, "uncached": <body>}, ...}}

``cached`` is the exact request ground truth makes, so it can be served from
the 120 s departures cache. ``uncached`` adds a ``lines`` filter naming every
PATH line, which bypasses that cache without dropping any PATH row, so the two
together separate collector lag from cache lag. The raw RidePATH body is kept
whole so a poll can be replayed through the collector's own discovery code.

Run from the repo root using the backend poetry environment:
    cd backend_v2 && poetry run python3 ../scripts/path-capture.py [base_url] \
        [--start 08:10] [--end 08:35] [--interval 30] [--output FILE]

Start it before 08:10 ET on a weekday; it waits for --start and exits at --end.
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta
from typing import Any

import httpx

# Add backend src to path so trackrat package is importable
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend_v2", "src"))

from trackrat.collectors.path.collector import (  # noqa: E402
    _get_destination_station_from_headsign,
    _match_in_order,
)
from trackrat.collectors.path.ridepath_client import (  # noqa: E402
    RIDEPATH_API_URL,
    PathArrival,
    RidePathClient,
)
from trackrat.config.route_topology import get_routes_for_data_source  # noqa: E402
from trackrat.utils.time import ET, now_et  # noqa: E402

# The (origin, destination) pairs ground truth keeps failing on (#1973, #1976, #1989).
ROUTES: tuple[tuple[str, str], ...] = (("PHO", "PWC"), ("PJS", "P33"), ("P33", "PJS"))


def all_path_line_codes() -> str:
    """Every PATH line code, comma-joined, for a cache-bypassing ``lines`` filter."""
    return ",".join(
        sorted(
            {
                code
                for route in get_routes_for_data_source("PATH")
                for code in route.line_codes
            }
        )
    )


def capture_window(start: str, end: str, now: datetime) -> tuple[datetime, datetime]:
    """Resolve HH:MM start/end times to ET datetimes on ``now``'s ET date.

    Raises:
        ValueError: if a time is malformed or end is not after start
    """
    day = now.astimezone(ET).date()
    bounds = []
    for value in (start, end):
        clock = datetime.strptime(value, "%H:%M").time()
        bounds.append(ET.localize(datetime.combine(day, clock)))
    if bounds[1] <= bounds[0]:
        raise ValueError(f"--end {end} must be after --start {start}")
    return bounds[0], bounds[1]


def origin_trains(
    arrivals: list[PathArrival], origin: str, destination: str
) -> list[datetime]:
    """RidePATH times of trains at ``origin`` headed to ``destination``, ascending."""
    return sorted(
        arrival.arrival_time
        for arrival in arrivals
        if arrival.station_code == origin
        and _get_destination_station_from_headsign(arrival.headsign) == destination
    )


def trackrat_trains(body: dict[str, Any]) -> list[tuple[datetime, str, str]]:
    """(departure time, observation type, train_id) per TrackRat row, ascending.

    The departure time is actual, else updated, else scheduled — the same
    precedence ground truth uses, so a row lines up here as it would there.
    """
    rows = []
    for dep in body.get("departures", []):
        times = dep.get("departure", {})
        stamp = (
            times.get("actual_time")
            or times.get("updated_time")
            or times.get("scheduled_time")
        )
        if stamp:
            rows.append(
                (
                    datetime.fromisoformat(stamp),
                    dep.get("observation_type", ""),
                    dep.get("train_id", ""),
                )
            )
    return sorted(rows)


def unmatched_trains(
    ridepath_times: list[datetime],
    trackrat_times: list[datetime],
    tolerance_minutes: float,
) -> list[datetime]:
    """RidePATH trains with no TrackRat row, pairing one-to-one in time order."""
    paired = _match_in_order(ridepath_times, trackrat_times, tolerance_minutes)
    return [t for i, t in enumerate(ridepath_times) if i not in paired]


def summarize(record: dict[str, Any], tolerance_minutes: float) -> list[str]:
    """Human-readable lines for one poll: each route's RidePATH and uncached TrackRat trains."""
    hhmmss = lambda t: t.astimezone(ET).strftime("%H:%M:%S")  # noqa: E731
    lines = [f"=== {record['captured_at']} ==="]
    if "error" in record["ridepath"]:
        lines.append(f"  RidePATH error: {record['ridepath']['error']}")
        return lines
    arrivals = RidePathClient()._parse_response(record["ridepath"])
    for origin, destination in ROUTES:
        key = f"{origin}-{destination}"
        gt = origin_trains(arrivals, origin, destination)
        body = record["trackrat"][key]["uncached"]
        lines.append(f"  {key} RidePATH: {' '.join(hhmmss(t) for t in gt) or '-'}")
        if "error" in body:
            lines.append(f"  {key} TrackRat error: {body['error']}")
            continue
        # Only rows near the RidePATH horizon; the full response is in the JSONL.
        horizon = (gt[-1] if gt else now_et()) + timedelta(minutes=10)
        rows = [r for r in trackrat_trains(body) if r[0] <= horizon]
        for stamp, observation, train_id in rows[-8:]:
            lines.append(f"      TR {hhmmss(stamp)} {observation:<9} {train_id}")
        missing = unmatched_trains(gt, [r[0] for r in rows], tolerance_minutes)
        if missing:
            lines.append(
                f"  {key} MISSING from TrackRat: {' '.join(hhmmss(t) for t in missing)}"
            )
    return lines


def fetch_json(
    client: httpx.Client, url: str, params: dict[str, Any] | None = None
) -> dict[str, Any]:
    """GET a JSON body, recording a failure as ``{"error": ...}`` instead of raising."""
    try:
        response = client.get(url, params=params)
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPError, ValueError) as e:
        return {"error": f"{type(e).__name__}: {e}"}


def poll(client: httpx.Client, base_url: str, line_codes: str) -> dict[str, Any]:
    """One capture: the raw RidePATH body plus both TrackRat variants per route."""
    record: dict[str, Any] = {"captured_at": now_et().isoformat(), "trackrat": {}}
    record["ridepath"] = fetch_json(client, RIDEPATH_API_URL)
    url = f"{base_url.rstrip('/')}/api/v2/trains/departures"
    for origin, destination in ROUTES:
        # Same parameters as ground-truth-validate.py's fetch_trackrat_departures.
        params = {
            "from": origin,
            "to": destination,
            "limit": 50,
            "hide_departed": "false",
            "data_sources": "PATH",
        }
        record["trackrat"][f"{origin}-{destination}"] = {
            "cached": fetch_json(client, url, params),
            "uncached": fetch_json(client, url, {**params, "lines": line_codes}),
        }
    return record


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Capture RidePATH vs TrackRat PATH departures (issue #2005)."
    )
    parser.add_argument(
        "base_url",
        nargs="?",
        # The #2005 failures were all seen by the production health check.
        default="https://apiv2.trackrat.net",
        help="TrackRat API base URL (default: production)",
    )
    parser.add_argument(
        "--start",
        default="08:10",
        help="ET start time HH:MM (default: 08:10; starts at once if past)",
    )
    parser.add_argument(
        "--end", default="08:35", help="ET end time HH:MM (default: 08:35)"
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=30.0,
        help="Seconds between polls (default: 30)",
    )
    parser.add_argument(
        "--tolerance",
        type=float,
        default=2.0,
        help="Minutes for the console MISSING flag (default: 2.0, as ground truth)",
    )
    parser.add_argument(
        "--output", help="JSONL output path (default: path-capture-YYYYMMDD.jsonl)"
    )
    args = parser.parse_args()

    now = now_et()
    start, end = capture_window(args.start, args.end, now)
    if now >= end:
        sys.exit(
            f"Capture window {args.start}-{args.end} ET has already ended ({now:%H:%M} ET)"
        )
    if now.weekday() >= 5:
        print(
            "WARNING: weekend — the #2005 failure has only been seen on weekdays",
            file=sys.stderr,
        )
    output = args.output or f"path-capture-{now:%Y%m%d}.jsonl"
    if now < start:
        print(f"Waiting until {start:%H:%M} ET...")
        time.sleep((start - now).total_seconds())

    line_codes = all_path_line_codes()
    polls = 0
    with httpx.Client(
        timeout=15, headers={"User-Agent": "TrackRat-path-capture"}
    ) as client, open(output, "a") as out:
        while now_et() < end:
            began = time.monotonic()
            record = poll(client, args.base_url, line_codes)
            out.write(json.dumps(record) + "\n")
            out.flush()
            polls += 1
            print("\n".join(summarize(record, args.tolerance)), flush=True)
            time.sleep(max(0.0, args.interval - (time.monotonic() - began)))
    print(f"Wrote {polls} polls to {output}")


if __name__ == "__main__":
    main()
