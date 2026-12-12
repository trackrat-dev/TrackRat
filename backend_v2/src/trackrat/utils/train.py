"""
Train-related utility functions for TrackRat V2.
"""

import re
from collections.abc import Container
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import ColumnElement, Select, and_, or_, select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm.base import NO_VALUE
from structlog import get_logger

from trackrat.models.database import TrainJourney
from trackrat.utils.time import normalize_to_et, now_et

logger = get_logger(__name__)

if TYPE_CHECKING:
    from trackrat.models.database import JourneyStop


def _stops_loaded(journey: "TrainJourney") -> bool:
    """Check if the stops relationship is eagerly loaded (safe to access in sync context).

    Accessing a lazy-loaded relationship in a sync function within an async
    SQLAlchemy session triggers MissingGreenlet. This helper uses SQLAlchemy's
    instance inspection to check whether stops were eagerly loaded (via
    selectinload/joinedload) without triggering a lazy load.
    """
    state = sa_inspect(journey, raiseerr=False)
    if state is None:
        return False
    return state.attrs.stops.loaded_value is not NO_VALUE


def get_effective_observation_type(journey: "TrainJourney") -> str:
    """
    Get the effective observation type for display.

    For SCHEDULED trains from systems without real-time discovery (e.g. PATCO),
    we upgrade to OBSERVED if the origin departure time has passed and a stop
    has actually departed. This prevents showing "Scheduled" for trains that
    are running but lack real-time confirmation.

    For NJT and Amtrak, SCHEDULED trains that were never observed should NOT
    be promoted — there is no evidence they exist. NJT's reconciliation job
    eventually marks them cancelled. Amtrak's are pattern projections that a
    timetable change can leave behind (issue #1881); a real train is promoted
    in the database by discovery or JIT once it appears in the feed, and
    departures hides one still unseen near its departure time
    (``_filter_stale_scheduled_trains``) — a check this promotion used to
    bypass. Other real-time systems don't create SCHEDULED records (PATH,
    LIRR, MNR).

    Args:
        journey: The train journey record

    Returns:
        "OBSERVED" or "SCHEDULED"
    """
    from trackrat.utils.time import now_et

    if journey.observation_type != "SCHEDULED":
        return journey.observation_type or "OBSERVED"

    # Don't promote SCHEDULED NJT/Amtrak trains that have no evidence of
    # actually running (see docstring).
    if journey.data_source in ("NJT", "AMTRAK"):
        return "SCHEDULED"

    # For schedule-only systems (PATCO): promote if departure time has passed.
    # Guard against lazy-load in sync context — if stops weren't eagerly loaded,
    # fall back to SCHEDULED rather than triggering MissingGreenlet.
    if not _stops_loaded(journey) or not journey.stops:
        return "SCHEDULED"

    sorted_stops = sorted(journey.stops, key=stop_sequence_sort_key)
    first_stop = sorted_stops[0]

    origin_departure = first_stop.scheduled_departure or first_stop.scheduled_arrival
    if origin_departure and origin_departure <= now_et():
        return "OBSERVED"

    return "SCHEDULED"


def is_amtrak_train(train_id: str) -> bool:
    """Determine if a train ID is for an Amtrak train.

    Amtrak trains follow the pattern: A + digits (e.g., A153, A2290)

    Args:
        train_id: The train identifier

    Returns:
        True if this is an Amtrak train ID
    """
    if not train_id or len(train_id) < 2:
        return False

    return train_id.startswith("A") and train_id[1:].isdigit()


def get_train_data_source(train_id: str) -> str:
    """Get the data source for a train based on its ID.

    Note: This function can only distinguish Amtrak trains (A-prefixed) from NJT.
    PATH, PATCO, LIRR, and MNR trains must be identified by their database
    data_source field, not by train_id pattern alone.

    Args:
        train_id: The train identifier

    Returns:
        Data source: "AMTRAK" or "NJT" (default fallback)
    """
    return "AMTRAK" if is_amtrak_train(train_id) else "NJT"


