#!/usr/bin/env bash
# e2e-api-test.sh - End-to-end API validation mimicking iOS app behavior
#
# Pre-loop: Tests congestion API (network-wide + per data source)
#
# Per-route loop (Phase 1: fixed routes, Phase 2: random routes):
#   1. Fetch departures for a route
#   2. Fetch train detail (with predictions) for the first active train
#   3. Fetch track + delay predictions at ML-enabled stations
#   4. Fetch route history (7-day stats: OTP, delay breakdown)
#   5. Fetch route summary (headline, body, metrics)
#
# Phase 2 randomly selects additional routes from the backend route topology
# and runs the same validation. Deduplicates against fixed routes.
#
# Usage: ./scripts/e2e-api-test.sh [base_url] [--no-random] [--seed N]
#   base_url     defaults to https://staging-api.trackrat.net
#   --no-random  skip random route phase
#   --seed N     reproducible random selection

set -euo pipefail

BASE="https://staging-api.trackrat.net"
NO_RANDOM=false
SEED=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --no-random) NO_RANDOM=true; shift ;;
    --seed) SEED="$2"; shift 2 ;;
    *) BASE="$1"; shift ;;
  esac
done
API="$BASE/api/v2"
# Backend schedules run on Eastern time regardless of where this script runs
# (CI containers are UTC). Day-of-week must be Eastern too: from 19:00 ET the
# UTC date has already rolled over, so Sunday evening would read as Monday and
# test weekday-only routes that have no service (issue #1998).
et_date() { TZ=America/New_York date "$@"; }
TODAY=$(et_date +%Y-%m-%d)
DOW=$(et_date +%u)  # 1=Monday .. 7=Sunday
IS_WEEKEND=false
[[ "$DOW" -ge 6 ]] && IS_WEEKEND=true
DOW_NAME=$(et_date +%A)
PASS=0
FAIL=0
WARN=0
SKIP=0
TMPDIR=$(mktemp -d)
trap 'rm -rf "$TMPDIR"' EXIT
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

# python3 with the backend importable. route_topology's package imports
# (trackrat.config.*, and through it settings.py's pydantic) resolve only in
# backend_v2's Poetry virtualenv, so run there when poetry can; otherwise fall
# back to bare python3 and let the caller's import error surface (#2200).
backend_python() {
  if command -v poetry >/dev/null 2>&1 \
    && poetry -C "$REPO_ROOT/backend_v2" run python3 -c 'import trackrat' >/dev/null 2>&1; then
    poetry -C "$REPO_ROOT/backend_v2" run python3 "$@"
  else
    python3 "$@"
  fi
}

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BOLD='\033[1m'
NC='\033[0m'

FAILED_ROUTES=()
SLOW_THRESHOLD=5  # seconds
# Hour (ET) from which an all-OBSERVED NJT or Amtrak board stops being
# suspicious. For Amtrak: the 00:45 ET job (scheduler.generate_amtrak_schedules) creates SCHEDULED
# rows for both today AND tomorrow, so next-day rows exist in the DB all day —
# but the departures endpoint serves a 26-hour window from today's midnight
# ET, so only next-day departures before 02:00 ET can appear, and Amtrak runs
# none then on these routes. Amtrak's last departures run to roughly 23:30 and
# are discovered ~an hour ahead, so the day's visible SCHEDULED records are
# exhausted well before midnight. NJT shares the gate, but only on pairs with
# no departure before 02:00 ET tomorrow (see the 0-SCHEDULED check, #2003).
SCHEDULE_QUIET_FROM_HOUR=20

# How far /trains/recent-departures looks back (its maximum) when a route's
# board is empty: trains that already ran mean the service day is over, not
# that the route is dark (issue #2003).
RAN_RECENTLY_WINDOW_MINUTES=240

# Sampled at each check site rather than once at startup: a full run makes
# hundreds of curls and takes 20-40+ minutes, so a start-time snapshot drifts
# across the very boundaries these checks key on (a 00:35 start reaching the
# subway trip pairs at 01:10 would FAIL instead of WARNing as overnight; same
# skew at the 06:00 boundary and the Amtrak evening gate).
current_et_hour() { et_date +%-H; }

# Departures in a departures-response FILE that leave on DATE (YYYY-MM-DD)
# before HOUR:00, both in ET. A next-day board's 24:xx GTFS trips fall on the
# day after DATE, so they are not counted.
count_departures_before_et_hour() {
  python3 -c "
import json, sys
from datetime import datetime
from zoneinfo import ZoneInfo
path, day, hour = sys.argv[1], sys.argv[2], int(sys.argv[3])
et = ZoneInfo('America/New_York')
times = [
    datetime.fromisoformat(d['departure']['scheduled_time']).astimezone(et)
    for d in json.load(open(path))['departures']
    if d['departure'].get('scheduled_time')
]
print(sum(1 for t in times if t.date().isoformat() == day and t.hour < hour))
" "$1" "$2" "$3"
}

pass() { printf "  ${GREEN}PASS${NC} %s\n" "$1"; PASS=$((PASS + 1)); }
fail() { printf "  ${RED}FAIL${NC} %s\n" "$1"; FAIL=$((FAIL + 1)); }
fail_v() { printf "  ${RED}FAIL${NC} %s\n       %s\n" "$1" "$2"; FAIL=$((FAIL + 1)); }
warn() { printf "  ${YELLOW}WARN${NC} %s\n" "$1"; WARN=$((WARN + 1)); }
skip() { printf "  ${YELLOW}SKIP${NC} %s\n" "$1"; SKIP=$((SKIP + 1)); }
urlencode() { jq -rn --arg v "$1" '$v | @uri'; }

# Fetch URL, write body to $TMPDIR/resp.json, print HTTP status code.
# Also writes response time (seconds) to $TMPDIR/last_time.txt for check_timing().
# Usage: api <url> [max_time]
api() {
  local result max_time="${2:-15}"
  > "$TMPDIR/resp.json"  # Clear stale response from previous call
  result=$(curl -s -o "$TMPDIR/resp.json" -w "%{http_code} %{time_total}" --max-time "$max_time" "$1" 2>/dev/null) || result="000 0"
  echo "${result#* }" > "$TMPDIR/last_time.txt"
  echo "${result%% *}"
}

# Print response body snippet on error (first 200 chars of JSON message or raw body)
print_error_body() {
  if [[ -f "$TMPDIR/resp.json" ]]; then
    local msg
    msg=$(jq -r '.detail // .message // .error // empty' "$TMPDIR/resp.json" 2>/dev/null)
    if [[ -n "$msg" ]]; then
      printf "       Body: %.200s\n" "$msg"
    else
      printf "       Body: %.200s\n" "$(head -c 200 "$TMPDIR/resp.json" 2>/dev/null)"
    fi
  fi
}

# Print timing warning if response was slow
check_timing() {
  local t
  t=$(cat "$TMPDIR/last_time.txt" 2>/dev/null) || t="0"
  if [[ -n "$t" ]] && awk "BEGIN{exit !($t > $SLOW_THRESHOLD)}" 2>/dev/null; then
    printf "  ${YELLOW}SLOW${NC} %.1fs (threshold: ${SLOW_THRESHOLD}s)\n" "$t"
  fi
}

# True unless the backend's own GTFS timetable has no trips on this pair today.
# A failed lookup counts as service, so an outage can't hide behind a skip.
# Usage: has_timetable_today from to source [lines]
has_timetable_today() {
  [[ "$(api "$API/trains/departures?from=$1&to=$2&date=$TODAY&schedule_only=true&limit=1&data_sources=$3&lines=${4:-}")" != "200" ]] ||
    [[ "$(jq '.departures | length' "$TMPDIR/resp.json")" -gt 0 ]]
}

# Why a weekday-only pair has no service today; returns 1 when it has service.
# Weekends come from the clock, weekday holidays from the timetable (#2017).
# Usage: weekday_service_gap from to source [lines]
weekday_service_gap() {
  if [[ "$IS_WEEKEND" == "true" ]]; then
    echo "today is $DOW_NAME"
  elif ! has_timetable_today "$@"; then
    echo "no timetabled trips today"
  else
    return 1
  fi
}

# --- Preflight ---

command -v jq >/dev/null 2>&1 || { echo "jq is required"; exit 1; }

echo -e "${BOLD}TrackRat E2E API Test${NC}"
echo -e "Target: $BASE"
echo -e "Date:   $TODAY ($DOW_NAME)\n"

echo -e "${BOLD}Health check...${NC}"
code=$(api "$BASE/health")
if [[ "$code" != "200" ]]; then
  echo -e "${RED}Health check failed (HTTP $code). Aborting.${NC}"
  exit 1
fi
status=$(jq -r '.status' "$TMPDIR/resp.json")
env=$(jq -r '.environment // "unknown"' "$TMPDIR/resp.json")
echo -e "Status: $status | Environment: $env"

# Data sources this deployment has turned off via TRACKRAT_DISABLED_DATA_SOURCES,
# read from /health. Disabled systems serve no departures/trips, so we SKIP them
# instead of reporting spurious failures (mirrors the weekday-only skip below).
DISABLED_SOURCES=$(jq -r '.data_sources.disabled // [] | join(" ")' "$TMPDIR/resp.json" 2>/dev/null || echo "")
if [[ -n "$DISABLED_SOURCES" ]]; then
  echo -e "Disabled data sources: ${DISABLED_SOURCES}"
fi
echo ""

# True if data source $1 is disabled on this deployment (case-insensitive).
is_source_disabled() {
  local needle=" ${1^^} " haystack=" ${DISABLED_SOURCES^^} "
  [[ -n "$DISABLED_SOURCES" && "$haystack" == *"$needle"* ]]
}

