"""
Journey collection service for TrackRat V2.

Collects complete journey details using the getTrainStopList API.
"""

from datetime import date, datetime, timedelta
from enum import Enum
from typing import Any, cast

from sqlalchemy import and_, delete, func, select, text, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from structlog import get_logger

from trackrat.collectors.njt.capacity import apply_njt_capacity
from trackrat.collectors.njt.client import (
    NJTransitAPIError,
    NJTransitClient,
    NJTransitCooldownError,
    NJTransitNullDataError,
    TrainNotFoundError,
)
from trackrat.collectors.njt.refresh_outcome import (
    mark_refresh_attempted,
    mark_refresh_failed,
)
from trackrat.config.stations import expand_station_codes, get_station_name
from trackrat.models.api import NJTransitStopData, NJTransitTrainData
from trackrat.models.database import JourneyStop, TrainJourney
from trackrat.services.gtfs import GTFSService
from trackrat.services.transit_analyzer import TransitAnalyzer
from trackrat.utils.locks import acquire_njt_journey_lock
from trackrat.utils.sanitize import sanitize_track
from trackrat.utils.time import (
    DATETIME_MAX_ET,
    DATETIME_MIN_ET,
    ET,
    ensure_timezone_aware,
    now_et,
    parse_njt_time,
)
from trackrat.utils.train import (
    departed_stop_time,
    is_njt_stop_cancelled,
    njt_cancellation_reason,
    parse_njt_line_code,
    resolve_actual_departure,
    strip_njt_connecting_service,
)

logger = get_logger(__name__)

# Furthest a GTFS origin departure may sit from the origin's TIME and still be
# trusted as this run's schedule (issue #2041). TIME runs up to ~26 min ahead of
# the timetable and moves later with a delay; a trip from the wrong service day
# is ~24h off.
ORIGIN_GTFS_MAX_OFFSET = timedelta(hours=3)


class JourneyMatchResult(Enum):
    """Outcome of validating an NJT API response against a stored journey row.

    Distinguishes "definitely a different journey" from "probably the same
    journey, just out of sync" so the caller can choose to expire the row or
    only skip the current update.
    """

    MATCH = "match"
    DEPARTURE_TIME_MISMATCH = "departure_time_mismatch"
    STALE_PRIOR_RUN = "stale_prior_run"
    PRIOR_RUN_DATA = "prior_run_data"


# A first-stop departure-time mismatch larger than this cannot be a real-world
# delay; it means the NJT API is serving a different service day's run. NJT
# reuses the same numeric train_id every day, so getTrainStopList(<id>) on a
# later day returns that day's run, ~24h displaced from a stored prior-day
# journey. 6h sits far above any plausible NJT delay yet well below the ~24h
# daily displacement, so it cleanly separates "delayed today" from "yesterday's
# reused train_id". See JourneyMatchResult.STALE_PRIOR_RUN and issue #1238.
STALE_PRIOR_RUN_THRESHOLD_SECONDS = 6 * 3600


def is_prior_run_response(
    stored_departure: datetime | None, api_train_data: NJTransitTrainData
) -> bool:
    """True when a getTrainStopList response is an earlier service day's run.

    The mirror image of STALE_PRIOR_RUN: getTrainStopList is keyed by train
    number alone, and shortly after midnight NJT still returns *yesterday's*
    completed run for it. Applied to today's row, that run's schedule, actuals
    and DEPARTED flags mark a train that has not left yet as completed
    (issue #1996). The API's first-stop schedule can never be legitimately
    more than STALE_PRIOR_RUN_THRESHOLD_SECONDS *earlier* than the row's own
    scheduled departure: a delay only moves times later, and a row discovered
    at an intermediate station is at most one trip's running time past the
    origin. Compared against ``scheduled_departure`` rather than
    ``journey_date``, because a 23:50 origin discovered after midnight is
    legitimately dated the next day.
    """
    if stored_departure is None or not api_train_data.STOPS:
        return False
    first_stop = api_train_data.STOPS[0]
    dep_time = first_stop.SCHED_DEP_DATE or first_stop.DEP_TIME
    if not dep_time:
        return False
    if stored_departure.tzinfo is None:
        stored_departure = ET.localize(stored_departure)
    api_departure = parse_njt_time(dep_time)
    return (
        stored_departure - api_departure
    ).total_seconds() > STALE_PRIOR_RUN_THRESHOLD_SECONDS


# Maximum gap between a candidate's stored scheduled stop time at the polled
# station and a board item's SCHED_DEP_DATE for stop-level matching (#2066).
# NJT's station-board SCHED_DEP_DATE uses 30-second increments while GTFS /
# getTrainStopList can round to the minute, and terminal stops fall back from
# scheduled_departure to scheduled_arrival (up to ~1 min dwell). 2 minutes
# absorbs that rounding and dwell gap while staying far below the multi-hour
# separation between distinct runs of any train number.
BOARD_STOP_MATCH_TOLERANCE_SECONDS = 2 * 60


def njt_run_offset_seconds(
    stored_departure: datetime,
    board_departure: datetime,
) -> float | None:
    """How far a board sighting is from a stop-less row's run, or None if another run's.

    Fallback for candidate rows that have no scheduled stops yet (e.g. a row
    discovery just created before collection). Rows with scheduled stops are
    matched at the stop level instead (see ``njt_row_for_board_item``).

    NJT reuses a train number across days, and rows are dated by origin
    departure (#1499). A sighting belongs to a stop-less row when its departure
    lies within ``STALE_PRIOR_RUN_THRESHOLD_SECONDS`` of the row's
    ``scheduled_departure`` (either side, since a row discovered downstream
    carries a later departure than the origin's).
    """
    if stored_departure.tzinfo is None:
        stored_departure = ET.localize(stored_departure)
    if board_departure.tzinfo is None:
        board_departure = ET.localize(board_departure)
    offset = abs((board_departure - stored_departure).total_seconds())
    return offset if offset <= STALE_PRIOR_RUN_THRESHOLD_SECONDS else None


def _njt_stop_match_offset_seconds(
    stops: list[JourneyStop],
    station_code: str,
    board_departure: datetime,
) -> float | None:
    """Match a board sighting against a candidate's scheduled stop at station_code.

    Matches across equivalent station codes (e.g. SC/SE/TS at Secaucus).
    Compares against ``scheduled_departure`` (falling back to
    ``scheduled_arrival``) only — never ``updated_departure`` or
    ``updated_arrival``, whose NJT semantics depend on stop position
    (docs/journey-lifecycle.md §2).
    """
    if board_departure.tzinfo is None:
        board_departure = ET.localize(board_departure)
    station_codes = set(expand_station_codes(station_code))
    best: float | None = None
    for stop in stops:
        if stop.station_code not in station_codes:
            continue
        stop_sched = stop.scheduled_departure or stop.scheduled_arrival
        if stop_sched is None:
            continue
        if stop_sched.tzinfo is None:
            stop_sched = ET.localize(stop_sched)
        offset = abs((board_departure - stop_sched).total_seconds())
        if offset <= BOARD_STOP_MATCH_TOLERANCE_SECONDS and (
            best is None or offset < best
        ):
            best = offset
    return best


def njt_row_for_board_item(
    candidates: list[TrainJourney],
    board_item: dict[str, Any],
    today: date,
    station_code: str,
) -> TrainJourney | None:
    """Pick the candidate row for the physical run a station-board item lists.

    Shared by both NJT station-board writers (discovery and DepartureService)
    so they agree on which run a sighting belongs to (issue #2066).

    - When a candidate has a scheduled stop at ``station_code`` (including
      equivalent codes such as SC/SE/TS), require that stop's scheduled time
      to match the item's ``SCHED_DEP_DATE`` within
      ``BOARD_STOP_MATCH_TOLERANCE_SECONDS`` (tier 0). If it disagrees, reject
      the candidate with no fallback, even when ``has_complete_journey`` is
      False.
    - When a candidate has no scheduled stop at ``station_code``:
      - If ``has_complete_journey`` is True, reject with no fallback (preserves
        strictness against an evening run on day D absorbing a next-day
        early-morning run on D+1 before D+1's row exists).
      - If ``has_complete_journey`` is False (freshly discovered rows before
        collection, or 1-stop ``schedule.py`` placeholders whose single stop
        is at another station), fall back to ``njt_run_offset_seconds``
        (tier 1).

    An item without ``SCHED_DEP_DATE`` cannot be placed by time and keeps the
    legacy rule (today's row). A malformed ``SCHED_DEP_DATE`` returns ``None``.
    """
    sched_dep = board_item.get("SCHED_DEP_DATE")
    if not sched_dep:
        return next((j for j in candidates if j.journey_date == today), None)
    try:
        board_departure = parse_njt_time(sched_dep)
    except (ValueError, TypeError, OverflowError):
        logger.warning(
            "invalid_board_sched_dep_date",
            train_id=board_item.get("TRAIN_ID"),
            station_code=station_code,
            sched_dep=sched_dep,
        )
        return None

    station_codes = set(expand_station_codes(station_code))
    best: TrainJourney | None = None
    best_key: tuple[int, float] | None = None
    for candidate in candidates:
        stops = candidate.stops
        has_scheduled_stop_at_station = any(
            s.station_code in station_codes
            and (s.scheduled_departure is not None or s.scheduled_arrival is not None)
            for s in stops
        )
        if has_scheduled_stop_at_station:
            offset = _njt_stop_match_offset_seconds(
                stops, station_code, board_departure
            )
            tier = 0
        elif candidate.has_complete_journey:
            continue
        else:
            if candidate.scheduled_departure is None:
                continue
            offset = njt_run_offset_seconds(
                candidate.scheduled_departure, board_departure
            )
            tier = 1
        if offset is None:
            continue
        key = (tier, offset)
        if best_key is None or key < best_key:
            best, best_key = candidate, key
    return best


# Safety cap on the unobserved-train reconciliation sweep. If a single run would
# cancel more than this many trains, that is almost certainly a systemic
# discovery/feed outage (discovery stopped upgrading SCHEDULED->OBSERVED for the
# whole system) rather than that many genuine silent cancellations. Falsely
# marking running trains "Cancelled" is far worse for riders than leaving a
# handful of truly-cancelled trains showing as scheduled, so on a spike this
# large the sweep skips the update and logs an error for investigation.
MAX_UNOBSERVED_CANCELLATIONS_PER_RUN = 50


def _journey_eager_options() -> list[Any]:
    """Standard selectinload options for TrainJourney queries that flow into
    collect_journey_details().

    All delete-orphan cascade relationships must be eagerly loaded to prevent
    MissingGreenlet errors during SQLAlchemy's unit-of-work flush process,
    which bypasses lazy="raise_on_sql" and attempts real IO in async context.
    """
    return [
        selectinload(TrainJourney.stops),
        selectinload(TrainJourney.segment_times),
        selectinload(TrainJourney.dwell_times),
        selectinload(TrainJourney.progress),
        selectinload(TrainJourney.progress_snapshots),
    ]


