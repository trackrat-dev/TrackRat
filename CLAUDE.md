# CLAUDE.md

> Think carefully and implement the most concise solution that changes as little code as possible.

## Project Overview

TrackRat is an open-source transit tracking framework (GPLv3) with:
- **Backend**: Python (FastAPI + PostgreSQL + APScheduler) in `backend_v2/`
- **iOS**: Swift (SwiftUI + ActivityKit) in `ios/`
- **Android**: Kotlin (Jetpack Compose + Hilt + Retrofit) in `android/`
- **Web**: React (TypeScript + Vite + Tailwind) in `webpage_v2/` - See `webpage_v2/CLAUDE.md`
- **Backend docs**: See `backend_v2/CLAUDE.md` for detailed backend architecture
- **iOS docs**: See `ios/CLAUDE.md` for iOS architecture and development
- **Android docs**: See `android/CLAUDE.md` for Android architecture and development
- **Infrastructure**: Terraform (Google Cloud Platform) in `infra_v2/`

## USE SUB-AGENTS FOR CONTEXT OPTIMIZATION

### 1. Always use the file-analyzer sub-agent when asked to read files.
The file-analyzer agent is an expert in extracting and summarizing critical information from files, particularly log files and verbose outputs. It provides concise, actionable summaries that preserve essential information while dramatically reducing context usage.

### 2. Always use the code-analyzer sub-agent when asked to search code, analyze code, research bugs, or trace logic flow.

The code-analyzer agent is an expert in code analysis, logic tracing, and vulnerability detection. It provides concise, actionable summaries that preserve essential information while dramatically reducing context usage.

### 3. Always use the test-runner sub-agent to run tests and analyze the test results.

Using the test-runner agent ensures:

- Full test output is captured for debugging
- Main conversation stays clean and focused
- Context usage is optimized
- All issues are properly surfaced
- No approval dialogs interrupt the workflow

## Philosophy

### Error Handling

- **Fail fast** for critical configuration (missing text model)
- **Log and continue** for optional features (extraction model)
- **Graceful degradation** when external services unavailable
- **User-friendly messages** through resilience layer

### Testing

- Always use the test-runner agent to execute tests.
- Do not use mock services for anything ever.
- Do not move on to the next test until the current test is complete.
- If the test fails, consider checking if the test is structured correctly before deciding we need to refactor the codebase.
- Tests to be verbose so we can use them for debugging.

**Test Commands:**
```bash
# Backend
poetry run pytest                    # All tests
poetry run pytest --cov=trackrat    # With coverage
poetry run pytest tests/unit/        # Unit only

# iOS
xcodebuild test -scheme TrackRat -destination 'platform=iOS Simulator,name=iPhone 16'

# Web
cd webpage_v2
npm run build                        # TypeScript compile + Vite build
npm test                             # Run all tests (Vitest + React Testing Library)
npm run test:watch                   # Watch mode for development
```

**Staging Validation:**

After deploying to staging (or when reviewing staging health), use the unified script:

```bash
# All-in-one: health check + E2E API tests + error log check
# Auto-installs Python dependencies for log checking if missing
bash scripts/validate-staging.sh

# Common flags:
bash scripts/validate-staging.sh --no-wait              # Skip 30s stabilization sleep
bash scripts/validate-staging.sh --no-random             # Skip Phase 2 random routes
bash scripts/validate-staging.sh --skip-logs             # Skip GCP log check (no creds needed)
bash scripts/validate-staging.sh --no-wait --no-random   # Fast: health + fixed routes only
bash scripts/validate-staging.sh --ground-truth           # Include ground truth validation (all providers)
bash scripts/validate-staging.sh --coverage               # Include line-coverage sweep (every active line)

# Against production:
bash scripts/validate-staging.sh https://apiv2.trackrat.net
```