# Map a station code to its transit system, but only for systems that can be
# disabled AND appear in trip-search pairs. Only BART uses a distinguishable
# prefix here; the other disabled-capable systems (WMATA/MBTA/METRA) are not
# part of the transfer network, so they never reach trip search.
station_system() {
  case "$1" in
    BART_*) echo "BART" ;;
    *) echo "" ;;
  esac
}

# --- Active planned work ---
#
# Agencies close segments and truncate lines constantly, especially at weekends,
# and the backend reports that faithfully: a line running only part of its route
# genuinely has no through service, so a hardcoded terminal-to-terminal pair
# returns 0 trains and the suite calls it a failure. Three subway pairs failed
# that way on 2026-08-08 while the backend was completely correct, and which
# pairs failed rotated between runs, so the output could not be trusted at a
# glance (issue #1771).
#
# TrackRat already collects the answer. `/api/v2/alerts/service` carries MTA,
# NJT and SEPTA alerts with `affected_route_ids` and `active_periods`, so an
# empty board can be checked against the agency's own explanation rather than
# guessed at from the clock.
#
# Indexed once here as `SOURCE<TAB>ROUTE_ID<TAB>headline<TAB>suspended<TAB>closed_stops`,
# filtered to planned_work active at this moment. Alerts are advisory for this
# suite — if the endpoint is unreachable the file is empty and every check keeps
# its original strictness.
#
# `suspended` is 1 when the alert suspends a segment of *that row's own* line —
# MTA's "No [L] between …" or "[3] is suspended", case-insensitive and anywhere
# in the text — and 0 otherwise. Most planned work is not a closure (skip-stops,
# local running, reduced frequency, entrance changes; 14 subway alerts on
# 2026-10-11 touched 13 lines, only 2 were suspensions), and "no [1] at <stop>"
# closes one station, not the line. Classified against the full header_text,
# not the 120-char headline: one alert can suspend several lines in turn
# ("No [4] between … No [6] between …"), and later clauses fall past the cut.
# The bracketed id must be the row's own, so the [6] row is judged by its own
# clause, not the [4] one (issue #1884).
#
# `closed_stops` lists the stations a subway "no [7] at <stop>" alert closes to
# that row's own line, as space-separated TrackRat codes, and is empty for every
# other row. It comes from the alert's `affected_stop_ids`, never from the
# station name in the text. TrackRat subway codes are "S" + the GTFS parent
# stop id (config/stations/subway.py), and MTA names stations by parent id.
# The API lists an alert's stops without saying which line each belongs to, so
# an alert closing stations to two lines fills neither row: a miss keeps the
# check strict, while a wrong attribution would hide a real empty search.
# One station closure never excuses a line. It only lets a transfer pair whose
# own origin or destination is closed count that line as down for the pair
# (required_legs_note, issue #2008).
echo -e "${BOLD}Service alerts...${NC}"
: > "$TMPDIR/planned_work.tsv"
if curl -s -f --max-time 20 -o "$TMPDIR/alerts.json" "$API/alerts/service" 2>/dev/null; then
  python3 - "$TMPDIR/alerts.json" "$TMPDIR/planned_work.tsv" <<'PY' 2>/dev/null || true
import json, re, sys, time

with open(sys.argv[1]) as fh:
    payload = json.load(fh)
alerts = payload.get("alerts", payload) if isinstance(payload, dict) else payload
now = int(time.time())


def active(alert):
    # No active_periods means the alert carries no window and is in force now.
    periods = alert.get("active_periods") or []
    if not periods:
        return True
    return any(
        (p.get("start") is None or p["start"] <= now)
        and (p.get("end") is None or p["end"] >= now)
        for p in periods
    )


rows = []
for alert in alerts:
    if alert.get("alert_type") != "planned_work" or not active(alert):
        continue
    text = " ".join((alert.get("header_text") or "").split())
    closure_lines = set(re.findall(r"\bno \[(\w+)\] at\b", text, re.IGNORECASE))
    for route_id in alert.get("affected_route_ids") or []:
        line = re.escape(f"[{route_id}]")
        suspended = re.search(
            rf"\bno {line} between|{line} (?:is|are) suspended", text, re.IGNORECASE
        )
        closed_stops = ""
        if alert.get("data_source") == "SUBWAY" and closure_lines == {route_id}:
            closed_stops = " ".join(
                f"S{stop_id}" for stop_id in alert.get("affected_stop_ids") or []
            )
        rows.append(
            f"{alert.get('data_source', '')}\t{route_id}\t{text[:120]}"
            f"\t{int(bool(suspended))}\t{closed_stops}"
        )

with open(sys.argv[2], "w") as out:
    out.write("\n".join(sorted(set(rows))) + ("\n" if rows else ""))
PY
  pw_count=$(wc -l < "$TMPDIR/planned_work.tsv" | tr -d ' ')
  echo -e "Active planned work: ${pw_count} line(s) affected"
else
  echo -e "${YELLOW}Service alerts unavailable — empty boards will not be excused${NC}"
fi
echo ""

# NJT's parser types every non-RSS advisory as "planned_work" with an
# open-ended active window (start=pubdate, end=None), so for NJT alert_type
# means "advisory", not "closure" — a months-old line-scoped notice (fare
# change, schedule pamphlet) would otherwise permanently excuse a dark NEC or
# NJCL board. NJT rows therefore get an extra gate: the headline itself must
# look closure-shaped. LIRR and MNR rows get the same gate for a related
# reason: MTA's railroad feeds tag system-wide notices as planned work against
# every route id at once ("Alcohol is not allowed on LIRR trains…", "LIRR trains
# run on a weekend schedule on Thanksgiving Day"), which would excuse every LIRR
# or MNR pair while one was in force (issue #1994). Subway keeps the alert_type
# contract as designed. Matches the NJT planned-work sample in the collector's
# own tests (tests/unit/collectors/test_service_alerts.py: "Service suspended
# between A and B." — caught by "suspend") and MTA's bus-substitution wording
# ("Buses replace trains between Bridgeport and Waterbury").
CLOSURE_GATED_SOURCES='^(NJT|LIRR|MNR)$'
CLOSURE_HEADLINE_RE='suspend|no (rail |train )?service|bus(es)? (will )?(replace|substitut)|shuttle|not operat|closed|cancel'