def normalize_njt_stop_times(
    time_field: datetime | None,
    dep_time_field: datetime | None,
    is_origin_station: bool,
    has_departed: bool,
) -> dict[str, datetime | None]:
    """
    Normalize NJT API TIME and DEP_TIME fields based on stop type.

    NJT API field semantics differ between origin and intermediate stops:

    At ORIGIN station:
    - TIME = an earlier fixed time, NOT reliably the scheduled departure: when
      SCHED_DEP_DATE is absent it runs 11-26 min ahead of the timetable for
      some trains (issue #2041). Resolve the origin's schedule with
      ``JourneyCollector._origin_scheduled_departure``, not from this value.
    - DEP_TIME = Actual/updated departure time (changes with delays)

    At INTERMEDIATE stops:
    - TIME = Actual/estimated arrival time (live updating)
    - DEP_TIME = Original scheduled departure time (immutable)

    This semantic inversion was discovered through direct NJT API testing:
    - Delayed trains from NY Penn show TIME < DEP_TIME at origin
    - On-time trains show TIME == DEP_TIME at origin
    - Intermediate stops always show TIME > DEP_TIME when delayed

    Args:
        time_field: Parsed TIME field from NJT API
        dep_time_field: Parsed DEP_TIME field from NJT API
        is_origin_station: Whether this stop is the journey's origin
        has_departed: Whether the train has departed this stop (DEPARTED="YES")

    Returns:
        Dict with normalized times:
        - scheduled_arrival: None (caller uses SCHED_ARR_DATE for immutable schedule)
        - scheduled_departure: Original scheduled departure time
        - actual_arrival: Live arrival estimate at intermediate stops (None at origin)
        - actual_departure: Actual departure time (only set when departed)
    """
    if is_origin_station:
        # At origin: TIME = original schedule, DEP_TIME = actual departure
        return {
            "scheduled_arrival": None,  # No arrival at origin
            "scheduled_departure": time_field,  # TIME = original schedule at origin
            "actual_arrival": None,  # No arrival at origin
            "actual_departure": dep_time_field if has_departed else None,
        }
    else:
        # At intermediate: TIME = actual/estimate, DEP_TIME = original schedule
        # Don't use TIME as scheduled_arrival — it's a live estimate that drifts
        # with delays, causing inversions with scheduled_departure (DEP_TIME).
        # The caller uses SCHED_ARR_DATE for immutable scheduled arrival instead.
        return {
            "scheduled_arrival": None,
            "scheduled_departure": dep_time_field,
            "actual_arrival": time_field,
            "actual_departure": time_field if has_departed else None,
        }