def stop_sequence_sort_key(stop: "JourneyStop") -> tuple[bool, int]:
    """Ordering key for a ``JourneyStop`` that sorts a NULL ``stop_sequence`` last.

    Discovery-created stops (and schedule-only rows) carry
    ``stop_sequence = NULL`` until a full collection assigns one. The historical
    ``key=lambda s: s.stop_sequence or 0`` idiom collapsed NULL to ``0``, tying an
    unsequenced stop with the origin (sequence 0) so it floated to the top of a
    stops list and misclassified from/to direction checks (issue #1536).

    Returning ``(stop.stop_sequence is None, stop.stop_sequence or 0)`` keeps every
    fully-sequenced journey ordered exactly as before — for non-NULL sequences
    ``(False, a) < (False, b)`` iff ``a < b`` — while ordering any NULL-sequence
    stop *after* all known ones (nulls-last). Use it wherever stops are sorted,
    ``min()``-ed for the origin, or compared for from/to direction (tuple keys
    compare lexicographically, so ``stop_sequence_sort_key(a) > stop_sequence_sort_key(b)``
    is the nulls-last equivalent of ``(a.stop_sequence or 0) > (b.stop_sequence or 0)``).

    Terminal/last-stop detection deliberately does **not** use this key: a
    nulls-last ``max()`` would pick the unsequenced stop as the terminal. Those
    callers keep the ``or 0`` form — where a NULL collapses to 0 and can never win
    the ``max()`` over a real terminal — or the fully-sequenced guard in
    :func:`terminal_stop_index`.
    """
    return (stop.stop_sequence is None, stop.stop_sequence or 0)


def terminal_stop_index(
    sorted_stops: "list[JourneyStop]", terminal_station_code: str | None
) -> int | None:
    """Index of the genuine terminal stop in a ``stop_sequence``-sorted list,
    or ``None`` when positional detection can't be trusted.

    Callers sort stops with :func:`stop_sequence_sort_key` (nulls-last), so the
    last element is only reliably the terminal once a journey is **fully
    collected**. NJT discovery/schedule rows carry ``stop_sequence = NULL`` (sorted
    to the *end* by that key) and the journey's ``terminal_station_code`` is still
    an origin/discovery placeholder until full collection rewrites it to the last
    API stop. On such a partially-collected journey ``sorted_stops[-1]`` can be an
    unsequenced or intermediate stop; flagging it terminal would skip
    ``effective_njt_updated_times``'s ``max()`` and expose NJT's raw scheduled
    ``DEP_TIME``, hiding that stop's delay (PR #1495 review).

    Guard against that by only accepting the last stop as terminal when every stop
    has a non-null ``stop_sequence`` (i.e. the journey has been fully sequenced)
    **and** that last stop's ``station_code`` matches ``terminal_station_code``.
    Both conditions hold together only after full journey collection, which is
    exactly when the terminal exemption is meant to apply.
    """
    if not sorted_stops:
        return None
    if any(s.stop_sequence is None for s in sorted_stops):
        return None
    last_index = len(sorted_stops) - 1
    if sorted_stops[last_index].station_code != terminal_station_code:
        return None
    return last_index


def journey_terminates_at_station(
    sorted_stops: "list[JourneyStop]",
    terminal_station_code: str | None,
    station_codes: Container[str],
) -> bool:
    """Whether the journey *ends* at one of ``station_codes`` rather than
    departing from it.

    A train that terminates at a station never boards there, so anything framed
    around its departure — most notably a track/platform prediction — is
    meaningless for that stop. Worse than meaningless, in the track-prediction
    case: providers publish tracks for departures, so a terminal stop carries no
    track of its own (verified across NJT arrivals into NY Penn, including
    completed runs), the train-id level of
    :class:`~trackrat.services.historical_track_predictor.HistoricalTrackPredictor`
    can never reach its record threshold, and the hierarchy falls through to a
    distribution built entirely from *other, departing* trains. Issue #1773: a
    rider whose selected route started at NY Penn opened NJT 7832 — a Trenton →
    NY Penn run terminating at Penn — and was shown Penn departure platforms.

    Positional detection is delegated to :func:`terminal_stop_index`, so this
    returns ``False`` on a journey that isn't fully sequenced yet (NJT discovery
    and schedule rows carry ``stop_sequence = NULL`` and a placeholder
    ``terminal_station_code``). That is the deliberate direction to fail: a
    just-discovered train sitting at its origin should keep its prediction, and
    only a journey whose shape is known can prove the stop is an arrival.

    ``station_codes`` is a container so callers can pass an equivalence-expanded
    set (``expand_station_codes``) and match whichever code the journey stored.
    """
    terminal_index = terminal_stop_index(sorted_stops, terminal_station_code)
    if terminal_index is None:
        return False
    return sorted_stops[terminal_index].station_code in station_codes