# Echo a planned-work headline when EVERY line serving a pair has active work.
# Usage: planned_work_note <data_source> <comma-separated line codes>
#
# Requiring *all* of them is the point. Many lines carry some planned work at
# any hour — 18 subway lines did during the run that motivated this — so
# excusing a pair because one of its lines is touched would suppress genuine
# outages wholesale. A pair served by a single line needs that line closed; a
# multi-line trunk is never excused by one branch's work, which is why
# many-line pairs deliberately leave the field empty.
#
# Pass `suspended` as a third argument to count only rows the indexer
# classified as a suspension of that line (see required_legs_note). A fourth
# argument, the pair's space-separated endpoint codes, also counts a row that
# closes one of those stations to that line.
planned_work_note() {
  local source="$1" lines="$2" only_suspended="${3:-}" endpoints="${4:-}" line note first=""
  [[ -z "$lines" || ! -s "$TMPDIR/planned_work.tsv" ]] && return 1
  local IFS=,
  for line in $lines; do
    note=$(awk -F'\t' -v s="$source" -v l="$line" -v gated="$CLOSURE_GATED_SOURCES" \
      -v closure_re="$CLOSURE_HEADLINE_RE" -v susp="$only_suspended" -v ends="$endpoints" '
      function closes_endpoint(   n, i, e) {
        n = split(ends, e, " ")
        for (i = 1; i <= n; i++) if (index(" " $5 " ", " " e[i] " ")) return 1
        return 0
      }
      $1 == s && $2 == l && (s !~ gated || tolower($3) ~ closure_re) &&
        (susp == "" || $4 == "1" || closes_endpoint()) { print $3; exit }' \
      "$TMPDIR/planned_work.tsv")
    [[ -z "$note" ]] && return 1
    [[ -z "$first" ]] && first="$note"
  done
  echo "$first"
}

# Echo a suspension headline when ANY required leg of a transfer itinerary has
# EVERY one of its lines suspended.
# Usage: required_legs_note <data_source> <leg groups> [endpoints]
#   leg groups: ';'-separated legs, each the ','-separated lines that can serve
#               it — "L;4,5" is "the L, then the 4 or the 5".
#   endpoints:  the pair's origin and destination codes ("S701 SR01").
#
# A transfer trip is legitimately empty when one leg it cannot avoid is closed,
# so legs are any-of. Within a leg, every alternative must be down: Coney Island
# is reached by the D, F, N and Q, and a Q suspension alone still leaves three
# ways in. Only suspensions count (planned_work_note's `suspended` mode) — an
# any-planned-work rule would have excused nearly every transfer pair on
# 2026-10-11 (issue #1884). One exception: a line closed at the pair's own
# origin or destination counts as down for that leg ("no [7] at Flushing-Main
# St" empties Flushing↔Astoria, since only the 7 reaches Flushing). A closure
# of any other station never does. Legs are not tied to a particular endpoint,
# since the reverse search reuses the same groups (issue #2008). Two deliberate
# limits:
#   - Segment-blind, like the `lines` rule: a suspension anywhere on the L
#     excuses every L leg. `--coverage --fail-empty` is the backstop.
#   - Groups describe the lines trip search routes the pair over today, read
#     from live responses. If it gains transfer points, they can go stale.
required_legs_note() {
  local source="$1" legs="$2" endpoints="${3:-}" leg
  [[ -z "$legs" ]] && return 1
  local IFS=';'
  for leg in $legs; do
    planned_work_note "$source" "$leg" suspended "$endpoints" && return 0
  done
  return 1
}

# --- Congestion API (network-wide, tested once per data source) ---

echo -e "${BOLD}Congestion API...${NC}"

# Test with no filter first (network-wide)
code=$(api "$API/routes/congestion")
check_timing
if [[ "$code" != "200" ]]; then
  fail "Congestion (network): HTTP $code"
  print_error_body
else
  meta_trains=$(jq '.metadata.total_trains // -1' "$TMPDIR/resp.json")
  meta_agg=$(jq '.metadata.total_aggregated_segments // -1' "$TMPDIR/resp.json")
  meta_levels=$(jq '.metadata.congestion_levels | keys | length' "$TMPDIR/resp.json" 2>/dev/null || echo 0)
  positions=$(jq '.train_positions | length' "$TMPDIR/resp.json")
  agg_segs=$(jq '.aggregated_segments | length' "$TMPDIR/resp.json")

  if [[ "$meta_trains" -lt 0 ]]; then
    fail "Congestion: metadata.total_trains missing"
  else
    pass "Congestion: $meta_trains trains, $agg_segs segments, $positions positions"
  fi

  if [[ "$meta_levels" -ne 4 ]]; then
    got=$(jq -c '.metadata.congestion_levels | keys' "$TMPDIR/resp.json" 2>/dev/null)
    fail_v "Congestion: expected 4 congestion_levels" "Got: $got"
  else
    levels=$(jq -c '.metadata.congestion_levels' "$TMPDIR/resp.json")
    pass "Congestion levels: $levels"
  fi

  # Validate aggregated segment structure (spot-check first segment)
  if [[ "$agg_segs" -gt 0 ]]; then
    seg_ok=$(jq '[.aggregated_segments[0] | .from_station, .to_station, .congestion_level, .sample_count] | all(. != null)' "$TMPDIR/resp.json")
    if [[ "$seg_ok" != "true" ]]; then
      fail "Congestion: aggregated segment missing required fields"
    else
      pass "Congestion: segment structure valid"
    fi

    # Validate congestion_level values are valid enums
    bad_levels=$(jq '[.aggregated_segments[].congestion_level | select(. != "normal" and . != "moderate" and . != "heavy" and . != "severe")] | length' "$TMPDIR/resp.json")
    if [[ "$bad_levels" -gt 0 ]]; then
      sample=$(jq -r '[.aggregated_segments[].congestion_level | select(. != "normal" and . != "moderate" and . != "heavy" and . != "severe")][0]' "$TMPDIR/resp.json")
      fail_v "Congestion: $bad_levels segments with invalid congestion_level" "Got: $sample"
    else
      pass "Congestion: all congestion_level values valid"
    fi
  fi

  # Validate train position structure (spot-check first position)
  if [[ "$positions" -gt 0 ]]; then
    pos_ok=$(jq '[.train_positions[0] | .train_id, .data_source] | all(. != null)' "$TMPDIR/resp.json")
    if [[ "$pos_ok" != "true" ]]; then
      fail "Congestion: train position missing required fields"
    else
      pass "Congestion: position structure valid"
    fi
  fi
fi

# Test per data source (smoke test: just check HTTP 200)
for cong_src in NJT AMTRAK PATH LIRR MNR SUBWAY PATCO BART MBTA METRA WMATA; do
  if is_source_disabled "$cong_src"; then
    skip "Congestion ($cong_src): data source disabled"
    continue
  fi
  code=$(api "$API/routes/congestion?data_source=$cong_src")
  if [[ "$code" != "200" ]]; then
    fail "Congestion ($cong_src): HTTP $code"
    print_error_body
  else
    trains=$(jq '.metadata.total_trains // 0' "$TMPDIR/resp.json")
    pass "Congestion ($cong_src): $trains trains"
  fi
done

echo ""

# --- Routes ---
# Format: "label|from|to|data_source|ml_station|flags|lines"
#   ml_station: station code for ML prediction tests (empty if none)
#   flags:  w = weekday-only (skip on weekends and on days the backend's
#               timetable has no trips on the pair, e.g. holidays, along with
#               any trip search over the same pair; see weekday_service_gap)
#           s = schedule-only data source (skip OBSERVED check)
#   lines:  comma-separated line codes serving this pair, as they appear in
#           service alerts' `affected_route_ids`. Used only to explain an empty
#           board: a route serving 0 trains is downgraded from FAIL to WARN when
#           EVERY listed line has active planned work (see planned_work_note).
#
#           Codes must be canonical alert-namespace codes. route_topology's
#           line_codes is a DB-matching set, not the alert namespace: it also
#           carries strings journeys' line_code column may hold — NJT titlecase
#           legacy aliases ("Ra", "Mo") and subway express variants ("7X") —
#           which alerts never use. Since every listed code must have an alert,
#           one stray alias would make the pair permanently inexcusable.
#
#           LIRR / MNR alerts carry numeric GTFS route ids (`LIRR|9` is the
#           Port Washington Branch), not route_topology's `LIRR-PW`, so their
#           rows list those ids: every route serving the pair, translated by
#           LIRR_ROUTES / MNR_ROUTES. tests/unit/test_e2e_route_list.py pins
#           each row to exactly that set (issue #1994).
#
#           Deliberately empty in two cases, because a wrong or over-broad
#           value here silently suppresses real outages:
#             - Pairs served by many lines (SEPTA RR through Center City runs
#               13). Planned work on one branch is no reason to excuse the whole
#               trunk being empty.
#             - Sources that can never produce a planned_work row: PATH, PATCO,
#               Amtrak, BART, MBTA and Metra publish no service-alert feed at
#               all; WMATA has an incidents feed but the collector types every
#               incident "alert", never "planned_work" (and the source is
#               disabled in committed config); SEPTA's alert remapper likewise
#               emits only "elevator"/"alert", so SEPTA_RR / SEPTA_METRO codes
#               here could never fire.
#           MNR New Haven (GCT->MSTM) is a trunk of four routes (New Haven plus
#           the New Canaan, Danbury and Waterbury branches), so it stays empty.

ROUTES=(
  # NJ Transit - high frequency, reliable all-week
  "NJT NEC|NY|TR|NJT|NY||NE"
  "NJT NJCL|NY|LB|NJT|NY||NC"
  "NJT Main Line|HB|SF|NJT|HB|"
  # NJ Transit - weekday-only (limited weekend service)
  # Alert-feed codes only: `Mo`/`Ra` are pre-2026-03 database aliases that the
  # alert parser never emits, and planned_work_note requires every listed code
  # to have an alert, so including them made these two rows unexcusable. `MO`
  # stays on the M&E pair because Montclair-Boonton genuinely serves HB->DV.
  "NJT Morris & Essex|HB|DV|NJT|HB|w|ME,MO"
  "NJT Raritan Valley|NP|HG|NJT|NP|w|RV"
  # Amtrak
  "Amtrak NEC|NY|WS|AMTRAK|NY|"
  "Amtrak Keystone|PH|HAR|AMTRAK|PH|"
  "Amtrak Empire|NY|ALB|AMTRAK|NY|"
  "Amtrak Acela|NY|BOS|AMTRAK|NY|"
  "Amtrak NEC Short|NY|PH|AMTRAK|NY|"
  # PATH - all major routes and directions
  "PATH HOB-33|PHO|P33|PATH||"
  "PATH NWK-WTC|PNK|PWC|PATH||"
  "PATH NWK-WTC (reverse)|PWC|PNK|PATH||"
  "PATH JSQ-33|PJS|P33|PATH||"
  "PATH JSQ-33 (reverse)|P33|PJS|PATH||"
  # PATH - weekday-only (HOB-WTC does not run on weekends)
  "PATH HOB-WTC|PHO|PWC|PATH||w"
  # PATH mid-route checks (catches route attribution bugs)
  "PATH mid:GRV->WTC|PGR|PWC|PATH||"
  "PATH mid:NPT->33rd|PNP|P33|PATH||"
  # LIRR - high frequency
  "LIRR Babylon|JAM|BTA|LIRR|JAM||1,5"
  "LIRR Ronkonkoma|JAM|RON|LIRR|JAM||4,13"
  "LIRR Port Washington|NY|PWS|LIRR|||9"
  "LIRR Long Beach|JAM|LBH|LIRR|JAM||6"
  # LIRR - weekday-only (limited weekend branch service)
  "LIRR Hempstead|JAM|LHEM|LIRR|JAM|w|2"
  # Metro-North
  "MNR Hudson|GCT|MPOK|MNR|GCT||1"
  "MNR Harlem|GCT|MWPL|MNR|GCT||2"
  "MNR New Haven|GCT|MSTM|MNR|GCT|"
  "MNR New Haven Main|GCT|MNHV|MNR|GCT||3"
  "MNR Hudson Short|GCT|MCRH|MNR|GCT||1"
  # Subway
  "Subway 1|S101|S142|SUBWAY|||1"
  "Subway A|SA55|SA24|SUBWAY|||A,C"
  "Subway L|SL29|SL01|SUBWAY|||L"
  # MTA scopes alerts to the base route id, not express variants ("7X" is a
  # separate DB line_code, never an alert route), so the Flushing pair keys
  # on "7" alone.
  "Subway 7|S701|S726|SUBWAY|||7"
  "Subway N|SR01|SD43|SUBWAY|||N"
  # PATCO - schedule-only (no real-time API available)
  "PATCO Speedline|LND|FFL|PATCO||s"
  # SEPTA Regional Rail — Center City pairs (all lines pass 30th St/Suburban).
  # No `lines` values for SEPTA: its alert remapper only ever emits
  # "elevator"/"alert", never "planned_work", so a code here could never match
  # the index.
  "SEPTA RR Center City|SEPR90004|SEPR90005|SEPTA_RR||"
  "SEPTA RR Trenton Line|SEPR90701|SEPR90004|SEPTA_RR||"
  # SEPTA Metro — NHSL is the real-time-upgraded Metro line (Broad St / MFL are
  # schedule-first and covered by the line-coverage sweep instead).
  # Probes Bridgeport, not Norristown TC: SEPTA has truncated NHSL at Bridgeport
  # for construction through at least 2026-12-19, and its bundle carries zero M1
  # stop_times at Norristown TC (SEPM30520) for any service, so the old
  # terminal-to-terminal pair returned 0 trains against a correct backend. SEPTA
  # rows carry no `lines`, so planned_work_note can never downgrade that to WARN
  # (see above) — the pair itself has to track the service SEPTA runs. Restore
  # SEPM30520 when through service returns (issue #1795).
  "SEPTA Metro NHSL|SEPM1892|SEPM416|SEPTA_METRO||"
  # BART (San Francisco)
  "BART Red|BART_RICH|BART_SFIA|BART||"
  "BART Orange|BART_BERY|BART_RICH|BART||"
  "BART Yellow|BART_ANTC|BART_SFIA|BART||"
  # MBTA (Boston Commuter Rail) — use shorter segments for better evening coverage
  "MBTA Franklin|BOS|BFRK|MBTA||"
  "MBTA Worcester|BOS|BFRM|MBTA||"
  "MBTA Providence|BOS|BMAN|MBTA||"
  # Metra (Chicago)
  "Metra BNSF|AURORA|CUS|METRA||"
  "Metra UP-N|KENOSHA|OTC|METRA||"
  "Metra RI|JOLIET|LSS|METRA||"
  # WMATA (Washington DC Metro) — use central stations for broader service hours
  "WMATA Red|A01|B04|WMATA||"
  "WMATA Orange|K08|D13|WMATA||"
  "WMATA Green|F11|E10|WMATA||"
)

# --- Random routes (Phase 2) ---

FIXED_COUNT=${#ROUTES[@]}

if [[ "$NO_RANDOM" != "true" ]]; then
  seed_arg=""
  if [[ -n "$SEED" ]]; then seed_arg="random.seed($SEED)"; fi

  if backend_python -c "
import random, importlib.util, os, sys, datetime
root = '${REPO_ROOT}/backend_v2/src/trackrat/config'
def _load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(root, name + '.py'))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod
rt = _load('route_topology')
sc = _load('station_configs')
${seed_arg}
ml = set(sc.get_prediction_enabled_stations())
is_weekend = datetime.date.today().weekday() >= 5
# Sources whose route_topology line codes are the same strings the service-alert
# feed puts in affected_route_ids. LIRR and MNR are excluded: MTA publishes
# numeric GTFS route ids for them, so only the fixed table (which translates
# and test-pins every route serving its pairs) carries their codes. SEPTA_RR and
# SEPTA_METRO are excluded for a different reason: the SEPTA alert remapper only
# ever emits 'elevator' or 'alert', never 'planned_work', so a SEPTA code could
# never match the planned-work index. See the 'lines' notes on the fixed table.
ALERT_LINE_SOURCES = {'SUBWAY', 'NJT'}
# A pair served by more lines than this is a trunk; planned work on one branch
# is no reason to excuse the whole thing being empty, so it gets no codes.
MAX_ALERT_LINES = 3
def alert_line_codes(src, codes):
    # route_topology line_codes is a DB-matching set, not the alert namespace:
    # it holds every string journeys' line_code column may contain. Alerts only
    # ever carry canonical codes, and planned_work_note requires EVERY listed
    # code to have an alert, so one non-canonical code makes the pair
    # permanently inexcusable. Filter to the alert namespace:
    if src == 'NJT':
        # Titlecase entries ('Ra', 'Mo', 'Pa', ...) are pre-2026-03 DB aliases —
        # 8 of 12 NJT routes carry one beside the canonical code;
        # canonical NJT codes (the NJT_LINE_SCOPE_TO_CODES values) are all
        # uppercase.
        codes = {c for c in codes if c == c.upper()}
    if src == 'SUBWAY':
        # MTA scopes alerts to base route ids; express variants ('7X', '6X')
        # are dropped when their base route is also listed.
        codes = {c for c in codes if not (c.endswith('X') and c[:-1] in codes)}
    return sorted(codes)
for src, n in [('NJT',3),('AMTRAK',3),('PATH',2),('LIRR',3),('MNR',2),('SUBWAY',2),('PATCO',1),('BART',2),('MBTA',3),('METRA',3),('WMATA',2)]:
    routes = rt.get_routes_for_data_source(src)
    flags = 's' if src == 'PATCO' else ''
    for r in random.sample(routes, min(n, len(routes))):
        stations = r.stations
        f = stations[0]
        # On weekends, use a station 75% along the route instead of the terminus
        # to avoid extreme branch endpoints that may lack weekend service
        if is_weekend and len(stations) > 6:
            t = stations[int(len(stations) * 0.75)]
        else:
            t = stations[-1]
        m = next((s for s in [f, t] if s in ml), '')
        codes = alert_line_codes(src, r.line_codes) if src in ALERT_LINE_SOURCES else []
        lines = ','.join(codes) if 0 < len(codes) <= MAX_ALERT_LINES else ''
        print(f'{src} {r.name}|{f}|{t}|{src}|{m}|{flags}|{lines}')
" > "$TMPDIR/random_routes.txt" 2>"$TMPDIR/random_routes_err.txt"; then
    # Dedup: skip routes whose from|to|source already appears in fixed set
    for route in "${ROUTES[@]}"; do
      IFS='|' read -r _ from to source _ <<< "$route"
      echo "${from}|${to}|${source}"
    done > "$TMPDIR/fixed.keys"

    while IFS= read -r line; do
      IFS='|' read -r _ from to source _ <<< "$line"
      if is_source_disabled "$source"; then
        continue
      fi
      if ! grep -qxF "${from}|${to}|${source}" "$TMPDIR/fixed.keys"; then
        ROUTES+=("$line")
      fi
    done < "$TMPDIR/random_routes.txt"
  else
    err_msg=$(head -c 200 "$TMPDIR/random_routes_err.txt" 2>/dev/null)
    echo -e "  ${YELLOW}Skipping random routes (backend not importable)${NC}"
    [[ -n "$err_msg" ]] && echo -e "  ${YELLOW}Error: $err_msg${NC}"
    echo ""
  fi
fi

# --- Test loop ---

IDX=0
for route in "${ROUTES[@]}"; do
  if [[ "${#ROUTES[@]}" -gt "$FIXED_COUNT" ]]; then
    if [[ "$IDX" -eq 0 ]]; then
      echo -e "${BOLD}Phase 1: Fixed routes ($FIXED_COUNT)${NC}\n"
    elif [[ "$IDX" -eq "$FIXED_COUNT" ]]; then
      echo -e "${BOLD}Phase 2: Random routes ($((${#ROUTES[@]} - FIXED_COUNT)))${NC}\n"
    fi
  fi
  IFS='|' read -r label from to source ml flags lines <<< "$route"
  flags="${flags:-}"
  lines="${lines:-}"

  # Skip data sources this deployment has disabled (no data is served for them)
  if is_source_disabled "$source"; then
    echo -e "${YELLOW}--- $label ($from -> $to) ---${NC}"
    skip "$label ($source disabled on this deployment)"
    echo ""
    IDX=$((IDX + 1))
    continue
  fi

  # Skip weekday-only routes with no weekday service today
  if [[ "$flags" == *w* ]] && gap=$(weekday_service_gap "$from" "$to" "$source"); then
    echo -e "${YELLOW}--- $label ($from -> $to) ---${NC}"
    skip "$label (weekday-only, $gap)"
    echo ""
    IDX=$((IDX + 1))
    continue
  fi

  echo -e "${YELLOW}--- $label ($from -> $to) ---${NC}"

  # 1. DEPARTURES (iOS: fetchDepartures)
  dep_url="$API/trains/departures?from=$from&to=$to&limit=50&hide_departed=true&data_sources=$source"
  code=$(api "$dep_url")
  check_timing
  if [[ "$code" != "200" ]]; then
    fail "Departures: HTTP $code"
    print_error_body
    FAILED_ROUTES+=("$label ($from -> $to): Departures HTTP $code")
    echo ""
    IDX=$((IDX + 1))
    continue
  fi
  cp "$TMPDIR/resp.json" "$TMPDIR/dep.json"

  count=$(jq '.departures | length' "$TMPDIR/dep.json")
  if [[ "$count" -eq 0 ]]; then
    # An empty board is only a defect if the agency is claiming to run the
    # service. When every line on this pair has active planned work, 0 trains
    # is the backend correctly reflecting a closure — WARN rather than SKIP,
    # because the run did test it and the headline is worth reading.
    #
    # Likewise after the route's last train of the day: the board then holds
    # nothing until tomorrow. hide_departed=false can't tell that apart — the
    # departures query drops completed journeys — so ask recent-departures,
    # which keeps them (issue #2003). Only from SCHEDULE_QUIET_FROM_HOUR: the
    # board's window ends at 02:00 ET tomorrow, so only in the evening can a
    # route have legitimately run out of trains. Earlier in the day the GTFS
    # merge fills the board from now on, so an empty board is a defect — and
    # recent-departures is a separate query, so excusing it then would let a
    # departures regression that empties every board pass as WARNs. SUBWAY
    # runs all night and is never excused. What this gives up: a route that
    # goes dark in the evening within RAN_RECENTLY_WINDOW_MINUTES of a train
    # is a WARN.
    if pw_note=$(planned_work_note "$source" "$lines"); then
      warn "Departures: 0 trains — planned work: $pw_note"
    elif [[ "$source" != "SUBWAY" && "$(current_et_hour)" -ge "$SCHEDULE_QUIET_FROM_HOUR" ]] &&
         [[ "$(api "$API/trains/recent-departures?from=$from&to=$to&window_minutes=$RAN_RECENTLY_WINDOW_MINUTES&limit=50&data_sources=$source")" == "200" ]] &&
         ran=$(jq '[.departures[] | select(.is_cancelled != true)] | length' "$TMPDIR/resp.json") &&
         [[ "$ran" -gt 0 ]]; then
      warn "Departures: 0 trains left — $ran ran in the last $((RAN_RECENTLY_WINDOW_MINUTES / 60))h (service over for the day)"
    else
      fail "Departures: 0 trains"
      FAILED_ROUTES+=("$label ($from -> $to): 0 trains")
    fi
    echo ""
    IDX=$((IDX + 1))
    continue
  fi
  pass "Departures: $count trains"

  # Check observation type mix
  sched=$(jq '[.departures[] | select(.observation_type == "SCHEDULED")] | length' "$TMPDIR/dep.json")
  obs=$(jq '[.departures[] | select(.observation_type == "OBSERVED")] | length' "$TMPDIR/dep.json")
  if [[ "$flags" == *s* ]]; then
    # Schedule-only source (e.g., PATCO) — OBSERVED trains are never expected
    pass "Schedule-only: $sched scheduled"
  elif [[ "$source" != "NJT" && "$source" != "AMTRAK" ]]; then
    # Real-time-only systems (PATH, LIRR, MNR, SUBWAY, BART, MBTA, METRA, WMATA)
    # don't create SCHEDULED records — they go straight to OBSERVED.
    # However, the GTFS merge service may add SCHEDULED departures for future trains
    # beyond the real-time window, so all-SCHEDULED is valid (e.g., late night).
    if [[ "$obs" -gt 0 ]]; then
      pass "Real-time: $obs observed"
    elif [[ "$sched" -gt 0 ]]; then
      pass "Real-time: $sched scheduled (GTFS only, no real-time trains)"
    else
      fail "No trains (OBSERVED or SCHEDULED)"
      FAILED_ROUTES+=("$label ($from -> $to): 0 trains")
    fi
  elif [[ "$sched" -eq 0 && "$source" == "AMTRAK" && "$obs" -gt 0 && "$(current_et_hour)" -ge "$SCHEDULE_QUIET_FROM_HOUR" ]]; then
    # Amtrak's SCHEDULED records are upgraded to OBSERVED as each train is
    # discovered, so by late evening today's are all consumed. Tomorrow's do
    # exist — the 00:45 ET job generates today *and* tomorrow
    # (services/scheduler.py::generate_amtrak_schedules) — but they are almost
    # entirely out of range: the departures query defaults its window to
    # midnight-today + 26 hours (services/departure.py), i.e. it stops at 02:00
    # ET tomorrow. An all-OBSERVED Amtrak board late in the evening is
    # therefore expected rather than a discovery gap.
    #
    # What this gives up: on a route with genuine post-midnight Amtrak service,
    # a total failure of tomorrow's generation would have left a SCHEDULED row
    # inside that 00:00-02:00 slice, and this now swallows it. That signal is
    # thin and route-dependent, which is why the check false-failed.
    #
    # No exemption is needed at 00:00-00:45: the new service day's rows were
    # generated a day ahead (yesterday's tomorrow pass), so a 0-SCHEDULED
    # board just after midnight means generation really failed.
    #
    # Three Amtrak routes failed this check at 22:00 ET and passed unchanged at
    # 10:30 the next morning (issue #1771). NJT is handled below.
    pass "Amtrak: $obs observed, 0 scheduled (after ${SCHEDULE_QUIET_FROM_HOUR}:00 ET, tomorrow's board is past the 26h query window)"
  elif [[ "$sched" -eq 0 ]]; then
    # NJT's 27-hour schedule collection lands post-midnight SCHEDULED trains
    # inside the same 02:00 cutoff, but only on pairs that have such trains.
    # A pair whose service ends before midnight (HB->DV at 22:04, NP->HG at
    # 23:08) has nothing left to be SCHEDULED once its last trains are
    # OBSERVED (issue #2003). Trips GTFS files under today's service day as
    # 24:xx (NY->TR's 01:22) are already on this board via the GTFS merge, so
    # sched would not be 0 for them; what is left to rule out is a trip filed
    # under tomorrow's service before 02:00, which tomorrow's GTFS board
    # shows. When that lookup fails the check stays strict.
    njt_early=""
    if [[ "$source" == "NJT" && "$obs" -gt 0 && "$(current_et_hour)" -ge "$SCHEDULE_QUIET_FROM_HOUR" ]]; then
      tomorrow=$(TZ=America/New_York date -v+1d +%Y-%m-%d 2>/dev/null || TZ=America/New_York date -d tomorrow +%Y-%m-%d)
      if [[ "$(api "$API/trains/departures?from=$from&to=$to&date=$tomorrow&limit=50&data_sources=NJT")" == "200" ]]; then
        njt_early=$(count_departures_before_et_hour "$TMPDIR/resp.json" "$tomorrow" 2 2>/dev/null || echo "")
      fi
    fi
    if [[ "$njt_early" == "0" ]]; then
      pass "NJT: $obs observed, 0 scheduled (after ${SCHEDULE_QUIET_FROM_HOUR}:00 ET, no departure before 02:00 ET tomorrow on this pair)"
    else
      fail "No SCHEDULED trains ($obs observed, 0 scheduled)"
      FAILED_ROUTES+=("$label ($from -> $to): 0 SCHEDULED trains")
    fi
  elif [[ "$obs" -eq 0 ]]; then
    # Nothing can be OBSERVED before it has run. Only fail if a SCHEDULED
    # train's departure is already in the past (real discovery miss) —
    # otherwise this route just hasn't had a departure yet today.
    overdue=$(python3 -c "
import json
from datetime import datetime, timezone
d = json.load(open('$TMPDIR/dep.json'))
now = datetime.now(timezone.utc)
print('1' if any(
    dep['departure']['scheduled_time'] and
    datetime.fromisoformat(dep['departure']['scheduled_time']) < now
    for dep in d['departures'] if dep['observation_type'] == 'SCHEDULED'
) else '0')
" 2>/dev/null || echo 0)
    if [[ "$overdue" == "1" ]]; then
      fail "No OBSERVED trains ($sched scheduled, 0 observed) — earliest SCHEDULED already overdue"
      FAILED_ROUTES+=("$label ($from -> $to): 0 OBSERVED trains")
    else
      warn "No OBSERVED trains ($sched scheduled) — all still in the future"
    fi
  else
    pass "Mix: $sched scheduled + $obs observed"
  fi

  # Required fields on every departure
  bad=$(jq '[.departures[] | select(
    .train_id == null or .data_source == null or
    .departure.scheduled_time == null or
    .line.color == null or .line.code == null
  )] | length' "$TMPDIR/dep.json")
  if [[ "$bad" -gt 0 ]]; then
    sample=$(jq -c '[.departures[] | select(
      .train_id == null or .data_source == null or
      .departure.scheduled_time == null or
      .line.color == null or .line.code == null
    )][0] | {train_id, data_source, line: .line.code, color: .line.color, time: .departure.scheduled_time}' "$TMPDIR/dep.json")
    fail_v "$bad departures missing required fields" "$sample"
  else
    pass "Required fields present"
  fi

  # OBSERVED trains should have real-time times (updated_time or actual_time)
  stale=$(jq '[.departures[] | select(
    .observation_type == "OBSERVED" and
    .departure.updated_time == null and
    .departure.actual_time == null
  )] | length' "$TMPDIR/dep.json")
  obs_total=$(jq '[.departures[] | select(.observation_type == "OBSERVED")] | length' "$TMPDIR/dep.json")
  if [[ "$stale" -gt 0 ]]; then
    sample=$(jq -c '[.departures[] | select(
      .observation_type == "OBSERVED" and
      .departure.updated_time == null and
      .departure.actual_time == null
    )][0] | {train_id, data_source, scheduled: .departure.scheduled_time}' "$TMPDIR/dep.json")
    fail_v "$stale/$obs_total OBSERVED departures missing real-time times (updated_time and actual_time both null)" "$sample"
  elif [[ "$obs_total" -gt 0 ]]; then
    pass "OBSERVED departures have real-time times ($obs_total checked)"
  fi

  # Line color hex format
  bad=$(jq '[.departures[].line.color // "" | select(. != "" and (test("^#[0-9A-Fa-f]{6}$") | not))] | length' "$TMPDIR/dep.json")
  if [[ "$bad" -gt 0 ]]; then
    sample=$(jq -r '[.departures[].line.color // "" | select(. != "" and (test("^#[0-9A-Fa-f]{6}$") | not))][0]' "$TMPDIR/dep.json")
    fail_v "Invalid line color on $bad departures" "Got: $sample"
  else
    pass "Line colors valid"
  fi

  # Data source matches expected
  wrong=$(jq --arg s "$source" '[.departures[] | select(.data_source != $s)] | length' "$TMPDIR/dep.json")
  if [[ "$wrong" -gt 0 ]]; then
    got=$(jq -r --arg s "$source" '[.departures[] | select(.data_source != $s) | .data_source] | unique | join(", ")' "$TMPDIR/dep.json")
    fail_v "$wrong departures have wrong data_source" "Expected: $source, got: $got"
  else
    pass "Data source: $source"
  fi

  # 2. TRAIN DETAIL (iOS: fetchTrainDetails with include_predictions=true)
  train_id=$(jq -r '[.departures[] | select(.is_cancelled != true)][0].train_id // empty' "$TMPDIR/dep.json")
  j_date=$(jq -r '[.departures[] | select(.is_cancelled != true)][0].journey_date // empty' "$TMPDIR/dep.json" | cut -dT -f1)

  if [[ -z "$train_id" ]]; then
    fail "All trains cancelled - cannot test detail"
    FAILED_ROUTES+=("$label ($from -> $to): All trains cancelled")
    echo ""
    IDX=$((IDX + 1))
    continue
  fi

  detail_url="$API/trains/$(urlencode "$train_id")?date=${j_date}&include_predictions=true&from_station=${from}&data_source=${source}"
  code=$(api "$detail_url" 30)  # 30s timeout: predictions trigger heavy DB queries
  check_timing
  if [[ "$code" != "200" ]]; then
    fail "Detail ($train_id): HTTP $code"
    print_error_body
    FAILED_ROUTES+=("$label ($from -> $to): Detail HTTP $code")
    echo ""
    IDX=$((IDX + 1))
    continue
  fi
  cp "$TMPDIR/resp.json" "$TMPDIR/detail.json"

  stops=$(jq '.train.stops | length' "$TMPDIR/detail.json")
  if [[ "$stops" -lt 2 ]]; then
    fail "Train $train_id: $stops stops (need >=2)"
  else
    pass "Train $train_id: $stops stops"
  fi

  bad=$(jq '[.train.stops[] | select(
    .station.code == null or
    (.scheduled_departure == null and .scheduled_arrival == null)
  )] | length' "$TMPDIR/detail.json")
  if [[ "$bad" -gt 0 ]]; then
    fail "Train $train_id: $bad stops missing station code or times"
  else
    pass "Train $train_id: stops valid"
  fi

  has_route=$(jq '.train.route | (.origin_code != null and .destination_code != null)' "$TMPDIR/detail.json")
  if [[ "$has_route" != "true" ]]; then
    fail "Train $train_id: missing route codes"
  else
    pass "Train $train_id: route present"
  fi

  # 3. PREDICTIONS (iOS: inline predictions + standalone endpoints, ML stations only)
  if [[ -n "$ml" ]]; then
    # Track prediction
    code=$(api "$API/predictions/track?station_code=${ml}&train_id=${train_id}&journey_date=${j_date}")
    check_timing
    if [[ "$code" == "200" ]]; then
      primary=$(jq -r '.primary_prediction // "null"' "$TMPDIR/resp.json")
      conf=$(jq '.confidence // 0' "$TMPDIR/resp.json")
      plats=$(jq '.platform_probabilities | length' "$TMPDIR/resp.json")
      if [[ "$plats" -gt 0 && "$primary" != "null" ]]; then
        pass "Track prediction: $primary (conf: $conf, $plats platforms)"
      else
        fail "Track prediction: empty response"
        FAILED_ROUTES+=("$label ($from -> $to): Track prediction empty")
      fi
    elif [[ "$code" == "404" || "$code" == "400" ]]; then
      pass "Track prediction: N/A ($code)"
    else
      fail "Track prediction: HTTP $code"
      print_error_body
      FAILED_ROUTES+=("$label ($from -> $to): Track prediction HTTP $code")
    fi

    # Delay prediction
    code=$(api "$API/predictions/delay?train_id=${train_id}&station_code=${ml}&journey_date=${j_date}")
    check_timing
    if [[ "$code" == "200" ]]; then
      samples=$(jq '.sample_count // 0' "$TMPDIR/resp.json")
      on_time=$(jq '.delay_probabilities.on_time // 0' "$TMPDIR/resp.json")
      if jq -e '.sample_count > 0' "$TMPDIR/resp.json" >/dev/null 2>&1; then
        pass "Delay prediction: $samples samples, on-time: $on_time"
      else
        fail "Delay prediction: 0 samples"
        FAILED_ROUTES+=("$label ($from -> $to): Delay prediction 0 samples")
      fi
    elif [[ "$code" == "404" || "$code" == "400" ]]; then
      pass "Delay prediction: N/A ($code)"
    else
      fail "Delay prediction: HTTP $code"
      print_error_body
      FAILED_ROUTES+=("$label ($from -> $to): Delay prediction HTTP $code")
    fi
  fi

  # 4. ROUTE HISTORY (iOS: Route Alert view stats)
  hist_url="$API/routes/history?from_station=$from&to_station=$to&data_source=$source&days=7"
  code=$(api "$hist_url" 30)  # 30s timeout: history aggregation can be slow
  check_timing
  if [[ "$code" == "200" ]]; then
    total_trains=$(jq '.route.total_trains // -1' "$TMPDIR/resp.json")
    otp=$(jq '.aggregate_stats.on_time_percentage // -1' "$TMPDIR/resp.json")
    breakdown_keys=$(jq -c '.aggregate_stats.delay_breakdown | keys | sort' "$TMPDIR/resp.json" 2>/dev/null || echo "[]")
    expected_keys='["major","on_time","significant","slight"]'

    # on_time_percentage is null when no trains have arrival data (by design)
    otp_null=$(jq '.aggregate_stats.on_time_percentage == null' "$TMPDIR/resp.json" 2>/dev/null || echo "false")

    if [[ "$total_trains" -lt 0 ]]; then
      fail "History: total_trains missing"
    elif [[ "$total_trains" -eq 0 ]]; then
      warn "History: 0 trains in 7-day window"
    elif [[ "$otp_null" == "true" ]]; then
      warn "History: $total_trains trains but no arrival data (OTP null)"
    else
      pass "History: $total_trains trains, OTP: $otp%"
    fi

    if [[ "$total_trains" -gt 0 && "$otp_null" != "true" ]]; then
      if [[ "$breakdown_keys" != "$expected_keys" ]]; then
        fail_v "History: delay_breakdown keys wrong" "Expected: $expected_keys, got: $breakdown_keys"
      else
        pass "History: delay_breakdown valid"
      fi
    elif [[ "$total_trains" -gt 0 && "$otp_null" == "true" ]]; then
      # delay_breakdown is also null when no arrival data — skip check
      pass "History: delay_breakdown N/A (no arrival data)"
    fi

    # Validate OTP range (only when OTP is not null)
    if [[ "$otp_null" != "true" && "$total_trains" -gt 0 ]]; then
      otp_valid=$(jq '.aggregate_stats.on_time_percentage >= 0 and .aggregate_stats.on_time_percentage <= 100' "$TMPDIR/resp.json" 2>/dev/null || echo "false")
      if [[ "$otp_valid" != "true" ]]; then
        fail_v "History: OTP out of range" "Got: $otp"
      fi
    fi
  elif [[ "$code" == "404" ]]; then
    pass "History: no data ($code)"
  else
    fail "History: HTTP $code"
    print_error_body
    FAILED_ROUTES+=("$label ($from -> $to): History HTTP $code")
  fi

  # 5. ROUTE SUMMARY (iOS: Route Alert view headline)
  summ_url="$API/routes/summary?scope=route&from_station=$from&to_station=$to&data_source=$source"
  code=$(api "$summ_url")
  check_timing
  if [[ "$code" == "200" ]]; then
    headline=$(jq -r '.headline // ""' "$TMPDIR/resp.json")
    body=$(jq -r '.body // ""' "$TMPDIR/resp.json")
    scope=$(jq -r '.scope // ""' "$TMPDIR/resp.json")
    train_count=$(jq '.metrics.train_count // 0' "$TMPDIR/resp.json")
    metrics_null=$(jq '.metrics == null' "$TMPDIR/resp.json")

    if [[ "$scope" != "route" ]]; then
      fail_v "Summary: wrong scope" "Expected: route, got: $scope"
    elif [[ -z "$headline" && "$metrics_null" == "true" ]]; then
      # No trains in recent window — valid "no data" response
      pass "Summary: no recent trains"
    elif [[ -z "$headline" ]]; then
      fail "Summary: empty headline (but metrics present)"
    elif [[ -z "$body" ]]; then
      fail "Summary: empty body"
    else
      pass "Summary: \"$headline\" ($train_count trains)"
    fi

    # Validate generated_at is present
    gen_at=$(jq -r '.generated_at // ""' "$TMPDIR/resp.json")
    if [[ -z "$gen_at" ]]; then
      fail "Summary: missing generated_at"
    else
      pass "Summary: generated_at present"
    fi
  elif [[ "$code" == "404" ]]; then
    pass "Summary: no data ($code)"
  else
    fail "Summary: HTTP $code"
    print_error_body
    FAILED_ROUTES+=("$label ($from -> $to): Summary HTTP $code")
  fi

  echo ""
  IDX=$((IDX + 1))
