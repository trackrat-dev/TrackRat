# TrackRat Backend V2 - Development Guide for Claude

This guide provides comprehensive information for Claude Code when working with the TrackRat Backend V2, a radical simplification of the train tracking system that reduces API calls by ~95% while maintaining production robustness.

**Last Updated:** August 2026
**Database:** PostgreSQL with asyncpg (production-ready)
**Key Features:** Multi-transit support (NJT, Amtrak, PATH, PATCO, LIRR, Metro-North, NYC Subway, BART, MBTA, Metra, WMATA, SEPTA Regional Rail, SEPTA Metro), track/delay predictions, route alerts, API caching, schedule generation, GTFS integration

## Quick Start

```bash
# Install dependencies
cd backend_v2
poetry install

# Run database migrations
alembic upgrade head

# Start the development server
poetry run uvicorn trackrat.main:app --reload --port 8000

# Run tests
poetry run pytest
```

## Architecture Overview

### Core Philosophy: Radical Simplicity

The V2 backend eliminates the complexity of V1 by:
- **Single source of truth**: One database record per train journey per day
- **Minimal API calls**: ~95% reduction through smart caching and scheduling
- **No consolidation needed**: Unified data model from the start
- **PostgreSQL**: Production-ready database with async driver and connection pooling
- **Multi-Transit Support**: NJ Transit, Amtrak, PATH, PATCO, LIRR, Metro-North, NYC Subway, BART, MBTA, Metra, WMATA, and SEPTA (Regional Rail + Metro) data sources with extensible architecture
- **Prediction Features**: Track predictions, arrival forecasting, delay/cancellation forecasting, and congestion analysis
- **API Response Caching**: Intelligent caching system for performance optimization

### System Architecture

```
┌─────────────────┐     ┌─────────────────┐     ┌─────────────────┐
│ Transit APIs    │────▶│  Backend V2     │────▶│  Client Apps    │
│ • NJ Transit    │     │ • Discovery     │     │ • iOS App       │
│ • Amtrak        │     │ • Schedule Gen  │     │ • Android App   │
│ • PATH          │     │ • JIT Updates   │     │ • Web App       │
│ • PATCO (GTFS)  │     │ • Predictions   │     │ • Live Activities│
│ • LIRR (GTFS-RT)│     │ • GTFS Feed     │     └─────────────────┘
│ • MNR (GTFS-RT) │     │ • API Caching   │
│ • Subway(GTFS-RT)│    │ • Route Alerts  │
│ • BART (GTFS-RT)│     │ • Analytics     │
│ • MBTA (GTFS-RT)│     │ • Validation    │
│ • Metra(GTFS-RT)│     └────────┬────────┘
│ • WMATA (REST)  │              │
│ • SEPTA(GTFS-RT)│              │
└─────────────────┘     ┌────────▼────────┐
                        │   PostgreSQL    │
                        │ • Train Data    │
                        │ • ML Models     │
                        │ • Analytics     │
                        │ • Cache         │
                        │ • Schedules     │
                        └─────────────────┘
```

## Key Components

### 1. Data Collection Pipeline

**Multi-Phase Approach:**

1. **Schedule Generation** (Daily)
   - **NJT**: Fetches 27-hour schedule data once daily, creates SCHEDULED journey records
   - **Amtrak**: Analyzes 22-day patterns, generates SCHEDULED records for expected trains
   - Provides future train visibility beyond 30-60 minute window

2. **Discovery Phase** (Every 30 minutes, configurable)
   - **NJT**: Polls 21 stations (NY, NP, TR, LB, PL, DN, MP, HB, HG, GL, ND, BU, HQ, DV, JA, RA, ST, SV, RW, WW, HN) via `getTrainSchedule`
   - **Amtrak**: Polls major stations for active trains
   - Updates journey records from SCHEDULED to OBSERVED when trains appear