class JourneyCollector:
    """Collects complete journey data for trains."""

    def __init__(self, njt_client: NJTransitClient) -> None:
        """Initialize the journey collector.

        Args:
            njt_client: NJ Transit API client
        """
        self.njt_client = njt_client
        self._gtfs_service = GTFSService()

    async def _origin_scheduled_departure(
        self,
        session: AsyncSession,
        journey: TrainJourney,
        origin_stop: NJTransitStopData,
    ) -> datetime | None:
        """Scheduled departure at the train's origin (issue #2041).

        SCHED_DEP_DATE is authoritative when present. getTrainStopList often
        omits it at the origin, and the origin's TIME is then not the
        schedule: it runs a fixed 11-26 minutes early for a given train
        (5719 NP 09:41 vs 10:02, 3855 NY 15:04 vs 15:30). Storing it made every
        later collection fail ``_is_same_journey`` against the true DEP_TIME.
        The NJT GTFS static schedule is used instead, and TIME only when GTFS
        has no trip for this train number stopping at the origin, or when the
        GTFS time is more than ORIGIN_GTFS_MAX_OFFSET from TIME. That bound
        rejects a trip from the wrong service day (an after-midnight departure
        filed as 24:xx under the previous day resolves a day off), which would
        lock the train out exactly as the early TIME does.
        """
        if origin_stop.SCHED_DEP_DATE:
            return parse_njt_time(origin_stop.SCHED_DEP_DATE)
        live_time = parse_njt_time(origin_stop.TIME) if origin_stop.TIME else None
        if origin_stop.STATION_2CHAR and journey.train_id and journey.journey_date:
            gtfs_departure = (
                await self._gtfs_service.get_scheduled_departure_at_station(
                    session,
                    "NJT",
                    journey.train_id,
                    journey.journey_date,
                    origin_stop.STATION_2CHAR,
                )
            )
            if gtfs_departure and (
                live_time is None
                or abs(gtfs_departure - live_time) <= ORIGIN_GTFS_MAX_OFFSET
            ):
                return gtfs_departure
            if gtfs_departure:
                logger.warning(
                    "origin_schedule_gtfs_implausible",
                    train_id=journey.train_id,
                    journey_date=str(journey.journey_date),
                    origin=origin_stop.STATION_2CHAR,
                    gtfs_departure=gtfs_departure.isoformat(),
                    origin_time=live_time.isoformat() if live_time else None,
                )
                return live_time
        logger.debug(
            "origin_schedule_not_in_gtfs",
            train_id=journey.train_id,
            journey_date=str(journey.journey_date),
            origin=origin_stop.STATION_2CHAR,
        )
        return live_time

    async def _expire_old_journeys(self, session: AsyncSession) -> None:
        """Expire stale incomplete NJT journeys to clean up the database.

        The cutoff is ``today - 1 day`` (exclusive): only journeys dated the day
        before yesterday or earlier are expired. The periodic update sweep keeps
        ``journey_date >= today - 1 day`` in its active-candidate window
        (scheduler ``schedule_periodic_updates``) so trains crossing midnight
        (origin before, arrival after) keep updating — expiring anything inside
        that window would kill such a train mid-run. Nothing two calendar days
        old can still be running, so this cutoff never races an active journey.
        """
        cutoff_date = now_et().date() - timedelta(days=1)

        stmt = (
            update(TrainJourney)
            .where(
                and_(
                    TrainJourney.journey_date < cutoff_date,
                    TrainJourney.is_completed.is_not(True),
                    TrainJourney.is_expired.is_not(True),
                    TrainJourney.data_source == "NJT",
                )
            )
            .values(is_expired=True)
        )

        result = cast(CursorResult[tuple[()]], await session.execute(stmt))

        if result.rowcount and result.rowcount > 0:
            logger.info(
                "expired_old_journeys",
                count=result.rowcount,
                cutoff_date=cutoff_date.isoformat(),
            )

    async def _reconcile_unobserved_trains(self, session: AsyncSession) -> None:
        """Mark SCHEDULED trains as cancelled if they were never observed.

        If a train from the NJT schedule was never upgraded to OBSERVED by
        discovery and its origin departure time is more than 50 minutes ago,
        it almost certainly did not run. Discovery polls 7+ stations every
        30 minutes, so 50 minutes gives at least one full discovery cycle
        with margin.

        This fills a gap where NJT silently cancels trains by removing them
        from the real-time feed rather than explicitly flagging stops as
        "Cancelled". A spike in candidates (see
        MAX_UNOBSERVED_CANCELLATIONS_PER_RUN) is treated as a systemic outage
        and skipped rather than mass-cancelling running trains.
        """
        now = now_et()
        cutoff_time = now - timedelta(minutes=50)

        candidate_filter = and_(
            TrainJourney.data_source == "NJT",
            TrainJourney.journey_date == now.date(),
            TrainJourney.observation_type == "SCHEDULED",
            TrainJourney.is_cancelled.is_(False),
            TrainJourney.is_expired.is_(False),
            TrainJourney.is_completed.is_(False),
            TrainJourney.scheduled_departure < cutoff_time,
        )

        candidate_count = await session.scalar(
            select(func.count()).select_from(TrainJourney).where(candidate_filter)
        )
        if not candidate_count:
            return

        if candidate_count > MAX_UNOBSERVED_CANCELLATIONS_PER_RUN:
            # Almost certainly a discovery/feed outage, not this many real
            # cancellations. Skip rather than falsely cancel running trains.
            logger.error(
                "unobserved_reconciliation_skipped_spike",
                candidate_count=candidate_count,
                limit=MAX_UNOBSERVED_CANCELLATIONS_PER_RUN,
                cutoff_time=cutoff_time.isoformat(),
            )
            return

        stmt = (
            update(TrainJourney)
            .where(candidate_filter)
            .values(
                is_cancelled=True,
                cancellation_reason="Not observed in real-time feed",
            )
        )

        result = cast(CursorResult[tuple[()]], await session.execute(stmt))

        if result.rowcount and result.rowcount > 0:
            logger.info(
                "reconciled_unobserved_trains",
                count=result.rowcount,
                cutoff_time=cutoff_time.isoformat(),
            )

    async def _is_same_journey(
        self,
        session: AsyncSession,
        stored_journey: TrainJourney,
        api_train_data: NJTransitTrainData,
    ) -> JourneyMatchResult:
        """
        Verify if API data represents the same journey as our stored record.

        For a complete journey (``has_complete_journey``), identity is decided
        by the first stop's scheduled departure
        (±10 min tolerance, compared against the immutable SCHED_DEP_DATE when
        present): a skew beyond 6h on a prior-day row is NJT reusing the
        train_id for a later service day (STALE_PRIOR_RUN); a smaller skew may
        be a journey swap or a heavily delayed train (DEPARTURE_TIME_MISMATCH).
        An incomplete journey is accepted as MATCH unchecked: discovery may
        have recorded the wrong origin or departure time. The one exception,
        checked first for every row, is an earlier service day's run
        (PRIOR_RUN_DATA, see ``is_prior_run_response``).

        Neither destination nor line code is an identity signal. NJT spells
        the same terminal differently across its APIs ("Newark Penn" vs
        "Newark Penn Station", "Long Branch" vs "Long Branch with connecting
        service to Bay Head") and genuinely changes a running train's
        destination (diversions to Hoboken), and it returns inconsistent line
        codes between discovery ("No") and journey details ("NC"). Rejecting
        on destination expired 40–80 live trains a day without ever
        catching a different run (issue #1878); update_journey_metadata adopts
        the API's destination instead.
        """

        # Checked before anything is adopted from the response, and for
        # incomplete rows too: the has_complete_journey gate below is exactly
        # what let yesterday's run through onto today's row (issue #1996).
        if is_prior_run_response(stored_journey.scheduled_departure, api_train_data):
            first_stop = api_train_data.STOPS[0]
            logger.info(
                "journey_prior_run_data_detected",
                journey_id=stored_journey.id,
                train_id=stored_journey.train_id,
                stored_departure=(
                    stored_journey.scheduled_departure.isoformat()
                    if stored_journey.scheduled_departure
                    else None
                ),
                raw_api_sched_dep_date=first_stop.SCHED_DEP_DATE,
                raw_api_dep_time=first_stop.DEP_TIME,
                journey_date=(
                    stored_journey.journey_date.isoformat()
                    if stored_journey.journey_date
                    else None
                ),
                has_complete_journey=stored_journey.has_complete_journey,
            )
            return JourneyMatchResult.PRIOR_RUN_DATA

        # Update line code if API provides a different one (likely more
        # accurate), canonicalized so NJT's own codes ("ML", "BC", ...) don't
        # replace TrackRat's ("MA", "BE", ...) (issue #1839)
        api_line_code = (
            parse_njt_line_code(api_train_data.LINECODE)
            if api_train_data.LINECODE
            else None
        )
        if api_line_code and api_line_code != stored_journey.line_code:
            logger.info(
                "updating_line_code",
                journey_id=stored_journey.id,
                train_id=stored_journey.train_id,
                old_line_code=stored_journey.line_code,
                new_line_code=api_line_code,
            )
            stored_journey.line_code = api_line_code

        # First stop departure time should match (with tolerance)
        # IMPORTANT: If the journey doesn't have complete data yet, skip this check
        # because discovery might have recorded the wrong origin/departure time
        if stored_journey.has_complete_journey:
            if api_train_data.STOPS and (
                api_train_data.STOPS[0].SCHED_DEP_DATE
                or api_train_data.STOPS[0].DEP_TIME
            ):
                first_stop = api_train_data.STOPS[0]
                # At the origin, DEP_TIME is the live departure estimate that
                # moves with delays (see normalize_njt_stop_times), so comparing
                # it against the stored schedule falsely rejects any train
                # delayed >10 minutes *before* departure. The departed-stop
                # guard in collect_journey_details never engages for such a
                # train (no stop has departed, and the mismatch path skips stop
                # updates so DEPARTED=YES is never persisted), so it strikes
                # out, expires, and flaps via discovery reactivation for the
                # whole run (issue #1496). SCHED_DEP_DATE is the immutable
                # schedule, so prefer a schedule-to-schedule comparison;
                # DEP_TIME remains the fallback for responses that omit
                # SCHED_DEP_DATE.
                dep_time = first_stop.SCHED_DEP_DATE or first_stop.DEP_TIME
                if dep_time is not None:
                    api_departure = parse_njt_time(dep_time)

                    # The stops table is the more reliable source of truth for a
                    # given station's scheduled_departure: it is populated each
                    # collection cycle and frozen once set, so it tracks the
                    # schedule that was in effect when the stop row was created.
                    # The journey-record `scheduled_departure` field, by contrast,
                    # can drift -- e.g. when schedule.py creates the journey before
                    # NJT returns STOPS data and discovery later populates stops
                    # from a revised schedule, or when a journey is discovered at
                    # an intermediate station and origin metadata is never
                    # corrected. When the journey-record value disagrees with the
                    # stops table, comparing the API against the stale journey
                    # field falsely rejects the same journey, marks it expired,
                    # and prevents update_journey_metadata from ever correcting
                    # the drift -- a self-perpetuating cycle.
                    #
                    # Prefer the stops-table value for the API's first station;
                    # fall back to the journey record only if no matching stop
                    # exists in our database.
                    stored_departure: datetime | None = None
                    if first_stop.STATION_2CHAR:
                        db_stop_stmt = select(JourneyStop).where(
                            and_(
                                JourneyStop.journey_id == stored_journey.id,
                                JourneyStop.station_code == first_stop.STATION_2CHAR,
                            )
                        )
                        db_stop = await session.scalar(db_stop_stmt)
                        if db_stop and db_stop.scheduled_departure:
                            stored_departure = db_stop.scheduled_departure
                            if (
                                stored_journey.scheduled_departure is not None
                                and stored_journey.scheduled_departure
                                != db_stop.scheduled_departure
                            ):
                                logger.info(
                                    "using_stops_table_departure_for_comparison",
                                    journey_id=stored_journey.id,
                                    train_id=stored_journey.train_id,
                                    api_first_station=first_stop.STATION_2CHAR,
                                    stops_table_departure=db_stop.scheduled_departure.isoformat(),
                                    journey_record_departure=stored_journey.scheduled_departure.isoformat(),
                                )
                    if stored_departure is None:
                        stored_departure = stored_journey.scheduled_departure

                    if stored_departure is not None:
                        # Ensure stored departure is timezone-aware for comparison
                        if stored_departure.tzinfo is None:
                            # If naive, assume it's already in Eastern time
                            stored_departure = ET.localize(stored_departure)

                        time_diff = abs(
                            (api_departure - stored_departure).total_seconds()
                        )
                    else:
                        time_diff = 0  # If no stored departure, consider it a match

                # Allow 10 minute tolerance for schedule adjustments
                if time_diff > 600:
                    # time_diff > 600 implies stored_departure is not None (otherwise time_diff would be 0)
                    assert stored_departure is not None

                    # Before rejecting, check if stored origin appears as an intermediate stop
                    # This happens when discovery finds a train at an intermediate station
                    stored_origin_found_in_stops = False

                    if stored_journey.origin_station_code:
                        for stop in api_train_data.STOPS:
                            if stop.STATION_2CHAR == stored_journey.origin_station_code:
                                # Found the stored origin as an intermediate stop
                                # Check if its departure time matches what we have stored
                                if stop.DEP_TIME:
                                    intermediate_departure = parse_njt_time(
                                        stop.DEP_TIME
                                    )
                                    intermediate_time_diff = abs(
                                        (
                                            intermediate_departure - stored_departure
                                        ).total_seconds()
                                    )

                                    if (
                                        intermediate_time_diff <= 600
                                    ):  # Within 10-minute tolerance
                                        # This is the same journey, just discovered at wrong station
                                        logger.info(
                                            "journey_discovered_at_intermediate_station",
                                            journey_id=stored_journey.id,
                                            train_id=stored_journey.train_id,
                                            stored_origin=stored_journey.origin_station_code,
                                            actual_origin=first_stop.STATION_2CHAR,
                                            stored_departure=stored_departure.isoformat(),
                                            intermediate_stop_departure=intermediate_departure.isoformat(),
                                            actual_first_departure=api_departure.isoformat(),
                                            time_diff_minutes=int(
                                                intermediate_time_diff / 60
                                            ),
                                        )
                                        stored_origin_found_in_stops = True
                                        # Reset has_complete_journey so correction can happen
                                        stored_journey.has_complete_journey = False
                                        break

                    # If we found the stored origin as an intermediate stop, continue processing
                    # so the journey correction logic can fix the origin
                    if stored_origin_found_in_stops:
                        # Don't return False - let the journey continue to be processed
                        pass
                    elif (
                        time_diff > STALE_PRIOR_RUN_THRESHOLD_SECONDS
                        and stored_journey.journey_date is not None
                        and stored_journey.journey_date < now_et().date()
                    ):
                        # A mismatch this large is not a delay: NJT reuses the
                        # same numeric train_id every service day, so
                        # getTrainStopList is now serving a later day's run,
                        # ~24h displaced from this stored prior-day journey.
                        # The stored row physically ran but was never finalized,
                        # so it stays an update candidate and the scheduler
                        # re-polls it every cycle for the rest of the day.
                        # Classify it distinctly (and log at info, since reused
                        # train_id is expected, not anomalous) so the caller can
                        # finalize it instead of looping. See issue #1238.
                        #
                        # Gate on journey_date < today: the finalize path in
                        # collect_journey_details bypasses the departed-stop
                        # guard and 3-strike behavior used for a generic
                        # DEPARTURE_TIME_MISMATCH, so we only take it for a
                        # genuine prior-service-day row. A same-day train with a
                        # large skew (a severe >6h delay or an API date anomaly)
                        # is NOT a reused-train_id case and must keep the
                        # conservative mismatch path so it isn't prematurely
                        # removed from active tracking / /departures.
                        logger.info(
                            "journey_stale_prior_run_detected",
                            journey_id=stored_journey.id,
                            train_id=stored_journey.train_id,
                            stored_departure=stored_departure.isoformat(),
                            api_departure=api_departure.isoformat(),
                            difference_minutes=int(time_diff / 60),
                            api_first_station=first_stop.STATION_2CHAR,
                            journey_date=(
                                stored_journey.journey_date.isoformat()
                                if stored_journey.journey_date
                                else None
                            ),
                        )
                        return JourneyMatchResult.STALE_PRIOR_RUN
                    else:
                        # This is actually a different journey
                        logger.warning(
                            "journey_mismatch_departure_time",
                            journey_id=stored_journey.id,
                            train_id=stored_journey.train_id,
                            stored_departure=(
                                stored_journey.scheduled_departure.isoformat()
                                if stored_journey.scheduled_departure
                                else None
                            ),
                            api_departure=api_departure.isoformat(),
                            difference_minutes=int(time_diff / 60),
                            # Additional debugging context
                            stored_origin=stored_journey.origin_station_code,
                            api_first_station=first_stop.STATION_2CHAR,
                            api_first_station_name=first_stop.STATIONNAME,
                            stored_destination=stored_journey.destination,
                            api_destination=api_train_data.DESTINATION,
                            stored_line_code=stored_journey.line_code,
                            api_line_code=api_train_data.LINECODE,
                            journey_date=(
                                stored_journey.journey_date.isoformat()
                                if stored_journey.journey_date
                                else None
                            ),
                            has_complete_journey=stored_journey.has_complete_journey,
                            stored_departure_tz_info=str(stored_departure.tzinfo),
                            api_departure_tz_info=str(api_departure.tzinfo),
                            raw_api_compared_time=dep_time,
                            raw_api_dep_time=first_stop.DEP_TIME,
                            raw_api_sched_dep_date=first_stop.SCHED_DEP_DATE,
                        )
                        return JourneyMatchResult.DEPARTURE_TIME_MISMATCH
        else:
            # Journey doesn't have complete data yet - likely discovered at an intermediate station
            # The journey collector will fix the origin and departure time
            logger.info(
                "skipping_departure_time_check_for_incomplete_journey",
                journey_id=stored_journey.id,
                train_id=stored_journey.train_id,
                has_complete_journey=stored_journey.has_complete_journey,
            )

        # Log successful validation for debugging patterns
        logger.debug(
            "journey_validation_successful",
            journey_id=stored_journey.id,
            train_id=stored_journey.train_id,
            departure_time_check_skipped=not stored_journey.has_complete_journey,
            line_code_updated=(
                api_line_code is not None and api_line_code != stored_journey.line_code
            ),
        )

        return JourneyMatchResult.MATCH

    async def collect_journey_details(
        self,
        session: AsyncSession,
        journey: TrainJourney,
        skip_enhancement: bool = False,
        prefetched_train_data: NJTransitTrainData | None = None,
    ) -> None:
        """Collect complete journey details for a train.

        Args:
            session: Database session
            journey: Journey to collect data for
            skip_enhancement: If True, skip departure board enhancement (for scheduled batch collection)
            prefetched_train_data: If provided, skip the NJT API call and use this data
                directly. Used by the batch collector to share one canonical write path.
        """
        # Track start time for performance measurement
        start_time = now_et()

        # Serialize this journey's writers across replicas (issue #1369):
        # scheduled collection, JIT refresh, and the nightly schedule rebuild
        # can otherwise interleave a phantom-stop delete with a stop update.
        await acquire_njt_journey_lock(session, journey.train_id, journey.journey_date)

        logger.debug(
            "collecting_journey_details",
            train_id=journey.train_id,
            journey_id=journey.id,
            last_updated=(
                journey.last_updated_at.isoformat() if journey.last_updated_at else None
            ),
        )

        if prefetched_train_data is not None:
            train_data = prefetched_train_data
        else:
            # Get train stop list
            if not journey.train_id:
                raise ValueError(f"Journey {journey.id} has no train_id")

            try:
                train_data = await self.njt_client.get_train_stop_list(journey.train_id)
            except NJTransitNullDataError:
                # NJT has no stop-list coverage for this train. Persistent, not a
                # failure on our side (see NJTransitNullDataError) — the train
                # likely still appears on departure boards, so do NOT increment
                # api_error_count or discard the last known data.
                #
                # Advance freshness metadata anyway: `schedule_periodic_updates`
                # orders its batch by `last_updated_at` ASC, so a journey that
                # never stamps stays pinned at the head of the queue and is
                # re-selected every tick for its whole in-flight window, starving
                # trains behind it (issue #1748). The clock records "we asked",
                # which is exactly what happened.
                mark_refresh_attempted(journey)
                logger.info(
                    "train_null_data_skipped",
                    train_id=journey.train_id,
                    journey_id=journey.id,
                    api_error_count=journey.api_error_count,
                )
                await session.flush()
                return
            except TrainNotFoundError:
                # Train is genuinely not available (empty/None response) —
                # increment error count toward expiry threshold.
                if mark_refresh_failed(journey):
                    # Train disappeared from API — likely completed its run.
                    # Check if penultimate stop departed, which means the train
                    # reached its terminal. We can't set terminal actual_arrival
                    # (no API data), but marking the journey completed is still
                    # valuable for analytics that only need completion status.
                    if not journey.is_completed:
                        await self._attempt_completion_on_expiry(session, journey)

                    if not journey.is_completed:
                        journey.is_expired = True
                    logger.warning(
                        (
                            "train_marked_expired"
                            if journey.is_expired
                            else "train_completed_on_expiry"
                        ),
                        train_id=journey.train_id,
                        journey_id=journey.id,
                        api_error_count=journey.api_error_count,
                    )
                else:
                    logger.warning(
                        "train_not_found_error_incremented",
                        train_id=journey.train_id,
                        journey_id=journey.id,
                        api_error_count=journey.api_error_count,
                    )

                await session.flush()
                return
            except NJTransitAPIError as e:
                # Upstream failed: HTTP error, timeout, or a body that wasn't
                # JSON. Ordering matters — this arm must stay *below* the two
                # subclasses above, which carry their own semantics.
                #
                # Stamp, no strike. `api_error_count` answers "is this train
                # failing", and an HTTP error is evidence about NJT, not about
                # the train — the run did not end, NJT just stopped answering.
                # Striking here would do two wrong things: expire every
                # in-flight journey about 15 minutes into any provider-wide
                # outage, removing them from /departures (the query excludes
                # expired rows) until a later discovery pass that needs the same
                # broken API to succeed; and, because the counter is shared with
                # the not-found path, leave a journey primed so the next genuine
                # TrainNotFoundError expires it on the first occurrence instead
                # of the third.
                #
                # The stamp alone is what #1827 needs. The storm came from
                # journeys never leaving the head of the oldest-first batch and
                # from the JIT path re-asking on every station-board view;
                # advancing the clock ends both. Bounding total daily volume is
                # a different problem — the upstream-5xx cooldown in client.py
                # (#2007) — and expiring live trains is not a substitute for it.
                mark_refresh_attempted(journey)
                # A cooldown or quota skip never called NJT, and repeats for
                # every train until it lifts: debug, not warning (#2196).
                log = (
                    logger.debug
                    if isinstance(e, NJTransitCooldownError)
                    else logger.warning
                )
                log(
                    "train_upstream_error_skipped",
                    train_id=journey.train_id,
                    journey_id=journey.id,
                    api_error_count=journey.api_error_count,
                    error=str(e) or repr(e),
                    error_type=type(e).__name__,
                )

                await session.flush()
                return

        # Debug: Log journey validation inputs
        logger.debug(
            "validating_journey_match",
            journey_id=journey.id,
            train_id=journey.train_id,
            stored_destination=journey.destination,
            api_destination=train_data.DESTINATION,
            stored_line_code=journey.line_code,
            api_line_code=train_data.LINECODE,
            stored_departure=(
                journey.scheduled_departure.isoformat()
                if journey.scheduled_departure
                else None
            ),
            api_first_departure=(
                train_data.STOPS[0].DEP_TIME if train_data.STOPS else None
            ),
            has_complete_journey=journey.has_complete_journey,
            api_stops_count=len(train_data.STOPS),
        )

        # Verify this API data matches our stored journey
        match_result = await self._is_same_journey(session, journey, train_data)
        if match_result is JourneyMatchResult.STALE_PRIOR_RUN:
            # NJT reused this train_id for a later service day; the API is now
            # serving that day's run (~24h displaced). Our row is a prior-day
            # journey that physically ran but never got is_completed/is_expired
            # set, so schedule_periodic_updates keeps re-polling it — and each
            # poll re-fetches the wrong day and re-triggers this path — until
            # its journey_date ages out of the candidate window (~next
            # midnight). Finalize it now so it drops out of the candidate set.
            # We never applied the displaced data, so there is no user-facing
            # change; we only flip the lifecycle flags. Prefer real completion
            # (using stored data only) and fall back to expiry.
            if not journey.is_completed:
                await self._attempt_completion_on_expiry(session, journey)

            if not journey.is_completed:
                journey.is_expired = True

            journey.last_updated_at = now_et()

            logger.info(
                "stale_prior_run_finalized",
                train_id=journey.train_id,
                journey_id=journey.id,
                journey_date=(
                    journey.journey_date.isoformat() if journey.journey_date else None
                ),
                is_completed=journey.is_completed,
                is_expired=journey.is_expired,
            )

            await session.flush()
            return

        if match_result is JourneyMatchResult.PRIOR_RUN_DATA:
            # NJT is still serving an earlier service day's run for this
            # train_id. Our row is fine and its own run is still ahead, so
            # apply nothing and take no strike — the next poll gets today's
            # run once NJT rolls over. Stamp so the oldest-first batch moves on.
            mark_refresh_attempted(journey)
            await session.flush()
            return

        if match_result is JourneyMatchResult.DEPARTURE_TIME_MISMATCH:
            # The API's first-stop time is outside the 10-minute tolerance.
            # Usually a real-world delay rather than a journey swap, so we skip applying this snapshot but leave the
            # row valid for the next collection cycle. (`_is_same_journey`
            # has already logged the detailed `journey_mismatch_departure_time`
            # warning with full context.)
            #
            # Advance freshness metadata so the scheduler doesn't treat this
            # journey as stale and busy-loop re-collecting it every cycle.
            journey.last_updated_at = now_et()
            journey.update_count = (journey.update_count or 0) + 1

            # If any stop on this journey is already marked departed, the
            # train physically ran — the mismatch is necessarily stale
            # upstream data (NJT often holds a delayed DEP_TIME estimate
            # for hours after a train left on time), not evidence the row
            # is a phantom slot. Skip the strike so we don't false-expire
            # real, running trains and remove them from /departures.
            if await self._journey_has_departed_stop(session, journey):
                logger.info(
                    "skipping_mismatch_strike_for_departed_journey",
                    train_id=journey.train_id,
                    journey_id=journey.id,
                    api_error_count=journey.api_error_count or 0,
                )
                await session.flush()
                return

            # Increment api_error_count so a *sustained* mismatch eventually
            # expires the row. Without this, a stale slot that the API keeps
            # serving with wrong-time data would never trigger expiry — the
            # journey collector would never see TrainNotFoundError, and the
            # row would linger indefinitely (along with any Live Activity
            # bound to it). Use the same 3-strike threshold as the not-found
            # path so behavior is symmetric across the two failure modes.
            journey.api_error_count = (journey.api_error_count or 0) + 1
            if journey.api_error_count >= 3:
                if not journey.is_completed:
                    await self._attempt_completion_on_expiry(session, journey)

                if not journey.is_completed:
                    journey.is_expired = True

                logger.warning(
                    (
                        "train_marked_expired_on_sustained_time_mismatch"
                        if journey.is_expired
                        else "train_completed_on_sustained_time_mismatch"
                    ),
                    train_id=journey.train_id,
                    journey_id=journey.id,
                    api_error_count=journey.api_error_count,
                )

            await session.flush()
            return

        # Enhance with real-time departure board data if applicable
        if not skip_enhancement:
            await self.enhance_with_departure_board_data(journey, train_data)

        # Update journey metadata
        await self.update_journey_metadata(session, journey, train_data)

        # Update stops
        await self.update_journey_stops(session, journey, train_data.STOPS)
        await apply_njt_capacity(session, journey, train_data.CAPACITY or [])

        # Analyze any newly completed segments (for real-time predictions)
        # This runs immediately without waiting for journey completion
        transit_analyzer = TransitAnalyzer()
        segments_created = await transit_analyzer.analyze_new_segments(session, journey)

        if segments_created > 0:
            logger.info(
                "realtime_segments_analyzed",
                train_id=journey.train_id,
                journey_id=journey.id,
                segments_created=segments_created,
            )

        # Check if journey is complete
        await self.check_journey_completion(session, journey, train_data.STOPS)

        # Commit changes to make sure all updates are persisted
        await session.flush()

        # Analyze transit times and dwell times if any stops have actual times
        # Transit time analysis is now done on-the-fly in API endpoints

        # Calculate processing time
        end_time = now_et()
        processing_time_ms = int((end_time - start_time).total_seconds() * 1000)

        logger.info(
            "journey_collected",
            train_id=journey.train_id,
            journey_id=journey.id,
            stops_count=len(train_data.STOPS),
            is_completed=journey.is_completed,
            is_cancelled=journey.is_cancelled,
            processing_time_ms=processing_time_ms,
            destination=train_data.DESTINATION,
            update_count=journey.update_count,
        )

    async def update_journey_metadata(
        self,
        session: AsyncSession,
        journey: TrainJourney,
        train_data: NJTransitTrainData,
    ) -> None:
        """Update journey metadata from train data.

        Args:
            session: Database session
            journey: Journey to update
            train_data: Train data from API
        """
        # Update basic info
        journey.destination = strip_njt_connecting_service(train_data.DESTINATION)
        journey.line_color = train_data.BACKCOLOR.strip()

        # Update origin and terminal stations from actual journey data
        if train_data.STOPS:
            first_stop = train_data.STOPS[0]
            last_stop = train_data.STOPS[-1]

            # CRITICAL FIX: Always update origin from actual first stop
            # This corrects discovery errors where train was found at intermediate station
            old_origin = journey.origin_station_code
            journey.origin_station_code = first_stop.STATION_2CHAR

            if old_origin != journey.origin_station_code:
                logger.info(
                    "corrected_journey_origin",
                    train_id=journey.train_id,
                    journey_id=journey.id,
                    old_origin=old_origin,
                    new_origin=journey.origin_station_code,
                )
                # Reset complete journey flag so future validations are more lenient
                journey.has_complete_journey = False

            # Update scheduled departure from the immutable schedule. DEP_TIME
            # is the live departure at the origin and must NOT be used here.
            sched_dep_candidate = await self._origin_scheduled_departure(
                session, journey, first_stop
            )

            if sched_dep_candidate:
                old_departure = journey.scheduled_departure
                journey.scheduled_departure = sched_dep_candidate

                if old_departure and old_departure != journey.scheduled_departure:
                    logger.info(
                        "corrected_journey_departure_time",
                        train_id=journey.train_id,
                        journey_id=journey.id,
                        old_departure=(
                            old_departure.isoformat() if old_departure else None
                        ),
                        new_departure=journey.scheduled_departure.isoformat(),
                    )
                    # Reset complete journey flag so future validations are more lenient
                    journey.has_complete_journey = False

            # Update terminal station (last stop)
            journey.terminal_station_code = last_stop.STATION_2CHAR

            # Update scheduled arrival from immutable schedule fields.
            # SCHED_DEP_DATE is reliably immutable; SCHED_ARR_DATE can be
            # updated by NJT during delays, so only use it as a fallback.
            # TIME is a live estimate at terminal stops — never use it here.
            # Only set if not already populated (preserves schedule-collector values).
            if journey.scheduled_arrival is None:
                sched_arr_candidate = None
                if last_stop.SCHED_DEP_DATE:
                    sched_arr_candidate = parse_njt_time(last_stop.SCHED_DEP_DATE)
                elif last_stop.SCHED_ARR_DATE:
                    sched_arr_candidate = parse_njt_time(last_stop.SCHED_ARR_DATE)
                if sched_arr_candidate:
                    journey.scheduled_arrival = sched_arr_candidate

        # Mark as having complete journey data
        journey.has_complete_journey = True
        journey.stops_count = len(train_data.STOPS)
        journey.last_updated_at = now_et()
        journey.update_count = (journey.update_count or 0) + 1

        # Reset error count on successful update
        if journey.api_error_count and journey.api_error_count > 0:
            logger.info(
                "resetting_api_error_count",
                train_id=journey.train_id,
                previous_count=journey.api_error_count,
            )
            journey.api_error_count = 0

    async def update_journey_stops(
        self,
        session: AsyncSession,
        journey: TrainJourney,
        stops_data: list[NJTransitStopData],
    ) -> None:
        """Update journey stops with immutable scheduled times and intelligent actual time inference.

        Args:
            session: Database session
            journey: Journey record
            stops_data: List of stop data from API
        """
        # First, validate the API response for duplicate stations
        station_codes = [
            stop.STATION_2CHAR for stop in stops_data if stop.STATION_2CHAR
        ]
        duplicate_stations = {
            code for code in station_codes if station_codes.count(code) > 1
        }

        if duplicate_stations:
            logger.warning(
                "api_response_contains_duplicate_stations",
                train_id=journey.train_id,
                journey_id=journey.id,
                duplicates=list(duplicate_stations),
                total_stops=len(stops_data),
            )
            # Filter out duplicates, keeping only the first occurrence
            seen_stations = set()
            filtered_stops = []
            for stop_data in stops_data:
                if stop_data.STATION_2CHAR not in seen_stations:
                    seen_stations.add(stop_data.STATION_2CHAR)
                    filtered_stops.append(stop_data)
            stops_data = filtered_stops

        # Sort stops by time to ensure geographic order for sequential inference.
        # The NJT API may return stops in non-geographic order when times are corrupted
        # (e.g., scheduled_departure < scheduled_arrival). This sort ensures that
        # enumerate() indices match the actual journey order, which is critical for
        # the Tier 2 sequential inference logic below.
        # Uses same min(arrival, departure) logic as _resequence_stops().
        def get_stop_sort_time(stop_data: NJTransitStopData) -> datetime:
            """Get sort time for a stop, using min(arrival, departure) for robustness."""
            arr_time = parse_njt_time(stop_data.TIME) if stop_data.TIME else None
            dep_time = (
                parse_njt_time(stop_data.DEP_TIME) if stop_data.DEP_TIME else None
            )

            if arr_time and dep_time:
                return min(arr_time, dep_time)
            elif arr_time:
                return arr_time
            elif dep_time:
                return dep_time
            else:
                # No times available - place at end (won't affect departure inference)
                # Use timezone-aware constant for safe comparison with ET-localized times
                return DATETIME_MAX_ET

        stops_data = sorted(stops_data, key=get_stop_sort_time)

        # Load existing departed stops from DB so Tier 2 inference accounts for
        # stops that were confirmed departed in previous collection cycles —
        # even if the NJT API flips DEPARTED back to NO (known inconsistency).
        db_departed_codes: set[str] = set()
        departed_stmt = select(JourneyStop.station_code).where(
            and_(
                JourneyStop.journey_id == journey.id,
                JourneyStop.has_departed_station.is_(True),
            )
        )
        db_departed_result = await session.execute(departed_stmt)
        db_departed_codes = {
            c for c in db_departed_result.scalars().all() if c is not None
        }

        # First pass: Find the furthest departed stop for sequential inference.
        # Combines current API flags with DB state to handle NJT's inconsistent
        # DEPARTED flag (can flip between YES/NO across collection cycles).
        max_departed_sequence = -1
        for sequence, stop_data in enumerate(stops_data):
            if (
                stop_data.DEPARTED == "YES"
                or stop_data.STATION_2CHAR in db_departed_codes
            ):
                max_departed_sequence = max(max_departed_sequence, sequence)

        # Detect dialect once for the stop-insert upsert below.
        # Both PostgreSQL and SQLite dialect inserts support on_conflict_do_nothing.
        dialect_name = session.bind.dialect.name if session.bind else "postgresql"
        dialect_insert: Any
        if dialect_name == "sqlite":
            from sqlalchemy.dialects.sqlite import insert as _sqlite_insert

            dialect_insert = _sqlite_insert
        else:
            from sqlalchemy.dialects.postgresql import insert as _pg_insert

            dialect_insert = _pg_insert

        # Snapshot "now" once for the whole pass so every stop's
        # past/future comparisons use the same reference point.
        now = now_et()

        # Second pass: Process each stop
        for sequence, stop_data in enumerate(stops_data):
            # Parse raw time fields from NJT API
            time_field = parse_njt_time(stop_data.TIME) if stop_data.TIME else None
            dep_time_field = (
                parse_njt_time(stop_data.DEP_TIME) if stop_data.DEP_TIME else None
            )

            # Parse schedule fields from API.
            # SCHED_DEP_DATE is reliably immutable across collection cycles.
            # SCHED_ARR_DATE is NOT always immutable — NJT updates it with live
            # estimates during delays, so we validate it before trusting it.
            sched_arr = (
                parse_njt_time(stop_data.SCHED_ARR_DATE)
                if stop_data.SCHED_ARR_DATE
                else None
            )
            sched_dep = (
                parse_njt_time(stop_data.SCHED_DEP_DATE)
                if stop_data.SCHED_DEP_DATE
                else None
            )

            # Validate SCHED_ARR_DATE: at any stop, scheduled arrival must be
            # <= scheduled departure (train arrives, then departs). If arrival
            # is after departure, NJT has overwritten it with a delayed estimate.
            if sched_arr and sched_dep and sched_arr > sched_dep:
                logger.debug(
                    "discarding_corrupted_sched_arr_date",
                    train_id=journey.train_id,
                    station=stop_data.STATION_2CHAR,
                    sched_arr=sched_arr.isoformat(),
                    sched_dep=sched_dep.isoformat(),
                )
                sched_arr = None

            # Determine if this is the origin station
            # Use journey's origin_station_code for reliable detection
            is_origin = stop_data.STATION_2CHAR == journey.origin_station_code
            has_departed = stop_data.DEPARTED == "YES"

            # Normalize times based on stop type (origin vs intermediate)
            # NJT API has inverted semantics at origin stations
            normalized = normalize_njt_stop_times(
                time_field, dep_time_field, is_origin, has_departed
            )

            # For scheduled times, prefer the immutable SCHED_*_DATE fields
            # over the normalized values derived from TIME/DEP_TIME. The
            # normalized values are live estimates at intermediate stops,
            # which drift as NJT revises predictions.
            best_scheduled_arrival = sched_arr or normalized["scheduled_arrival"]
            if is_origin:
                # The origin's normalized value is TIME, which is not the
                # schedule there when SCHED_DEP_DATE is absent (issue #2041).
                best_scheduled_departure = await self._origin_scheduled_departure(
                    session, journey, stop_data
                )
            else:
                best_scheduled_departure = (
                    sched_dep or normalized["scheduled_departure"]
                )

            # Find existing stop or create new
            stmt = select(JourneyStop).where(
                and_(
                    JourneyStop.journey_id == journey.id,
                    JourneyStop.station_code == stop_data.STATION_2CHAR,
                )
            )
            stop = await session.scalar(stmt)

            if not stop:
                # NEW STOP - Set scheduled times (immutable).
                # Use INSERT ... ON CONFLICT DO NOTHING to handle the race with
                # discovery creating the same stop.  This avoids begin_nested()
                # savepoints whose rollback expires eagerly-loaded relationship
                # state and triggers MissingGreenlet on the next flush.
                insert_values: dict[str, Any] = {
                    "journey_id": journey.id,
                    "journey_date": journey.journey_date,
                    "station_code": stop_data.STATION_2CHAR,
                    "station_name": stop_data.STATIONNAME
                    or get_station_name(stop_data.STATION_2CHAR or ""),
                    "stop_sequence": sequence,
                    "scheduled_arrival": best_scheduled_arrival,
                    "scheduled_departure": best_scheduled_departure,
                }
                if dialect_name == "sqlite":
                    # SQLite has no ROWID-alias autoincrement for a column in
                    # a composite primary key (`id` is part of
                    # `(id, journey_date)` since issue #1343), and Core-level
                    # inserts bypass the ORM `before_insert` event that
                    # backstops this for session.add()-based inserts. Assign
                    # one explicitly; Postgres uses a real Identity() column
                    # and must not receive an explicit id.
                    insert_values["id"] = (
                        await session.execute(
                            text("SELECT COALESCE(MAX(id), 0) + 1 FROM journey_stops")
                        )
                    ).scalar_one()
                insert_stmt = (
                    dialect_insert(JourneyStop)
                    .values(**insert_values)
                    .on_conflict_do_nothing(
                        index_elements=["journey_id", "station_code", "journey_date"]
                    )
                )
                insert_result = await session.execute(insert_stmt)

                if insert_result.rowcount:  # type: ignore[attr-defined]
                    logger.debug(
                        "created_stop_with_scheduled_times",
                        train_id=journey.train_id,
                        station=stop_data.STATION_2CHAR,
                        is_origin=is_origin,
                        scheduled_arrival=(
                            best_scheduled_arrival.isoformat()
                            if best_scheduled_arrival
                            else None
                        ),
                        scheduled_departure=(
                            best_scheduled_departure.isoformat()
                            if best_scheduled_departure
                            else None
                        ),
                    )
                else:
                    logger.info(
                        "stop_created_by_concurrent_process",
                        train_id=journey.train_id,
                        station=stop_data.STATION_2CHAR,
                    )

                # Re-fetch the stop (whether we just created it or it already existed)
                stop = await session.scalar(stmt)
            else:
                # EXISTING STOP - Never update scheduled times unless they're NULL
                if stop.scheduled_arrival is None and best_scheduled_arrival:
                    stop.scheduled_arrival = best_scheduled_arrival
                    logger.info(
                        "recovered_missing_scheduled_arrival",
                        train_id=journey.train_id,
                        station=stop_data.STATION_2CHAR,
                        is_origin=is_origin,
                    )

                if stop.scheduled_departure is None and best_scheduled_departure:
                    stop.scheduled_departure = best_scheduled_departure
                    logger.info(
                        "recovered_missing_scheduled_departure",
                        train_id=journey.train_id,
                        station=stop_data.STATION_2CHAR,
                        is_origin=is_origin,
                    )

                # Update sequence to match API order (fixes schedule-generated stops)
                if stop.stop_sequence != sequence:
                    logger.info(
                        "correcting_stop_sequence",
                        train_id=journey.train_id,
                        station=stop_data.STATION_2CHAR,
                        old_sequence=stop.stop_sequence,
                        new_sequence=sequence,
                    )
                stop.stop_sequence = sequence

            # Raw NJT API time fields — NOT true "updated estimates" at all stops.
            #
            # NJT's TIME and DEP_TIME have INVERTED semantics by stop type:
            #   Origin:       TIME = scheduled arrival (meaningless), DEP_TIME = actual departure
            #   Intermediate: TIME = live estimate (delayed),        DEP_TIME = original schedule
            #   Terminal:     TIME = live estimate (delayed),        DEP_TIME = not provided
            #
            # At intermediate stops, updated_departure (DEP_TIME = schedule) is typically
            # EARLIER than updated_arrival (TIME = delayed estimate). Consumers must use
            # max(updated_departure, updated_arrival) to get the true delayed time.
            # See departure.py DepartureService and the model definition in database.py.
            stop.updated_arrival = time_field
            stop.updated_departure = dep_time_field

            # Three-tier actual DEPARTURE inference
            # Cancelled stops never physically departed — skip all inference
            is_stop_cancelled = is_njt_stop_cancelled(stop_data.STOP_STATUS)

            # The live departure reading for this stop in NJT's
            # position-dependent semantics (DEP_TIME at the origin, TIME
            # everywhere else). has_departed is forced True to ask the
            # normalizer for the reading itself; whether this stop actually
            # departed is decided by the tiers below, which include sequential
            # inference for stops NJT has not yet flagged. Mirrors
            # DepartureService._update_stops_from_embedded_data.
            observed_departure = normalize_njt_stop_times(
                time_field, dep_time_field, is_origin, has_departed=True
            )["actual_departure"]

            # Tier 1: Explicit DEPARTED flag from API (most reliable)
            if is_stop_cancelled:
                if not stop.has_departed_station:
                    stop.has_departed_station = False
                    stop.departure_source = None
            elif stop_data.DEPARTED == "YES":
                # resolve_actual_departure applies the freeze (NJT revises TIME for
                # hours; the reading taken at the stop is the accurate one) and
                # refuses to substitute the schedule when that reading is still in
                # the future — which is how this tier used to manufacture on-time
                # departures for delayed trains (issue #1768).
                stop.actual_departure = resolve_actual_departure(
                    stop.actual_departure,
                    observed_departure,
                    stop.actual_arrival,
                    now,
                )
                stop.has_departed_station = True
                stop.departure_source = "api_explicit"

            # Tier 2: Sequential inference (very reliable)
            elif sequence < max_departed_sequence:
                # If a later stop has departed, this one must have too.
                # resolve_actual_departure keeps a value captured when the train
                # was at this stop rather than overwriting it with a stale NJT
                # timestamp from a later cycle, and — as in tier 1 — records
                # nothing rather than the schedule when no live reading has yet
                # moved into the past (issue #1768).
                stop.actual_departure = resolve_actual_departure(
                    stop.actual_departure,
                    observed_departure,
                    stop.actual_arrival,
                    now,
                )
                stop.has_departed_station = True
                stop.departure_source = stop.departure_source or "sequential_inference"

            # Tier 3: Time-based inference (moderately reliable)
            elif (
                stop.scheduled_departure
                and stop.scheduled_departure < now - timedelta(minutes=5)
                # NJT's live-estimate fields must agree the stop is in the past.
                # The normalize_njt_stop_times docstring claims TIME and DEP_TIME
                # have inverted semantics at origin vs intermediate stops, so we
                # cannot know which one carries the live estimate at a given
                # stop. Gate on both: only time-infer once every populated
                # estimate is in the past. For severely delayed trains, NJT
                # keeps DEPARTED=NO and pushes the live estimate into the
                # future — that's our signal the train truly has not reached
                # this stop, so we must not time-infer departure. Without this
                # guard, time_inference falsely marks the stop as departed and
                # Tier 2 on the next cycle propagates back to earlier stops,
                # writing future TIME values into actual_departure
                # (issue #1221).
                and (time_field is None or time_field <= now)
                and (dep_time_field is None or dep_time_field <= now)
            ):
                # Train should have departed by now (5-minute grace period).
                # Mark as departed for position tracking, but do NOT set
                # actual_departure — we have no real data for the actual time,
                # and using the schedule creates false "on time" status.
                stop.has_departed_station = True
                stop.departure_source = stop.departure_source or "time_inference"

            else:
                # Not yet departed — but never revert a stop that was
                # previously marked as departed (API data can be inconsistent)
                if not stop.has_departed_station:
                    stop.has_departed_station = False
                    stop.departure_source = None

            # Update actual_arrival — only for stops the train has reached.
            # After the three-tier departure inference above, has_departed_station
            # reflects whether the train has passed this stop. We only write
            # actual_arrival for confirmed stops to prevent future stops from
            # showing arrival times the train hasn't achieved yet.
            # Once set, actual_arrival is frozen to preserve the value captured
            # when the train was at/near the station.
            if stop.has_departed_station:
                if (
                    stop.actual_arrival is None
                    and stop.departure_source != "time_inference"
                ):
                    # Write-side symmetry with the departure tiers: TIME can
                    # still be a future estimate at the moment NJT flips
                    # DEPARTED=YES (the #1768 shape). Stamping that future
                    # time here poisons resolve_actual_departure's repair
                    # clause on later cycles — a valid frozen departure reads
                    # as "before the arrival" and gets rewritten. Only an
                    # already-past reading is admissible; a future estimate
                    # leaves the arrival NULL for a later cycle to capture.
                    admissible_arrival = departed_stop_time(
                        normalized["actual_arrival"], now
                    )
                    if admissible_arrival is not None:
                        stop.actual_arrival = admissible_arrival
                        stop.arrival_source = "api_observed"
                elif stop.actual_arrival is not None and stop.arrival_source is None:
                    # Backfill arrival_source for stops written before the column existed
                    stop.arrival_source = "api_observed"
            else:
                # Clear any stale actual_arrival from legacy code that wrote
                # it unconditionally. Non-departed stops shouldn't show arrival.
                if stop.actual_arrival is not None:
                    logger.info(
                        "clearing_stale_actual_arrival",
                        train_id=journey.train_id,
                        station=stop_data.STATION_2CHAR,
                        stale_value=stop.actual_arrival.isoformat(),
                    )
                    stop.actual_arrival = None

            # Update raw status information
            stop.raw_njt_departed_flag = stop_data.DEPARTED

            # Update track if available - but don't overwrite existing track from discovery
            if stop_data.TRACK:
                sanitized_track = sanitize_track(stop_data.TRACK)
                if sanitized_track and sanitized_track != stop.track:
                    logger.info(
                        "track_changed",
                        train_id=journey.train_id,
                        station_code=stop.station_code,
                        old_track=stop.track,
                        new_track=sanitized_track,
                    )
                if sanitized_track:
                    stop.track = sanitized_track
                    if not stop.track_assigned_at:
                        stop.track_assigned_at = now_et()
            elif not stop_data.TRACK and stop.track:
                # Preserve track from discovery if API doesn't provide it
                logger.debug(
                    "preserving_track_from_discovery",
                    train_id=journey.train_id,
                    station_code=stop.station_code,
                    track=stop.track,
                )

            # Update stop characteristics
            stop.pickup_only = bool(stop_data.PICKUP)
            stop.dropoff_only = bool(stop_data.DROPOFF)

        # Flush changes so newly created/updated stops are visible in the database
        await session.flush()

        # Delete phantom stops that don't appear in the API response.
        # This removes schedule-generated placeholder stops that don't match reality.
        api_station_codes = {
            stop_data.STATION_2CHAR
            for stop_data in stops_data
            if stop_data.STATION_2CHAR
        }
        if api_station_codes:
            deleted = cast(
                CursorResult[tuple[()]],
                await session.execute(
                    delete(JourneyStop)
                    .where(
                        and_(
                            JourneyStop.journey_id == journey.id,
                            JourneyStop.station_code.notin_(api_station_codes),
                        )
                    )
                    .execution_options(synchronize_session="fetch")
                ),
            )
            phantom_count = deleted.rowcount or 0
            if phantom_count:
                logger.warning(
                    "deleted_phantom_stops",
                    journey_id=journey.id,
                    train_id=journey.train_id,
                    count=phantom_count,
                    api_station_codes=sorted(api_station_codes),
                )

        # Re-sequence all stops for this journey to ensure consistency
        await self._resequence_stops(session, journey)

        # Critical: Flush changes to database to ensure resequencing is persisted
        await session.flush()

        # Validate that we don't have duplicate sequences after processing
        await self._validate_stop_sequences(session, journey)

    async def _resequence_stops(
        self, session: AsyncSession, journey: TrainJourney
    ) -> None:
        """Resequence all stops for a journey based on scheduled times.

        Uses min(scheduled_arrival, scheduled_departure) when both are available,
        which handles corrupted NJT data where departure < arrival (physically
        impossible). Falls back to whichever time is available for origin stations
        (departure only) or terminal stations (arrival only).
        """
        logger.debug("resequencing_stops", journey_id=journey.id)

        # Get all stops for the journey
        stmt = select(JourneyStop).where(JourneyStop.journey_id == journey.id)
        result = await session.execute(stmt)
        stops = list(result.scalars().all())

        # Track stops with missing times for logging
        stops_without_times: list[str] = []
        # Track stops with corrupted times (departure before arrival - physically impossible)
        stops_with_corrupted_times: list[dict[str, str]] = []

        # Earliest scheduled moment across all stops = the origin's scheduled
        # time. Used to clamp the schedule-less updated_* fallback below so a
        # stale/bogus live time can never sort a schedule-less stop ahead of
        # the origin (issue #1535). Derived from the stops rather than
        # journey.scheduled_departure because the two can diverge (the journey
        # field is set at discovery/materialization and is not always the
        # origin stop's scheduled departure).
        scheduled_anchor_candidates = [
            t
            for candidate in stops
            for t in (candidate.scheduled_arrival, candidate.scheduled_departure)
            if t is not None
        ]
        earliest_scheduled = (
            min(scheduled_anchor_candidates) if scheduled_anchor_candidates else None
        )

        # Sort stops by scheduled times, but preserve sequence for stops without times
        # This prevents stops with null times from being incorrectly placed at position 0
        def get_sort_key(
            stop: JourneyStop,
        ) -> (
            tuple[int, datetime] | tuple[int, datetime, int] | tuple[int, datetime, str]
        ):
            # If stop has a valid time, sort by that time
            if stop.scheduled_arrival or stop.scheduled_departure:
                # Use the EARLIEST available time for sorting.
                # This handles corrupted NJT data where scheduled_departure < scheduled_arrival
                # (physically impossible - train can't depart before arriving).
                # Using min() ensures we pick the correct time for route ordering.
                if stop.scheduled_arrival and stop.scheduled_departure:
                    if stop.scheduled_departure < stop.scheduled_arrival:
                        # Track this anomaly for logging
                        stops_with_corrupted_times.append(
                            {
                                "station": stop.station_code or "unknown",
                                "scheduled_arrival": stop.scheduled_arrival.isoformat(),
                                "scheduled_departure": stop.scheduled_departure.isoformat(),
                            }
                        )
                    time = min(stop.scheduled_arrival, stop.scheduled_departure)
                elif stop.scheduled_arrival is not None:
                    time = stop.scheduled_arrival
                else:
                    # Only scheduled_departure available (origin station case)
                    # Also consider updated_departure (raw DEP_TIME from NJT API).
                    # At origin stops, DEP_TIME is the actual departure while TIME is
                    # the scheduled arrival (often wrong). Use min() to pick the
                    # earlier/correct value. See database.py JourneyStop for full docs.
                    assert (
                        stop.scheduled_departure is not None
                    )  # Guaranteed by outer if
                    if stop.updated_departure is not None:
                        time = min(stop.scheduled_departure, stop.updated_departure)
                    else:
                        time = stop.scheduled_departure
                return (0, time)

            # Stop has no scheduled times - track it for logging.
            stops_without_times.append(stop.station_code or "unknown")

            # A stop discovered mid-journey (e.g. Secaucus added by the discovery
            # phase before a full collection) carries only updated_arrival /
            # updated_departure and no scheduled_* times. Without this fallback it
            # would be bucketed to DATETIME_MAX_ET below and sort to the end of the
            # journey, rendering out of order (e.g. Newark Penn before Secaucus,
            # issue #1530). Order it by its earliest live time so it lands in the
            # correct geographic position among the scheduled stops.
            if stop.updated_arrival or stop.updated_departure:
                updated_times = [
                    t
                    for t in (stop.updated_arrival, stop.updated_departure)
                    if t is not None
                ]
                earliest_updated = min(updated_times)
                # Clamp against the origin (issue #1535): a stale or bogus live
                # TIME earlier than the earliest scheduled stop would otherwise
                # sort this schedule-less stop to sequence 0, displacing the
                # origin (whose key is its own scheduled departure). Only trust
                # the live time when it is not earlier than the earliest
                # scheduled stop; otherwise discard it and let the stop fall
                # through to the end bucket below, preserving the origin's
                # position while keeping the #1530 fallback for plausible
                # (in-window) live times.
                if earliest_scheduled is None or earliest_updated >= earliest_scheduled:
                    return (0, earliest_updated)

            # Use timezone-aware max to place after all timed stops,
            # but preserve relative order using existing sequence
            if stop.stop_sequence is not None:
                # Place after timed stops but maintain relative order
                # Use stop_sequence directly as secondary sort key
                return (1, DATETIME_MAX_ET, stop.stop_sequence)
            else:
                # Last resort: use station code for stable ordering
                assert (
                    stop.station_code is not None
                )  # station_code is not nullable in database
                return (2, DATETIME_MAX_ET, stop.station_code)

        stops.sort(key=get_sort_key)

        # Log if we found stops without times
        if stops_without_times:
            logger.warning(
                "stops_missing_scheduled_times",
                journey_id=journey.id,
                train_id=journey.train_id,
                stations_without_times=stops_without_times,
                count=len(stops_without_times),
            )

        # Log if we found stops with corrupted times (departure before arrival)
        if stops_with_corrupted_times:
            logger.warning(
                "stops_with_corrupted_times",
                journey_id=journey.id,
                train_id=journey.train_id,
                corrupted_stops=stops_with_corrupted_times,
                count=len(stops_with_corrupted_times),
                message="NJT API returned stops where scheduled_departure < scheduled_arrival",
            )

        # Update the stop_sequence for each stop
        # CRITICAL FIX (Issue #256): Always assign sequences to ensure they persist
        # This fixes duplicate sequence bugs where stops from schedule generation
        # conflict with journey collection (e.g., both Trenton and Hamilton with seq=0)
        changes_made = False
        for i, stop in enumerate(stops):
            if stop.stop_sequence != i:
                logger.info(
                    "updating_stop_sequence",
                    journey_id=journey.id,
                    station_code=stop.station_code,
                    old_sequence=stop.stop_sequence,
                    new_sequence=i,
                    scheduled_arrival=(
                        stop.scheduled_arrival.isoformat()
                        if stop.scheduled_arrival
                        else None
                    ),
                    scheduled_departure=(
                        stop.scheduled_departure.isoformat()
                        if stop.scheduled_departure
                        else None
                    ),
                )
                changes_made = True

            # Always assign the sequence (SQLAlchemy automatically tracks changes to scalar fields)
            stop.stop_sequence = i

        if changes_made:
            logger.info(
                "stop_sequences_updated",
                journey_id=journey.id,
                train_id=journey.train_id,
                total_stops=len(stops),
            )

        # Phase 2: Verify sequences were actually assigned in the session
        # This helps detect if SQLAlchemy isn't tracking changes properly
        sequence_mismatches = []
        for i, stop in enumerate(stops):
            if stop.stop_sequence != i:
                sequence_mismatches.append(
                    {
                        "station": stop.station_code,
                        "expected": i,
                        "actual": stop.stop_sequence,
                    }
                )

        if sequence_mismatches:
            logger.error(
                "sequence_assignment_verification_failed",
                journey_id=journey.id,
                train_id=journey.train_id,
                mismatches=sequence_mismatches,
                message="Sequences not properly assigned in session - this indicates a deeper SQLAlchemy issue",
            )

        # Validation: Check for anomalies in the final sequence
        # The first stop (sequence 0) should be the origin station
        if stops and len(stops) > 1:
            first_stop = stops[0]
            # Check if any non-first stop has sequence 0 (shouldn't happen after our fix)
            anomalies = [stop for stop in stops[1:] if stop.stop_sequence == 0]
            if anomalies:
                logger.error(
                    "invalid_stop_sequences_after_resequencing",
                    journey_id=journey.id,
                    train_id=journey.train_id,
                    first_stop_station=first_stop.station_code,
                    anomalous_stations=[s.station_code for s in anomalies],
                )

            # Also check if the origin station is not at position 0
            if (
                journey.origin_station_code
                and first_stop.station_code != journey.origin_station_code
            ):
                logger.warning(
                    "origin_station_not_first",
                    journey_id=journey.id,
                    train_id=journey.train_id,
                    expected_origin=journey.origin_station_code,
                    actual_first=first_stop.station_code,
                    first_stop_sequence=first_stop.stop_sequence,
                )

    async def _validate_stop_sequences(
        self, session: AsyncSession, journey: TrainJourney
    ) -> None:
        """Validate that no duplicate stop sequences exist for this journey.
        If duplicates are found, automatically fix them.

        Args:
            session: Database session
            journey: Journey to validate
        """
        # Query stops directly to avoid lazy loading issues
        stops_stmt = select(JourneyStop.stop_sequence, JourneyStop.station_code).where(
            JourneyStop.journey_id == journey.id
        )
        result = await session.execute(stops_stmt)
        stop_data = [(row[0], row[1]) for row in result.fetchall()]
        sequences = [seq for seq, _ in stop_data if seq is not None]

        # Find duplicates
        duplicate_sequences = {seq for seq in sequences if sequences.count(seq) > 1}

        if duplicate_sequences:
            logger.warning(
                "duplicate_stop_sequences_detected_attempting_fix",
                train_id=journey.train_id,
                journey_id=journey.id,
                duplicate_sequences=list(duplicate_sequences),
                total_sequences=len(sequences),
                stop_details=stop_data,
            )

            # Self-healing: Force re-sequence based on scheduled times
            logger.info(
                "forcing_stop_resequence_due_to_duplicates",
                train_id=journey.train_id,
                journey_id=journey.id,
            )

            # Get all stops with their scheduled arrival times
            full_stops_stmt = select(JourneyStop).where(
                JourneyStop.journey_id == journey.id
            )
            full_result = await session.execute(full_stops_stmt)
            stops = list(full_result.scalars().all())

            # Sort by scheduled arrival time, using scheduled departure for origin station
            # Use timezone-aware constant for safe comparison with DB times
            stops.sort(
                key=lambda s: s.scheduled_arrival
                or s.scheduled_departure
                or DATETIME_MIN_ET
            )

            # Force update all sequences
            for i, stop in enumerate(stops):
                stop.stop_sequence = i
                logger.info(
                    "force_updated_stop_sequence",
                    journey_id=journey.id,
                    station_code=stop.station_code,
                    new_sequence=i,
                )

            # Force flush to database
            await session.flush()

            # Verify fix worked
            verify_stmt = select(JourneyStop.stop_sequence).where(
                JourneyStop.journey_id == journey.id
            )
            verify_result = await session.execute(verify_stmt)
            verify_sequences = [
                row[0] for row in verify_result.fetchall() if row[0] is not None
            ]
            verify_duplicates = {
                seq for seq in verify_sequences if verify_sequences.count(seq) > 1
            }

            if verify_duplicates:
                logger.error(
                    "duplicate_sequences_persist_after_fix",
                    train_id=journey.train_id,
                    journey_id=journey.id,
                    duplicate_sequences=list(verify_duplicates),
                )
                # Mark journey for manual review
                journey.api_error_count = (journey.api_error_count or 0) + 1
            else:
                logger.info(
                    "duplicate_sequences_fixed_successfully",
                    train_id=journey.train_id,
                    journey_id=journey.id,
                )
        else:
            logger.debug(
                "stop_sequence_validation_passed",
                train_id=journey.train_id,
                journey_id=journey.id,
                total_stops=len(sequences),
            )

    async def _journey_has_departed_stop(
        self,
        session: AsyncSession,
        journey: TrainJourney,
    ) -> bool:
        """Return True if any stop on this journey is marked departed.

        Used by the DEPARTURE_TIME_MISMATCH path to distinguish a real
        running train (whose journey row must not be expired) from a
        phantom train_id slot. Once any stop has has_departed_station=True,
        we have evidence the train physically ran, regardless of whether
        the API's lingering DEP_TIME for the origin still matches.
        """
        result = await session.scalar(
            select(JourneyStop.id)
            .where(
                and_(
                    JourneyStop.journey_id == journey.id,
                    JourneyStop.has_departed_station.is_(True),
                )
            )
            .limit(1)
        )
        return result is not None

    @staticmethod
    def _terminal_arrival_reference(
        terminal_stop: JourneyStop,
        terminal_api_stop: NJTransitStopData | None = None,
    ) -> tuple[datetime | None, str | None]:
        """Best terminal arrival timestamp for deciding completion.

        Prefer the current NJT terminal TIME field when available because it is
        the live terminal-arrival estimate. On expiry, use the last stored
        terminal estimate before falling back to the static schedule.
        """
        if terminal_stop.actual_arrival:
            return terminal_stop.actual_arrival, terminal_stop.arrival_source

        if terminal_api_stop and terminal_api_stop.TIME:
            return parse_njt_time(terminal_api_stop.TIME), "api_observed"

        if terminal_stop.updated_arrival:
            return terminal_stop.updated_arrival, "api_observed"

        if terminal_stop.scheduled_arrival:
            return terminal_stop.scheduled_arrival, "scheduled_fallback"

        return None, None

    @classmethod
    def _terminal_arrival_due(
        cls,
        terminal_stop: JourneyStop,
        terminal_api_stop: NJTransitStopData | None = None,
    ) -> bool:
        """Return True only once the terminal arrival time is no longer future."""
        terminal_arrival, _ = cls._terminal_arrival_reference(
            terminal_stop, terminal_api_stop
        )
        if terminal_arrival is None:
            return False

        return ensure_timezone_aware(terminal_arrival) <= now_et()

    async def _attempt_completion_on_expiry(
        self,
        session: AsyncSession,
        journey: TrainJourney,
    ) -> None:
        """Last-chance completion when a train disappears from the NJT API.

        If the penultimate stop has explicitly departed and the terminal
        arrival time is due, mark the journey completed. Without current API
        data, use the stored terminal estimate or schedule as a conservative
        fallback.
        """
        # Get last two stops by sequence. Postgres sorts NULLs FIRST on DESC,
        # and discovery/schedule generation create placeholder stops with
        # stop_sequence = NULL — without nulls_last() an arbitrary placeholder
        # is picked as "terminal" on partially-collected journeys, suppressing
        # valid completions or writing actual_arrival from the wrong stop
        # (issue #1506). Note the unit-test backend (SQLite) orders NULLs LAST
        # on DESC, the opposite of Postgres, so only nulls_last() gives both
        # the same, correct behavior.
        last_two_stmt = (
            select(JourneyStop)
            .where(JourneyStop.journey_id == journey.id)
            .order_by(JourneyStop.stop_sequence.desc().nulls_last())
            .limit(2)
        )
        result = await session.execute(last_two_stmt)
        last_two = result.scalars().all()

        if len(last_two) < 2:
            return

        terminal_stop = last_two[0]
        penultimate_stop = last_two[1]

        if (
            terminal_stop.stop_sequence is None
            or penultimate_stop.stop_sequence is None
        ):
            # Positional terminal/penultimate detection can't be trusted while
            # unsequenced placeholder rows remain (same conservative posture
            # as utils/train.terminal_stop_index).
            return

        if not (
            penultimate_stop.has_departed_station
            and penultimate_stop.departure_source == "api_explicit"
            and self._terminal_arrival_due(terminal_stop)
        ):
            return

        # Penultimate stop departed and terminal arrival is due.
        journey.is_completed = True

        terminal_arrival, arrival_source = self._terminal_arrival_reference(
            terminal_stop
        )
        if terminal_arrival:
            journey.actual_arrival = terminal_arrival
            if terminal_stop.actual_arrival is None:
                terminal_stop.actual_arrival = terminal_arrival
                terminal_stop.arrival_source = arrival_source

        logger.info(
            "journey_completed_on_expiry",
            train_id=journey.train_id,
            journey_id=journey.id,
            terminal_arrival_source=terminal_stop.arrival_source,
        )

        # Run full analysis on completed journey
        transit_analyzer = TransitAnalyzer()
        await transit_analyzer.analyze_journey(session, journey)

    async def check_journey_completion(
        self,
        session: AsyncSession,
        journey: TrainJourney,
        stops_data: list[NJTransitStopData],
    ) -> None:
        """Check if journey is completed or cancelled.

        Args:
            session: Database session
            journey: Journey record
            stops_data: List of stop data
        """
        if not stops_data:
            return

        # Check if journey is completed by examining stop departure status.
        # Uses the inferred departure status from the three-tier logic:
        # 1. api_explicit: DEPARTED="YES" from API
        # 2. sequential_inference: earlier stops have departed
        # 3. time_inference: >5 minutes past scheduled time
        #
        # Terminal stops (e.g., NY Penn) almost never get DEPARTED="YES" from
        # the NJT API, and sequential_inference can't fire (nothing after them).
        # So we also check if the penultimate stop has departed *via
        # api_explicit* and the terminal arrival time is due.
        #
        # The penultimate check MUST require `api_explicit` and reject
        # `time_inference` / `sequential_inference`. Time_inference fires
        # 5 minutes after the penultimate's scheduled departure passes,
        # which on a delayed train still inbound to that stop will
        # falsely flip the penultimate to "departed" while the train has
        # 10–20 minutes of trip remaining. (Sequential_inference for the
        # penultimate would require the terminal itself to have departed,
        # and the terminal can only get `time_inference` for NJT — same
        # unreliable signal cascading.) See premature-completion of NJT
        # train 3918 on 2026-05-08 for the production failure mode this
        # guards against: penultimate (SE) was time_inferenced while the
        # train was at NP, and the user's Live Activity ended ~17 min
        # before the train actually reached NY Penn.

        # Get the last stop from the database (by max stop_sequence, not len)
        last_stop_stmt = (
            select(JourneyStop)
            .where(JourneyStop.journey_id == journey.id)
            .order_by(JourneyStop.stop_sequence.desc())
            .limit(1)
        )
        result = await session.execute(last_stop_stmt)
        last_stop_db = result.scalar_one_or_none()

        if not last_stop_db:
            return

        # The caller passes raw NJT API order here, while update_journey_stops
        # sorts only a local copy before sequencing. Match the authoritative
        # DB terminal by station code so a misordered non-terminal row cannot
        # supply the terminal ETA or terminal cancellation status.
        last_stop_api = next(
            (
                stop
                for stop in stops_data
                if stop.STATION_2CHAR == last_stop_db.station_code
            ),
            None,
        )

        # Terminal stop departed directly (rare for NJT terminals, but possible).
        # Still require the terminal arrival time to be due so time-inferred
        # terminal departures cannot complete a delayed or still-en-route trip.
        terminal_reached = (
            last_stop_db.has_departed_station
            and self._terminal_arrival_due(last_stop_db, last_stop_api)
        )

        # If not, check if the penultimate stop has departed.
        # Use ORDER BY desc with offset to handle non-contiguous sequences
        # (e.g., after phantom stop deletion: 0, 1, 3).
        if (
            not terminal_reached
            and last_stop_db.stop_sequence is not None
            and last_stop_db.stop_sequence > 0
        ):
            penultimate_stmt = (
                select(JourneyStop)
                .where(
                    and_(
                        JourneyStop.journey_id == journey.id,
                        JourneyStop.stop_sequence < last_stop_db.stop_sequence,
                    )
                )
                .order_by(JourneyStop.stop_sequence.desc())
                .limit(1)
            )
            result = await session.execute(penultimate_stmt)
            penultimate_stop = result.scalar_one_or_none()
            if (
                penultimate_stop
                and penultimate_stop.has_departed_station
                and penultimate_stop.departure_source == "api_explicit"
                and self._terminal_arrival_due(last_stop_db, last_stop_api)
            ):
                terminal_reached = True

        if terminal_reached:
            journey.is_completed = True

            # Set actual arrival from the current terminal estimate when
            # available, otherwise from the conservative stored fallback.
            arrival_time, arrival_source = self._terminal_arrival_reference(
                last_stop_db, last_stop_api
            )
            if arrival_time:
                journey.actual_arrival = arrival_time

                # Also set actual_arrival on the terminal stop itself.
                # Terminal stops never get DEPARTED="YES" from the NJT API,
                # so their departure_source is always "time_inference", which
                # prevents the normal actual_arrival logic from writing it.
                # Setting it here ensures route history stats can compute
                # on-time percentage at terminal destinations.
                if last_stop_db.actual_arrival is None:
                    last_stop_db.actual_arrival = arrival_time
                    last_stop_db.arrival_source = arrival_source

            logger.info(
                "journey_completed",
                train_id=journey.train_id,
                arrival_time=(
                    journey.actual_arrival.isoformat()
                    if journey.actual_arrival
                    else "unknown"
                ),
                departure_source=last_stop_db.departure_source,  # Log how we determined completion
            )

            # Run full analysis on completed journey (dwell times, progress, etc.)
            transit_analyzer = TransitAnalyzer()
            await transit_analyzer.analyze_journey(session, journey)
            logger.info(
                "completed_journey_analyzed",
                train_id=journey.train_id,
                journey_id=journey.id,
            )

        # A journey is cancelled if NJT marks every stop cancelled (train never
        # ran) OR the terminal stop is cancelled (train didn't complete its
        # journey). The second rule catches mid-journey cancellations where
        # the train left its origin before being annulled — origin stop then
        # reads "ON TIME" while every stop afterwards is "CANCELLED".
        # Observed on train #3930 on 2026-04-16. The rule itself lives in
        # utils/train.njt_cancellation_reason so every path that sees NJT
        # STOP_STATUS values applies the same one (issue #1670).
        #
        # The terminal is passed explicitly rather than left to the helper's
        # last-element default: stops_data is in raw NJT order, which is not
        # reliable, so the terminal status must come from last_stop_api —
        # resolved above by matching the authoritative DB terminal by station
        # code (same reason _terminal_arrival_due uses it).
        cancellation_reason = njt_cancellation_reason(
            [stop.STOP_STATUS for stop in stops_data],
            terminal_cancelled=(
                last_stop_api is not None
                and is_njt_stop_cancelled(last_stop_api.STOP_STATUS)
            ),
        )

        if cancellation_reason:
            journey.is_cancelled = True
            journey.cancellation_reason = cancellation_reason
            logger.info(
                "journey_cancelled",
                train_id=journey.train_id,
                cancelled_stops=sum(
                    1 for stop in stops_data if is_njt_stop_cancelled(stop.STOP_STATUS)
                ),
                total_stops=len(stops_data),
            )

        # Keep journey.actual_departure consistent with the first departed
        # stop's actual_departure. This used to be write-once
        # (`if not journey.actual_departure`), which preserved a corrupt
        # journey-level copy forever after the stop-level value was
        # guarded/repaired (issue #1768) — and that copy is served directly
        # by /api/v2/trains/{id} and /share. Syncing every cycle also clears
        # the journey value when the stop's has been repaired to NULL.
        first_departed_stmt = (
            select(JourneyStop)
            .where(
                and_(
                    JourneyStop.journey_id == journey.id,
                    JourneyStop.has_departed_station.is_(True),
                )
            )
            .order_by(JourneyStop.stop_sequence)
            .limit(1)
        )
        first_departed_stop = await session.scalar(first_departed_stmt)

        if (
            first_departed_stop is not None
            and journey.actual_departure != first_departed_stop.actual_departure
        ):
            logger.debug(
                "set_journey_actual_departure",
                train_id=journey.train_id,
                departure_time=(
                    first_departed_stop.actual_departure.isoformat()
                    if first_departed_stop.actual_departure
                    else None
                ),
                previous=(
                    journey.actual_departure.isoformat()
                    if journey.actual_departure
                    else None
                ),
                station_code=first_departed_stop.station_code,
            )
            journey.actual_departure = first_departed_stop.actual_departure

    def _is_monitored_station(self, station_code: str) -> bool:
        """Check if station is monitored for departure board data.

        Args:
            station_code: Two-character station code

        Returns:
            True if station is in our monitored stations list
        """
        return station_code in ["NY", "NP", "TR", "LB", "PL", "DN", "JA", "HB", "RA"]

    def _is_departing_within_minutes(
        self, scheduled_departure_str: str, minutes: int
    ) -> bool:
        """Check if train departs within specified minutes from now.

        Args:
            scheduled_departure_str: Scheduled departure time in NJT format
            minutes: Number of minutes to check within

        Returns:
            True if train departs within the specified time window
        """
        try:
            scheduled_time = parse_njt_time(scheduled_departure_str)
            now = now_et()
            time_until_departure = (scheduled_time - now).total_seconds() / 60
            return 0 <= time_until_departure <= minutes
        except Exception:
            # If we can't parse the time, skip enhancement for safety
            return False

    def _apply_departure_board_data(
        self, stop: NJTransitStopData, train_entry: dict[str, Any]
    ) -> None:
        """Apply real-time departure board data to a stop.

        Args:
            stop: Stop data to enhance
            train_entry: Train entry from departure board
        """
        # Update track if available in departure board
        if "TRACK" in train_entry and train_entry["TRACK"]:
            sanitized_track = sanitize_track(train_entry["TRACK"])
            if sanitized_track:
                stop.TRACK = sanitized_track
                logger.debug(
                    "enhanced_stop_with_departure_board_track",
                    station=stop.STATION_2CHAR,
                    track=stop.TRACK,
                )

        # Could add other fields here if needed in the future
        # e.g., real-time status, departure time updates, etc.

    async def enhance_with_departure_board_data(
        self, journey: TrainJourney, train_data: NJTransitTrainData
    ) -> None:
        """Enhance train data with real-time departure board info for origin station.

        Args:
            journey: Journey record
            train_data: Train data from getTrainStopList to enhance
        """
        # Only proceed if origin is monitored and train hasn't departed
        if not journey.origin_station_code or not self._is_monitored_station(
            journey.origin_station_code
        ):
            return

        if train_data.STOPS and train_data.STOPS[0].DEPARTED == "YES":
            return  # Already departed from origin

        # Only enhance if train is departing within 15 minutes
        if train_data.STOPS and train_data.STOPS[0].DEP_TIME:
            if not self._is_departing_within_minutes(train_data.STOPS[0].DEP_TIME, 15):
                return  # Not departing soon enough to need real-time data

        try:
            # Get departure board for origin station
            schedule_response = await self.njt_client.get_train_schedule_with_stops(
                journey.origin_station_code or ""
            )
            departure_board = schedule_response.get("ITEMS") or []

            # Find our train in the departure board
            for train_entry in departure_board:
                if train_entry.get("TRAIN_ID") == journey.train_id:
                    # Enhance origin stop with real-time data
                    self._apply_departure_board_data(train_data.STOPS[0], train_entry)
                    logger.debug(
                        "enhanced_train_with_departure_board_data",
                        train_id=journey.train_id,
                        origin_station=journey.origin_station_code,
                    )
                    break

        except Exception as e:
            # Log but don't fail - departure board enhancement is optional
            logger.debug(
                "departure_board_enhancement_failed",
                train_id=journey.train_id,
                origin_station=journey.origin_station_code,
                error=str(e),
            )