done

# --- Trip Search (bidirectional, cross-system, intra-subway) ---
#
# Every pair is tested in BOTH directions (A→B and B→A).
# Directional asymmetry — one direction works but the reverse doesn't —
# is flagged as a specific FAIL because it signals a code bug, not a data gap.
# During service hours (6AM–midnight ET), 0 results for known-good pairs
# is a FAIL, not a WARN.

echo -e "${BOLD}Trip Search API (bidirectional)...${NC}"

# Test a single trip search direction.
# Returns 0 on success, 1 on failure, 2 when excused by active planned work.
# Usage: trip_test "label" from to expected tmpfile [always_expect] [source] [lines] [legs]
#   expected: "transfer" | "direct" | "any" | "same_complex"
#             "same_complex" expects no_direct_trains/0 trips (origin and dest
#             are platforms in one station complex — see #1357)
#   always_expect: "true" to FAIL on 0 trips (for 24/7 services like subway)
#                  During overnight hours (1-5 AM ET), downgrades to WARN due to sparse real-time data
#   source/lines:  data source and comma-separated line codes serving this pair,
#                  used to excuse an empty result during planned work. Same
#                  semantics and same caveats as the ROUTES table's `lines`
#                  field — set only for single-line pairs (issue #1771).
#   legs:          leg groups of a transfer itinerary ("L;4,5"), excusing an
#                  empty result when one leg is suspended. Needs `source`; see
#                  required_legs_note (issue #1884).
trip_test() {
  local label="$1" from="$2" to="$3" expected="$4" tmpfile="$5" always_expect="${6:-false}"
  local source="${7:-}" lines="${8:-}" legs="${9:-}"
  local code count search_type is_direct legs transfers pw_note et_hour

  code=$(curl -s -o "$tmpfile" -w "%{http_code}" \
    "$API/trips/search?from=$from&to=$to&hide_departed=true&limit=10" 2>/dev/null)

  if [[ "$code" != "200" ]]; then
    fail "$label: HTTP $code"
    FAILED_ROUTES+=("Trip search $label: HTTP $code")
    return 1
  fi

  count=$(python3 -c "import json; d=json.load(open('$tmpfile')); print(len(d.get('trips',[])))" 2>/dev/null || echo 0)
  search_type=$(python3 -c "import json; d=json.load(open('$tmpfile')); print(d.get('metadata',{}).get('search_type',''))" 2>/dev/null || echo "")

  # Same-complex pairs: both codes are platforms within ONE physical station
  # complex (e.g. the 4/5/6 and N/R/W platforms at 14 St-Union Sq). There is no
  # train to ride between platforms, so trip search correctly reports
  # `no_direct_trains` with 0 trips (the #1231 Bug A/D design). 0 trips is the
  # PASS condition here — asserting a trip was a false positive (see #1357).
  if [[ "$expected" == "same_complex" ]]; then
    # Require BOTH no_direct_trains AND 0 trips: a same-complex pair must never
    # yield a ridable trip. Asserting only search_type would silently pass if the
    # backend ever regressed to attach trips to a no_direct_trains response.
    if [[ "$search_type" == "no_direct_trains" && "$count" -eq 0 ]]; then
      pass "$label: same complex (no_direct_trains, 0 trips — correct)"
      return 0
    fi
    fail "$label: same-complex pair expected no_direct_trains/0 trips, got '$search_type' ($count trips)"
    FAILED_ROUTES+=("Trip search $label: expected no_direct_trains/0 trips, got $search_type ($count trips)")
    return 1
  fi

  if [[ "$count" -eq 0 ]]; then
    # A line closed for planned work has no through service to find, so trip
    # search returning nothing is correct. Checked before the 24/7 assumption
    # below, which is exactly the assumption planned work suspends.
    if pw_note=$(planned_work_note "$source" "$lines") ||
       pw_note=$(required_legs_note "$source" "$legs" "$from $to"); then
      warn "$label: 0 trips ($search_type) — planned work: $pw_note"
      # Distinct from an ordinary miss so the caller can tell an excused
      # direction from a failing one when checking for asymmetry.
      return 2
    fi
    # Sampled here, not at script start: hundreds of curls run before the trip
    # tests, and a stale snapshot recreates the boundary false results this
    # branch exists to avoid (00:35 start reaching this pair at 01:10 → FAIL
    # instead of the overnight WARN; 05:5x → 06:2x mirror).
    et_hour=$(current_et_hour)
    if [[ "$always_expect" == "true" && "$et_hour" -ge 1 && "$et_hour" -lt 6 ]]; then
      warn "$label: 0 trips ($search_type) — overnight (24/7 service, sparse data)"
    elif [[ "$always_expect" == "true" || "$et_hour" -ge 6 ]]; then
      fail "$label: 0 trips ($search_type)"
      FAILED_ROUTES+=("Trip search $label: 0 trips ($search_type)")
    else
      warn "$label: 0 trips ($search_type) — late night"
    fi
    return 1
  fi

  # Validate expected trip type (direct vs transfer)
  if [[ "$expected" != "any" ]]; then
    is_direct=$(python3 -c "import json; d=json.load(open('$tmpfile')); print(d['trips'][0].get('is_direct', True))" 2>/dev/null || echo "True")
    if [[ "$expected" == "transfer" && "$is_direct" == "True" ]]; then
      fail "$label: expected transfer but got direct"
      FAILED_ROUTES+=("Trip search $label: expected transfer, got direct")
      return 1
    elif [[ "$expected" == "direct" && "$is_direct" == "False" ]]; then
      fail "$label: expected direct but got transfer"
      FAILED_ROUTES+=("Trip search $label: expected direct, got transfer")
      return 1
    fi
  fi

  # Transfer trips must have ≥2 legs and transfer info
  if [[ "$expected" == "transfer" ]]; then
    legs=$(python3 -c "import json; d=json.load(open('$tmpfile')); print(len(d['trips'][0].get('legs',[])))" 2>/dev/null || echo 0)
    transfers=$(python3 -c "import json; d=json.load(open('$tmpfile')); print(len(d['trips'][0].get('transfers',[])))" 2>/dev/null || echo 0)
    if [[ "$legs" -lt 2 ]]; then
      fail "$label: transfer trip has $legs leg(s), expected ≥2"
      FAILED_ROUTES+=("Trip search $label: only $legs leg(s)")
      return 1
    fi
    if [[ "$transfers" -lt 1 ]]; then
      fail "$label: transfer trip missing transfer info"
      FAILED_ROUTES+=("Trip search $label: no transfer info")
      return 1
    fi
  fi

  pass "$label: $count trips ($search_type)"
  return 0
}

