"""
NJ Transit API client for TrackRat V2.

Handles all communication with NJ Transit's rail data API.
"""

import time
from datetime import datetime, timedelta
from typing import Any

import httpx
from structlog import get_logger

from trackrat.models.api import NJTransitTrainData
from trackrat.settings import Settings, get_settings
from trackrat.utils.metrics import track_api_call
from trackrat.utils.sanitize import bounded_text
from trackrat.utils.time import ET, now_et

logger = get_logger(__name__)

# NJT returns HTML error pages (Cloudflare-style 409s) on some failures, and
# the body was previously interpolated whole into the raised error message.
NJT_ERROR_BODY_MAX_CHARS = 500
NJT_REQUIRED_TRAIN_FIELDS = ("TRAIN_ID", "LINECODE", "BACKCOLOR", "DESTINATION")

# Upstream-5xx cooldown (issue #2007). During an NJT outage every queued
# collect_journey job still made its call, because a 5xx fails fast and frees
# its semaphore permit. After NJT_5XX_TRIP_COUNT 5xx responses within
# NJT_5XX_WINDOW_SECONDS, with no success in between, calls are short-circuited
# for NJT_5XX_COOLDOWN_SECONDS. Module-level rather than per-instance because
# the scheduler, the JIT refresh, the train API and the alert collector each
# build their own client, and the cooldown has to cover all of their traffic.
NJT_5XX_TRIP_COUNT = 5
NJT_5XX_WINDOW_SECONDS = 30.0
NJT_5XX_COOLDOWN_SECONDS = 60.0
_njt_recent_5xx_times: list[float] = []
_njt_cooldown_until: float | None = None

# Daily-quota latch (issue #2192). NJT answers an exhausted endpoint with HTTP
# 500 and this marker in the body, e.g. {"errorMessage":"Daily usage
# limit:40000. Your current daily usage: 40001"}, until its counter resets at
# midnight ET. That is not an outage: counting it toward the 5xx cooldown kept
# re-tripping a process-wide cooldown all day, which also blocked
# getTrainSchedule — the station-board call that carries tracks — though only
# getTrainStopList had run out. So the exhausted endpoint alone is skipped
# until the next ET midnight, and the response never counts as a 5xx.
NJT_DAILY_QUOTA_MARKER = "Daily usage limit"
# Within the first 65 minutes after ET midnight (covering NTP/reset-job skew at
# midnight ET as well as a fixed-EST 01:00 EDT reset during DST), probe again
# after 5 minutes instead of latching for the entire new day on a residual
# prior-day counter.
NJT_QUOTA_MIDNIGHT_GRACE_MINUTES = 65
NJT_QUOTA_MIDNIGHT_PROBE_MINUTES = 5
_njt_quota_exhausted_until: dict[str, datetime] = {}


def _next_et_midnight(moment: datetime) -> datetime:
    """The first ET midnight after ``moment``, when NJT's daily counters reset."""
    next_day = moment.astimezone(ET).date() + timedelta(days=1)
    return ET.localize(datetime.combine(next_day, datetime.min.time()))


def _quota_reset_at(moment: datetime) -> datetime:
    """Compute latch expiry for a quota error observed at ``moment``."""
    eastern = moment.astimezone(ET)
    day_start = ET.localize(datetime.combine(eastern.date(), datetime.min.time()))
    if eastern - day_start < timedelta(minutes=NJT_QUOTA_MIDNIGHT_GRACE_MINUTES):
        return eastern + timedelta(minutes=NJT_QUOTA_MIDNIGHT_PROBE_MINUTES)
    return _next_et_midnight(eastern)


def _latch_njt_daily_quota(endpoint: str, body_preview: str) -> None:
    """Latch ``endpoint`` until its quota reset deadline and log once."""
    if endpoint not in _njt_quota_exhausted_until:
        reset_at = _quota_reset_at(now_et())
        _njt_quota_exhausted_until[endpoint] = reset_at
        logger.error(
            "njt_daily_quota_exhausted",
            endpoint=endpoint,
            reset_at=reset_at.isoformat(),
            body_preview=body_preview,
        )


def is_njt_quota_exhausted(endpoint: str) -> bool:
    """Return True while ``endpoint`` is latched for daily-quota exhaustion."""
    quota_reset_at = _njt_quota_exhausted_until.get(endpoint)
    return quota_reset_at is not None and now_et() < quota_reset_at