def journey_serves_station(
    sorted_stops: "list[JourneyStop]",
    terminal_station_code: str | None,
    station_codes: Container[str],
) -> bool:
    """Whether the journey calls at one of ``station_codes`` at all — or its
    shape is not yet known well enough to prove that it doesn't.

    Companion to :func:`journey_terminates_at_station`, covering the other way
    a track prediction can be about somebody else's train: the requested
    station is not on the route at all. The train-id level of the predictor
    finds no history for a station the train never visits, and the hierarchy
    falls through to distributions built entirely from *other* trains at that
    station — exactly the #1773 failure shape, reached from a different
    direction.

    Trust is delegated to :func:`terminal_stop_index` — the same conditions as
    the terminal check, deliberately: only a fully-sequenced journey whose
    last stop agrees with ``terminal_station_code`` has a proven shape. On an
    NJT discovery or schedule row (``stop_sequence = NULL``, placeholder
    terminal) the stop list is incomplete, so a station absent from it may
    still be served; this returns ``True`` there and the prediction is kept.
    A just-discovered train must never lose its prediction to a guess about a
    route we have not collected yet.

    ``station_codes`` is a container so callers can pass an
    equivalence-expanded set (``expand_station_codes``) and match whichever
    code the journey stored.
    """
    if terminal_stop_index(sorted_stops, terminal_station_code) is None:
        return True
    return any(stop.station_code in station_codes for stop in sorted_stops)


def effective_njt_updated_times(
    stop: "JourneyStop", data_source: str | None, is_terminal: bool = False
) -> tuple[datetime | None, datetime | None]:
    """Return ``(updated_arrival, updated_departure)`` with NJT inversion correction.

    NJT's ``TIME`` and ``DEP_TIME`` API fields have inverted semantics at
    intermediate stops: ``DEP_TIME`` is the original schedule (immutable) while
    ``TIME`` is the live delayed estimate. The collector persists both as raw
    passthroughs on ``JourneyStop.updated_departure`` and ``.updated_arrival``,
    so any client that reads ``updated_departure`` directly at an intermediate
    NJT stop sees the schedule and thinks the train is on time.

    For NJT records where both fields are populated, this helper returns
    ``max(updated_arrival, updated_departure)`` for both — the canonical
    pattern already used by ``services/departure.py`` for the departures
    endpoint. For all other providers (Amtrak, GTFS-RT, PATH, WMATA) both
    fields are genuine live estimates that may legitimately differ by the
    stop's dwell time, so we return them unmodified to preserve that
    distinction.

    The ``max()`` is correct at intermediate stops but wrong at the **terminal**:
    the train does not continue onward there, so ``DEP_TIME`` is not a live
    departure estimate. When NJT nonetheless populates it (e.g. with a later
    scheduled/turnaround departure), an on-time or lightly delayed train has
    ``TIME < DEP_TIME`` and the ``max()`` would promote the departure value into
    the arrival slot, inflating the displayed terminal arrival by several
    minutes (issue #1492). At the terminal the live arrival estimate is ``TIME``
    (``updated_arrival``) alone, so pass ``is_terminal=True`` to skip the
    ``max()`` and return the raw fields.
    """
    if data_source != "NJT":
        return stop.updated_arrival, stop.updated_departure

    if is_terminal:
        return stop.updated_arrival, stop.updated_departure

    if stop.updated_arrival is not None and stop.updated_departure is not None:
        latest = max(stop.updated_arrival, stop.updated_departure)
        return latest, latest

    return stop.updated_arrival, stop.updated_departure


def is_njt_stop_cancelled(status: str | None) -> bool:
    """True if an NJT STOP_STATUS value indicates a cancellation.

    NJT's getTrainStopList API returns both spellings in practice — sometimes
    within the same train's stop list. Observed on production train #3830 on
    2026-04-16: the origin stop was "CANCELED" (American) while all 14 other
    stops were "CANCELLED" (British). Normalize both here so no caller has to
    remember.
    """
    if not status:
        return False
    return status.strip().upper() in ("CANCELLED", "CANCELED")