# True when a ROUTES entry flagged w (weekday-only) covers this pair, in either
# direction, printing that entry's data source. Lets trip searches inherit the
# route list's weekday flag instead of restating it per call.
is_weekday_only_pair() {
  local entry r_label r_from r_to r_source r_ml r_flags r_lines
  for entry in "${ROUTES[@]}"; do
    IFS='|' read -r r_label r_from r_to r_source r_ml r_flags r_lines <<< "$entry"
    [[ "${r_flags:-}" == *w* ]] || continue
    if [[ "$r_from" == "$1" && "$r_to" == "$2" ]] ||
       [[ "$r_from" == "$2" && "$r_to" == "$1" ]]; then
      echo "$r_source"
      return 0
    fi
  done
  return 1
}

# Test A→B and B→A. Flag asymmetry if only one direction works.
# Usage: trip_bidi "label" from to expected [always_expect] [source] [lines] [legs]
#   always_expect: "true" to FAIL on 0 trips (for 24/7 services like subway)
#                  During overnight hours (1-5 AM ET), downgrades to WARN due to sparse real-time data
#   source/lines/legs: passed through to trip_test to excuse planned-work closures
trip_bidi() {
  local label="$1" from="$2" to="$3" expected="$4" always_expect="${5:-false}"
  local source="${6:-}" lines="${7:-}" legs="${8:-}"
  local fwd_rc=0 rev_rc=0 sys_from sys_to w_source gap

  # Skip pairs whose endpoints belong to a disabled data source.
  sys_from=$(station_system "$from")
  sys_to=$(station_system "$to")
  if { [[ -n "$sys_from" ]] && is_source_disabled "$sys_from"; } ||
     { [[ -n "$sys_to" ]] && is_source_disabled "$sys_to"; }; then
    echo -e "  ${BOLD}$label${NC}"
    skip "$label (data source disabled)"
    return 0
  fi

  # A pair ROUTES marks weekday-only (w) serves no trains without weekday
  # service, so 0 trips then is correct, not a failure (#1970: PATH
  # Hoboken↔WTC on weekends; #2017: weekday holidays).
  if w_source=$(is_weekday_only_pair "$from" "$to") &&
     gap=$(weekday_service_gap "$from" "$to" "$w_source"); then
    echo -e "  ${BOLD}$label${NC}"
    skip "$label (weekday-only, $gap)"
    return 0
  fi

  echo -e "  ${BOLD}$label${NC}"
  trip_test "  $from → $to" "$from" "$to" "$expected" "$TMPDIR/trip_fwd.json" \
    "$always_expect" "$source" "$lines" "$legs" || fwd_rc=$?
  trip_test "  $to → $from" "$to" "$from" "$expected" "$TMPDIR/trip_rev.json" \
    "$always_expect" "$source" "$lines" "$legs" || rev_rc=$?

  # rc 2 means the direction was excused by planned work. Asymmetry is only
  # meaningful between a working direction and a genuinely failing one —
  # single-direction closures ("Coney Island-bound F runs express") are real
  # and would otherwise be reported as a code bug.
  if [[ "$fwd_rc" -eq 0 && "$rev_rc" -eq 1 ]]; then
    fail "  ASYMMETRY: $from→$to works but $to→$from fails"
    FAILED_ROUTES+=("Trip asymmetry: $label reverse fails")
  elif [[ "$fwd_rc" -eq 1 && "$rev_rc" -eq 0 ]]; then
    fail "  ASYMMETRY: $to→$from works but $from→$to fails"
    FAILED_ROUTES+=("Trip asymmetry: $label forward fails")
  fi
}