def get_njt_quota_status() -> dict[str, datetime]:
    """Endpoints currently latched for daily-quota exhaustion, with reset times.

    Expired entries are only deleted lazily on the endpoint's next request, so
    they are filtered here rather than trusted (issue #2195).
    """
    now = now_et()
    return {
        endpoint: reset_at
        for endpoint, reset_at in _njt_quota_exhausted_until.items()
        if now < reset_at
    }


def njt_upstream_cooldown_remaining_seconds() -> float:
    """Seconds until the upstream-5xx cooldown ends; 0.0 when none is active.

    For callers that would rather wait than be short-circuited, such as the
    nightly stop-list sweep (collectors/njt/schedule.py).
    """
    if _njt_cooldown_until is None:
        return 0.0
    return max(0.0, _njt_cooldown_until - time.monotonic())


def _has_explicit_null_train_fields(response: dict[str, Any]) -> bool:
    """Return whether NJT supplied every required train field explicitly null."""
    return all(
        field in response and response[field] is None
        for field in NJT_REQUIRED_TRAIN_FIELDS
    )


class NJTransitAPIError(Exception):
    """Exception raised when NJ Transit API calls fail."""

    pass


class NJTransitCooldownError(NJTransitAPIError):
    """Raised without calling NJT while the upstream-5xx cooldown is active.

    Callers handle it as the base upstream error (stamp, no strike); the
    subclass exists so upstream_api_requests records it as status="cooldown"
    rather than "error", since NJT was never called.
    """

    pass


class NJTransitQuotaExhaustedError(NJTransitCooldownError):
    """Raised without calling NJT while an endpoint's daily quota is spent.

    A cooldown subclass, so callers and ``upstream_api_requests`` treat it as
    a skip (no strike, freshness stamped, status="cooldown").
    """

    pass


class TrainNotFoundError(NJTransitAPIError):
    """Exception raised when train data is not available from NJ Transit API."""

    pass


class NJTransitNullDataError(NJTransitAPIError):
    """Exception raised when NJ Transit API returns a response with all key fields null.

    The train still appears on departure boards but the detail API has no data
    for it. Unlike TrainNotFoundError, this must NOT count toward the expiry
    threshold — the train is still running, so expiring it would erase a live
    journey over a gap in NJT's detail coverage.

    Not transient, despite how this read until issue #1725. Production evidence
    over seven nightly runs: the set of train numbers that fail is identical
    from one night to the next (116 trains failed on all five nights of
    2026-07-27..07-31), and individual trains return null 113-162 times in a
    single day. A retry — immediate or after a backoff — re-asks a question
    NJT has no answer to. The observed pattern is coverage, not flakiness:
    NJT publishes stop lists for a subset of train numbers, and the subset
    turns over wholesale at a timetable change (2026-08-01 shared exactly one
    failing train with the night before, and failed 80% of its trains).

    Callers should therefore treat this as "upstream has no detail for this
    train right now" and account for it separately from a genuine failure,
    rather than retrying or counting it as an error.
    """

    pass