NJT_CANCELLATION_REASON_ALL_STOPS = "All stops cancelled by NJT"
NJT_CANCELLATION_REASON_TERMINATED = "Journey terminated before reaching destination"


def njt_cancellation_reason(
    stop_statuses: list[str | None],
    *,
    terminal_cancelled: bool | None = None,
) -> str | None:
    """The reason a train's NJT stop statuses indicate cancellation, else None.

    This is the single source of NJT's cancellation rule: a train is cancelled
    if NJT marks *every* stop cancelled (train never ran) OR the *terminal*
    stop is cancelled (train didn't complete its journey — origin may read
    "ON TIME" while every later stop is "CANCELLED").

    ``stop_statuses`` must be in stop order; the last element is treated as the
    terminal stop. An empty list is not a cancellation (absent evidence), so
    callers gating on this stay conservative.

    ``terminal_cancelled`` overrides that last-element heuristic for callers
    that can resolve the authoritative terminal themselves. The full
    ``getTrainStopList`` collector must use it: NJT ships misordered stop lists,
    so the collector matches the terminal against the DB row by station code —
    trusting raw API order there could miss a cancelled real terminal, or
    falsely cancel a journey because a cancelled non-terminal happened to sort
    last.

    Every path that ingests NJT stop statuses must apply this rule, not just
    the full ``getTrainStopList`` collection: the station-board payload carries
    the same STOP_STATUS values *and* marks the journey fresh, so a path that
    reads the board without evaluating cancellation leaves the row looking
    up-to-date and not-cancelled while NJT is annulling the train (issue
    #1670).
    """
    if not stop_statuses:
        return None
    cancelled = [is_njt_stop_cancelled(s) for s in stop_statuses]
    cancelled_count = sum(cancelled)
    if not cancelled_count:
        return None
    if cancelled_count == len(stop_statuses):
        return NJT_CANCELLATION_REASON_ALL_STOPS
    if cancelled[-1] if terminal_cancelled is None else terminal_cancelled:
        return NJT_CANCELLATION_REASON_TERMINATED
    return None


def departed_stop_time(
    inferred: datetime | None,
    now: datetime,
) -> datetime | None:
    """An inferred pass time admissible as ``actual_*`` on a departed stop.

    ``hide_departed`` does not simply drop rows flagged
    ``has_departed_station``. It keeps any row whose
    ``coalesce(actual_departure, scheduled_departure)`` is still upcoming, so
    that a train dwelling at its origin terminal stays boardable (issue
    #1422). The consequence is that a stop written as departed but stamped
    with a *future* time is served as a boardable departure at a station the
    train has not reached — issue #1689 on the subway, issue #1701 on PATH.

    So an inference that the train already passed a stop is only admissible
    if the resulting timestamp lies in the past. Callers get ``None`` when it
    does not and must decide what that means for them: where the future time
    contradicts the premise of the inference itself, decline to mark the stop
    departed at all; where departure is evidenced independently (a later stop
    is confirmed departed) and only the timestamp is unreliable, substitute a
    time that is known to be in the past rather than writing this one.

    This is the same invariant ``collectors.mta_common.synthetic_origin_departure``
    enforces for GTFS-RT origin inference, expressed over an already-computed
    timestamp rather than one derived from ``ORIGIN_TRAVEL_BUFFER``.

    Args:
        inferred: The candidate pass time, or None if there isn't one.
        now: Current time, compared in Eastern Time so naive database values
            and timezone-aware API values compare consistently.

    Returns:
        ``inferred`` when it is strictly in the past, otherwise None.
    """
    if inferred is None:
        return None
    if normalize_to_et(inferred) < normalize_to_et(now):
        return inferred
    return None