# ── Inter-system multi-leg transfers (requires 2+ trains) ───────────
# Each sensible pair of transit systems with a transfer point.
# Routes are chosen to be achievable in a single transfer — pairs requiring
# 2+ transfers (e.g., NJT→Union Sq needs NJT→1/2/3→4/5/6) are excluded.
# NJT↔LIRR (via NY Penn)
trip_bidi "NJT→LIRR Trenton↔Jamaica"        "TR"   "JAM"  "transfer"
# NJT↔Subway: Trenton -> NJT to Penn Station -> transfer to 1/2/3 -> Times Sq.
# (Destination is on a line through the Penn subway complex, so it's a genuine
# single-transfer trip. Trenton->34St-Penn itself is not tested as a transfer:
# S128 sits inside the NJT arrival complex, so there is no onward train leg.)
trip_bidi "NJT→SUBWAY Trenton↔TimesSq"      "TR"   "S127" "transfer"
# Amtrak↔LIRR (via NY Penn)
trip_bidi "Amtrak→LIRR WAS↔Jamaica"         "WS"   "JAM"  "transfer"
# LIRR↔MNR (Penn→GCT via subway/walk)
trip_bidi "LIRR→MNR Jamaica↔WhitePlains"    "JAM"  "MWPL" "transfer"
# LIRR↔Subway (Jamaica↔Broadway Junction via East New York proximity)
trip_bidi "LIRR→SUBWAY Jamaica↔BroadwayJunction" "JAM" "SA51" "transfer"
# MNR↔Subway (GCT complex has MNR+Subway; 4/5/6 serve Union Sq)
trip_bidi "MNR→SUBWAY Stamford↔UnionSq"     "MSTM" "S635" "transfer"
# PATH↔NJT (Hoboken PATH ↔ Hoboken NJT, shared station)
trip_bidi "PATH→NJT WTC↔Trenton"            "PWC"  "TR"   "transfer"
# PATH↔Subway (33rd St PATH → Herald Sq B/D/F/M, nearby walk transfer)
trip_bidi "PATH→SUBWAY 33rd↔HeraldSq"       "P33"  "SD17" "transfer"
# NJT↔PATCO (via Lindenwold: NJT LW ↔ PATCO LND)
trip_bidi "NJT→PATCO AtlanticCity↔Philadelphia" "AC" "FFL" "transfer"