class NJTransitClient:
    """Async client for NJ Transit rail data API."""

    def __init__(self, settings: Settings | None = None) -> None:
        """Initialize the client."""
        self.settings: Settings | None = settings or get_settings()
        self.base_url = self.settings.njt_api_url.rstrip("/")
        self.token = self.settings.njt_api_token
        self._init_http_client()

    def _init_http_client(self) -> None:
        """Create long-lived HTTP client with connection pooling and retries."""
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0),
            follow_redirects=True,
            transport=httpx.AsyncHTTPTransport(
                retries=3,  # Built-in retry handling
                verify=True,
            ),
            limits=httpx.Limits(
                max_keepalive_connections=10,
                max_connections=20,
            ),
        )

    @classmethod
    def from_token(
        cls, token: str, base_url: str = "https://raildata.njtransit.com/api"
    ) -> "NJTransitClient":
        """Create a lightweight client without requiring full backend Settings.

        Useful for standalone scripts that only need the NJT API.
        """
        instance = object.__new__(cls)
        instance.settings = None
        instance.base_url = base_url
        instance.token = token
        instance._init_http_client()
        return instance

    async def close(self) -> None:
        """Close the HTTP client."""
        if self._client:
            await self._client.aclose()

    async def __aenter__(self) -> "NJTransitClient":
        """Async context manager entry."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object | None,
    ) -> None:
        """Async context manager exit."""
        await self.close()

    async def _make_request(
        self, endpoint: str, data: dict[str, Any]
    ) -> dict[str, Any]:
        """Make a request to the NJ Transit API.

        Args:
            endpoint: API endpoint path
            data: Form data to send

        Returns:
            JSON response data

        Raises:
            NJTransitAPIError: If the request fails.
            NJTransitCooldownError: Without calling NJT while the upstream-5xx
                cooldown is active. Callers handle it through the base class,
                as a no-strike upstream error that still advances the
                freshness clock.
            NJTransitQuotaExhaustedError: Without calling NJT while this
                endpoint's daily quota is spent (until the next ET midnight).
        """
        global _njt_cooldown_until
        quota_reset_at = _njt_quota_exhausted_until.get(endpoint)
        if quota_reset_at is not None:
            if now_et() < quota_reset_at:
                raise NJTransitQuotaExhaustedError(
                    f"Skipped {endpoint}: NJT daily usage limit reached until "
                    f"{quota_reset_at.isoformat()}"
                )
            del _njt_quota_exhausted_until[endpoint]
            logger.info("njt_daily_quota_reset", endpoint=endpoint)

        if _njt_cooldown_until is not None:
            if time.monotonic() < _njt_cooldown_until:
                raise NJTransitCooldownError(
                    f"Skipped {endpoint}: NJT upstream-5xx cooldown active"
                )
            _njt_cooldown_until = None
            logger.info("njt_upstream_cooldown_ended", endpoint=endpoint)

        url = f"{self.base_url}/{endpoint}"
        data["token"] = self.token

        try:
            logger.debug(
                "making_njt_api_request",
                endpoint=endpoint,
                data_keys=list(data.keys()),
            )

            response = await self._client.post(
                url, data=data, headers={"accept": "application/json"}
            )

            response.raise_for_status()

            # NJ Transit API returns JSON
            result = response.json()

        except httpx.HTTPStatusError as e:
            # NJT answers some failures with a Cloudflare-style HTML page
            # rather than JSON. Interpolating the body whole put tens of KB
            # into the exception message, which then reached the logs once per
            # train via the nightly stop-list sweep (issue #1725).
            body = bounded_text(e.response.text, NJT_ERROR_BODY_MAX_CHARS)
            logger.error(
                "njt_api_http_error",
                endpoint=endpoint,
                status_code=e.response.status_code,
                error=str(e) or repr(e),
                error_type=type(e).__name__,
                body_preview=body,
            )
            if NJT_DAILY_QUOTA_MARKER in e.response.text:
                _latch_njt_daily_quota(endpoint, body)
            # Responses still in flight when the cooldown opened don't count
            # toward the next one, so it opens (and logs) once per outage.
            elif e.response.status_code >= 500 and _njt_cooldown_until is None:
                now = time.monotonic()
                _njt_recent_5xx_times[:] = [
                    t
                    for t in _njt_recent_5xx_times
                    if now - t <= NJT_5XX_WINDOW_SECONDS
                ] + [now]
                if len(_njt_recent_5xx_times) >= NJT_5XX_TRIP_COUNT:
                    _njt_cooldown_until = now + NJT_5XX_COOLDOWN_SECONDS
                    _njt_recent_5xx_times.clear()
                    logger.warning(
                        "njt_upstream_cooldown_started",
                        endpoint=endpoint,
                        status_code=e.response.status_code,
                        trip_count=NJT_5XX_TRIP_COUNT,
                        window_seconds=NJT_5XX_WINDOW_SECONDS,
                        cooldown_seconds=NJT_5XX_COOLDOWN_SECONDS,
                    )
            raise NJTransitAPIError(
                f"HTTP {e.response.status_code} from {endpoint}: {body}"
            ) from e

        except Exception as e:
            # str(e) is empty for an argless exception — httpx.ReadTimeout() is
            # the common one here — which produced a bare `error=` in the logs
            # and a message ending in a colon that propagated to every
            # downstream `error=str(e)` (issue #1725).
            detail = str(e) or repr(e)
            logger.error(
                "njt_api_request_failed",
                endpoint=endpoint,
                error=detail,
                error_type=type(e).__name__,
            )
            raise NJTransitAPIError(f"Failed to call {endpoint}: {detail}") from e

        if (
            isinstance(result, dict)
            and isinstance(result.get("errorMessage"), str)
            and NJT_DAILY_QUOTA_MARKER in result["errorMessage"]
        ):
            body = bounded_text(result["errorMessage"], NJT_ERROR_BODY_MAX_CHARS)
            _latch_njt_daily_quota(endpoint, body)
            raise NJTransitAPIError(f"HTTP 200 from {endpoint}: {body}")

        _njt_recent_5xx_times.clear()

        logger.debug(
            "njt_api_request_success",
            endpoint=endpoint,
            response_size=len(response.text),
        )

        return result  # type: ignore[no-any-return]

    @track_api_call(
        api_name="njtransit",
        endpoint="train_schedule_with_stops",
        cooldown_exceptions=(NJTransitCooldownError,),
    )
    async def get_train_schedule_with_stops(self, station_code: str) -> dict[str, Any]:
        """Get train schedule for a station WITH embedded stop data.

        This uses getTrainSchedule (not getTrainSchedule19Rec) which includes
        a STOPS array for each train with complete journey information.

        Args:
            station_code: Two-character station code (e.g., "NY", "NP")

        Returns:
            Full response dict with ITEMS containing trains with STOPS data
        """
        logger.info(
            "API QUERY: getting train schedule with embedded stops using getTrainSchedule",
            station_code=station_code,
        )

        response = await self._make_request(
            "TrainData/getTrainSchedule", {"station": station_code}
        )

        # Handle None/empty response (some low-traffic stations have no trains at times)
        if response is None:
            logger.debug(
                "train_schedule_empty_response",
                station_code=station_code,
            )
            return {"ITEMS": []}

        # Log response structure for debugging
        logger.debug(
            "train_schedule_with_stops_response",
            station_code=station_code,
            response_type=type(response).__name__,
            response_keys=list(response.keys()) if isinstance(response, dict) else None,
            items_count=(
                len(response.get("ITEMS") or []) if isinstance(response, dict) else None
            ),
        )

        # Log sample stop data if available
        if (
            isinstance(response, dict)
            and response.get("ITEMS")
            and len(response["ITEMS"]) > 0
            and "STOPS" in response["ITEMS"][0]
        ):
            sample_train = response["ITEMS"][0]
            stops_count = len(sample_train.get("STOPS") or [])
            logger.debug(
                "train_schedule_stops_sample",
                station_code=station_code,
                train_id=sample_train.get("TRAIN_ID"),
                stops_count=stops_count,
                has_stops_data=stops_count > 0,
            )

        return response

    @track_api_call(
        api_name="njtransit",
        endpoint="train_stop_list",
        quiet_exceptions=(NJTransitNullDataError, TrainNotFoundError),
        cooldown_exceptions=(NJTransitCooldownError,),
    )
    async def get_train_stop_list(self, train_id: str) -> NJTransitTrainData:
        """Get detailed stop list for a specific train.

        This is the primary data collection method in V2.

        Args:
            train_id: Train ID (e.g., "3840")

        Returns:
            Parsed train data with all stops

        Raises:
            NJTransitAPIError: If the request fails or data is invalid
        """
        logger.info(
            "API QUERY: getting train stop list with getTrainStopList",
            train_id=train_id,
        )

        response = await self._make_request(
            "TrainData/getTrainStopList", {"train": train_id}
        )

        # Validate response is not None or empty
        if response is None:
            logger.warning(
                "train_not_found_none_response",
                train_id=train_id,
            )
            raise TrainNotFoundError(f"Train {train_id} not found - API returned None")

        if not isinstance(response, dict):
            logger.error(
                "invalid_response_type",
                train_id=train_id,
                response_type=type(response).__name__,
                response_content=str(response)[:200] if response else None,
            )
            raise NJTransitAPIError(
                f"Expected dict response for train {train_id}, got {type(response).__name__}"
            )

        # Check for empty response or missing required fields
        if not response:
            logger.warning(
                "train_not_found_empty_response",
                train_id=train_id,
            )
            raise TrainNotFoundError(
                f"Train {train_id} not found - API returned empty response"
            )

        # Check if all required fields are None — NJT has no detail for this
        # train. The train may still appear on departure boards
        # (getTrainSchedule) even though getTrainStopList returns null data.
        # Distinct from a genuine TrainNotFoundError and must NOT count toward
        # expiry. Persistent rather than transient — see NJTransitNullDataError.
        if _has_explicit_null_train_fields(response):
            logger.info(
                "train_null_data_response",
                train_id=train_id,
                response_keys=list(response.keys()),
            )
            raise NJTransitNullDataError(
                f"Train {train_id} - API returned null data "
                "(no upstream detail for this train)"
            )

        # Validate and parse response
        try:
            # The response should match our NJTransitTrainData model
            train_data = NJTransitTrainData(**response)

            logger.debug(
                "train_stop_list_retrieved",
                train_id=train_id,
                destination=train_data.DESTINATION,
                stops_count=len(train_data.STOPS),
            )

            return train_data

        except Exception as e:
            detail = str(e) or repr(e)
            logger.error(
                "failed_to_parse_train_data",
                train_id=train_id,
                error=detail,
                error_type=type(e).__name__,
                response_keys=(
                    list(response.keys()) if isinstance(response, dict) else None
                ),
                response_sample=(
                    dict(list(response.items())[:5])
                    if isinstance(response, dict)
                    else str(response)[:200]
                ),
            )
            raise NJTransitAPIError(f"Invalid train data format: {detail}") from e

    @track_api_call(
        api_name="njtransit",
        endpoint="station_messages",
        cooldown_exceptions=(NJTransitCooldownError,),
    )
    async def get_station_messages(
        self, station: str = "", line: str = ""
    ) -> list[dict[str, Any]]:
        """Get station/line service messages via getStationMSG.

        Args:
            station: Station code (e.g., "NP") or empty for all.
            line: Line code (e.g., "NE") or empty for all.

        Returns:
            List of message dicts with MSG_TYPE, MSG_TEXT, MSG_PUBDATE_UTC, etc.
            Empty list if no messages or API returns None/null.
        """
        logger.info(
            "API QUERY: getting station messages using getStationMSG",
            station=station or "ALL",
            line=line or "ALL",
        )

        response = await self._make_request(
            "TrainData/getStationMSG", {"station": station, "line": line}
        )

        # API returns None for bad token, [] for no messages
        if response is None:
            logger.warning("station_messages_null_response")
            return []

        if not isinstance(response, list):
            logger.warning(
                "station_messages_unexpected_type",
                response_type=type(response).__name__,
            )
            return []

        logger.info("station_messages_retrieved", count=len(response))
        return response

    @track_api_call(
        api_name="njtransit",
        endpoint="station_schedule",
        cooldown_exceptions=(NJTransitCooldownError,),
    )
    async def get_station_schedule(
        self, station_code: str | None = None, njt_only: bool = False
    ) -> list[dict[str, Any]]:
        """Get 27-hour schedule data for a station or all stations.

        This API has limited access (5 times per day) and should only be called
        once daily, ideally after 12:30 AM.

        Args:
            station_code: Two-character station code (e.g., "NY", "NP").
                         Pass None or empty string for all stations.
            njt_only: If True, return NJT trains only. If False, include Amtrak.

        Returns:
            List of station schedule dictionaries with train data

        Raises:
            NJTransitAPIError: If the request fails
        """
        logger.info(
            "API QUERY: getting station schedule using getStationSchedule",
            station_code=station_code or "ALL",
            njt_only=njt_only,
        )

        # Build request data
        data = {"NJTOnly": "true" if njt_only else "false"}
        if station_code:
            data["station"] = station_code
        else:
            # Empty string for all stations
            data["station"] = ""

        response = await self._make_request("TrainData/getStationSchedule", data)

        # The API returns a list of station dictionaries
        if not isinstance(response, list):
            logger.error(
                "invalid_schedule_response_type",
                response_type=type(response).__name__,
                station_code=station_code,
            )
            raise NJTransitAPIError(
                f"Expected list response for schedule, got {type(response).__name__}"
            )

        logger.info(
            "station_schedule_retrieved",
            station_count=len(response),
            station_code=station_code or "ALL",
        )

        return response