def resolve_actual_departure(
    existing: datetime | None,
    observed: datetime | None,
    actual_arrival: datetime | None,
    now: datetime,
) -> datetime | None:
    """The value ``JourneyStop.actual_departure`` should hold after an observation.

    ``actual_departure`` means "the train was observed leaving this stop". Every
    writer therefore has to answer the same two questions, and both were
    answered wrongly on different paths before issue #1768:

    **What may be written.** Only a live observation, never the timetable. NJT
    flags ``DEPARTED=YES`` while its live estimate for that stop is still in the
    future, so a writer that falls back to ``scheduled_departure`` when the
    estimate is inadmissible stamps the schedule into the actuals column. That
    value is indistinguishable from a train that ran on time: the stop's delay
    computes to zero, the train-detail row drops its delay badge (a rider on
    train 7825 saw six of eleven departed stops read "on time" while the train
    ran 35 minutes late), the on-time percentage counts it as punctual, and the
    segment analyzer measures the following hop from the scheduled time instead
    of the real one. Silence is strictly better than a plausible wrong number,
    which is why every consumer already handles ``None``
    (``coalesce(actual_departure, scheduled_departure)`` on the departure board,
    ``actual_departure or actual_arrival`` in the segment analyzer, the live
    estimate branch in ``summary``) — the tier-3 branch of NJT's departure
    inference has always said so in a comment while tiers 1 and 2 did the
    opposite. ``departed_stop_time`` supplies the "must be in the past" half of
    this rule.

    **When it may be rewritten.** The value is otherwise frozen at first
    capture: NJT revises its estimates for hours after a train passes, and the
    reading taken while the train was at the stop is the accurate one. The sole
    exception is a value that cannot be true — a departure recorded *before* the
    arrival recorded at that same stop. Freezing that keeps the corruption
    permanent (both writers only ever filled a ``NULL``), so it is replaced by
    the current observation — but only when that observation is itself at or
    after the recorded arrival, so the repair cannot manufacture a fresh
    impossible state. An observation that is admissible yet still precedes the
    arrival (NJT reverting TIME to the timetable is the known producer) clears
    the value instead, exactly as when no observation is admissible at all.
    Clearing is a repair, not a loss: it hands each consumer back to its own
    honest fallback.

    Args:
        existing: The value already stored on the stop, if any.
        observed: The live departure reading for this stop, in the provider's
            own semantics — for NJT that is ``normalize_njt_stop_times``'
            ``actual_departure`` (DEP_TIME at the origin, TIME elsewhere), which
            already resolves the position-dependent TIME/DEP_TIME inversion.
        actual_arrival: The arrival recorded at this same stop, used only to
            detect the impossible ordering described above.
        now: Current time; compared in Eastern Time by ``departed_stop_time`` so
            naive database values and aware API values compare consistently.

    Returns:
        The value to assign to ``actual_departure`` — which may be ``None``,
        both when there is nothing admissible to record yet and when an
        impossible stored value is being cleared.
    """
    admissible = departed_stop_time(observed, now)

    if existing is None:
        return admissible

    if actual_arrival is not None and normalize_to_et(existing) < normalize_to_et(
        actual_arrival
    ):
        # Repairing: never trade one impossible value for another. Only an
        # observation at/after the recorded arrival may replace it; anything
        # earlier (NJT reverting TIME to the timetable) counts as no reading.
        if admissible is not None and normalize_to_et(admissible) >= normalize_to_et(
            actual_arrival
        ):
            return admissible
        return None

    return existing


# Trailing decorations NJT puts on one destination format but not the other.
# Shared with the SQL twin in ``collectors/njt/discovery.py`` (applied in this
# order, to the lowercased, trimmed destination) so both sides normalize alike.
# - Secaucus-connection marker: the real-time feed sends "Long Branch -SEC
#   &#9992" where the schedule API sends "LONG BRANCH" (issue #1839).
# - " TRANSIT CENTER": the schedule API sends "TRENTON TRANSIT CENTER" where
#   the real-time feed sends "Trenton" (issue #1329).
NJT_DESTINATION_SEC_MARKER_PATTERN = r"(\s*-sec)?(\s*&#9992;?)?\s*$"
NJT_DESTINATION_TRANSIT_CENTER_PATTERN = r"\s+transit center$"

# getTrainStopList appends the train's onward connection to the terminal
# ("Long Branch with connecting service to Penn Station New York"); every other
# NJT source names the terminal alone.
_NJT_CONNECTING_SERVICE_SUFFIX = re.compile(
    r"\s+with connecting service to\b.*$", re.IGNORECASE
)