# ── Inter-system direct (single train via shared station codes) ─────
# These test station equivalence resolution, not multi-leg routing
trip_bidi "NJT/PATH Newark Penn↔WTC"        "NP"   "PWC"  "any"
trip_bidi "NJT→Amtrak Trenton↔WAS"          "TR"   "WS"   "any"
trip_bidi "Amtrak→MNR WAS↔Stamford"         "WS"   "MSTM" "any"
trip_bidi "PATH→SUBWAY WTC↔UnionSq"         "PWC"  "S635" "any"

# ── Intra-system multi-leg (transfer between routes in same system) ─
# PATH: Newark↔33rd requires transfer at Journal Sq or Grove St
trip_bidi "PATH Newark↔33rd St"              "PNK"  "P33"  "any"
# NJT: Morris & Essex↔Montclair-Boonton share stations on trunk
trip_bidi "NJT M&E↔Montclair Dover↔NetcongJunction" "DV" "ND" "any"
# BART: cross-line routes that share trunk stations (direct or single transfer)
trip_bidi "BART Antioch↔SFO"                "BART_ANTC" "BART_SFIA" "any"
trip_bidi "BART SFAirport↔Richmond"          "BART_SFIA" "BART_RICH" "any"

# ── PATH direct (single PATH train serves both stations) ────────────
trip_bidi "PATH Hoboken↔WTC"                 "PHO"  "PWC"  "direct"
trip_bidi "PATH Grove St↔33rd St"            "PGR"  "P33"  "direct"