Every requested step runs even after an earlier one fails (#2002): a failing E2E step is
exactly when logs and ground truth are most useful. The script ends with a per-step summary
and exits non-zero if any step failed. The only early exit is an unreachable deployment
(step 1 fails and `/health/live` does not answer).

The individual steps can still be run separately if needed:

```bash
# 1. Verify deployment health (reachability, scheduler, metrics)
bash scripts/verify-deployment.sh https://staging-api.trackrat.net [--no-wait]

# 2. Run E2E API tests (mimics iOS app call sequence across all providers)
# --no-random skips the random-route phase; --seed N makes that phase reproducible
bash scripts/e2e-api-test.sh https://staging-api.trackrat.net --no-random

# 3. Check backend logs for errors
PYTHONPATH=/tmp/pylibs:$PYTHONPATH python3 .claude/scripts/gcp-logs.py --env staging --errors
```

When E2E fails, correlate with logs using the route and timestamp from the failure output.
The E2E script prints response bodies on HTTP errors and flags slow responses (>5s).
A failure in the random-route phase is reproducible with `--seed N` (same N picks the
same routes), which `validate-staging.sh` does not expose — call the script directly.

The suite reads `/api/v2/alerts/service` at startup and indexes planned work that is
active right now. A route or trip pair serving 0 trains is reported as WARN with the
agency's own headline — rather than FAIL — when **every** line serving that pair is
closed for planned work; weekend GO work otherwise makes hardcoded terminal-to-terminal
pairs fail while the backend is entirely correct (#1771). Requiring *all* the pair's
lines is deliberate: many lines carry some planned work at any hour, so excusing a pair
because one of its lines is touched would suppress real outages. LIRR/MNR rows list MTA's
numeric GTFS route ids (the alert namespace, e.g. `9` = Port Washington), pinned by
`test_e2e_route_list.py` to every route serving the pair via `LIRR_ROUTES`/`MNR_ROUTES`;
NJT, LIRR and MNR rows count only when the headline is closure-shaped, since NJT types every
advisory as planned work and MTA's railroads tag system-wide notices against every route
id (#1994). The `lines` field is left empty for many-line trunks and for sources that never
emit `planned_work` alerts — an empty field means the route keeps its original strictness. Codes are
restricted to what the alert parser actually emits: `route_topology.line_codes` carries
pre-2026-03 Title-case database aliases (`Ra`, `Mo`, …) that never appear in an alert,
and since every listed line must match, including them would silently make a pair
unexcusable. The tradeoff: on planned-work-heavy weekends the 0-trains check on
single-line pairs frequently downgrades to WARN even though an alert's presence doesn't
prove the line is actually closed — `--coverage --fail-empty` is the backstop for a line
going genuinely dark. Subway *transfer* trip-search pairs use a different rule (#1884): each lists
its leg groups (`"L;4,5"` = the L, then the 4 or 5), and an empty result is a WARN only when some
leg has **every** line that can serve it under a *suspension* — a `No [X] between …` or
`[X] is suspended` headline for that line, classified against the full alert text. Skip-stops,
local running and reduced frequency never excuse a transfer pair. A single-station closure
(`No [X] at <stop>`) counts only when it closes the pair's own origin or destination, matched
by the alert's `affected_stop_ids`, never by station name (#2008): the 7 closed at Flushing
empties Flushing↔Astoria, while the N closed at Coney Island still leaves the D, F and Q. Amtrak is likewise exempt from the "0 SCHEDULED trains" assertion
after 20:00 ET when at least one train is OBSERVED: the 00:45 job generates SCHEDULED
rows for today *and* tomorrow, but the departures query window ends at 02:00 ET
tomorrow, so an all-OBSERVED evening board is expected. NJT gets the same exemption only
on pairs whose GTFS board for tomorrow has no departure before 02:00 ET; pairs with
post-midnight service stay strict (#2003). After 20:00 ET an empty board ("0 trains") is a
WARN rather than a FAIL when `/trains/recent-departures` shows the pair ran in the last 4
hours, since the route's service day is then over rather than dark. Earlier in the day, and
always for SUBWAY, an empty board stays a FAIL: the GTFS merge keeps a working board
non-empty, and `recent-departures` is a separate query that would mask a departures regression.

Weekday-only (`w`) routes, and trip searches over their pairs, are skipped on weekends by
the ET clock and on weekdays whose backend GTFS timetable has no trips on the pair
(`/trains/departures?date=<today>&schedule_only=true`, `weekday_service_gap`). That is how
weekday holidays are detected without a holiday list (#2017); a failed lookup counts as
service. The same probe decides whether the W counts toward the Astoria transfer leg.
PATH holidays are not detected: its expired calendar is matched by day of week only (#1419).

**Ground Truth Validation:**

Compares TrackRat departures against raw transit provider APIs to verify data quality.
Run from `backend_v2/` using poetry. Supports PATH, NJT, AMTRAK, LIRR, MNR, SUBWAY, WMATA, SEPTA_RR.

```bash
cd backend_v2

# PATH (no auth needed)
poetry run python3 ../scripts/ground-truth-validate.py --provider PATH --verbose

# NJT (needs token via NJT_TOKEN env var, TRACKRAT_NJT_API_TOKEN env var, or .njt-token file)
poetry run python3 ../scripts/ground-truth-validate.py --provider NJT --verbose

# Amtrak (no auth needed)
poetry run python3 ../scripts/ground-truth-validate.py --provider AMTRAK --verbose

# LIRR (no auth needed)
poetry run python3 ../scripts/ground-truth-validate.py --provider LIRR --verbose

# MNR (no auth needed)
poetry run python3 ../scripts/ground-truth-validate.py --provider MNR --verbose

# SUBWAY (no auth needed)
poetry run python3 ../scripts/ground-truth-validate.py --provider SUBWAY --verbose

# WMATA (needs token via TRACKRAT_WMATA_API_KEY or WMATA_API_KEY env var)
poetry run python3 ../scripts/ground-truth-validate.py --provider WMATA --verbose

# SEPTA Regional Rail (no auth; ground truth is SEPTA's rider-facing Arrivals REST
# API, since the GTFS-RT feed TrackRat consumes is delay-only. SEPTA Metro is
# schedule-first with no independent real-time departure API, so it is not covered.)
poetry run python3 ../scripts/ground-truth-validate.py --provider SEPTA_RR --verbose

# All providers at once
poetry run python3 ../scripts/ground-truth-validate.py --all --verbose
```

Options: `--all` (run all providers sequentially), `--tolerance N` (minutes, default 2.0; supports decimals e.g. 2.0 = 120s), `--window N` (minutes, default 120; GT departures beyond this are ignored), `--far-future N` (minutes, default 12; GT arrivals beyond this are WARN not FAIL), `--verbose` (show raw GT/TR data and nearest-match on FAILs), `--stop-order-warn` (report NJT stop-order inversions as WARN instead of FAIL; NJT also runs a stop-order check comparing TrackRat's persisted `stop_sequence` order against NJT `getTrainStopList` geographic order — see #1538).
Default target is staging; pass a URL as first positional arg for production.

The NJT API token can be set via `NJT_TOKEN` env var, `TRACKRAT_NJT_API_TOKEN` env var,
or `.njt-token` file (gitignored) in the repo root. Priority: TRACKRAT_NJT_API_TOKEN > NJT_TOKEN > .njt-token file.

The WMATA API key is set via `TRACKRAT_WMATA_API_KEY` env var for the backend.
The ground-truth validation script also accepts `WMATA_API_KEY` as a fallback.

**Line Coverage Sweep:**

Catches a whole line silently going dark (e.g. SEPTA Metro's Market-Frankford line
serving zero trains) that the hardcoded E2E route list doesn't exercise. Data-driven
from `route_topology`, so new lines are covered automatically. Reads `/health` for the
deployment's active (non-disabled) sources, then probes every line of every active
system — a few adjacent segments per line, in both directions, so through-routed /
branch-to-hub lines (LIRR branches transferring at Jamaica, SEPTA RR branches through
Center City) aren't false-flagged — and reports any line with zero departures. AMTRAK
is skipped (single national line_code; verified via `--provider AMTRAK` ground truth).

The sweep also asserts that lines expected to carry real-time data actually reach
`OBSERVED`. A system whose real-time ingest is entirely dark still returns a full,
plausible board off the static timetable, so emptiness checks alone cannot see it.
The expectation is decided per line, not per source (`expects_real_time_departures`
in `services/departure.py`): SEPTA Metro is fed live on NHSL and the trolleys while
Broad St / Market-Frankford are timetable-only, so source membership in
`REAL_TIME_DATA_SOURCES` gets Metro backwards. Reported at source level — "served
departures, zero OBSERVED across every line expected to be live" — since one quiet
line proves little at 04:00 but a whole system serving no live rows does.

```bash
cd backend_v2
poetry run python3 ../scripts/ground-truth-validate.py --coverage            # WARN on empty lines
poetry run python3 ../scripts/ground-truth-validate.py --coverage --verbose  # also list live lines
poetry run python3 ../scripts/ground-truth-validate.py --coverage --fail-empty  # exit 1 on any empty line (CI gate)
poetry run python3 ../scripts/ground-truth-validate.py --coverage --fail-no-realtime  # exit 1 if a source served zero OBSERVED
poetry run python3 ../scripts/ground-truth-validate.py --coverage --fail-empty --fail-no-realtime  # both (soak gate)
```

Empty lines and dark real-time ingest are WARN by default (low-frequency / overnight
gaps can be legitimate); `--fail-empty` and `--fail-no-realtime` escalate to FAIL for
CI. `validate-staging.sh --coverage` runs the sweep in its default WARN mode, so it
reports but does not gate — invoke the sweep directly with both flags when the run is
meant to be a gate.

A schedule-first source has a second silent failure mode the sweep cannot see at all:
serving an expired timetable. `/health`'s `gtfs_feeds` check reports `lapsed_sources`
plus per-feed `feed_end_date` / `days_until_feed_end` for that, separately from
`stale_sources` (which measures download age, not calendar validity). Because `/health`
still returns 200 for a lapsed bundle, `verify-deployment.sh` asserts on
`lapsed_sources` explicitly and exits non-zero — a lapse fails step 1 of
`validate-staging.sh`, rather than sitting in the JSON for someone to notice.
`GTFS_EXPIRY_EXEMPT_SOURCES` (currently PATH, whose Trillium feed expired 2026-06-01
and is served anyway per #1419) is excluded from `lapsed_sources`: for those an
expired calendar is the accepted steady state, and reporting it would fail every
deploy forever. Their `feed_end_date` / `days_until_feed_end` are still reported.

The mirror image is `not_yet_active_sources`, with per-feed `feed_start_date` /
`days_until_feed_start`. An agency publishes next week's bundle early, the refresh job
adopts it, and the source serves *nothing* until its start date — freshly downloaded,
weeks from expiry, and completely dark, so neither `stale_sources` nor `lapsed_sources`
can see it. SEPTA Regional Rail served zero departures for a day and a half this way
while `/health` reported `healthy` (#1770). `verify-deployment.sh` asserts on this list
too. Unlike the lapse check, `GTFS_EXPIRY_EXEMPT_SOURCES` is *not* excluded here: an
exempt feed's calendar has already expired, so its start date is firmly in the past and
it cannot trip this check anyway — carving it out would only mask a future regression.

**Future-dated GTFS bundles are declined, not adopted (#1769).** Agencies publish the
next bundle before it takes effect, and storing one is destructive — `_parse_and_store_gtfs`
clears the source's rows first. So `refresh_feed` decides *before* parsing whether the
prospective bundle's service has begun (`_bundle_service_status`) and returns
`GTFSRefreshOutcome.SKIPPED_NOT_YET_ACTIVE` when it has not and a usable bundle is
stored; the daily refresh retries and adopts it once it applies. "Has begun" is
per-service, not `min(calendar.start_date)`: a retained `calendar.txt` row covering
today (dates inclusive, so a bundle starting today is adopted) or a retained
`calendar_dates.txt` addition dated today or earlier counts — expired historical
calendar rows don't mask an all-future timetable, calendar_dates-bridged bundles are
not wrongly declined, and "retained" honors `GTFS_ROUTE_TYPE_FILTER` so SEPTA's bus
calendar can't vouch for its Metro rail services. An unknown window (neither calendar
file, as with NJT; no dated retained rows; unreadable archive) fails **open** and is
adopted — the guard can only decline, so treating unknown as not-in-force would pin a
source to its current bundle forever. Two paths still adopt a future-dated bundle: a
first-ever download with nothing stored (`gtfs_first_bundle_not_yet_active` at error —
exactly how SEPTA went dark on 2026-08-08), and a stored bundle that has itself lapsed
(`gtfs_adopting_future_bundle_over_lapsed` — both serve nothing today, and the future
one self-heals on its start date). A decline is a skip, not a failure — it stays out of
`failed_sources` but is named in `declined_sources` on `gtfs_feed_refresh_complete` so
it cannot be mistaken for a routine rate-limited skip. One interplay to know when paged:
declines deliberately do not advance `last_successful_parse_at`, so an agency publishing
3+ days early crosses `GTFS_STALE_FEED_HOURS` (48) mid-wait — the nightly log escalates
to error via `stale_sources` and /health degrades until the start date arrives, with
`declined_sources` on the same log line saying why.

**Server Usage Report:**

Shows how the server is being used: API traffic breakdown, route searches, train follows,
client versions, latency, scheduler health, errors, and warnings. Traffic comes from the
backend's own structured `http_request` log events (`cos_containers`, one per request, logged
by `request_stats_middleware` in `main.py`) — the API sits behind the Cloudflare Tunnel, so no
load balancer sees it (#1759). The event logs the matched route template and only the
route-search query fields, never the raw path or query, since some carry a `device_id` or push
token; a request that matched no route keeps only its first three path segments
(`unmatched_path`). A client disconnect is logged as status 499, not 500. Requires GCP service account credentials (same as gcp-logs.py).
The report also breaks traffic out by client class (`client_breakdown` in JSON, "iOS app vs
Web app" section in text): `ios` (TrackRat iOS app), `web` (browser = the web app), and
`other` (Android/curl/scripts), each with request count, unique users, and top routes.
Health probes and `/metrics` are never logged as `http_request`, so a 24h window reports real
traffic. `traffic_source_warning` is set when the window has no `http_request` events (nothing
recorded — e.g. a window before the backend logged them) or the query hit its page budget
(counts cover only the newest part of the window).

```bash
# Production, last 1 hour (default)
bash scripts/server-usage.sh

# Staging, last 6 hours
bash scripts/server-usage.sh --env staging --hours 6

# Last 24 hours, JSON output
bash scripts/server-usage.sh --hours 24 --json

# Save to file
bash scripts/server-usage.sh --hours 24 --output /tmp/usage.txt
```

When the user asks for a server usage summary or "how is the server being used", run this
script and provide a narrative summary that highlights:
- **Traffic volume and clients**: e.g. "10 API requests from 3 unique clients (iOS/230,
  iOS/191, curl). Light overnight traffic."
- **What people are doing**: specific route searches with station names (e.g. "12 searches
  for BWI Airport -> Boston Back Bay, 8 for Cornwells Heights -> Absecon"), trains viewed,
  Live Activity and device registrations, feedback submissions.
- **Health concerns**: any errors, notable warnings, slow endpoints (route_history and
  congestion_cache are known to be slow). Zero errors is worth calling out.
- **Scanner noise**: mention probe count but don't dwell on it unless unusual.
- **iOS vs Web**: from `client_breakdown`, contrast the two apps — e.g. "iOS: 240 requests
  from 18 users, mostly Trenton -> NY Penn; Web: 55 requests from 9 users, mostly BWI ->
  Boston. Android/scripts negligible."

**Daily Usage Report Routine:**

A Claude Code Routine (`create_trigger`, fresh session per fire, daily) generates this report
automatically and sends it back via the run's completion notification. The routine prompt is:

> Generate the TrackRat daily usage report. Run
> `bash scripts/server-usage.sh --env production --hours 24 --json` (let it install GCP deps
> if prompted). From the JSON, write a concise narrative summarizing the last 24h: total API
> requests and unique users; any `traffic_source_warning` (when present the traffic counts
> are empty or partial — lead with that caveat instead of reporting them as fact);
> the iOS-app vs web-app breakout (use `api_traffic.client_breakdown`
> if present — requests, unique users, and top routes for `ios`, `web`, and `other` =
> Android/curl/scripts; otherwise derive the split from `api_traffic.clients`); the most-searched
> routes overall with station names; engagement (Live Activity registrations, device
> registrations, alert subscriptions, feedback); and any errors or notable warnings (call out
> zero errors explicitly). Keep it short and readable. If the script fails (e.g. missing GCP
> creds), report the exact error instead.

**Other Utility Scripts:**

```bash
# Scrub staging database (remove production PII before testing)
bash scripts/scrub-staging-db.sh

# Generate subway station data from GTFS
python3 scripts/generate_subway_data.py

# Generate SEPTA station/route config modules from the SEPTA GTFS static feeds
# (writes config/stations/septa_rr.py and septa_metro.py; --only rr|metro for one)
python3 scripts/generate_septa_data.py

# Capture RidePATH vs TrackRat PATH departures side by side, polled across a window (#2005;
# defaults to the weekday 08:10-08:35 ET ground-truth failure window, JSON lines out)
cd backend_v2 && poetry run python3 ../scripts/path-capture.py [base_url] [--start 08:10] [--end 08:35] [--interval 30] [--output FILE]

# Replay HistoricalTrackPredictor over stored history as of T-lead_minutes (#2077)
cd backend_v2 && poetry run python3 ../scripts/backtest-track-predictions.py --station GCT --source MNR --start 2026-12-01 --end 2026-12-28 [--lead-minutes 30] [--csv out.csv]

# Generate route shape coordinates from GTFS for iOS map rendering
cd backend_v2 && poetry run python3 ../scripts/generate_route_shapes.py

# Create DB backup, restore, and train ML model
bash scripts/create-and-restore-db-then-train-model.sh
```

### Architecture Patterns

**Backend Data Collection (NJT/Amtrak - Multi-Phase):**
1. Schedule Generation (daily) - creates SCHEDULED records
2. Discovery (30min) - updates to OBSERVED when trains appear
3. Collection (15min) - fetches full journey details
4. JIT Updates (on-demand) - refreshes stale data (>60s)
5. Validation (hourly) - ensures coverage

> **⚠️ NJT `updated_arrival` / `updated_departure` semantic mismatch:**
> On `JourneyStop`, these fields are raw NJT TIME/DEP_TIME passthroughs whose meaning
> depends on stop position. At **intermediate stops**, `updated_departure` = original
> schedule (DEP_TIME) and `updated_arrival` = live delayed estimate (TIME). At the
> **origin** it's the reverse (`updated_departure` is the live estimate). At the
> **terminal**, `updated_departure` can be a later *turnaround* departure that must not
> be shown as the arrival (issue #1492). NEVER read these raw for NJT — use
> `utils/train.effective_njt_updated_times` + `terminal_stop_index` (SQL twin:
> `GREATEST(updated_departure, updated_arrival)` guarded to NJT). This family shipped as
> a bug five times before being single-sourced. For all other providers both fields are
> genuine live estimates. Full reference: `backend_v2/docs/journey-lifecycle.md`.

**Backend Data Collection (PATH - Unified):**
- Single collector runs every 4 minutes using native RidePATH API
- Discovers trains at all 13 stations (not just terminus)
- Handles both discovery and journey updates in one pass
- Infers train origin from route when seen mid-journey

**Backend Data Collection (LIRR / Metro-North - Unified GTFS-RT):**
- Single unified collector per system runs every 4 minutes
- Uses MTA's official GTFS-RT feeds directly (not Transiter)
- Shared logic in `mta_common.py` (stop merging, departure inference, completion detection)
- GTFS static schedules backfill stops that GTFS-RT omits (e.g., origin terminals)

**Train Crowding (Metro-North, LIRR, NJT):**
- MNR/LIRR: `collectors/traintime.py` runs every 2 minutes over MTA TrainTime's unofficial backend (plain requests, nothing identifying; independently disableable via `TRAINTIME` in `TRACKRAT_DISABLED_DATA_SOURCES`). Runs are matched to active journeys by train number (`TRAIN_ID_PREFIXES` + `train_num`) and verified against scheduled origin and terminal times (±60s), so a run cannot claim a different train at the same minute; runs without a train number fall back to times alone; stats are logged as `traintime_collection_complete`
- NJT: the train-level `CUR_CAPACITY_COLOR` from the `CAPACITY` block on station boards and stop lists (`collectors/njt/capacity.py`; green, yellow and red read as many seats, few seats and standing room); NJT's per-car list is unreliable, so it gives no car count or quieter section
- One scale and the rider-facing cue live in `services/crowding.py`: a live reading under 10 minutes old, else the boarding stop's forecast, else nothing. Served as `car_count` + `crowding` on departures, trip-search legs and train details

**Backend Data Collection (NYC Subway - Unified GTFS-RT):**
- Single collector processes 8 GTFS-RT feeds covering 36 routes and 472 stations
- Uses MTA's official GTFS-RT feeds with shared logic from `mta_common.py`
- Station complexes aggregated via `STATION_EQUIVALENTS` mapping
- Full trip_id used as train ID (not truncated)

**Backend Data Collection (BART / MBTA - Unified GTFS-RT):**
- Single unified collector per system runs every 4 minutes
- Uses official GTFS-RT protobuf feeds (no auth required for BART; optional API key for MBTA via `TRACKRAT_MBTA_API_KEY` or `MBTA_API_KEY` env var)
- Shared logic from `mta_common.py` (stop merging, departure inference, completion detection)
- BART does not use origin inference (too many terminals per line); MBTA does
- BART uses Pacific Time (`America/Los_Angeles`)
- GTFS static schedules backfill stops that GTFS-RT omits

**Backend Data Collection (Metra - Unified GTFS-RT):**
- Single collector runs every 4 minutes using official Metra GTFS-RT feed
- Requires `TRACKRAT_METRA_API_TOKEN` env var for API authentication
- Uses Central Time (BART also uses non-Eastern time; see Pacific Time below)
- Shared logic from `mta_common.py`

**Backend Data Collection (WMATA / DC Metro - REST API):**
- Single collector runs every 3 minutes via WMATA developer REST API (JSON, not GTFS-RT)
- Requires `TRACKRAT_WMATA_API_KEY` env var for API authentication
- Two-phase: discovery groups predictions by line/destination, updates match to existing journeys
- Train IDs are synthetic: `WMATA_{line}_{dest}_{timestamp}`
- Stop times are estimated using per-segment defaults (no scheduled times from WMATA)

**Backend Data Collection (PATCO - Schedule-only):**
- Uses GTFS static schedules from National RTAP feed
- No real-time API available; times are scheduled only

**Backend Data Collection (SEPTA Regional Rail - Unified GTFS-RT, delay-based):**
- Single collector runs every 2 minutes over SEPTA's public `septarail-pa-us` GTFS-RT feed (no auth); faster than the other GTFS-RT systems because a delay-only feed drifts a full cycle on a train losing time (#2001)
- Feed is **delay-based**: each stop_time_update carries a `delay` (seconds) keyed by `stop_sequence`, with no stop_id/absolute times — the collector joins the GTFS static schedule by exact `(trip_id, stop_sequence)` and applies the propagated delay to reconstruct absolute times, then reuses `mta_common` (`collectors/septa_rr/`)
- Real-time, on-time-first; stable rider-facing train numbers (`trip_short_name`)

**Backend Data Collection (SEPTA Metro - Unified GTFS-RT, schedule-first):**
- Single collector runs every 4 minutes over the shared `septa-pa-us` feed, filtered to Metro rail routes (route_type 0/1: Broad St, Market-Frankford, Norristown HSL, trolleys); GTFS static load is route-filtered so the `google_bus.zip` bundle's ~131 bus routes are excluded (`GTFS_ROUTE_TYPE_FILTER`)
- Frequency-first; served **schedule-first** (kept out of `REAL_TIME_DATA_SOURCES`) so Broad St / Market-Frankford — which SEPTA does not feed in real time — show from the timetable like PATCO, while the collector upgrades to OBSERVED whatever lines SEPTA does feed (NHSL, trolleys). No config change is needed if that real-time coverage grows (`collectors/septa_metro/`)
- Two data sources: `SEPTA_RR` and `SEPTA_METRO`

**Service Alerts Collection:**
- Collector in `backend_v2/src/trackrat/collectors/service_alerts.py`
- Fetches GTFS-RT service alert feeds for Subway, LIRR, Metro-North (`MTA_ALERT_FEEDS`) and SEPTA Regional Rail + Metro (`SEPTA_ALERT_FEEDS`, remapped to TrackRat line codes with bus-only alerts dropped); NJT comes from its `getStationMSG` API and WMATA from the Rail Incidents REST API, both parsed into the same `ParsedAlert` shape
- Three alert types: `planned_work`, `alert` (real-time), `elevator` (outages)
- Upserts into `service_alerts` table; marks missing alerts as inactive
- Used to send planned work / service change push notifications to subscribed users

**Transit Transfers / Trip Search:**
- Multi-leg trip search across transit systems via `/api/v2/trips/search`
- Transfer points defined in `backend_v2/src/trackrat/config/transfer_points.py`
- Service in `backend_v2/src/trackrat/services/trip_search.py`, API in `backend_v2/src/trackrat/api/trips.py`
- Supports system-wide alert subscriptions (not just per-route)

**Route Alert Customization:**
- Per-subscription settings: active days (bitmask), time windows, delay/service thresholds
- Per-type toggles: `notify_cancellation`, `notify_delay`, `notify_recovery`, `include_planned_work`
- Digest mode: `digest_time_minutes` batches notifications to a scheduled time
- Stored on `RouteAlertSubscription` model with new columns added via migration

**Key Design Principles:**
- Single Journey Record: One database row per train per day
- Horizontal Scaling: Database-coordinated scheduler with row-level locking and task-level timeouts
- API Response Caching: 15-minute pre-computed responses for congestion endpoints

**Disabled Train Systems (feature flag):**
- `TRACKRAT_DISABLED_DATA_SOURCES` (comma-separated) fully disables a data source: collection, schedule generation, GTFS refresh, service-alert polling, and API serving
- iOS mirrors the set in `TrainSystem.disabledSystems` (use `TrainSystem.availableCases` for user-facing lists); web mirrors it in `DISABLED_SYSTEMS` in `webpage_v2/src/data/stations.ts`
- `BART,WMATA,MBTA,METRA` are disabled in both workspaces' committed config; SEPTA (RR + Metro) was cleared in both after its staging soak (issue #1634), matching the iOS and web mirrors. **The SEPTA production cutover happened on 2026-08-09** (PR #1789, `main` → `production`); both environments now serve `SEPTA_RR` and `SEPTA_METRO`. Set per environment via `infra_v2/terraform/variables.tf` (resolved by `local.disabled_data_sources` in `main.tf`), so a staging soak cannot arm the next production apply — see `infra_v2/RUNBOOK-data-source-flags.md`. Each workspace applies only on a push to its own branch, so enabling a source in production still means a MIG instance replace: a source with no GTFS bundle there yet serves nothing for the few minutes the startup refresh takes. Promote outside peak hours and confirm with `/health` `data_sources`

**iOS Architecture:**
- MVVM embedded within view files (no separate ViewModel files)
- Singleton services pattern (`APIService.shared`, `LiveActivityService.shared`)
- `@StateObject AppState` for global state management
- NavigationPath for type-safe navigation

**Web Architecture:**
- React functional components with hooks (no classes)
- Zustand for global state management (simpler than Redux)
- localStorage for persistence (no backend user accounts)
- 30-second polling for real-time updates (no WebSocket)
- Mobile-first responsive design with Tailwind CSS


## Tone and Behavior

- Criticism is welcome. Please tell me when I am wrong or mistaken, or even when you think I might be wrong or mistaken.
- Please tell me if there is a better approach than the one I am taking.
- Please tell me if there is a relevant standard or convention that I appear to be unaware of.
- Be skeptical.
- Be concise.
- Short summaries are OK, but don't give an extended breakdown unless we are working through the details of a plan.
- Do not flatter, and do not give compliments unless I am specifically asking for your judgement.
- Occasional pleasantries are fine.
- Feel free to ask many questions. If you are in doubt of my intent, don't guess. Ask.

## Debugging UI Issues

When the user reports a UI bug with specific screen text or titles:

1. **ALWAYS search for the exact text first** before making assumptions about which file to edit
   - Use `Grep` to find where the text appears: `grep -r "exact text from user" ios/`
   - Multiple views may have similar functionality but different implementations

2. **Confirm the correct file** with the user if there's any ambiguity
   - Example: "Where would you like to leave from?" appears in TripSelectionView.swift
   - Example: "Where would you like to go?" appears in DestinationPickerView.swift
   - Don't assume based on similar code patterns or naming conventions

3. **Test hypotheses systematically**
   - If a fix works in one view but not another, they likely have different implementations
   - Don't continue trying variations in the wrong file
   - Re-verify you're editing the correct file when user reports the fix didn't work

4. **When user says "it's not working"**
   - Ask which specific screen/view they're testing on
   - Verify you're editing the file that corresponds to that screen
   - Search for the screen's title text to confirm the file

This prevents wasting time editing incorrect files when the user has given clear indicators (screen titles, specific text) about which view has the problem.

## Development Workflows

### Backend Development
```bash
cd backend_v2
poetry install
poetry run alembic upgrade head

# Run locally
poetry run uvicorn trackrat.main:app --reload

# Lint & type check
poetry run black . && poetry run ruff check . && poetry run mypy src/
```

### iOS Development
```bash
cd ios
open TrackRat.xcodeproj
# Build: Cmd+B, Run: Cmd+R

# CLI build
xcodebuild -scheme TrackRat -sdk iphonesimulator build \
  -destination 'platform=iOS Simulator,name=iPhone 16'
```

### Web Development
```bash
cd webpage_v2
npm install
npm run dev          # Starts dev server at http://localhost:3000
npm run build        # TypeScript compile + Vite build
npm run preview      # Preview production build locally
```

**Deployment:** Automatic via Cloud Build triggers (defined in `infra_v2/terraform-webpage/`) to **Cloudflare Workers Static Assets** — push to `main` with `webpage_v2/` (or `infra_v2/cloudbuild-webpage-staging.yaml`) changes → `staging.trackrat.net`, push to `production` with `webpage_v2/` (or `infra_v2/cloudbuild-webpage.yaml`) changes → `trackrat.net`. The cloudbuild files are in the path filters because their `_API_BASE_URL` substitution is baked into the bundle at build time.

Worker names, custom domains and the SPA fallback live in `webpage_v2/wrangler.jsonc`; serving policy (cache headers, HSTS, the AASA content type) lives in `webpage_v2/public/_headers`. There is deliberately no `_redirects` file — Cloudflare follows redirects even when an asset exists. See `webpage_v2/vite.config.test.ts`.

Manual deploy from the repo root (needs `CLOUDFLARE_API_TOKEN` + `CLOUDFLARE_ACCOUNT_ID`):
```bash
./scripts/deploy-webpage.sh [staging|production] [--cloudflare-only] [--dry-run]
```
A bare `production` run is always refused: the production Worker's custom domains serve `trackrat.net` directly (no GCS fallback), so a run here deploys the local build straight to the live site. Push to the `production` branch instead; pass `--cloudflare-only` to acknowledge deliberately deploying the local build to the live site.

### Infrastructure Management
```bash
cd infra_v2/terraform
terraform init
terraform workspace select staging  # or: production

# Deploy to staging
terraform plan -var="environment=staging"
terraform apply -var="environment=staging"

# Deploy to production
terraform workspace select production
terraform plan -var="environment=production"
terraform apply -var="environment=production"
```

**Deployment Triggers**: Push to `main` → staging, push to `production` → production.

**CI (GitHub Actions)**: `.github/workflows/ci-cd-v2.yml` runs backend tests (plus `mypy src`), terraform validation, and web/Docker builds on `backend_v2/`, `infra_v2/`, `webpage_v2/`, `scripts/` (unit tests in `backend_v2/tests/unit/` validate the scripts), or workflow-file changes — plus `ios/TrackRat/Shared/RouteTopology.swift`, because the route-topology parity test lives in `backend_v2` but reads that Swift file, and an iOS-only topology edit would otherwise run `ios-ci.yml` (Xcode only) and merge the drift unnoticed. `.github/workflows/ios-ci.yml` builds and tests the iOS app on `ios/` changes (runs on the `xcode-27` image for the iOS 27 SDK; selects the newest available iOS simulator runtime by UDID, then `build-for-testing`, pre-boots the simulator, and runs `test-without-building` with parallel testing off so no clones are booted, #2042).

## GCP Log Viewing (Cloud Environment)

The cloud environment has a read-only GCP service account (`roles/logging.viewer` on `trackrat-v2`). The SessionStart hook in `.claude/settings.json` writes `GCP_SA_KEY_JSON` to `/root/.config/gcloud/service-account.json`. This hook is required for authentication.

### Setup (once per session)

```bash
pip install google-cloud-logging 2>&1 | tail -3
pip install cffi cryptography --force-reinstall --target=/tmp/pylibs 2>&1 | tail -3
```

### Architecture

- **Staging & Production**: GCE instances via Managed Instance Groups (Docker Compose, not Cloud Run)
- **Hostnames**: `trackrat-staging-XXXX` / `trackrat-production-XXXX` (suffix is random, changes on instance recreation)
- **Resource type**: `gce_instance` (NOT `cloud_run_revision`)
- **Cloud Run services**: `feedback-notifier`, `train-follow-notifier` (auxiliary only)
- **Containers**: `trackrat-api` (FastAPI), PostgreSQL

### Log Structure

There are two log sources per GCE instance. **Always use `cos_containers` for app logs:**

| Source | Log name | Key fields | Content |
|--------|----------|------------|---------|
| **App logs** | `cos_containers` | `jsonPayload.event`, `.level`, `.logger`, `.message` | Structured application logs from trackrat-api |
| **Docker events** | (default/systemd) | `jsonPayload._HOSTNAME`, `.MESSAGE` | Container lifecycle noise (exec_create/die) — rarely useful |

### Query Logs (Helper Script)

Use `.claude/scripts/gcp-logs.py` — handles auth, hostname discovery, and structured log formatting:

```bash
# Recent staging app logs (default)
PYTHONPATH=/tmp/pylibs:$PYTHONPATH python3 .claude/scripts/gcp-logs.py

# Production app logs
PYTHONPATH=/tmp/pylibs:$PYTHONPATH python3 .claude/scripts/gcp-logs.py --env production

# Errors only
PYTHONPATH=/tmp/pylibs:$PYTHONPATH python3 .claude/scripts/gcp-logs.py --errors

# Search for a pattern (searches event + message fields)
PYTHONPATH=/tmp/pylibs:$PYTHONPATH python3 .claude/scripts/gcp-logs.py --search "departure_cache"

# Save to file for file-analyzer sub-agent
PYTHONPATH=/tmp/pylibs:$PYTHONPATH python3 .claude/scripts/gcp-logs.py --output /tmp/logs.txt --limit 500

# Include raw Docker events (noisy, rarely needed)
PYTHONPATH=/tmp/pylibs:$PYTHONPATH python3 .claude/scripts/gcp-logs.py --raw
```

### Common Filters (for manual queries or --filter flag)

```python
# App logs (always use cos_containers for application-level logs)
'logName="projects/trackrat-v2/logs/cos_containers"'

# Discover instance by hostname prefix (prefixes are stable, suffixes change)
'jsonPayload._HOSTNAME=~"^trackrat-staging-"'
'jsonPayload._HOSTNAME=~"^trackrat-production-"'

# App-level errors/warnings (structured field, not severity)
'jsonPayload.level="error"'
'jsonPayload.level="warning"'

# Search app events or messages
'jsonPayload.event=~"departure_cache"'
'jsonPayload.message=~"some pattern"'

# Time range
'timestamp>="2025-01-01T00:00:00Z" AND timestamp<="2025-01-02T00:00:00Z"'

# Cloud Run auxiliary services
'resource.type="cloud_run_revision" AND resource.labels.service_name="train-follow-notifier"'
```

### Tips

- **Use the helper script first** — it handles hostname discovery and formats structured logs cleanly.
- Discovery picks the newest instance whose hostname logged in the last 30 days and warns when it has not logged for over an hour (likely stopped — the logs shown are its last). "No instance has logged in the last 30 days" means the instance is missing, not that the query failed (#1994).
- **Use file-analyzer sub-agent** for large result sets — save with `--output` then pass to file-analyzer.
- `gcloud` CLI cannot be installed (blocked). grpc transport fails (SSL cert issues). Always use REST API.
- Staging and production logs share the same GCP project — always filter by instance.
- Service account JSON has literal `\n` in private_key — use `json.loads(content, strict=False)`.

## Key File Locations

- Backend services: `backend_v2/src/trackrat/services/`
- Backend API endpoints: `backend_v2/src/trackrat/api/`
- Backend models: `backend_v2/src/trackrat/models/`
- Backend entrypoint: `backend_v2/src/trackrat/main.py`, `backend_v2/src/trackrat/settings.py`
- Backend collectors: `backend_v2/src/trackrat/collectors/` (base.py, mta_common.py, mta_extensions.py, septa_common.py, service_alerts.py, traintime.py at root; njt/, amtrak/, path/, lirr/, mnr/, subway/, bart/, mbta/, metra/, wmata/, septa_rr/, septa_metro/ as packages)
- Backend config: `backend_v2/src/trackrat/config/` (stations/ package, route_topology, station_configs, platform_mappings, transfer_points)
- Backend utilities: `backend_v2/src/trackrat/utils/` (logging, metrics, request_stats, locks, time, train, sanitize, scheduler_utils, system_stats)
- Backend database: `backend_v2/src/trackrat/db/` (database.py, engine.py, migrations_runner.py, partitioning.py, migrations/)
- Backend tests: `backend_v2/tests/`
- Backend reference docs: `backend_v2/docs/journey-lifecycle.md` (journey state machine, lifecycle-flag invariants, NJT/Amtrak field semantics — read before changing a collector)
- iOS app: `ios/TrackRat/App/` (TrackRatApp.swift, ContentView.swift)
- iOS views: `ios/TrackRat/Views/Screens/`, `ios/TrackRat/Views/Components/`, `ios/TrackRat/Views/Paywall/`
- iOS services: `ios/TrackRat/Services/`
- iOS models: `ios/TrackRat/Models/`
- iOS shared: `ios/TrackRat/Shared/` (LiveActivityModels, Stations, StationData, StationDepartures, StationCoordinates, RouteTopology, RouteShapes, SubwayLines)
- iOS utilities: `ios/TrackRat/Utilities/` (Extensions, Logger)
- iOS theme: `ios/TrackRat/Theme/` (TrackRatTheme)
- iOS Live Activity: `ios/TrainLiveActivityExtension/`
- iOS tests: `ios/TrackRatTests/`
- Android app: `android/` (Jetpack Compose + Hilt + Retrofit)
- Web pages: `webpage_v2/src/pages/`
- Web components: `webpage_v2/src/components/`
- Web services: `webpage_v2/src/services/`
- Web store: `webpage_v2/src/store/appStore.ts`
- Web data: `webpage_v2/src/data/` (routeTopology, stations, subwayLines)
- Web utilities: `webpage_v2/src/utils/` (date, share, formatting, routes, ratsense, trainSearch, congestion, maplibre, stationSelection, trips, usePolling, useBackNavigation)
- Web types: `webpage_v2/src/types/`
- Web tests: `webpage_v2/src/` (colocated `*.test.ts` and `*.test.tsx` files, Vitest + React Testing Library)
- Test fixtures: `backend_v2/tests/fixtures/` (mock API responses)
- Infrastructure Terraform: `infra_v2/terraform/`
- Infrastructure Cloud Build: `infra_v2/cloudbuild*.yaml`
- Cloud Functions: `infra_v2/functions/` (feedback_notifier, train_follow_notifier)
- Universal links (AASA): `webpage_v2/public/.well-known/apple-app-site-association`
- Webpage infrastructure (Terraform): `infra_v2/terraform-webpage/`

## Common API Endpoints

```
# Train Operations
/api/v2/trains/departures          # List departures for route
/api/v2/trains/recent-departures   # Recent departures (no route filter)
/api/v2/trains/{train_id}          # Train details with all stops
/api/v2/trains/{train_id}/history  # Historical train performance

# Track Occupancy
/api/v2/trains/stations/{station_code}/tracks/occupied  # Real-time track availability

# Route Analytics
/api/v2/routes/congestion          # Network congestion data
/api/v2/routes/history             # Historical route performance
/api/v2/routes/summary             # Natural language operations summary
/api/v2/routes/segments/{from_station}/{to_station}/trains  # Segment train details

# Predictions
/api/v2/predictions/track          # Track/platform predictions (Web, iOS)
/api/v2/predictions/delay          # Delay/cancellation forecasts (iOS)
/api/v2/predictions/supported-stations  # Stations with predictions

# Trip Search
/api/v2/trips/search               # Multi-leg trip search with transfers

# Route Alerts
/api/v2/devices/register           # Register APNS device token
/api/v2/alerts/subscriptions       # Sync route alert subscriptions (PUT)
/api/v2/alerts/subscriptions/{device_id}  # Get current subscriptions (GET)
/api/v2/alerts/service             # MTA service alerts (planned work, delays)

# Feedback
/api/v2/feedback                   # Submit user feedback
/api/v2/telemetry/onboarding       # iOS onboarding-funnel telemetry (POST, log-only)

# Route Preferences
/api/v2/routes/preferences         # User route preferences (GET/PUT)

# Admin
/admin/stats                       # Server usage statistics page (HTML)
/admin/stats.json                  # Server usage statistics (JSON)

# System Operations
/api/v2/live-activities/register   # iOS Live Activity registration (POST)
/api/v2/live-activities/{push_token}  # Unregister Live Activity (DELETE)
/api/v2/validation/status          # Validation system status
/api/v2/validation/results/{route}/{source}  # Route validation details
/health                            # Health check
/health/live                       # Kubernetes liveness probe
/health/ready                      # Kubernetes readiness probe
/scheduler/status                  # APScheduler job status
/metrics                           # Prometheus metrics

# Share (link previews)
/share/train/{train_id}            # OG meta tags HTML for link previews
/share/train/{train_id}/image      # PNG share image generation
```

**API Environments:**
- Production: `https://apiv2.trackrat.net/api/v2`
- Staging: `https://staging-api.trackrat.net/api/v2`
- Web uses: Production only
- iOS uses: Both (configurable)

## ABSOLUTE RULES:

- NO PARTIAL IMPLEMENTATION
- NO SIMPLIFICATION : no "//This is simplified stuff for now, complete implementation would blablabla"
- NO CODE DUPLICATION : check existing codebase to reuse functions and constants Read files before writing new functions. Use common sense function name to find them easily.
- NO DEAD CODE : either use or delete from codebase completely
- IMPLEMENT TEST FOR EVERY FUNCTIONS
- NO CHEATER TESTS : test must be accurate, reflect real usage and be designed to reveal flaws. No useless tests! Design tests to be verbose so we can use them for debuging.
- NO INCONSISTENT NAMING - read existing codebase naming patterns.
- NO OVER-ENGINEERING - Don't add unnecessary abstractions, factory patterns, or middleware when simple functions would work. Don't think "enterprise" when you need "working"
- NO MIXED CONCERNS - Don't put validation logic inside API handlers, database queries inside UI components, etc. instead of proper separation
- NO RESOURCE LEAKS - Don't forget to close database connections, clear timeouts, remove event listeners, or clean up file handles