def strip_njt_connecting_service(destination: str) -> str:
    """Drop getTrainStopList's "with connecting service to ..." suffix.

    Collection adopts the API's destination in place (issue #1878), so without
    this the long form reached every client's destination label and escaped
    the departures dedup (``_destination_prefix``), which compares against
    the schedule API's "Long Branch". The terminal itself is kept as sent.
    """
    return _NJT_CONNECTING_SERVICE_SUFFIX.sub("", destination)


def normalize_njt_destination(destination: str | None) -> str:
    """Normalize an NJT destination string for cross-source matching.

    NJT's daily schedule API (``getTrainSchedule`` used for schedule
    generation) and its real-time discovery feed describe the same terminus
    differently: the schedule API uses the full official station name
    ("TRENTON TRANSIT CENTER"), while the real-time feed uses the short
    common name ("Trenton") and appends a Secaucus-connection marker to some
    trains ("Long Branch -SEC &#9992"). Without normalization, SCHEDULED rows
    created from the schedule API never match the OBSERVED row created from
    the real-time feed for the same physical train — the discovery merge
    misses it (creating a duplicate journey) and the departures dedup safety
    net also misses it (leaving the stale "Train TBD" row visible alongside
    the real train). Strip both decorations so the forms compare equal.
    """
    if not destination:
        return ""
    normalized = re.sub(
        NJT_DESTINATION_SEC_MARKER_PATTERN, "", destination.strip().lower()
    )
    return re.sub(NJT_DESTINATION_TRANSIT_CENTER_PATTERN, "", normalized)


# NJT LINE field prefixes → canonical 2-char codes.
# The schedule API returns full line names (e.g., "Northeast Corridor"); the
# real-time discovery API returns short codes (e.g., "NEC") for some lines and
# abbreviated names for others ("No Jersey Coast", "Atl. City Line") — the
# latter must resolve to the same code as the schedule row or the two rows
# for one physical train never dedupe (issue #1839).
#
# A miss here is near-invisible, which is why two of these were wrong for
# months (issue #1796). The fallback truncates to `line[:2]`, and eight NJT
# routes carry a Title-case legacy alias in `line_codes` for pre-2026-03 rows
# ("At", "Ra", "Mo", …) — so a missed prefix usually lands on a code that
# still resolves, hiding the defect from every topology lookup while the
# `lines=` filter (which matches raw) silently drops the rows. Prefixes must
# therefore be kept broad enough to survive NJT abbreviating a name:
# "atl" rather than "atlantic", because NJT sends "Atl. City Line".
#
# Order matters only where one prefix is a prefix of another; "bergen" must
# stay ahead of "main" so combined "Main/Bergen County Line" forms resolve the
# way services/gtfs.py's MNBN mapping already does.
_NJT_LINE_NAME_PREFIXES: list[tuple[str, str]] = [
    ("northeast", "NE"),
    ("north jersey", "NC"),
    ("no jersey", "NC"),
    ("gladstone", "GL"),
    ("montclair", "MO"),
    ("boonton", "MO"),
    ("morris", "ME"),
    ("raritan", "RV"),
    ("pascack", "PV"),
    ("bergen", "BE"),
    ("main", "MA"),
    ("port jervis", "PJ"),
    ("atl", "AC"),  # "Atlantic City Rail Line" and "Atl. City Line"
    ("princeton", "PR"),
    # SEPTA trains NJT lists at Trenton; "SP" is their LINECODE (issue #1883)
    ("septa", "SP"),
]

# NJT's own short line codes (``LINECODE`` on ``getTrainStopList``, and some
# real-time ``LINE`` values) that differ from TrackRat's canonical codes.
# Without this, journey collection overwrote a Main Line train's "MA" with
# "ML" while its schedule-API twin kept "MA", so the two rows for one physical
# train never shared a line code and both showed on the board (issue #1839).
NJT_LINECODE_ALIASES: dict[str, str] = {
    "ML": "MA",  # Main Line
    "BC": "BE",  # Bergen County Line
    "GS": "GL",  # Gladstone Branch
    "MC": "MO",  # Montclair-Boonton Line
}


