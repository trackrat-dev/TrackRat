# Journey Lifecycle & Data Semantics

The reference for how a `train_journeys` row and its `journey_stops` behave
over a train's run: which flags exist, who sets and clears them, what the
provider time fields actually mean, and the invariants that past incidents
taught us. **Read this before touching any collector, the JIT service, or
any consumer of `updated_arrival`/`updated_departure`.**

Almost every recurring production bug in this system (issues #1115, #1329,
#1487–#1508) came from violating one of the rules below.

## 1. The journey state machine

`observation_type`: `SCHEDULED` (created by schedule generation before the
train exists in a real-time feed) → `OBSERVED` (promoted when real-time data
first arrives). Promotion is one-way by design.

Lifecycle flags — each one **blocks refresh paths**, so each must have at
least one automatic writer that can clear it (see the invariant below):

| Flag | Meaning | Set by | Cleared by | Blocks |
|---|---|---|---|---|
| `is_expired` | Row abandoned (feed lost the train / sustained mismatch) | 3-strike not-found / sustained-mismatch backstops in collectors | NJT: discovery reactivation (`reactivated_expired_train`). Amtrak: the batch requeue of expired rows (#1500) — JIT never refreshes an expired row, even with `refresh=true` (#2198). SEPTA: a valid nonempty feed snapshot or successful JIT refresh reobserves omission-expired journeys. GTFS-RT (SUBWAY, LIRR, MNR, BART, MBTA, Metra): reobservation in `_process_trip` or JIT `collect_journey_details` via `mta_common.update_journey_metadata` for non-completed, non-cancelled journeys (#1982, #2088). | JIT (`needs_refresh`), background collection candidacy |
| `is_completed` | Run finished | Terminal-arrival detection; completion-on-expiry backstops (GTFS-RT: `mta_common.expire_unseen_journey` when the last live estimate is within `UNSEEN_COMPLETION_GRACE`, #2001); Amtrak `trainState == "Terminated"` | Nothing (final state) | JIT, batch collection, Live Activity updates end |
| `is_cancelled` | Run annulled | NJT: API `STOP_STATUS` (all stops or terminal cancelled). Amtrak: `trainState == "Cancelled"` | Amtrak: reobservation. **NJT: nothing — known one-way door, issue #1498** | JIT, all scheduler NJT update queries, discovery fuzzy re-match |
| `api_error_count` | Strike counter toward expiry | Incremented on not-found / mismatch | Reset on any successful fetch/reobservation (all collectors and paths that use it) | ≥3 triggers the expiry backstops |

**Invariant (the #1489 rule): any flag that blocks refresh must have an
automatic writer that can clear it.** A flag with no clearer is a one-way
door: one transient feed gap or data glitch strands the row for its lifetime
— users see frozen or "Cancelled" data while the train runs. This exact
shape shipped four times (#1115, #1489, #1498, #1500) before it was named.
When adding a new gate to `JustInTimeUpdateService.needs_refresh` or a new
scheduler candidate filter, identify the clearer first.

`needs_refresh` also applies a `MIN_REFRESH_AGE_SECONDS` (15s) floor to the
two paths that otherwise bypass staleness — `force_refresh` and
`has_complete_journey=False` — so `?refresh=true` and an NJT train whose stop
list never completes cannot call `getTrainStopList` on every request. NJT JIT
refreshes take the journey lock before collecting and re-check `needs_refresh`
on the re-read committed row, so concurrent requests coalesce (#2198). The
floor sits well under the ~60s Live Activity track poll.

SEPTA omission strikes are reconciled only from a successfully fetched,
nonempty whole-system snapshot. HTTP, network, and protobuf failures and
globally empty snapshots are not evidence that every active trip disappeared.
Feed presence is recorded before per-trip enrichment so a local processing
failure cannot turn a trip that was visibly present into an omission strike.
Regional Rail trips carry no service date of their own, so presence is keyed on
the date resolved from the GTFS static schedule; only when that resolution fails
is the strike suppressed for the train number across every recent service day.
The strike that expires a journey also goes through
`mta_common.expire_unseen_journey`, so a trip SEPTA drops near its terminal is
completed rather than only expired (#2001): SEPTA removes many trips 0.5–4 min
before their terminal estimate, and with a future estimate no longer
schedule-inferred, nothing else would complete them.

A failed fetch (`SeptaFeedFetchError`, including the collector's own fetch
timeout) propagates out of `collect()` after rollback rather than being folded
into `stats["errors"]`. Swallowing it would let `run_with_freshness_check` stamp
`last_successful_run` on a run that never saw the provider, so a dead SEPTA feed
would read as healthy — the same observability hole closed for the other
freshness-wrapped tasks in #1507.

Known open gaps: the NJT `is_cancelled` clearer (#1498) and the NJT
silent-cancellation *setter* — `JourneyCollector._reconcile_unobserved_trains`
is dead code that nothing schedules (#1497).

## 2. NJT `TIME` / `DEP_TIME` field semantics (the inversion)

`JourneyStop.updated_arrival` / `updated_departure` are **raw passthroughs**
of NJT's `TIME` / `DEP_TIME` fields, whose meaning depends on stop position
(established by direct API testing; see `normalize_njt_stop_times` in
`collectors/njt/journey.py`):

| Stop position | `TIME` → `updated_arrival` | `DEP_TIME` → `updated_departure` |
|---|---|---|
| **Origin** | an earlier fixed time — **not** reliably the schedule (#2041) | **live departure estimate — moves with delays** |
| **Intermediate** | **live arrival estimate — moves with delays** | original schedule (immutable) |
| **Terminal** | **live arrival estimate** | usually absent; when present it can be a **later turnaround departure** (#1492) |

`getTrainStopList` often omits `SCHED_DEP_DATE` at the origin. The origin's
`TIME` is then not its scheduled departure — it runs a fixed 11–26 minutes
ahead of the timetable for a given train (5719 NP 09:41 vs 10:02, 3855 NY 15:04
vs 15:30). Storing it made every later collection fail `_is_same_journey`
against the true `DEP_TIME` and locked ~160 trains a week out of collection
(#2041). `JourneyCollector._origin_scheduled_departure` resolves the origin from
`SCHED_DEP_DATE`, then the NJT GTFS static schedule, and only then `TIME`.

`SCHED_DEP_DATE` / `SCHED_ARR_DATE` are the immutable schedule everywhere —
always prefer them for schedule-to-schedule comparisons (#1496: comparing
the origin's live `DEP_TIME` against a stored schedule falsely expired every
train delayed >10 min before departure).

`DESTINATION` is **not** an identity signal (#1878): the schedule and
real-time APIs spell one terminal differently ("Newark Penn" / "Newark Penn
Station", "Long Branch" / "Long Branch with connecting service to Bay Head"),
and NJT diverts running trains (New York → Hoboken). `_is_same_journey`
decides identity by the origin's scheduled departure alone — and only for a
complete journey (`has_complete_journey`); an incomplete row is accepted
unchecked, since its origin may be a discovery placeholder — and
`update_journey_metadata` adopts the API's destination. Rejecting on
destination expired 40–80 live trains a day, each re-expired after every
discovery reactivation, without ever catching a different run.

### Consumer rules

1. **Never read `updated_arrival`/`updated_departure` raw for NJT.** Route
   through `utils/train.effective_njt_updated_times(stop, data_source,
   is_terminal)` — it applies `max()` at intermediate stops (surfacing the
   live estimate) and skips it at the terminal (where the `max()` would
   promote the turnaround time and inflate the arrival).
2. **Terminal detection must be conservative.** Use
   `utils/train.terminal_stop_index()` — positional detection is only
   trusted when every stop is sequenced AND the last stop matches
   `terminal_station_code`. Partially collected journeys keep the `max()`.
3. **In SQL**, the twin is
   `GREATEST(updated_departure, updated_arrival)` guarded by
   `data_source = 'NJT' AND both IS NOT NULL` (see the congestion
   `stop_pairs` CTE, #1503). Segment from-stops are never terminals when
   consumers filter `to_station IS NOT NULL`, so no terminal exemption is
   needed there. Departure boards rely on the same property:
   `DepartureService._effective_updated_time` has no terminal exemption
   because both board loops skip a journey that terminates at the board
   station (#1882). Letting terminating trains onto a board again would
   bring back #1492 there.
4. The **arrival side is safe**: `updated_arrival or updated_departure` is
   correct for NJT at both intermediate and terminal stops.
5. Non-NJT providers carry genuine live estimates in both fields — the
   helper passes them through unchanged; never apply the `max()` manually.

This family shipped as a bug **five separate times** (#1268 `/trains/{id}`,
#1487/#1492 terminal inflation, #1503 congestion, #1504 Live Activities,
#1505 departure boards) precisely because inline copies of the correction
existed. If you find yourself writing `max(updated_...)` inline, stop and
use the helper.

### Writer rule: `actual_departure` is an observation, never the schedule

The rules above govern *reading* the live fields. Writing
`JourneyStop.actual_departure` has its own rule, and #1768 broke it on two
paths at once:

- **Never substitute `scheduled_departure` (or `scheduled_arrival`) when no
  live reading is admissible.** NJT flips `DEPARTED=YES` while its live
  estimate for that stop is still in the future, so any "fall back to the
  schedule" branch fires constantly on delayed trains. A schedule sitting in
  the actuals column is indistinguishable from a train that ran on time: the
  stop's delay computes to zero for *every* consumer simultaneously — delay
  badge, on-time percentage, dwell analysis, and the next segment's transit
  time. Write nothing instead. Every consumer already has an honest fallback
  for `NULL` (`coalesce(actual_departure, scheduled_departure)` on the
  departure board, `actual_departure or actual_arrival` in the segment
  analyzer, the live-estimate branch in `summary`).
- **`has_departed_station` and `actual_departure` are separate facts.**
  Knowing the train left is not knowing when. Set the flag; withhold the
  timestamp.
- **The value is frozen at first capture**, because NJT revises estimates for
  hours after a train passes. The one exception is a departure stored *before*
  the arrival recorded at the same stop — impossible, and the freeze is what
  made #1768's corruption permanent, since both writers only ever filled a
  `NULL`.

All of this is single-sourced in `utils/train.resolve_actual_departure(existing,
observed, actual_arrival, now)`; `departed_stop_time` is its past-only half.
Pass `observed` in the provider's own semantics — for NJT that means
`normalize_njt_stop_times(...)["actual_departure"]`, which resolves the
position-dependent inversion above (DEP_TIME at the origin, TIME elsewhere).

## 3. `journey_date` convention

`journey_date` is the **service date of the train's origin departure**, not
the date any code happened to run:

- NJT discovery and the station-board refresh (`DepartureService`) both resolve
  a board sighting against candidate rows in `{sighting_date - 1, sighting_date}`
  (or `{today - 1, today, today + 1}` for the board refresh) via
  `njt_row_for_board_item` (#2066): a candidate with a scheduled stop at the
  polled station (matching equivalent codes such as `SC`/`SE`/`TS`) must match
  the item's `SCHED_DEP_DATE` within `BOARD_STOP_MATCH_TOLERANCE_SECONDS`
  (2 min), comparing `scheduled_departure` (or `scheduled_arrival`) only and
  never falling back to the 6h origin-offset heuristic
  (`njt_run_offset_seconds`) even when `has_complete_journey=False`. Without a
  scheduled stop at the polled station, complete journeys
  (`has_complete_journey=True`) are rejected with no fallback, while incomplete
  rows (`has_complete_journey=False` — freshly discovered rows before
  collection, or 1-stop `schedule.py` placeholders whose single stop is at
  another station) fall back to the 6h offset. When no candidate matches,
  discovery files a new row under `SCHED_DEP_DATE`'s date — or skips if that
  date already holds a different run.
- NJT schedule generation clusters each train's departures across the 27-hour
  window into runs (>6h gap starts a new run) and dates each run by its
  **earliest** departure (#1499 — stamping the run date created a zombie
  duplicate for every after-midnight departure; per-item dates would split
  cross-midnight trains into two rows). Any cluster starting within
  `STALE_PRIOR_RUN_THRESHOLD_SECONDS` (6h) after midnight is skipped when it
  matches the previous service day's row via `njt_row_for_board_item` (sharing
  one rule with discovery and `DepartureService`) or collides with a later
  cluster starting on the same date (#2157 — prevents last night's in-progress
  tail from creating a phantom row or overwriting tonight's `scheduled_departure`).
- Amtrak derives it from the first *surviving* feed stop's `schDep` —
  imperfect mid-run because the feed trims passed stations (see §4).
- Queries over active NJT trains must use a yesterday-inclusive window
  (`journey_date >= today - 1`), never `== today`: after-midnight legs of a
  cross-midnight run carry the prior service date.
- A train number alone does not name a run. Late in the evening an
  overnight run is already dated tomorrow while today's row for the same
  number is this morning's run, often completed. A consumer that knows which
  run it means must carry its `journey_date` and match it exactly: Live
  Activity tokens store the client's `journey_date`, and
  `live_activity_journey_query` uses the date window only for tokens from
  clients that predate it (#2046).

## 4. Amtrak feed semantics

- **The Amtraker feed trims already-passed stations.** Any "first stop" /
  "lowest sequence" heuristic sees a *future* stop mid-run. Durable signals
  live on the journey row instead: `journey.actual_departure` is recorded
  **write-once, keyed to the origin stop** while that stop is still in the
  feed (#1501), and gates the expiry backstop (`_has_departed_origin`).
- **Stop deletion is guarded**: stops absent from the feed are deleted only
  when they carry no recorded reality (`has_departed_station = False`, no
  actuals) — pattern-scheduler template stops for unserved stations are
  still cleaned up; passed stops with recorded actuals are preserved
  (#1502).
- **Sequencing**: surviving feed stops are numbered starting *after* the
  preserved stops' max sequence, so trimming never collides sequences.
  `stops_count` is recounted from the DB, not `len(feed stops)`.
- **Two stop-sync paths, one contract**: `_convert_to_journey`
  (discovery/batch — new rows, SCHEDULED promotion, and expired-row requeue)
  and `collect_journey_details` (JIT / Live Activity refresh). Both must
  carry the three protections above; the #1500 requeue is what first routed
  mid-run rows through `_convert_to_journey`.
- Known residual: Amtrak train numbers recur daily and long-haul instances
  run concurrently; the per-number dedup can refresh a row from the other
  physical instance around midnight. Bounded (no permanent corruption after
  #1500's hardening) but not yet solved.

## 5. Partial-collection states

Until full collection, NJT rows carry `stop_sequence = NULL` placeholder
stops and a **placeholder** `terminal_station_code` (the discovery/schedule
station). Rules:

- Positional logic (last stop = terminal, top-2 = terminal/penultimate) is
  only valid on fully sequenced journeys — decline otherwise
  (`terminal_stop_index` posture; completion-on-expiry does the same).
- Postgres orders NULLs **FIRST** under `ORDER BY ... DESC`; always add
  `.nulls_last()` when sorting by `stop_sequence` descending (#1506).

## 6. Scheduler task failure handling

Freshness-wrapped tasks (`run_with_freshness_check`) must **re-raise** after
logging a failure (#1507, and the retention_cleanup precedent). Swallowing
the exception stamps `last_successful_run`, which both masks the failure
from monitoring and skips the retry as "still fresh". The wrapper handles a
raising task correctly (rollback, `task_execution_failed`, no timestamp).

## 7. Testing gotchas

- **Postgres vs SQLite divergence**: some collector unit tests run on
  SQLite, which orders NULLs LAST on DESC — the opposite of Postgres. Bugs
  in NULL-sequence handling are structurally invisible on SQLite; write
  such tests against the Postgres `db_session` fixture.
- **Anchor test times relative to `now_et()`** when exercising the full
  update path: absolute times-of-day (e.g. `replace(hour=7)`) fall into the
  past depending on when the suite runs, and departure inference /
  completion logic legitimately fires on past times.
- Unit tests expect PostgreSQL on port 5434
  (`postgresql+asyncpg://trackratuser:password@localhost:5434/trackratdb_test`),
  matching CI. NJT test fixtures (`tests/fixtures/njt_api_responses.py`)
  default `SCHED_DEP_DATE = None`, so tests exercise the DEP_TIME fallback
  unless they opt in via `sched_dep_date=`.