# ── Intra-subway multi-leg (24/7 — requires transfer between lines) ─
# always_expect=true because subway runs 24/7.
# The last argument lists each pair's leg groups (required_legs_note), read
# from live trip-search responses on 2026-10-11. A group lists every line that
# can serve that leg, so one line's suspension never excuses a leg another line
# still serves. A line is listed only on days it runs: one that isn't running
# has no alert and would block a legitimate excuse.
# Different physical stations (true multi-leg transfer)
# Metropolitan Av(G) is in the Lorimer St complex: the trip rides the L, then the 4/5
trip_bidi "SUBWAY G↔4/5 MetroAv↔WallSt"     "SG29" "S419" "transfer" "true" "SUBWAY" "" "L;4,5"
trip_bidi "SUBWAY L↔4/5 BedfordAv↔WallSt"    "SL08" "S419" "transfer" "true" "SUBWAY" "" "L;4,5"
# Inwood-207St(A) ↔ Coney Island(D/F/N/Q) — requires A↔D/F/N transfer
# (W 4 St, Canal St or 145 St; any of the four lines can take the Coney Island leg)
trip_bidi "SUBWAY A↔D Inwood↔ConeyIsland"    "SA02" "SD43" "transfer" "true" "SUBWAY" "" "A;D,F,N,Q"
# Flushing(7) ↔ Astoria(N/W) — no shared stations, requires 7↔N transfer.
# The W serves Astoria on weekdays only, so not on weekends or holidays.
if weekday_service_gap "SR01" "SR20" "SUBWAY" "W" >/dev/null; then
  trip_bidi "SUBWAY 7↔N Flushing↔Astoria"    "S701" "SR01" "transfer" "true" "SUBWAY" "" "7;N"
else
  trip_bidi "SUBWAY 7↔N Flushing↔Astoria"    "S701" "SR01" "transfer" "true" "SUBWAY" "" "7;N,W"
fi
# Pelham Bay(6) ↔ Canarsie(L) — requires 6↔L transfer
trip_bidi "SUBWAY 6↔L PelhamBay↔Canarsie"    "S601" "SL29" "transfer" "true" "SUBWAY" "" "6;L"
# Same-complex pairs: both codes are platforms in ONE physical station complex
# (verified via SUBWAY_STATION_COMPLEXES — e.g. S635/SR20 are both "14 St-Union
# Sq"). There is no train to ride between platforms, so trip search correctly
# returns `no_direct_trains`/0 trips (the #1231 Bug A/D design), NOT a transfer
# trip. Expecting a trip here was a false positive that kept #1357 reopening;
# assert the correct no_direct_trains outcome instead.
trip_bidi "SUBWAY 4/5/6↔N/R/W UnionSq"       "S635" "SR20" "same_complex"
trip_bidi "SUBWAY 7↔A/C/E TimesSq"           "S725" "SA27" "same_complex"
trip_bidi "SUBWAY 1/2↔A/B/C/D 59St-Columbus" "S125" "SA24" "same_complex"
trip_bidi "SUBWAY 2/3↔B/Q AtlanticAv"        "S235" "SD24" "same_complex"
trip_bidi "SUBWAY A/C↔2/3 FultonSt"          "SA38" "S229" "same_complex"
trip_bidi "SUBWAY A/C/F↔N/R/W JaySt"         "SA41" "SR29" "same_complex"
trip_bidi "SUBWAY A/C↔L BroadwayJunction"    "SA51" "SL22" "same_complex"
trip_bidi "SUBWAY 7↔G CourtSq"               "S719" "SG22" "same_complex"

# ── Same-line direct (single subway train, 24/7) ───────────────────
trip_bidi "SUBWAY 4/5 UnionSq↔WallSt"       "S635" "S419" "direct"   "true" "SUBWAY" "4,5"
trip_bidi "SUBWAY L UnionSq↔BedfordAv"       "SL03" "SL08" "direct"   "true" "SUBWAY" "L"
trip_bidi "SUBWAY A 59St↔CanalSt"            "SA24" "SA34" "direct"   "true" "SUBWAY" "A"
trip_bidi "SUBWAY 7 Flushing↔HudsonYards"    "S701" "S726" "direct"   "true" "SUBWAY" "7"
trip_bidi "SUBWAY F 4Av-9St↔W4St"            "SF23" "SD20" "direct"   "true" "SUBWAY" "F"
trip_bidi "SUBWAY 1/2/3 96St↔Chambers"       "S120" "S137" "direct"   "true" "SUBWAY" "1,2,3"
trip_bidi "SUBWAY G CourtSq↔ChurchAv"        "SG22" "SF27" "direct"   "true" "SUBWAY" "G"

echo ""

# --- Summary ---

echo -e "${BOLD}========== SUMMARY ==========${NC}"
total=$((PASS + FAIL))
echo -e "  ${GREEN}PASS${NC}: $PASS"
echo -e "  ${RED}FAIL${NC}: $FAIL"
[[ "$WARN" -gt 0 ]] && echo -e "  ${YELLOW}WARN${NC}: $WARN"
if [[ "$SKIP" -gt 0 ]]; then
  skip_note="weekday-only routes with no weekday service today"
  [[ -n "$DISABLED_SOURCES" ]] && skip_note="$skip_note; disabled sources: $DISABLED_SOURCES"
  echo -e "  ${YELLOW}SKIP${NC}: $SKIP ($skip_note)"
fi
echo -e "  Total: $total checks across ${#ROUTES[@]} routes"
if [[ "${#ROUTES[@]}" -gt "$FIXED_COUNT" ]]; then
  echo -e "  Fixed: $FIXED_COUNT | Random: $((${#ROUTES[@]} - FIXED_COUNT))"
fi

if [[ "$FAIL" -gt 0 ]]; then
  echo -e "\n${BOLD}Failed routes:${NC}"
  for f in "${FAILED_ROUTES[@]}"; do
    echo -e "  ${RED}-${NC} $f"
  done
  echo -e "\n${RED}FAILED${NC}"
  exit 1
else
  echo -e "\n${GREEN}ALL PASSED${NC}"
fi