def parse_njt_line_code(line: str) -> str:
    """Extract canonical 2-char NJT line code from the LINE field.

    The NJT schedule API returns full line names (e.g., "Northeast Corridor")
    while the real-time discovery API returns short codes (e.g., "NEC").
    This function handles both formats.
    """
    if not line:
        return ""
    # Short codes (≤3 chars) from real-time API — map NJT's own codes,
    # otherwise truncate to 2
    if len(line) <= 3:
        return NJT_LINECODE_ALIASES.get(line, line[:2])
    # Full names from schedule API — match by known prefix
    lower = line.lower()
    # Meadowlands event trains are named after a changing sponsor ("BetMGM
    # Meadowlands", "DoorDash Meadowlands Line"), so no prefix can match them.
    # Truncation turned "BetMGM…" into "Be", Bergen County's legacy alias
    # (issue #1883); "SL" is NJT's own LINECODE for these trains.
    if "meadowlands" in lower:
        return "SL"
    for prefix, code in _NJT_LINE_NAME_PREFIXES:
        if lower.startswith(prefix):
            return code
    # Unknown — log for investigation, fall back to truncation
    logger.warning("unknown_njt_line_name", line=line, fallback=line[:2])
    return line[:2]


def live_activity_journey_query(
    train_number: str, data_source: str | None, journey_date: date | None = None
) -> Select[tuple[TrainJourney]]:
    """The journey a Live Activity for ``train_number`` follows.

    Shared by the push job and ``/live-activities/register`` so registration
    checks the same run that will be pushed. Callers add their own eager loads.

    Filter by data_source when the token has one to avoid picking the wrong
    journey on cross-system train_id collisions.

    When the client sent the run's ``journey_date``, match that run exactly.
    The window below cannot tell same-numbered runs apart: NJT and Amtrak date
    an overnight run by its own departure, so at 23:45 tonight's 00:30 train is
    dated tomorrow, while today's row for that number is this morning's
    completed run, which the window picks and the push job ends at once
    (issue #2046). No fallback to the window: a missing row means "not yet
    materialized or discovered", and the window's answer is the wrong run.

    Older clients send no date. For them, don't anchor to today's date alone:
    PATH (and any late-night service) stamps ``journey_date`` from the origin
    departure, which for trains that begin late in the ET evening sits on the
    *previous* calendar day once the user pulls into a midnight-or-later stop.
    An equality filter on today's date would miss those rows and silently stop
    push updates while the trip is still in progress (issue #1211). Search a 2-day window (yesterday +
    today) and take the most recently updated journey — token ``expires_at``
    is only 6 h so we can't pick up something genuinely stale, and
    ``ORDER BY journey_date DESC`` keeps tomorrow's pre-generated SCHEDULED
    rows from outranking today's OBSERVED one for recurring NJT train numbers.
    PATH alone may also match tomorrow: a train departing just after midnight
    is dated tomorrow while it is already listed tonight (issue #1918), and
    PATH ids embed the origin epoch, so no other trip can share the id.
    """
    filters: list[ColumnElement[bool]] = [TrainJourney.train_id == train_number]
    if journey_date is not None:
        filters.append(TrainJourney.journey_date == journey_date)
    else:
        today = now_et().date()
        filters += [
            TrainJourney.journey_date >= today - timedelta(days=1),
            or_(
                TrainJourney.journey_date <= today,
                and_(
                    TrainJourney.data_source == "PATH",
                    TrainJourney.journey_date <= today + timedelta(days=1),
                ),
            ),
        ]
    if data_source:
        filters.append(TrainJourney.data_source == data_source)
    return (
        select(TrainJourney)
        .where(and_(*filters))
        .order_by(
            TrainJourney.journey_date.desc(),
            TrainJourney.last_updated_at.desc(),
        )
        .limit(1)
    )


def journey_arrives_after(
    journey: "TrainJourney", destination_code: str, deadline: datetime
) -> bool:
    """True when ``journey`` is scheduled to reach ``destination_code`` after ``deadline``.

    Backstop for the iOS Live Activity gate (issue #1979), which also covers
    clients that predate it: a trip arriving after its registration expires
    loses its pushes mid-ride. Uses the scheduled arrival, so it never refuses
    a trip the delay-aware iOS gate allowed. ``journey.stops`` must be loaded;
    a destination missing from the journey is not judged (False).
    """
    arrival = next(
        (
            stop.scheduled_arrival
            for stop in journey.stops
            if stop.station_code == destination_code
        ),
        None,
    )
    return arrival is not None and normalize_to_et(arrival) > deadline