3. **Collection Phase** (Every 15 minutes, configurable)
   - Collects full journey details via `getTrainStopList` (NJT) or station APIs (Amtrak)
   - Updates all stops with actual times and tracks
   - Only collects trains discovered in last 90 minutes
   - **NJT upstream-5xx cooldown** (#2007, `collectors/njt/client.py`): after `NJT_5XX_TRIP_COUNT` (5) 5xx responses within 30s with no success between, every NJT call process-wide raises `NJTransitCooldownError` without reaching NJT for 60s (`upstream_api_requests` status `cooldown`). The stop-list sweep waits cooldowns out, capped at `STOP_COLLECTION_COOLDOWN_WAIT_BUDGET_SECONDS` (600s) since the last train that reached NJT; past it the rest count as `stop_collections_abandoned` (#2033)
   - **NJT daily-quota latch** (#2192, `collectors/njt/client.py`): an HTTP 500 or 200 `errorMessage` carrying `Daily usage limit` latches only that endpoint until the next ET midnight (or for a 5m probe within the first 65m after ET midnight so clock/reset skew or a fixed-EST `01:00 EDT` reset never locks out the new day; `njt_daily_quota_exhausted` at error, `njt_daily_quota_reset`; skips raise `NJTransitQuotaExhaustedError`, a cooldown subclass) and never counts toward the 5xx cooldown, so an exhausted `getTrainStopList` cannot block `getTrainSchedule`. The station-board second pass (`DepartureService`, up to 50 `getTrainStopList` calls per view) selects only due/in-flight trains (`<= now + 30m`, plus empty-`STOPS` board items) staler than `journey_update_interval_minutes` and short-circuits while latched, as does the nightly stop-list sweep (`stop_collection_abandoned_njt_quota`)
   - **Amtrak shared cache, coalescing & upstream-5xx cooldown** (#2128, `collectors/amtrak/client.py`): all `AmtrakClient` instances share a module-level 30s `/v3/trains` positive cache and serialize concurrent cold-cache fetches behind an event-loop lock; after `AMTRAK_5XX_TRIP_COUNT` (2) 5xx responses within 30s with no valid Amtrak payload between, calls process-wide raise `AmtrakCooldownError` without reaching Amtraker for 60s (`upstream_api_requests` status `cooldown`)
   - **NJT station-board bulk pass rate** (#2197, `services/departure.py`): `getTrainSchedule` runs at most once per `NJT_BOARD_REFRESH_COOLDOWN_SECONDS` (60s) per board per process (`_njt_board_refreshed_at`), because the DB staleness gate stays true all day for rows the board never stamps; inside the cooldown a view that wants the second pass still runs it. Boards refresh under `njt_board_station_code` (PHO→HB, PNK→NP, non-NJT codes skip; Secaucus SE/TS/SC stay distinct), `update_count` counts only board items with `STOPS`, and departure precompute stores entries under canonical codes

4. **JIT Update Phase** (On-demand)
   - Refreshes data when requested by users
   - Only updates if data is >60 seconds stale
   - Ensures real-time accuracy without constant polling

5. **Validation Phase** (Hourly)
   - Validates train coverage across key routes
   - Detects missing trains and API discrepancies
   - Updates metrics for monitoring dashboard

### 2. Database Schema

```sql
-- Core journey record (one per train per day)
train_journeys (
    id, train_id, journey_date, line_code, line_name, line_color,
    destination, origin_station_code, terminal_station_code,
    data_source (NJT/AMTRAK/PATH/PATCO/LIRR/MNR/SUBWAY/BART/MBTA/METRA/WMATA/SEPTA_RR/SEPTA_METRO), observation_type (OBSERVED/SCHEDULED),
    first_seen_at, last_updated_at, update_count,
    scheduled_departure, scheduled_arrival, actual_departure, actual_arrival,
    has_complete_journey, stops_count, is_cancelled, cancellation_reason, is_completed,
    api_error_count, is_expired, discovery_track, discovery_station_code,
    car_count, crowding (latest live reading: observed_at, level, quieter_section)

-- Individual stops with times and tracks
-- NOTE: updated_arrival / updated_departure have POSITION-DEPENDENT semantics
-- for NJT (raw TIME/DEP_TIME passthroughs). At intermediate stops
-- updated_departure = original schedule and updated_arrival = live estimate;
-- at the ORIGIN it's the reverse (updated_departure is the live estimate);
-- at the TERMINAL updated_departure can be a later turnaround departure.
-- NEVER read these raw for NJT — use utils/train.effective_njt_updated_times
-- (+ terminal_stop_index for the #1492 terminal exemption); the SQL twin is
-- GREATEST(updated_departure, updated_arrival) guarded to NJT.
-- Full reference: docs/journey-lifecycle.md §2.
-- PARTITIONED BY RANGE (journey_date) (issue #1343) — see "Partitioning" below.
-- journey_date is denormalized from train_journeys.journey_date (required by
-- Postgres so the partition key can sit in journey_stops' composite PK/unique
-- constraint); auto-populated via a `journey` relationship validator, or must
-- be set explicitly by callers that only have journey_id.
journey_stops (
    journey_id, journey_date, station_code, station_name, stop_sequence,
    scheduled_departure, scheduled_arrival,
    updated_departure, updated_arrival,
    actual_departure, actual_arrival,
    raw_amtrak_status, raw_njt_departed_flag,
    has_departed_station, departure_source, arrival_source,
    track, track_assigned_at, pickup_only, dropoff_only,
    crowding_forecast, crowding_observed,
    created_at, updated_at
)

-- Transit time analysis (NEW)
-- PARTITIONED BY RANGE (departure_time) (issue #1343) — see "Partitioning" below.
segment_transit_times (
    journey_id, from_station_code, to_station_code,
    scheduled_minutes, actual_minutes, delay_minutes,
    departure_time, hour_of_day, day_of_week
)

-- Station dwell time analysis (NEW)
station_dwell_times (
    journey_id, station_code, scheduled_minutes, actual_minutes,
    excess_dwell_minutes, is_origin, is_terminal,
    arrival_time, departure_time, hour_of_day, day_of_week
)

-- Real-time journey progress (NEW)
journey_progress (
    journey_id, last_departed_station, next_station,
    stops_completed, stops_total, journey_percent,
    initial_delay_minutes, total_delay_minutes,
    cumulative_transit_delay, cumulative_dwell_delay,
    prediction_confidence, prediction_based_on
)

-- API response caching
cached_api_responses (
    id, endpoint, params_hash, params, response, created_at, expires_at
)

-- Scheduler coordination (for horizontal scaling)
scheduler_task_runs (
    task_name, last_successful_run, last_attempt, run_count,
    average_duration_ms, last_duration_ms, last_instance_id,
    created_at, updated_at
)

-- Live Activity tokens
live_activity_tokens (
    id, push_token, activity_id, train_number,
    origin_code, destination_code, data_source, journey_date, expires_at
)

-- Validation results
validation_results (
    id, run_at, route, source,
    transit_train_count, api_train_count, coverage_percent,
    missing_trains, extra_trains, details
)

-- Device tokens for push notifications
device_tokens (
    id, device_id, apns_token, created_at, updated_at, last_registered_at
)

-- Route alert subscriptions
route_alert_subscriptions (
    id, device_id, data_source, line_id, from_station_code, to_station_code,
    train_id, direction, active_days, active_start_minutes, active_end_minutes,
    timezone, delay_threshold_minutes, service_threshold_pct, cancellation_threshold_pct,
    notify_cancellation, notify_delay, notify_recovery,
    digest_time_minutes, include_planned_work,
    created_at, last_alerted_at, last_alert_hash, last_digest_at, last_service_alert_ids
)

-- Discovery run tracking
discovery_runs (
    id, data_source, station_code, started_at, completed_at,
    trains_found, trains_created, trains_updated, error
)

-- MTA service alerts
service_alerts (
    id, alert_id, data_source, alert_type, header, description,
    affected_routes, affected_stops, active_periods, is_active,
    first_seen_at, last_seen_at, created_at, updated_at
)

-- GTFS static data tables
gtfs_feed_info, gtfs_routes, gtfs_trips, gtfs_stop_times,
gtfs_calendar, gtfs_calendar_dates

-- Route preferences
route_preferences (
    id, device_id, from_station_code, to_station_code, data_source,
    display_order, created_at, updated_at
)
```

**Partitioning (`journey_stops` / `segment_transit_times`, issue #1343):**

These two tables dominate database size (`journey_stops` alone was ~33 GB /
~70% of journey storage on production). Retention previously pruned them via
`DELETE` (cascading from `train_journeys`), which marks tuples dead but never
returns space to the filesystem — reclaiming it needs `VACUUM FULL`/`pg_repack`,
which need free space roughly equal to the table size to rewrite it in place.

Both tables are now Postgres RANGE partitions — `journey_stops` by
`journey_date`, `segment_transit_times` by `departure_time` — with monthly
partitions named `{table}_y{YYYY}_m{MM}` plus a `{table}_default` catch-all.
Retention (`SchedulerService.retention_cleanup`, `db/partitioning.py`) tops up
a rolling window (previous/current/+2 months, covering NJT's 27-hour and
Amtrak's 22-day schedule-generation lead times) and `DROP TABLE`s partitions
entirely older than `retention_days` — instant, and returns space to the
filesystem immediately, unlike DELETE + autovacuum. Partition drops use the
general `retention_days` cutoff, not SUBWAY's shorter one, since a single
partition mixes rows from every data source; SUBWAY rows are still pruned
granularly within a not-yet-dropped partition by the existing cascade delete.
A row dated beyond the window lands in `{table}_default`, and Postgres refuses
to create a partition whose range overlaps rows already there — which halted
every nightly top-up for 10+ days in October 2026 (issue #1877). The top-up now
detects that case and moves the rows (detach DEFAULT, create, re-insert,
re-attach, in one transaction), logging `partition_default_rows_moved`; a
top-up failure is also isolated so the other retention phases still run before
the job reports failure (`retention_partition_topup_failed`). Creating or
attaching a partition locks `train_journeys` (via the cloned FK) *after* the
partitioned table, the reverse of the collectors' order, which deadlocked nightly
(issue #1920). `topup_lock_sql` now takes every lock up front in collector order
under a short `lock_timeout` (5s, then 500ms for the partitioned tables — below
the 1s `deadlock_timeout`, so the top-up yields rather than a collector), and
`ensure_future_partitions` runs under `retry_on_deadlock` with a backoff spanning
the 55s `statement_timeout`.

`journey_stops` gained a `journey_date` column (denormalized from
`train_journeys.journey_date`) because Postgres requires every unique/primary
key constraint on a partitioned table to include the partition key. A
`@validates("journey")` hook on the model auto-populates it when a stop is
constructed via the ORM relationship (`JourneyStop(journey=...)` or
`TrainJourney.stops.append(...)`); collectors that only have a bare
`journey_id` (most of the GTFS-RT collectors, PATH, WMATA, NJT discovery) set
it explicitly. `id` uses `Identity()` rather than `autoincrement=True` since
SQLite (used by some collector unit tests) rejects autoincrement on a
composite primary key.

Migration `03db10760b28` renamed the existing tables to `*_legacy` (instant,
metadata-only — no table rewrite or scan at startup, learning from a prior
reverted backfill migration, f7a8b9c0d1e2, that caused MIG health-check
failures) and created fresh, empty partitioned tables under the original
names; all new writes land there immediately.

Because nothing reads `*_legacy`, a hard cutover would make all pre-migration
history (route history, congestion, segment analytics) invisible until the
new tables refilled. To avoid that, an idempotent background task
(`SchedulerService.backfill_legacy_partitions`, helpers in `db/partitioning.py`)
copies the most recent `retention_days` of rows from each `*_legacy` table
into the new partitions — newest-first, in bounded batches, coordinated across
replicas — so recent history becomes readable again within hours of deploy
rather than over the retention window. `journey_stops_legacy` has no
`journey_date` column (it's the new partition key), so the copy derives it by
joining `train_journeys`; `segment_transit_times_legacy` already has
`departure_time`. Progress is tracked in `partition_backfill_state` (copy by
descending legacy `id`, persisting the lowest id copied); this cursor is the
sole dedupe mechanism for `segment_transit_times`, which has no natural unique
key. The `journey_stops` copy additionally carries
`ON CONFLICT (journey_id, station_code, journey_date) DO NOTHING` — not for
resumption (the cursor handles that) but because a collector may have already
written a live row for a pre-cutover journey under that key before the backfill
reaches its legacy row (Amtrak's create-if-absent path, NJT's on-conflict
insert); without the clause that unique violation would abort the whole batch
and stall the backfill permanently. `DO NOTHING` keeps the collector's newer
row. Fresh target ids are assigned by the new tables' own sequences so they
can't collide with ids live collectors are already writing. Once a
table's backfill completes, that `*_legacy` table is `DROP TABLE`d
automatically, reclaiming the ~33 GB in one shot (rows older than
`retention_days` are past retention and intentionally discarded with it). The
task then no-ops cheaply once the legacy tables are gone.

### 3. API Endpoints

All endpoints are prefixed with `/api/v2/`:

```python
# Train Operations
GET /trains/departures?from=NY&to=TR&limit=50         # Find departures between stations
GET /trains/recent-departures?from=NY&data_sources=NJT&limit=50  # Recent departures (no route filter)
# Both accept `lines=MA,Ma` (comma-separated line codes, filtered server-side before
# the limit) so shared-terminal routes can be scoped to one line — same filter as
# /routes/history and /routes/summary?scope=route
GET /trains/{train_id}?date=2024-01-01&refresh=true   # Get specific train journey
GET /trains/{train_id}/history?date=2024-01-01        # Historical train performance
# /trains/{train_id}, /predictions/track|delay and /share/train/{train_id}[/image] accept an
# optional `data_source` to disambiguate train IDs shared by two systems (#2103)
GET /trains/stations/{station_code}/tracks/occupied   # Real-time track occupancy

# Route Analytics
GET /routes/history?from_station=NY&to_station=TR&data_source=NJT&days=30  # Historical route performance
GET /routes/congestion?time_window_hours=3&data_source=NJT                 # Real-time congestion analysis
GET /routes/summary                                   # Natural language operations summary
GET /routes/segments/{from}/{to}/trains?hours=24      # Segment train records

# Predictions
GET /predictions/track?station_code=NY&train_id=1234&journey_date=2024-01-01  # Track prediction
GET /predictions/delay?train_id=1234&station_code=NY&journey_date=2024-01-01  # Delay/cancellation forecast
GET /predictions/supported-stations                   # Stations with predictions

# Route Alerts & Service Alerts
POST /devices/register                               # Register APNS device token
PUT  /alerts/subscriptions                           # Sync route alert subscriptions
GET  /alerts/subscriptions/{device_id}               # Get current alert subscriptions
GET  /alerts/service                                 # MTA service alerts (planned work, delays)

# Validation
GET /validation/status                               # Validation status and recent results
GET /validation/results/{route}/{source}             # Route-specific validation details

# Feedback
POST /feedback                                       # Submit user feedback

# Telemetry
POST /telemetry/onboarding                           # iOS onboarding-funnel event (log-only, no station codes or IP)

# Live Activities Management
POST /live-activities/register    # Register Live Activity (422 `arrives_after_expiry` when the train reaches the destination after the 6h push window, #1979)
DELETE /live-activities/{token}   # Unregister Live Activity

# Admin (NOT under /api/v2/ prefix)
GET /admin/stats              # Server usage statistics (HTML, supports ?hours=N&ios_only=true)
GET /admin/stats.json         # Server usage statistics (JSON)

# Trip Search
GET /trips/search             # Multi-leg trip search with transfers

# Route Preferences
GET /routes/preferences       # User route preferences
PUT /routes/preferences       # Update route preferences

# Share / Link Previews (NOT under /api/v2/ prefix)
GET /share/train/{train_id}        # OG meta tag HTML with route times
GET /share/train/{train_id}/image  # PNG share card image

# System Health and Metrics
GET /health                    # Comprehensive health check
GET /health/live              # Liveness probe
GET /health/ready             # Readiness probe
GET /scheduler/status         # Detailed scheduler status
GET /metrics                  # Prometheus metrics
```

### 4. Background Scheduler (Horizontally Scalable)

The APScheduler runs in-process and handles:
- **Daily at 12:30 AM ET**: NJT schedule collection (27-hour schedules)
- **Daily at 12:45 AM ET**: Amtrak pattern-based schedule generation
- **Daily at 1:00 AM ET**: Lock manager cleanup
- **Daily at 3:00 AM ET**: GTFS static schedule refresh
- **Daily at 3:30 AM ET**: Data retention cleanup (deletes journeys, discovery runs, validation results, and inactive service alerts older than `TRACKRAT_RETENTION_DAYS`; active alerts are kept regardless of age). SUBWAY journeys use the shorter `TRACKRAT_SUBWAY_RETENTION_DAYS` window (it is ~70% of journey storage and real-time/frequency-based). Also tops up the `journey_stops`/`segment_transit_times` rolling partition window and drops partitions entirely older than `TRACKRAT_RETENTION_DAYS` — see "Partitioning" below. Finally deletes device registrations with **no alert subscriptions** whose `last_registered_at` (set on every `/devices/register`, i.e. every iOS launch) is older than `TRACKRAT_DEVICE_REGISTRATION_RETENTION_DAYS`; their `route_preferences` cascade. Devices with subscriptions are never swept — the app does not relaunch on an alert, so an alert-only user can go months without re-registering — and are pruned only by an APNS 410 (issue #1858).
- **Every 30 min**: NJT and Amtrak train discovery from major stations
- **Every 4 min**: PATH collection (unified, RidePATH API)
- **Every 4 min**: LIRR collection (unified, MTA GTFS-RT)
- **Every 4 min**: Metro-North collection (unified, MTA GTFS-RT)
- **Every 4 min**: NYC Subway collection (8 GTFS-RT feeds, 36 routes)
- **Every 4 min**: BART collection (unified, GTFS-RT)
- **Every 4 min**: MBTA Commuter Rail collection (unified, GTFS-RT)
- **Every 4 min**: Metra collection (unified, GTFS-RT, requires API token)
- **Every 3 min**: WMATA/DC Metro collection (REST API, requires API key)
- **Every 2 min**: SEPTA Regional Rail collection (unified, delay-based GTFS-RT; 2 min because a delay-only feed drifts a full cycle on a train losing time, #2001)
- **Every 4 min**: SEPTA Metro collection (unified, route-filtered GTFS-RT, schedule-first)
- **Every 2 min**: TrainTime crowding collection (Metro-North + LIRR car counts and crowding; skipped when `TRAINTIME` is disabled or both `MNR` and `LIRR` are disabled)
- **Every 5 min**: Journey update checks for active trains
- **Every 15 min**: NJT journey maintenance (silent-cancellation reconcile + old-journey expiry sweeps, re-homed from the dead `JourneyCollector.collect()` pipeline, #1497)
- **Every 2 min**: Legacy partition backfill (`journey_stops`/`segment_transit_times`; no-ops once the `*_legacy` tables are dropped — see "Partitioning")
- **Every 90 sec**: Departure cache pre-computation
- **Every 5 min**: Route history cache pre-computation
- **Every 15 min**: Congestion cache pre-computation
- **Every 15 min**: Resource usage check (logs data-disk, boot-filesystem and database size for Cloud Monitoring alerting). Both filesystems are reported as separate events (`data_disk_usage_check` / `boot_disk_usage_check`) and therefore separate metrics — the alerts reduce with `REDUCE_MEAN`, so one shared series would let a healthy data disk average a full boot disk back under the threshold (issue #1826)
- **Every 15 min**: Service alerts collection (MTA + SEPTA GTFS-RT feeds, NJT `getStationMSG`, WMATA Rail Incidents)
- **Every 1 min**: Live Activity push notification updates
- **Hourly**: Live Activity token cleanup
- **Hourly**: Train validation across key routes
- **Every 5 min**: Route alert evaluation and push notifications
- **Every 5 min**: Morning digest evaluation
- **Automatic startup**: Begins when FastAPI app starts
- **Disabled sources skipped**: Collection, schedule generation, GTFS refresh, and service-alert polling are skipped entirely for any source in `TRACKRAT_DISABLED_DATA_SOURCES`

**Horizontal Scaling Support:**
- **Database-based coordination**: Multiple replicas coordinate through `scheduler_task_runs` table
- **Freshness checking**: Tasks check last run time before executing to prevent duplicates
- **Safe intervals**: Tasks use 90% of scheduled interval with 2-minute buffer to prevent over-execution
- **Row-level locking**: PostgreSQL `WITH FOR UPDATE SKIP LOCKED` prevents race conditions
- **Instance tracking**: GCE instance hostname tracked for debugging
- **Task-level timeouts**: Each collector task has a timeout of 2x its scheduled interval; stuck tasks are cancelled via `asyncio.TimeoutError`
- **Batch commits**: GTFS-RT collectors commit every 50 trips, preserving partial progress if a task hits its timeout

### 5. Advanced Service Architecture

#### Schedule Generation Services
- **NJTScheduleCollector**: Fetches daily 27-hour schedules, creates SCHEDULED records
- **AmtrakPatternScheduler**: Analyzes 22-day patterns, generates expected train schedules
  - MIN_OCCURRENCES: 2 times in 3 weeks
  - TIME_VARIANCE_THRESHOLD: 35 minutes
  - Creates SCHEDULED records for trains not yet OBSERVED
  - Drops patterns whose train number the stored Amtrak GTFS knows but doesn't run that day (and deletes an already-projected SCHEDULED row), so a timetable change can't leave phantoms (issue #1881). Fails open for numbers absent from GTFS (San Joaquins), dates the feed doesn't cover, any error in the check, and an implausible drop (≥10 trains and more than half the day's patterns — the outgoing bundle at a timetable change can make nearly every train look not running; logged as `amtrak_timetable_check_implausible`). Before 03:00 ET a pattern may also match the previous GTFS service day: Amtrak files late-evening Central/Pacific departures under their local day with the Eastern clock wrapped (Sunset Limited Fri 22:00 PT = Fri "1:00:00", dated Sat by TrackRat)
  - Never displayed as OBSERVED until discovery/JIT actually sees the train (`get_effective_observation_type`), so departures' stale-SCHEDULED filter hides an unseen projection near its departure

#### Transit Analytics System

The system now includes comprehensive transit time analysis:

**Components:**
- **TransitAnalyzer**: Calculates segment times, dwell times, and journey progress
- **CongestionAnalyzer**: Real-time network congestion analysis
- **Route Analytics**: Historical performance metrics with delay breakdowns
- **DirectArrivalForecaster**: Real-time arrival time predictions calculated directly from recent journey data without intermediate storage
- **ApiCacheService**: Intelligent response caching with automatic pre-computation
- **TrackOccupancyService**: Real-time track availability analysis for predictions

**Automatic Analysis:**
- Segment transit times between consecutive stations
- Station dwell time tracking (arrival to departure)
- Journey progress updates with real-time position
- Congestion factor calculation using baseline vs current times

**API Endpoints:**
- `/api/v2/routes/congestion` - Real-time network congestion map with caching
- `/api/v2/routes/history` - Historical route performance with delay breakdowns
- `/api/v2/routes/summary` - Natural language operations summary
- `/api/v2/trains/departures` - Train departures with filtering and JIT updates
- `/api/v2/trains/{train_id}` - Enhanced details with progress and arrival forecasting
- `/api/v2/trains/{train_id}/history` - Historical train performance
- `/api/v2/trains/stations/{station_code}/tracks/occupied` - Real-time track availability
- `/api/v2/predictions/track` - Track/platform predictions
- `/api/v2/predictions/supported-stations` - Stations with predictions
- `/api/v2/validation/status` - Validation status and recent results
- `/api/v2/validation/results/{route}/{source}` - Route-specific validation details
- `/api/v2/feedback` - User feedback submission
- `/health` - Comprehensive health with scheduler status and accuracy metrics
- `/scheduler/status` - Detailed scheduler job status
- `/metrics` - Prometheus metrics endpoint

**Congestion Levels** (`services/congestion_types.py`; the API serves the level, not a colour — clients pick their own):
- **Normal** (factor ≤ 1.1) · **Moderate** (≤ 1.25) · **Heavy** (≤ 1.5) · **Severe** (> 1.5)

The factor is `1 + delay / max(baseline, CONGESTION_BASELINE_FLOOR_MINUTES)`, i.e. a
ratio against the segment's scheduled time with the denominator floored at 10 minutes
(issue #1715). Most inter-station hops are shorter than that, so in practice the tiers
track **lost minutes** — 1, 2.5 and 5 — rather than a percentage; without the floor two
minutes lost on a 3-minute hop read severe while the same two minutes on a 20-minute hop
read normal, which is what made the map jump green→red→green. `MIN_CONGESTION_DELAY_MINUTES`
suppresses sub-minute jitter below the first tier.

Cancellations are folded in separately (`effective_congestion_factor`, ~1 tier per 10% of
scheduled trains cancelled, gated by `CANCELLATION_MIN_JOURNEYS`), and the response carries
`congestion_cause` (`delays` / `cancellations` / `both`) so a segment escalated purely by
cancellations isn't captioned "Severe delays" beside a zero average delay (issue #1638).

## Development Workflow

### Making Changes

1. **API Changes**:
   - Update models in `models/api.py`
   - Modify endpoints in `api/trains.py`
   - Run tests: `poetry run pytest tests/`

2. **Database Changes**:
   - Create migration: `poetry run alembic revision -m "description"` — this generates a unique 12-char hex revision ID for you. **Never hand-write a migration file with a made-up or placeholder revision ID** (e.g. `a1b2c3d4e5f6`). Duplicate IDs cause Alembic to refuse to load the tree and the backend crash-loops on startup.
   - Edit the generated file in `db/migrations/versions/` (upgrade/downgrade bodies only; leave the `revision =` / `down_revision =` lines alone).
   - Before committing, verify the tree is valid: `poetry run alembic heads` must print exactly one head, and `poetry run alembic upgrade head --sql >/dev/null` must succeed. These two commands catch duplicate revision IDs and broken chains that application tests won't.
   - **NOTE**: Migrations run automatically during application startup (after backup restore). A broken migration tree = staging/prod crash loop.

3. **Collector Changes**:
   - **Read `docs/journey-lifecycle.md` first** — journey state machine,
     lifecycle-flag invariants ("every flag that blocks refresh needs an
     automatic clearer"), NJT/Amtrak field semantics, `journey_date`
     conventions, and the Postgres-vs-SQLite test gotchas. Most recurring
     collector bugs violated one of those rules.
   - NJT collectors in `collectors/njt/` (discovery.py, journey.py, client.py, schedule.py)
   - Amtrak collectors in `collectors/amtrak/` (discovery.py, journey.py, client.py)
   - PATH collector in `collectors/path/` (collector.py, client.py, ridepath_client.py, segment_times.py)
   - LIRR collector in `collectors/lirr/` (collector.py, client.py)
   - Metro-North collector in `collectors/mnr/` (collector.py, client.py)
   - NYC Subway collector in `collectors/subway/` (collector.py, client.py)
   - BART collector in `collectors/bart/` (collector.py, client.py)
   - MBTA collector in `collectors/mbta/` (collector.py, client.py)
   - Metra collector in `collectors/metra/` (collector.py, client.py)
   - WMATA collector in `collectors/wmata/` (collector.py, client.py)
   - SEPTA Regional Rail collector in `collectors/septa_rr/` (collector.py, client.py) — delay-based GTFS-RT, joins static schedule
   - SEPTA Metro collector in `collectors/septa_metro/` (collector.py, client.py) — subway + trolley, route-filtered GTFS-RT, schedule-first serving
   - Service alerts collector in `collectors/service_alerts.py`
   - Crowding: TrainTime (MNR + LIRR) in `collectors/traintime.py`, NJT `CAPACITY` in `collectors/njt/capacity.py`, shared scale and cue in `services/crowding.py`
   - MTA shared logic in `collectors/mta_common.py` and `collectors/mta_extensions.py`
   - SEPTA shared lifecycle policy (feed-omission expiry / recovery) in `collectors/septa_common.py`
   - Base classes in `collectors/base.py`
   - Test with data in `tests/unit/collectors/`

### Code Style & Quality

```bash
# Format code
poetry run black .

# Lint
poetry run ruff check .

# Type check
poetry run mypy src/

# Run all checks
poetry run black . && poetry run ruff check . && poetry run mypy src/
```

### Testing

```bash
# Unit tests (requires PostgreSQL test database)
poetry run pytest tests/unit/

# Integration tests (requires PostgreSQL)
poetry run pytest tests/integration/

# All tests with coverage
poetry run pytest --cov=trackrat
```

## Configuration

### Environment Variables

```bash
# Required - NJ Transit API
TRACKRAT_NJT_API_TOKEN=your_nj_transit_api_token
TRACKRAT_NJT_API_URL=https://raildata.njtransit.com/api

# Note: Amtrak uses public API - no authentication required
# Amtrak data collected from https://api-v3.amtraker.com/v3/trains

# WMATA (DC Metro) API
TRACKRAT_WMATA_API_KEY=your_wmata_developer_api_key

# Metra GTFS-RT API
TRACKRAT_METRA_API_TOKEN=your_metra_api_token
TRACKRAT_METRA_API_USERNAME=                     # Metra HTTP Basic Auth (alternative to token)
TRACKRAT_METRA_API_PASSWORD=                     # Metra HTTP Basic Auth (alternative to token)

# Note: BART uses public GTFS-RT feed - no authentication required

# MBTA API (optional, for higher rate limits)
TRACKRAT_MBTA_API_KEY=your_mbta_api_key

# Database Configuration (defaults to PostgreSQL)
TRACKRAT_DATABASE_URL=postgresql+asyncpg://trackratuser:password@localhost:5432/trackratdb
TRACKRAT_LOG_LEVEL=INFO
TRACKRAT_ENVIRONMENT=development

# APNS Settings (for Live Activities)
APNS_TEAM_ID=your_team_id
APNS_KEY_ID=your_key_id
APNS_AUTH_KEY_PATH=certs/apns_auth_key.p8
APNS_BUNDLE_ID=net.trackrat.TrackRat
APNS_ENVIRONMENT=dev

# Backup Settings (optional)
TRACKRAT_GCS_BACKUP_BUCKET=your-backup-bucket

# Collection Intervals (optional)
TRACKRAT_DISCOVERY_INTERVAL_MINUTES=30           # Train discovery frequency
TRACKRAT_JOURNEY_UPDATE_INTERVAL_MINUTES=15      # Journey collection frequency
TRACKRAT_JOURNEY_UPDATE_BATCH_SIZE=100           # Max NJT journeys refreshed per periodic-update tick (oldest-updated-first)
TRACKRAT_DATA_STALENESS_SECONDS=60               # JIT refresh threshold
TRACKRAT_HOT_DATA_STALENESS_SECONDS=20           # JIT refresh threshold for near-departure trains
TRACKRAT_HOT_TRAIN_WINDOW_MINUTES=15             # How close to departure triggers aggressive refresh
TRACKRAT_HOT_TRAIN_UPDATE_INTERVAL_SECONDS=120   # Update interval for near-departure trains

# Validation Settings (optional)
TRACKRAT_INTERNAL_API_URL=http://localhost:8000  # Internal API for validation
TRACKRAT_VALIDATION_MAX_TRAINS_TO_VERIFY=20      # Max missing trains to verify

# Feature Flags (optional)
TRACKRAT_USE_OPTIMIZED_AMTRAK_PATTERN_ANALYSIS=true  # Database-aggregated patterns
TRACKRAT_DISABLED_DATA_SOURCES=                  # Comma-separated data sources to fully disable (collection + alerts + serving), e.g. BART,WMATA,MBTA,METRA
TRACKRAT_ENABLE_SQL_LOGGING=false                    # SQLAlchemy query logging
TRACKRAT_ENABLE_METRICS=true                         # Mount the Prometheus /metrics endpoint

# Server Settings (optional)
TRACKRAT_DEBUG=false                             # Enable debug mode
TRACKRAT_API_HOST=0.0.0.0                        # API bind host
TRACKRAT_API_PORT=8000                           # API bind port
TRACKRAT_SKIP_MIGRATIONS=false                   # Skip auto-migrations on startup
TRACKRAT_BACKUP_INTERVAL_SECONDS=300             # GCS backup frequency (default 5min)
TRACKRAT_RETENTION_DAYS=60                       # Days to retain journey data (min 30)
TRACKRAT_SUBWAY_RETENTION_DAYS=14                # Days to retain SUBWAY journey data (shorter; high-volume/real-time, min 1)
TRACKRAT_DEVICE_REGISTRATION_RETENTION_DAYS=90   # Days unseen before a subscription-less device registration is deleted (min 30)
TRACKRAT_DATA_DISK_PATH=/mnt/disks/data           # Mount path of the persistent data disk to monitor

# APNS Auth Key Content (alternative to file path)
APNS_AUTH_KEY=                                   # Raw P8 key content (fallback if APNS_AUTH_KEY_PATH unavailable)

# GCE Instance Configuration (for horizontal scaling)
# K_REVISION is automatically set by GCE MIG (used for instance tracking)
```

### Settings Management

Settings are managed via Pydantic in `settings.py`:
- Automatic validation
- Environment variable loading
- Type conversion
- Default values

## Key Implementation Details

### 1. Async Everything

The backend uses async/await throughout:
- `asyncpg` for PostgreSQL database access
- `httpx` for API calls
- FastAPI async endpoints

### 2. Error Handling

Comprehensive error handling with:
- FastAPI HTTPException patterns in `api/utils.py`
- Retry logic for API calls
- Graceful degradation
- Structured error logging

### 3. Performance Optimizations

- Database connection pooling
- Efficient queries with proper indexes
- Minimal API calls through smart caching
- Background processing for heavy operations

### 4. Monitoring & Observability

- **Prometheus metrics** at `/metrics`
- **Structured JSON logging** with correlation IDs
- **Health checks** with detailed scheduler and database status
- **Request middleware** for correlation ID propagation

## Common Tasks

### Running Locally

```bash
# Start the development server
poetry run uvicorn trackrat.main:app --reload

# Use a custom database URL
TRACKRAT_DATABASE_URL=postgresql+asyncpg://user:pass@localhost:5432/custom_db poetry run uvicorn trackrat.main:app

# Run scheduler only
poetry run python -m trackrat.scheduler
```

### Database Operations

```bash
# Create new migration
alembic revision --autogenerate -m "Add new column"

# Apply migrations
alembic upgrade head

# Rollback one version
alembic downgrade -1

# View migration history
alembic history

# Migration files are located in:
# src/trackrat/db/migrations/versions/
```

### Debugging

```python
# Enable debug logging
TRACKRAT_LOG_LEVEL=DEBUG poetry run uvicorn trackrat.main:app

# Use interactive debugger
import ipdb; ipdb.set_trace()

# Check scheduler status
curl http://localhost:8000/health | jq .
```

## Deployment

### Docker

```bash
# Build image
docker build -t trackrat-backend-v2 .

# Run container
docker run -p 8000:8000 \
  -e TRACKRAT_NJT_API_TOKEN=xxx \
  -e TRACKRAT_DATABASE_URL=postgresql+asyncpg://... \
  -e APNS_TEAM_ID=xxx \
  -e APNS_KEY_ID=xxx \
  -e K_REVISION=local-dev \
  trackrat-backend-v2
```

**Important**: Database migrations run automatically during container startup, **after** any backup restore from GCS.

### Production Checklist

- [ ] Set production DATABASE_URL
- [ ] Configure secrets in environment (NJT API token, APNS keys)
- [ ] Enable Prometheus scraping on `/metrics`
- [ ] Set up log aggregation (Cloud Logging, etc.)
- [ ] Configure health check monitoring (`/health/live`, `/health/ready`)
- [ ] Review database connection pool settings
- [ ] Enable CORS for frontend domains
- [ ] Verify K_REVISION is set (used for instance tracking; automatic in GCE MIG)

## Troubleshooting

### Common Issues

1. **No trains found during discovery**
   - Check NJ Transit credentials
   - Verify station codes are correct
   - Check API is accessible

2. **Database connection errors**
   - Verify DATABASE_URL format
   - Check database is running
   - Run migrations: `alembic upgrade head`

3. **Scheduler not running**
   - Check logs for errors
   - Verify APScheduler is starting
   - Check system time is correct

4. **Duplicate task execution in multiple replicas**
   - Check scheduler_task_runs table for task status
   - Verify database locking is working
   - Look for "task_locked_by_another_replica" in logs
   - Ensure K_REVISION env var is set (automatic in GCE MIG)

### Debug Commands

```bash
# Check database connectivity
poetry run python -c "from trackrat.db.engine import get_engine; print('DB engine:', get_engine())"

# Verify NJ Transit API connectivity
curl -s http://localhost:8000/health | jq .data_freshness

# View scheduler jobs
curl http://localhost:8000/health | jq .scheduler

# Check scheduler task run history
poetry run python -c "
import asyncio
from trackrat.db.engine import get_session
from sqlalchemy import text

async def check_tasks():
    async with get_session() as db:
        result = await db.execute(text('SELECT * FROM scheduler_task_runs ORDER BY last_successful_run DESC'))
        for row in result:
            print(f'{row.task_name}: Last run {row.last_successful_run}, Count: {row.run_count}')

asyncio.run(check_tasks())
"
```

## Architecture Decisions

### Why These Choices?

1. **Single journey record**: Eliminates duplicate data issues
2. **30-minute discovery**: Balances freshness with API efficiency  
3. **15-minute collection**: Captures journey progress without excess
4. **60-second staleness**: Real-time feel without constant polling
5. **In-process scheduler**: Simplifies deployment and monitoring
6. **Async throughout**: Maximum performance with Python
7. **Pydantic settings**: Type-safe configuration management
8. **Database-based task coordination**: Simple, robust horizontal scaling without Redis/external services

### Trade-offs Accepted

1. **No Redis**: Simplicity over caching performance
2. **No message queue**: Direct execution over distributed processing
3. **Single deployment**: Monolith over microservices
4. **PostgreSQL-only**: Reliability over configuration simplicity
5. **Connection pooling**: Efficient database access over naive connections

## Future Enhancements

### Planned Features

1. **Enhanced Track Prediction Models**: Improved ML models with occupancy detection
2. **WebSocket Support**: Real-time updates for clients
3. **Additional Transit Systems**: NJ Light Rail, Caltrain
4. **Advanced Analytics**: Enhanced journey pattern analysis
5. **GraphQL API**: More efficient client queries

### Performance Targets

- API response time: <100ms (p95)
- Discovery completion: <30 seconds
- Journey collection: <5 seconds per train
- Database queries: <10ms
- Memory usage: <512MB

## Contributing Guidelines

### Code Standards

1. **Type hints required**: All functions must have type annotations
2. **Docstrings**: Google style for all public functions
3. **Tests**: Minimum 80% coverage for new code
4. **Async preferred**: Use sync only when necessary
5. **Error handling**: Never swallow exceptions silently

### Pull Request Process

1. Create feature branch from `main`
2. Write tests for new functionality
3. Ensure all checks pass
4. Update documentation
5. Request review from maintainers

## Key Service Classes

### Core Services

The backend is organized into service classes for better maintainability:

#### Data Collection
- **SchedulerService** (`services/scheduler.py`): Manages all background tasks and coordination
- **JustInTimeUpdateService** (`services/jit.py`): On-demand data refresh with staleness checking
- **NJTScheduleCollector** (`collectors/njt/schedule.py`): Daily NJT schedule collection
- **AmtrakPatternScheduler** (`services/amtrak_pattern_scheduler.py`): Pattern-based Amtrak schedules

#### API Services
- **DepartureService** (`services/departure.py`): Train departures with filtering and JIT updates
- **TrainValidationService** (`services/validation.py`): Coverage validation and monitoring
- **ApiCacheService** (`services/api_cache.py`): Intelligent response caching with pre-computation
- **SummaryService** (`services/summary.py`): Natural language operations summaries
- **GTFSService** (`services/gtfs.py`): GTFS static and real-time feed management
- **SegmentNormalizer** (`services/segment_normalizer.py`): Station segment normalization for analytics

#### Analytics & ML
- **TransitAnalyzer** (`services/transit_analyzer.py`): Transit time and dwell time analysis
- **CongestionAnalyzer** (`services/congestion.py`, `services/congestion_types.py`): Real-time network congestion monitoring
- **DirectArrivalForecaster** (`services/direct_forecaster.py`): Direct arrival predictions from recent data
- **HistoricalTrackPredictor** (`services/historical_track_predictor.py`): Historical pattern-based track predictions
- **TrackOccupancyService** (`services/track_occupancy.py`): Real-time track availability
- **DelayForecaster** (`services/delay_forecaster.py`): Delay and cancellation forecasting using hierarchical historical data

#### Route Alerts
- **AlertEvaluatorService** (`services/alert_evaluator.py`): Evaluates delay/cancellation conditions for route alert push notifications
- **AlertsAPI** (`api/alerts.py`): Device registration and alert subscription management endpoints

#### Trip Search & Transfers
- **TripSearchService** (`services/trip_search.py`): Multi-leg trip search across transit systems
- **TransferPoints** (`config/transfer_points.py`): Defines transfer connections between transit systems
- **TripsAPI** (`api/trips.py`): Trip search endpoint

#### Share / Link Previews
- **ShareAPI** (`api/share.py`): OG meta tag HTML and image endpoints for rich link previews
- **ShareImageService** (`services/share_image.py`): PNG rendering for share card images

#### Infrastructure
- **SimpleAPNSService** (`services/apns.py`): Apple Push Notifications for Live Activities and Route Alerts
- **BackupService** (`services/backup_service.py`): GCS backup management (optional)

## Recent Improvements & Known Issues

### Recent Improvements (December 2026)
- ✅ NJT station-board bulk refreshes record top-level `TRACK` at the queried station even when embedded `STOPS[0]["TRACK"]` is blank or `STOPS` is empty (issue #2190). Penn Station Control posts pre-departure NY Penn tracks on the top-level `getTrainSchedule` item ~10–15 min before departure while `STOPS[0]["TRACK"]` often remains empty until at/after departure, and `TrainDiscoveryCollector` polls only every 30 minutes while scheduled hot/periodic sweeps pass `skip_enhancement=True` — so trains departing NY Penn between 30-minute discovery ticks left with `track = NULL`. `DepartureService._do_bulk_refresh` (which polls NY Penn every 90s via departure-cache precompute and on user board views) now applies sanitized top-level `train_data["TRACK"]` across `expand_station_codes(station_code)` in `_update_stops_from_embedded_data` and `_apply_board_track_without_embedded_stops` (preserving `last_updated_at` unstamped on empty `STOPS` so Pass 2 still backfills stop times). (`services/departure.py`)
- ✅ NJT nightly schedule collection no longer dates last night's in-progress after-midnight tail as a new run for today (issue #2157). At the 00:30 ET run, cross-midnight trains (e.g. 7876 TR 22:57 → NY 00:32, 7276, 3888) still had post-midnight stops in the 27-hour window, forming a separate early-morning cluster dated today that either created a phantom row when the train does not run tonight or collided with tonight's run on `(train_id, today)` and won `scheduled_departure` via the earliest-wins guard — causing tonight's run to mismatch/expire and discovery to file its post-midnight sightings under tomorrow. `NJTScheduleCollector._build_schedule_date_maps` now batch-loads previous-day candidate rows for clusters starting within `STALE_PRIOR_RUN_THRESHOLD_SECONDS` (6h) after midnight and skips any cluster that matches the prior day's row via `njt_row_for_board_item` (sharing one rule with discovery and `DepartureService`, #2066) or collides with a later cluster starting on the same date (cold-start/missing-prior-row guard). (`collectors/njt/schedule.py`, `docs/journey-lifecycle.md`)
- ✅ SUBWAY no longer expires a recently active trip on its first missed snapshot (issue #2130). NYCT routinely drops and re-adds trips for one poll, often at origin terminals, which blacked out imminent departures for a full 4-minute cycle. Trips updated within the replacement window now need 2 consecutive missed succeeded snapshots (`_REPLACEMENT_MISS_THRESHOLD`, ~4–8 min, inside `SUBWAY_REALTIME_STALE_AFTER`); older ones keep the 3-strike rule (`_STALE_MISS_THRESHOLD`). Both count on `api_error_count`, which reobservation resets (#2088). (`collectors/subway/collector.py`)
- ✅ Reobserving a live GTFS-RT train clears `is_expired` and resets `api_error_count = 0` across every GTFS-RT collector and JIT path (issue #2088). Single-sourced in `mta_common.update_journey_metadata` guarded by `is_completed is not True and is_cancelled is not True`, so LIRR, MNR, Subway JIT, BART, MBTA, and Metra can neither accumulate non-consecutive feed blips into permanent 3-strike expiry nor strand a mid-route expired train off departure boards when it reappears, while completed/cancelled rows remain final. (`collectors/mta_common.py`, `collectors/subway/collector.py`, `collectors/mnr/collector.py`, `docs/journey-lifecycle.md`)

### Recent Improvements (November 2026)
- ✅ NJT board sightings around midnight land on their own run's row (issue #2066). Rows are dated by the run's origin (#1499), but the station-board refresh loaded only `journey_date == today`, the stale per-train refresh pass filtered on `journey_date == target_date`, and discovery dated sightings by the *polled station's* `SCHED_DEP_DATE`, so 3888 (TR 23:23 → NY 01:08) had its post-midnight tail written onto the next night's row, mixing two runs' stops, sequences and actuals. Both board refresh (`{yesterday, today, tomorrow}`) and discovery (`{sighting_date - 1, sighting_date}`) now share `njt_row_for_board_item`: candidates with a scheduled stop at the polled station (expanded via `expand_station_codes`) must match within `BOARD_STOP_MATCH_TOLERANCE_SECONDS` (2 min, scheduled fields only — never `updated_*`, no fallback); candidates without a scheduled stop at that station are rejected when `has_complete_journey=True` and fall back to `njt_run_offset_seconds` only when `has_complete_journey=False` (freshly discovered rows or 1-stop `schedule.py` placeholders at another station). Discovery skips a sighting if `sighting_date` is already occupied by a different run, `_stale_njt_station_conditions` includes `target_date - 1` rows only for stops scheduled at or after `start_of_target_date - 3h` with `journey_stops` partition pruning, and `_has_imminent_scheduled_njt` covers `{target_date - 1, target_date}`. Already-mixed rows are not repaired and age out with retention. (`collectors/njt/journey.py`, `collectors/njt/discovery.py`, `services/departure.py`, `docs/journey-lifecycle.md`)
- ✅ A Live Activity follows the run the rider started it on, not just its train number (issue #2046). NJT and Amtrak date an overnight run by its own departure, so at 23:45 the 00:30 train is dated tomorrow, while the yesterday/today window in `utils/train.live_activity_journey_query` picked this morning's completed run of the same number, and the push job ended the activity at once as "completed". iOS now sends the train's `journey_date` on `/live-activities/register`; it is stored on `live_activity_tokens.journey_date` (migration `838da805b4d7`), the push job groups tokens by it and resolves that exact run, and registration materializes GTFS rows and runs its 6h arrival check on that date. Tokens without a date (shipped clients) keep the window.
- ✅ Late GTFS-RT trains are no longer completed at their *scheduled* terminal time (issue #2001). `mta_common.update_stop_departure_status` fell through from a stop's future live estimate to the schedule-plus-2-minutes inference, so any train more than 2 minutes late had its terminal flagged departed early; `check_journey_completed` then set `is_completed`, which has no clearer, and every later collection skipped the journey. On 2026-11-28 SEPTA 8352 (~106 min late) froze at 18:56 with its terminal estimate at 20:07 while still running, and three other SEPTA RR trains froze the same evening. A future live estimate now wins over the timetable, and the schedule inference stops at the first stop the train has not reached, so a timetable-only stop after it (skip-stop or short-turn backfill) waits too. Since a train the feed drops before its last estimate passes is then never completed in-feed, the LIRR/MNR/SUBWAY/BART/MBTA/Metra expiry passes go through `mta_common.expire_unseen_journey`, which also completes the run when its last live estimate is within `UNSEEN_COMPLETION_GRACE` (10 min) of now — the Live Activity end push keys on `is_completed`, never `is_expired`. The row stays expired, so boards and congestion are unchanged. SEPTA's omission expiry (`septa_common.reconcile_journey_omissions`, RR and Metro) goes through the same helper: SEPTA drops many trips 0.5–4 min before their terminal estimate, and on 2026-11-29 staging 13 of 68 finished SEPTA RR trains were left expired but never completed until it did. `tests/integration/test_septa_rr_late_train_completion.py` replays two captured SEPTA feed snapshots against SEPTA's own GTFS rows (`tests/fixtures/septa_rr_gtfs_rt/`).
- ✅ Subway boards drop timetable trains that planned work has taken off the road (issue #2000, `DepartureService._drop_subway_phantoms`). MTA runs planned-work service as replacement trips under ids absent from the static bundle, and those omit skipped stops, so the static trips they replace never enter the feed and lingered as SCHEDULED rows. On a line with a fresh OBSERVED journey, a GTFS row whose trip has already left its origin (read from the NYCT trip id, `subway_trip_origin_time`) is dropped: the feed lists trips 20–60 min ahead, so a running trip is on the board as OBSERVED or does not stop here. On a line with none, rows inside an active planned-work alert whose headline takes the whole line out of service (`[M] is suspended`, `[H] … replaced by … shuttle buses`; never a `between` headline) are dropped. On a live line a row is also dropped, started or not, when the feed is tracking its trip (`subway_feed_train_ids`): skip-stop work is listed as the static trip under its key minus the path suffix (`121750_D..S` for `121750_D..S07R`) and minus the skipped stops, so that journey is the train. A short-key match also needs the same origin station, since two of a day's trips can share origin time, route and direction. This acts only on trips the feed lists, so it needs no lead time; a trip not listed yet keeps its row, so a terminal board under a segment closure (A at 207 St) still relies on the 5-minute stale filter, and a dark feed with no such alert still degrades to the timetable. Headlines qualified by a direction (`Southbound [Q] is suspended`) never count as whole-line.
- ✅ LIRR/Metro-North GTFS static now downloads from `rrgtfsfeeds.s3.amazonaws.com` (issue #1986). MTA retired the `web.mta.info` bundle URLs, which began redirecting to the mta.info homepage (200 `text/html`) and failed the nightly refresh with a bare `BadZipFile`. `GTFSService` now rejects any non-zip body as a download failure naming the final URL, content type and size (`services/gtfs.py`).
- ✅ SUBWAY journeys expired after 3 missed snapshots are unexpired when the trip reappears in the feed (issue #1982, later generalized to all GTFS-RT collectors in #2088 — see `docs/journey-lifecycle.md`).
- ✅ PATH trains departing just after midnight are served before midnight (issue #1918). PATH `journey_date` is the origin departure's and RidePATH lists trains ~40 min ahead, so from ~23:15 such a train is stored under tomorrow; train details, the departures date filter, the GTFS cutoff, the collector's update window and Live Activity updates now admit `date+1` for PATH only.
- ✅ Amtrak's cross-day fallback (#1500) only reuses a prior-day row for the same physical run (issue #1919): the row must share a feed stop at the same scheduled time (within 1h). Expired-not-completed runs had absorbed the next day's run, filing Sunday NEC trains under Saturday (`collectors/amtrak/journey.py`).
- ✅ NJT GTFS block train numbers are unpadded (`"0409"` → `"409"`) to match real time, which reports the bare number; 12% of NJT GTFS trips never matched their real-time train (issue #1921). Migration `1878afd52bd6` unpads stored `gtfs_trips` rows, deletes NJT SCHEDULED journeys materialized under a padded number, and re-keys active Live Activity tokens.
- ✅ `live_activity_tokens.train_number` and `route_alert_subscriptions.train_id` widened to `varchar(64)` (`TRAIN_ID_MAX_LENGTH`, migration `74985c32620b`) — untruncated subway trip ids reach 34 chars and 500'd Live Activity registration. Both request fields are capped at the same length, so anything wider is a 422 (issue #1928).
- ✅ Partition top-up no longer deadlocks collectors nightly (issue #1920) — see "Partitioning" above.

### Recent Improvements (October 2026)
- ✅ One PATH train is no longer split into two journeys by back-calculated origin times that disagree by ≥2 min (issue #1752). Four compounding errors in `collectors/path/`: `get_cumulative_time` missed every segment for trains running opposite to `PATH_ROUTE_STOPS` order and fell back to the flat 3 min/segment default (up to ~11 min off on NWK-WTC); arrivals were timed from RidePATH's minute-rounded `arrivalTimeMessage` (off by −30s..+60s) instead of `secondsToArrival`, which `ridepath_client.py` now prefers, falling back to the message; `segment_times.py` took one arbitrary GTFS trip per route — often a construction/holiday variant with a hold baked in — and now takes the per-direction median across every trip (borrowing the other direction only when GTFS has no trip running that way); and an empty load was cached for the process lifetime, so it now retries and a PATH GTFS refresh calls `clear_cache`. Measured same-train spread: max 1.95 min, under the 2-minute `SAME_TRAIN_TOLERANCE_MINUTES`.
- ✅ Amtrak stops with unmapped station codes are no longer silently dropped (issue #1866). A live-feed replay found 21 Amtraker codes missing from `AMTRAK_TO_INTERNAL_STATION_MAP` (`config/stations/amtrak.py`) — Bridgeport (`BRP`, every NEC train), Greenville SC, Keystone and San Joaquins stops, and the Canadian stops now sent as VIA codes (`MTRL`, `TRTO`, `VCVR`, …; Amtrak's GTFS still uses `MTR`/`TWO`/`VAC`, so both spellings map). Middletown PA maps to `MIDPA`, Ashland VA to `ASDVA` (PATCO owns `ASD`), and Newark Airport (`EWR`) to `NA` instead of being folded into Newark Penn. The new stops were added to the `amtrak-nec`, `amtrak-keystone` and San Joaquins routes in the backend/iOS/web topologies so congestion doesn't drop them as off-route. Discovery logs `amtrak_unmapped_stations` once per run for any remaining gap, and `scripts/ground-truth-validate.py` now ignores the VIA Rail and Brightline trains Amtraker also lists.
- ✅ Station boards no longer list trains that terminate at the station as departures (issue #1882). `/trains/departures` and `/trains/recent-departures` called with only `from` (both clients' Station Details screens) returned every journey stopping there, including ones whose stop was their last — 37/100 NY Penn rows, 55/100 Hoboken and 48/100 GCT on staging were arrivals listed with the station itself as destination, and a SEPTA through-train (inbound trip ending at Suburban Station, outbound trip starting there) appeared twice at the same minute. Both board loops now skip a journey for which `journey_terminates_at_station` holds (positional via `terminal_stop_index`, so unsequenced NJT discovery/schedule rows are kept), and `GTFSService._query_departures_for_source` requires a later stop in the same trip *in SQL*, before its 250-row cap, so a terminal's arrivals can't crowd its departures off the board. Route searches (`from`+`to`) are unchanged. With terminal from-stops gone, `_effective_updated_time`'s #1492 terminal branch was unreachable and was removed; the exemption remains on the arrival block. (`services/departure.py`, `services/gtfs.py`)

### Recent Improvements (September 2026)
- ✅ Disk alerting can now see the filesystem that actually fills, and notices when it stops being able to see anything (issue #1826). On 2026-09-01 the VM's boot disk filled and stayed full for **19 days** with no alert, no autohealing, and `/health` reporting `healthy` throughout — three compounding reasons, none of them a threshold that needed tuning. (1) Every disk check pointed at `settings.data_disk_path`, the mounted persistent disk, and explicitly not at the boot filesystem (that was #1344's deliberate choice); the data disk was genuinely healthy the whole time, so `/metrics` reported `system_disk_usage_percent 57.5` while `/` sat at 100%. `check_resource_usage` now samples `BOOT_DISK_PATH` too and emits a **separate** `boot_disk_usage_check` event feeding its own metric and its own 75%/85% policies — separate because the alerts reduce with `REDUCE_MEAN`, and 100% averaged with 57% is 78.75%, under the page. (2) The alerts are all thresholds on **log-based** metrics, so when the full disk broke Docker's log writing the metrics stopped receiving points — and a threshold on a metric with no data does not fire, it goes quiet. The monitoring intended to catch disk exhaustion was disabled by the disk exhaustion. A new `condition_absent` policy ("Application Logs Absent", 1h) inverts that: no data *is* the alert, so it covers a full disk, a crashed scheduler, a wedged container or a broken logging agent without enumerating them. It reduces across series (absence is per-series and these are keyed by `instance_id`, so an unreduced policy would page forever about every instance the MIG has replaced) and sets `auto_close` to 604800s with a daily `renotify_interval`, rather than the threshold policies' 1800s. Note that *omitting* `auto_close` would not have meant "never": Cloud Monitoring applies the same 7-day default to an incident whose condition has stopped receiving data, which is every incident this policy can open — so a repeat of the 19-day outage would have closed itself at day 7 with the logs still absent. 7 days is the maximum, so re-notification rather than a longer incident is what covers a blackout beyond it. (3) MIG autohealing probes `/health/ready`, which checks Postgres and the scheduler, both on the healthy data disk — deliberately left alone, since a disk check there would make a full disk trigger VM recreation, masking the bug on a loop while discarding the logs each time. Structural invariants are pinned in `tests/unit/test_disk_alerting.py` against the real `.tf` files, including the event-name coupling between `metrics.tf` and `scheduler.py` that nothing else checks. Still open: a source of truth that doesn't depend on the app at all (Ops Agent disk metrics), and the fact that **staging has no alerting at all** — every policy is `var.environment == "production"`. (`services/scheduler.py`, `infra_v2/terraform/metrics.tf`, `infra_v2/terraform/monitoring.tf`)

### Recent Improvements (August 2026)
- ✅ A GTFS bundle whose service period has not started yet is **declined rather than adopted** (issue #1769), and a source dark for that reason is now visible on `/health` (issue #1770). Storing a bundle is destructive — `_parse_and_store_gtfs` clears the source's rows first — so an agency publishing next week's timetable early used to leave the source freshly downloaded, weeks from expiry, and serving nothing; SEPTA Regional Rail went dark for a day and a half that way while `/health` reported `healthy`. `refresh_feed` now decides *before* parsing via `_bundle_service_status` and returns `GTFSRefreshOutcome.SKIPPED_NOT_YET_ACTIVE` when the service has not begun and a usable bundle is stored; "has begun" is per-service (a retained `calendar.txt` row covering today, or a retained `calendar_dates.txt` addition dated today or earlier), honors `GTFS_ROUTE_TYPE_FILTER`, and an unknown window fails **open**. Two paths still adopt a future-dated bundle: a first-ever download with nothing stored (`gtfs_first_bundle_not_yet_active`) and a stored bundle that has itself lapsed (`gtfs_adopting_future_bundle_over_lapsed`). A decline stays out of `failed_sources` but is named in `declined_sources` on `gtfs_feed_refresh_complete`, and deliberately does not advance `last_successful_parse_at` — so a source publishing 3+ days early crosses `GTFS_STALE_FEED_HOURS` mid-wait and degrades `/health` until its start date. `/health`'s `gtfs_feeds` check reports `not_yet_active_sources` (with per-feed `feed_start_date` / `days_until_feed_start`) beside `lapsed_sources` and `stale_sources`; `scripts/verify-deployment.sh` asserts on both lists. Full operational reference in the root `CLAUDE.md`. (`services/gtfs.py`, `api/health.py`, `scripts/verify-deployment.sh`)
- ✅ `journey.actual_departure` is derived from the **origin stop** in every GTFS-RT collector (issue #1750). GTFS-RT prunes stops a trip has already passed, so the earliest stop still in the feed is not the trip's origin; seven collectors assigned that stop's time to `actual_departure`, pairing an origin `scheduled_departure` with a downstream actual — which every consumer that subtracts the two reads as departure delay that *grows* as the train progresses. `mta_common.origin_actual_departure()` existed for exactly this and had only been adopted by SUBWAY; it is now used at all three sites in each of the remaining seven collectors (discovery constructor, update branch, JIT refresh), with the assignment moved after `update_stop_departure_status()` so it reads the stops the cycle just wrote. `tests/unit/collectors/test_origin_departure_wiring.py` scans every `*.py` under `collectors/` for the raw substitution, so new collectors are covered automatically. (`collectors/{lirr,mnr,bart,mbta,metra,septa_rr,septa_metro}/collector.py`)
- ✅ Track predictions are no longer served for a station a train only *arrives* at (issue #1773). A rider whose selected route started at NY Penn opened NJT 7832 (Trenton → NY Penn) and the details screen showed Penn platform predictions; 7832 terminates at Penn and never boards there. Data scarcity does not suppress this on its own — it *causes* it. Providers publish tracks for departures, so a terminal stop carries no `track` of its own (confirmed across NJT arrivals into Penn, including completed runs), `_get_train_id_distribution` finds nothing, and `HistoricalTrackPredictor`'s hierarchy falls through to `_get_time_line_distribution`, which returns the track distribution of the *opposite-direction* trains on the same line scheduled around the same minute (production returned `historical_v1_time_line_code`, 93 records). The reach is wider than train-number search: every client sends the user's selected route origin as `from_station` for whatever train it opens, so any train terminating at the rider's home station hits this — NY, HB, TR, LB, DN, GCT and the rest of `STATION_PREDICTION_CONFIGS` are mostly terminals. Guarded once in `utils/train.journey_terminates_at_station` (delegating positional detection to `terminal_stop_index`, so a not-yet-sequenced discovery row still gets its prediction) and applied at both serving paths — the inline `track_prediction` on `/trains/{train_id}` and the standalone `/predictions/track`, which 404s with a reason naming the terminal arrival. Backend-only by design: iOS (including shipped builds) and web both hide the card on a missing/404 prediction, so the invariant stays single-sourced instead of being restated in Swift and TypeScript. (`utils/train.py`, `api/trains.py`, `api/predictions.py`)
- ✅ The NJT timetable is no longer written into `actual_departure` (issue #1768). A rider on train 7825 (NY→TR, 35 minutes late) reported that some stops showed 30+ minute delays while others showed none: six of its eleven departed stops carried an `actual_departure` exactly equal to their `scheduled_departure`, five of them recording a departure 37–46 minutes *before* the arrival recorded at that same stop. A schedule in the actuals column is indistinguishable from a train that ran on time, so those stops computed a zero delay everywhere at once — the train-detail row dropped its delay badge, `summary` counted the train as punctual, `_analyze_dwell_times` logged `invalid_dwell_time` and dropped the stop, and `_analyze_segments` measured the following hop from the scheduled time (a 5-minute hop recorded as ~40, passing the `<=0 or >300 min` validity guard and silently skewing `segment_transit_times`). Two writers produced it: `DepartureService._update_stops_from_embedded_data` assigned `stop.scheduled_arrival or stop.scheduled_departure` under a comment intending the live TIME estimate — `scheduled_arrival` is a different column from the live `updated_arrival` the same loop parses 30 lines earlier, and is almost always NULL for NJT — and NJT's tier 1/tier 2 departure inference fell back to `scheduled_departure` whenever the live estimate was not yet in the past, which for a delayed train is the normal case at the moment NJT flips `DEPARTED=YES`. (Tier 3 had always refused to do this, in a comment saying why; that fallback was introduced by #1221, whose real invariant — never a *future* timestamp — `None` satisfies.) Both writers now route through `utils/train.resolve_actual_departure`, which records only a live reading that has already happened, keeps the first capture frozen against NJT's hours-long revisions, and reopens that freeze for the one case that cannot be true — a departure stored before the arrival at the same stop — replacing it with the current reading or clearing it. That last clause is the repair path: both writers only ever filled a `NULL`, so a code-only fix would have left every already-corrupt row corrupt. **Rows on journeys no longer being refreshed are not repaired** and age out with the retention window; route-history/congestion baselines stay skewed for those until then. iOS carried the display half of the same anti-pattern — `TrainDetailsView`'s departed-stop branch fell from a missing `actualDeparture` straight to `scheduledDeparture` — and now uses the new `StopV2.bestKnownDeparture` (actual → live estimate → schedule), which also de-duplicates the identical chain inlined in `TrainV2.getDepartureTime`. (`utils/train.py`, `collectors/njt/journey.py`, `services/departure.py`, `ios/TrackRat/Models/TrainV2.swift`, `ios/TrackRat/Views/Screens/TrainDetailsView.swift`)
- ✅ PATH short-headway matching is now one-to-one in both phases (issue #1723). RidePATH would list a train due in 1–11 minutes with no TrackRat record at all, because both matching passes resolved each arrival *independently* against a ±5 minute window. On JSQ-33 / NWK-WTC (2–4 minute headways) consecutive trains share line, origin and destination, so every train in a run fell inside that window of the one journey already on record: discovery kept "finding" it and creating nothing (quantizing the line to ~one journey per 5 minutes), and the update pass wrote a single arrival onto the stops of every journey it fitted. The window cannot shrink — RidePATH reports whole-minute countdowns and the origin departure is back-calculated from GTFS segment times, so one train seen at two stations lands minutes apart, and a 2-minute window would just trade swallowed trains for duplicates. Instead each cycle groups sightings by (date, line, origin, destination), collapses repeat sightings of one physical train (same-station arrivals are never the same train), then pairs whole *runs* of trains at once via a shared `_match_in_order` primitive — used for both sighting→journey and arrival→stop. PATH trains on a line do not overtake, so that matcher is order-preserving, and it maximizes the number of pairs before minimizing total separation: ranking candidate pairs by distance and claiming greedily would take the single closest pair (10:03→10:04) and strand both neighbours, duplicating a train already tracked. Both tolerances now come from one `MATCH_TOLERANCE_MINUTES` constant, and a sighting whose station is not on the resolved route is dropped instead of getting a fabricated origin time. (`collectors/path/collector.py`)
- ✅ Connected SEPTA Metro's split station codes (issue #1709). Two gaps, both invisible to Source 5 because it only pairs lines meeting at ONE station code: **Broad St ↔ Market-Frankford** shared no code (they interchange across the City Hall / 15th St concourse), so every BSL↔MFL trip returned `no_transfer_points`; and every **subway-surface trolley tunnel platform** is its own code per direction — SEPTA_METRO is the only source with directional `reverse_stations` — so a rider reversing mid-tunnel had no interchange short of the 13th St terminal. New `SEPTA_METRO_STATION_COMPLEXES` (`config/stations/common.py`) drives a generalized Source 4, which now takes `(system, complexes, lines)` instead of hardcoding `"SUBWAY"`, and emits same-lines pairs where `route_topology.models_directions_separately(system)` — those are the cross-platform interchanges rather than redundant duplicates. Modeled as **transfers only**, deliberately *not* spread into `STATION_EQUIVALENCE_GROUPS` like `SUBWAY_STATION_COMPLEXES`: equivalence pools departure boards and alerts across the group, which for a directional platform pair would put outbound trolleys on the inbound board. `trip_search._orient_transfer` also had to stop trusting line overlap — both sides of a platform pair carry the same lines, so it now falls back to `_junction_legs_run` to pick the orientation whose legs actually run (a no-op for every non-directional system). Over 4000 random Metro pairs, pairs that can produce an itinerary go from 239 to 456, with no pair losing one. Transfer-modeled codes also need endpoint handling: `_cross_modal_hub_direct_trips` (#1587) generalized to `_station_complex_direct_trips`, since a complex code as a trip *endpoint* leaves the transfer with a zero-length first leg — City Hall's Broad St platform to a Market-Frankford stop resolves as one MFL ride from the sibling code instead of returning nothing (`search_type` metadata `cross_modal` → `station_complex`). (`config/stations/common.py`, `config/transfer_points.py`, `config/route_topology.py`, `services/trip_search.py`)

### Recent Improvements (July 2026)
- ✅ Fixed NJT cancellation-detection latency and the "100% on time" it produced (issue #1670). Train 3918 was annulled mid-journey and TrackRat showed it running for 65 minutes; the status bar read "Past two hours: 100% on time" the whole time and the 7am digest reported normal service. Three independent defects:
  - **`schedule_periodic_updates` starvation** (`services/scheduler.py`): the candidate query matched on lifecycle flags alone — satisfied by *every* NJT train of the day, since the nightly schedule collector sets `has_complete_journey=True` on all of them and journeys that never reach a terminal keep `is_completed=False` until the next day's expiry sweep — then applied `LIMIT 50` **before** a Python-side staleness filter, with no `ORDER BY`. Production logged `count=50 total_active_trains=50` on every 5-minute tick around the clock (including 4am), and which trains got refreshed came down to Postgres' physical row order; 3918 lost that lottery for 12 consecutive ticks and received no collection between the nightly schedule build and a user-triggered JIT refresh. Now: a `scheduled_departure` window (`ACTIVE_JOURNEY_LOOKBACK_HOURS`) restricts candidates to trains that can plausibly be in flight, staleness moved into SQL, batch ordered oldest-updated-first, size configurable via `TRACKRAT_JOURNEY_UPDATE_BATCH_SIZE` (default 100), and the true eligible count + backlog logged — the old `total_active_trains` was clamped by the limit and could never reveal a backlog.
  - **Cancellation-blind station-board refresh** (`services/departure.py`, `collectors/njt/discovery.py`): both paths ingest the board's `STOP_STATUS` values and stamp `last_updated_at` — marking the row fresh for the periodic sweep and the JIT staleness check — but never applied NJT's cancellation rule, so they actively *delayed* detection. The rule is now single-sourced in `utils/train.njt_cancellation_reason` (`njt_stops_indicate_cancellation` is its boolean form) and applied by `collect_journey_details`, the departure-board refresh, and discovery. These paths only ever *set* the flag; clearing a stale cancellation remains discovery's job (issue #1498).
  - **Stalled trains counted on time** (`services/summary.py`): `_calculate_departure_stats` computed `delay = estimate - scheduled`, so a train whose provider keeps republishing an unchanged on-time estimate scored zero delay forever — 3918's remaining stops all still read their original schedule. A not-yet-departed stop whose live estimate is more than `STALE_ESTIMATE_GRACE_MINUTES` in the past is now floored at wall clock, gated to `REAL_TIME_DATA_SOURCES` and `OBSERVED` journeys so schedule-first sources (PATCO, SEPTA Metro) and never-observed rows are unaffected.
  - Also: "1 cancellation" no longer renders above an unqualified "100% ... departing on time" — cancelled trains are excluded from the on-time denominator, so the population is now named ("100% of the 19 similar NJ Transit trains that ran departed on time") whenever a cancellation is reported alongside the percentage, and the sentence is dropped entirely when nothing ran.
- ✅ NJT/Amtrak reliability sweep from a systematic latent-bug review (issues #1496–#1508, PRs #1509–#1518), plus the new `docs/journey-lifecycle.md` reference distilling the invariants:
  - **NJT collector**: `_is_same_journey` compares the immutable `SCHED_DEP_DATE` instead of the origin's live `DEP_TIME`, so pre-departure delays >10 min no longer strike and expire running trains (#1496); nightly schedule generation derives `journey_date` from each train's earliest departure instead of the run date, ending the nightly zombie-duplicate for after-midnight departures, and the stop-list pass covers `[today, today+1]` (#1499); schedule collection routes TRACK through `sanitize_track`, so String(5) overflows no longer abort a train's daily stop list (#1508); completion-on-expiry uses `nulls_last()` + an unsequenced-stop guard in both collectors — Postgres NULLS-FIRST no longer picks placeholder stops as "terminal" (#1506, invisible on SQLite-backed tests).
  - **NJT consumers**: the TIME/DEP_TIME inversion correction is now single-sourced through `utils/train.effective_njt_updated_times` + `terminal_stop_index` everywhere — Live Activity pushes (#1504, delayed trains no longer render on-time/departed on the lock screen), the congestion `stop_pairs` CTE via a guarded `GREATEST()` (#1503, delayed NJT trains no longer register their full delay as segment congestion), and both departure boards via `DepartureService._effective_updated_time` with the #1492 terminal exemption (#1505).
  - **Amtrak lifecycle**: stale-stop deletion preserves passed stops carrying recorded actuals (the feed trims passed stations), feed stops are sequenced after preserved stops, `stops_count` is recounted from the DB, and `journey.actual_departure` is recorded write-once keyed to the origin stop in BOTH stop-sync paths (`collect_journey_details` and `_convert_to_journey`) — restoring the #1490 expiry gate's durable signal (#1501, #1502); batch collection requeues expired-but-reobserved rows (and `_convert_to_journey` clears expiry/strikes) so the #1489 unexpire path is reachable without a Live Activity (#1500).
  - **Scheduler observability**: the five remaining freshness-wrapped tasks (GTFS refresh, both nightly schedule jobs, Live Activity token cleanup, train validation) re-raise failures like `retention_cleanup`, so a failed run no longer stamps `last_successful_run` and hides from monitoring (#1507).
  - **NJT maintenance sweeps re-homed** (#1497): the two database sweeps stranded in the never-called `JourneyCollector.collect()` pipeline — `_reconcile_unobserved_trains` (the only mechanism that flags trains NJT silently drops from the feed as cancelled) and `_expire_old_journeys` — now run as the `njt_journey_maintenance` scheduler task every 15 minutes. Set-based idempotent UPDATEs, so re-runs are safe; the old single-transaction batch with accumulating advisory locks was not wired up as-is.
  - **NJT `is_cancelled` is no longer a one-way door** (#1498): discovery's exact-match reactivation clears `is_cancelled`/`cancellation_reason` when the train reappears and its embedded `STOPS` don't indicate cancellation (`njt_stops_indicate_cancellation`), so a transient terminal-CANCELLED glitch no longer pins a running train to "Cancelled" for its lifetime (`collectors/njt/discovery.py`).
- ✅ Closed a disabled-source serving leak: `active_data_sources()` was only wired into the departure / recent-departure / trip-search paths, so the **analytics and train_id-scoped endpoints still served residual rows** from a disabled feed (present until they age out of the retention window). `/routes/congestion` was the standout — `CONGESTION_PROVIDERS` hard-listed the disabled sources, so the 15-min precompute kept re-warming their caches and the all-systems merge kept serving their `train_positions`. Fixes: precompute + merge now iterate `active_data_sources(CONGESTION_PROVIDERS)` and the congestion endpoint normalizes `requested_systems` to the active set (empty ⇒ empty map); `get_network_congestion_with_trains`, `_query_line_stats_sql`/route-summary, and `/routes/segments/.../trains` constrain `data_source` to the active set even when unscoped; a shared `api/utils.ensure_source_enabled()` 404s the train_id/source-scoped endpoints (`/trains/{id}`, `/trains/{id}/history`, `/predictions/track|delay`, `/routes/history`). (`api/utils.py`, `api/routes.py`, `api/trains.py`, `api/predictions.py`, `services/api_cache.py`, `services/congestion.py`, `services/summary.py`)
- ✅ Added `TRACKRAT_DISABLED_DATA_SOURCES` feature flag to fully disable train systems — a disabled source is skipped for real-time collection, schedule generation, GTFS refresh, and service-alert polling, and is filtered out of departure / trip-search API responses (`DepartureService.active_data_sources()`) so no stale data is served. Currently `BART,WMATA,MBTA,METRA` in both workspaces' committed config — SEPTA (RR + Metro) was cleared after its staging soak (issue #1634) and cut over to production on 2026-08-09 (PR #1789), so it is live in both environments — set per environment via `var.disabled_data_sources` in `infra_v2/terraform/variables.tf` (previously a single shared literal in `compute.tf`, which made a staging-only soak unsafe — see `infra_v2/RUNBOOK-data-source-flags.md`); iOS mirrors the set in `TrainSystem.disabledSystems`, web in `DISABLED_SYSTEMS` (`webpage_v2/src/data/stations.ts`) (PR #1401, `settings.py`, `services/scheduler.py`, `services/departure.py`, `collectors/service_alerts.py`)
- ✅ Partitioned `journey_stops` (RANGE on `journey_date`) and `segment_transit_times` (RANGE on `departure_time`) by month so retention can `DROP TABLE` an aged-out partition instead of relying on `DELETE` + autovacuum, which never returned space to the filesystem (`journey_stops` alone was ~33 GB / ~70% of journey storage on production). Existing rows are not rewritten in place: the prior tables are renamed to `*_legacy`, an idempotent background task (`SchedulerService.backfill_legacy_partitions`) copies the last `retention_days` of rows into the new partitions, and each `*_legacy` table is dropped once its backfill completes — so recent history stays readable and the reclaimed space comes back in one shot instead of over a 60-day drain. See "Partitioning" in the Database Schema section above for the full design. (issue #1343, `db/partitioning.py`, `models/database.py`, `services/scheduler.py`, migration `03db10760b28`)
- ✅ Added per-table vacuum/analyze health logging (`SchedulerService.check_resource_usage`) for the high-churn tables (`journey_stops`, `train_journeys`, `segment_transit_times`), feeding a new Terraform alert policy on dead-tuple ratio. Added after `journey_stops` (35M+ rows) went its entire lifetime with zero completed vacuum/analyze passes — the resulting stale visibility map surfaced only as a production `TimeoutError` on route-history precompute rather than as an alert. Now aggregates across child partitions so the partitioned parent's zero-row stats don't mask real bloat (issue #1359, `services/scheduler.py`, `infra_v2/terraform/metrics.tf`, `infra_v2/terraform/monitoring.tf`).
- ✅ Added a `statement_timeout=55000` (ms), below the asyncpg `command_timeout=60s`, scoped to the app's async engine `server_settings` (not a global Postgres default) so Postgres cancels runaway *request* queries itself instead of relying solely on the client-side cancel — while leaving Alembic migrations (a separate connection with no such setting) free to run long index builds without risk of a self-inflicted timeout crash-loop. Also fixed `get_operations_summary`'s `last_stops` subquery, which had no time-window filter and was sorting the entire `journey_stops` table on every request instead of just the journeys in the summary's cutoff window (issue #1366, `db/engine.py`, `services/summary.py`). `max_parallel_workers_per_gather` was deliberately left at `1` rather than `0` — that query genuinely needs parallelism for large scans until further query-level fixes land.

### Recent Improvements (June 2026)
- ✅ Cross-modal mega-hubs (Penn `NY`, Grand Central `GCT`, WTC `PWC`) are now modeled as **transfers**, not same-station equivalences: a rider arriving on NJT/MNR/PATH who continues on the subway makes a transfer, not a same-station move. The rail/PATH code was removed from the `{NY,S128,SA28}` / `{GCT,S631,…}` / `{PWC,S138,…}` equivalence groups (subway platforms stay mutually equivalent) and a new `CROSS_MODAL_HUBS` constant drives an explicit rail↔subway transfer edge in `transfer_points.py`. This stops the rail station's departure boards / alerts from pooling in subway trains, and makes trip search return proper multi-leg itineraries (e.g. Trenton→Times Sq) instead of a bogus "direct" trip. Removed the now-dead `other_code` cross-modal expansion added by #1231. (issue #1355, `config/stations/common.py`, `config/transfer_points.py`, `services/trip_search.py`)
- ✅ Added periodic data-disk / database-size logging (`SchedulerService.check_resource_usage`) feeding new Terraform alert policies, so disk exhaustion is caught automatically instead of found by manually SSHing in (issue #1344, `services/scheduler.py`, `infra_v2/terraform/metrics.tf`, `infra_v2/terraform/monitoring.tf`). Also fixed `/health`, `/admin/stats`, and `/metrics` to check the mounted persistent disk (`TRACKRAT_DATA_DISK_PATH`) instead of the container's boot filesystem.
- ✅ Live Activity materializes a SCHEDULED `train_journeys` row from GTFS at registration when none exists, so the push job has a row to update immediately instead of logging `journey_not_found_for_live_activity` every cycle (fixes frozen countdown for GTFS-only scheduled trains like NJT 3096) (issue #1298, `api/live_activities.py`, `services/gtfs.py::GTFSService.materialize_scheduled_journey`)
- ✅ Live Activity materialization gated to `MATERIALIZE_SCHEDULED_SOURCES = {NJT, AMTRAK}` — GTFS-RT systems mint their own train_ids on discovery and would orphan the materialized row (issue #1298 follow-up, `services/gtfs.py`)
- ✅ Retention sweep extended to inactive `service_alerts` so long-resolved alerts no longer accumulate (issue #1269, `services/scheduler.py`)
- ✅ NJT `updated_arrival` / `updated_departure` inversion normalized at the `/trains/{train_id}` endpoint via `utils/train.py` so consumers don't have to apply `max(updated_departure, updated_arrival)` themselves (issue #1268, `api/trains.py`)
- ✅ Route summary uses live estimate for boarding-stop departure on-time calculation; falls back to arrival estimate when departure is absent (issue #1282, `services/summary.py`)
- ✅ Congestion map level now reflects cancellations alongside delays (issue #1246, `services/congestion.py`, `services/congestion_types.py`, `services/segment_normalizer.py`)
- ✅ Metra UP-NW line code length increased on departures endpoint to prevent truncation (issue #1241, `models/api.py`)
- ✅ Removed the write-only `journey_snapshots` table — every write set `raw_stop_list_data={}` and the only reader (Live Activity's post-departure status fallback in `services/scheduler.py`) now derives `CANCELLED`/`COMPLETED`/`EN ROUTE` directly from `TrainJourney.is_cancelled`/`is_completed` instead (issue #1345, `models/database.py`, all journey collectors, migration `b9f37157aada`)

### Recent Improvements (May 2026)
- ✅ Train share metadata now includes route times for richer link previews (`api/share.py`)
- ✅ NJT terminal stop completion / Live Activity arrival timing fixes (`collectors/njt/journey.py`)
- ✅ Amtrak suffixed `train_id` matching in pattern consensus lookup; skip scheduled save when row is already OBSERVED (`services/amtrak_pattern_scheduler.py`)
- ✅ HistoricalTrackPredictor bounded to recent history to keep query cost predictable (issue #1168)
- ✅ Trip search surfaces PATH trains from Newark Penn Station (`services/trip_search.py`)
- ✅ Merge Hoboken / Hoboken PATH into one canonical station; PHO/PNK resolve to canonical (`config/stations/common.py`)
- ✅ Service alert evaluator: fix merged Hoboken PATH alerts (`services/alert_evaluator.py`)
- ✅ Add ALB (Albany-Rensselaer) to Amtrak `DISCOVERY_HUBS` so post-NYP Empire / Adirondack / Maple Leaf / Ethan Allen / Lake Shore Limited trains aren't silently dropped from discovery (issue #1230, `collectors/amtrak/discovery.py`)
- ✅ Trip search: short-circuit `_has_shared_line` for same-line pairs, expand subway-only systems via `other_code` to fix cross-modal pairs like TR↔S128, and fall back to `best(departure) + FALLBACK_TRANSIT_MINUTES` for subway legs with null intermediate arrivals (issue #1231 + PR #1235 codex follow-up, `services/trip_search.py`)
- ✅ NJT cross-day reused-train-id handling: classify whole-service-day displacement (>6h, prior-day row) as `JourneyMatchResult.STALE_PRIOR_RUN` and finalize the row instead of re-polling every cycle (issues #1238 / #1240, `collectors/njt/journey.py`)
- ✅ Postgres `/dev/shm` raised to 1GB and `max_parallel_workers_per_gather=1` on the db service to fix asyncpg `DiskFullError` on `predict_track` / `operations_summary` / route alert evaluation under concurrent parallel queries (issue #1232, `backend_v2/docker-compose.yml`)

### Recent Improvements (April 2026)
- ✅ Intra-system transfers for PATH, BART, NJT, LIRR, MBTA, Metra trip search
- ✅ Fix NJT congestion 500 error
- ✅ Fix trip search returning routes from disabled transit systems
- ✅ Fix reverse journey search returning no results for transfer trips
- ✅ Disambiguate all duplicate and confusing Amtrak station names
- ✅ Fix startup crash from duplicate 'Hollywood, FL' key in stationCodes dictionary
- ✅ Parallelize transfer queries and cache GTFS service IDs for faster trip search
- ✅ Multi-leg trip details view for web and iOS
- ✅ Open-source release (GPLv3)

### Recent Improvements (March 2026)
- ✅ PATH line color disambiguation: resolves misattribution for overlapping routes (e.g., JSQ-33H vs HOB-33)
- ✅ Expanded subway station complexes: 15+ missing in-station transfers added to STATION_EQUIVALENTS
- ✅ Unified shuttle station equivalences (S901/S902) across backend and iOS
- ✅ Fix cache race condition causing 503s on departures endpoint
- ✅ Fix Alembic migration cycle causing staging crash loop
- ✅ SUBWAY service alerts crash fix caused by duplicate entity IDs in MTA feed
- ✅ NJT alert deduplication and defensive active_periods handling
- ✅ Duplicate-row protection added to GTFS static parsers
- ✅ Removed Newark PATH (PNK) from search; Newark Penn Station covers it via equivalence
- ✅ Merged Newark PATH into Newark Penn Station equivalence group
- ✅ Subscription sync fix preventing notification deduplication state wipe
- ✅ Fix route segment map showing full route instead of selected segment
- ✅ Backend instance upgrade from t2d-standard-1 to t2d-standard-2
- ✅ Multi-leg trip search with transit transfers (`/api/v2/trips/search`)
- ✅ Transfer points configuration for cross-system connections
- ✅ System-wide alert subscriptions (not just per-route)
- ✅ Request stats tracking for API usage metrics
- ✅ Track assignment push notifications
- ✅ LIRR Port Washington line code collision fix

### Recent Improvements (February 2026)
- ✅ Recurring train alerts: subscribe to specific train numbers for daily commute monitoring
- ✅ Frequency-based stats for subway/PATH/PATCO recent departures (replaces on-time metric)
- ✅ System-appropriate health metric: auto-selects frequency vs on-time by transit system
- ✅ Frequency baseline coloring for route alert performance views
- ✅ PATH departure time fix: tz normalization eliminating lag vs station signs
- ✅ Scheduler stagger and jitter to prevent thundering herd on startup
- ✅ NJT fuzzy matching for scheduled-to-observed train merging
- ✅ NJT line code collision fixes preventing duplicate SCHEDULED trains
- ✅ Subway JIT refresh fix: correct train matching on non-branching lines
- ✅ Subway origin inference topology bug fix and increased train ID hash length
- ✅ Departure cache miss fix (params_hash including data_sources)
- ✅ Deadlock cascade prevention via scheduler coordination improvements
- ✅ Station code mismatch fix for subway/MNR departure times
- ✅ LIRR date-suffix trip_id handling for GTFS static backfill
- ✅ Greenlet lazy-load fix preventing greenlet_spawn errors in async context

### Previous Improvements (January 2026)
- ✅ Added NYC Subway (MTA) support: 472 stations, 36 routes, 8 GTFS-RT feeds
- ✅ Added route-based delay & cancellation alert system with APNS push notifications
- ✅ Added LIRR, Metro-North support with unified GTFS-RT collectors
- ✅ Added PATH train support with full GTFS integration
- ✅ Added PATCO Speedline support with schedule-based GTFS data (14 stations)
- ✅ Shared MTA logic in `mta_common.py` for stop merging, departure inference, completion detection
- ✅ Subway station complex aggregation via STATION_EQUIVALENTS
- ✅ Split station config into per-provider `stations/` package
- ✅ Added delay and cancellation forecasting with predictions
- ✅ Implemented GTFS future date schedule viewing for all transit systems
- ✅ Added `hide_departed` parameter for departures endpoint
- ✅ Ground truth validation expanded to include all providers

### Previous Improvements (Aug-Sep 2025)
- ✅ Added NJT schedule collection for future train visibility
- ✅ Implemented Amtrak pattern-based schedule generation
- ✅ Added horizontal scaling support with database coordination
- ✅ Implemented API response caching with pre-computation
- ✅ Added comprehensive validation service for coverage monitoring
- ✅ Enhanced arrival forecasting with direct calculation method
- ✅ Added support for SCHEDULED vs OBSERVED journey types
- ✅ Fixed stop_sequence nullable issue for schedule-only stops
- ✅ Added departure_source tracking for analytics
- ✅ Journey progress table with cumulative delay tracking
- ✅ Historical track predictor using pattern analysis
- ✅ Correlation ID middleware for request tracing

### Known Issues & Areas for Improvement
- ⚠️ Amtrak concurrent same-number instances (overnight long-haul + today's run) can cross-refresh one journey row around midnight — bounded since the #1500 hardening (no permanent corruption), not yet solved. See `docs/journey-lifecycle.md` §4.
- ⚠️ Cache invalidation strategy could be more sophisticated
- ⚠️ Test coverage for schedule generation features needs expansion
- ⚠️ Validation service route pairs are hardcoded (should be configurable)
- ⚠️ Track prediction accuracy metrics need dashboard visualization
- ℹ️ Note: ML model files (`ml_features.py`, `ml_predictor.py`) were planned but not implemented
- ℹ️ Current track prediction uses historical pattern analysis instead

### Performance Characteristics
- API response time: <100ms (p95) with caching
- Discovery completion: ~30 seconds for 21 stations
- Schedule generation: <60 seconds for all NJT trains
- Cache hit rate: ~80% for popular routes
- Database queries: <10ms for indexed queries
- Memory usage: ~300-400MB typical

## Contact & Support

For questions about the V2 backend:
- Review this guide first
- Check the test suite for examples
- Consult the API documentation
- Review git history for context
- Check recent migration files for schema changes

Remember: The goal is radical simplicity. If something seems complex, there's probably a simpler way.
