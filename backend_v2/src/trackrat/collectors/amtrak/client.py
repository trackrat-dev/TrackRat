"""
Amtrak API client for TrackRat V2.

Handles communication with the Amtrak API (https://api-v3.amtraker.com).
"""

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from typing import Self

import httpx
from structlog import get_logger

from trackrat.collectors.base import BaseClient
from trackrat.models.api import AmtrakTrainData
from trackrat.utils.metrics import track_api_call
from trackrat.utils.sanitize import bounded_text

logger = get_logger(__name__)

# A Pydantic ValidationError over a malformed train payload stringifies to a
# multi-line report that echoes the input, once per bad train.
AMTRAK_PARSE_ERROR_MAX_CHARS = 500


class AmtrakEmptyFeedError(Exception):
    """Raised when Amtraker returns an empty payload or zero Amtrak trains.

    Amtraker's /v3/trains endpoint serves Amtrak nationwide 24/7 alongside VIA
    Rail and Brightline. An empty body or a response containing only
    VIA/Brightline rows indicates Amtraker's Amtrak scraper returned no data —
    not that every Amtrak train vanished simultaneously (issue #2127).
    """


class AmtrakClient(BaseClient):
    """Client for interacting with the Amtrak API."""

    def __init__(self, timeout: float = 30.0):
        """Initialize the Amtrak client.

        Args:
            timeout: Request timeout in seconds
        """
        # Don't set base_url in init anymore - will build URL with date
        self.timeout = timeout
        self._session: httpx.AsyncClient | None = None

        # Simple in-memory cache
        self._cache: dict[str, Any] = {}
        self._cache_time: datetime | None = None
        self._cache_ttl = 30  # 30 second cache TTL

    @property
    def session(self) -> httpx.AsyncClient:
        """Get or create the HTTP session."""
        if self._session is None:
            self._session = httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout),
                headers={
                    "User-Agent": "TrackRat-V2/1.0",
                    "Accept": "application/json",
                },
            )
        return self._session

    async def __aenter__(self) -> "Self":
        """Async context manager entry."""
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """Async context manager exit."""
        await self.close()

    async def close(self) -> None:
        """Close the HTTP session."""
        if self._session:
            await self._session.aclose()
            self._session = None

    async def get_train_data(
        self, *args: Any, **kwargs: Any
    ) -> dict[str, list[AmtrakTrainData]]:
        """Get all train data from Amtrak API.

        This method satisfies the BaseClient interface.

        Returns:
            Dictionary mapping train numbers to lists of train data
        """
        return await self.get_all_trains()  # type: ignore[no-any-return]

    @track_api_call(api_name="amtrak", endpoint="all_trains")
    async def get_all_trains(self) -> dict[str, list[AmtrakTrainData]]:
        """Fetch all active Amtrak-operated trains from Amtraker API.

        Uses the dateless API endpoint which returns all currently active trains.
        The dated API endpoint has been unreliable, returning empty data even when
        trains are running. Non-Amtrak providers (VIA Rail, Brightline) are
        filtered out.

        Returns:
            Dictionary mapping train numbers to lists of Amtrak train data

        Raises:
            AmtrakEmptyFeedError: When Amtraker returns an empty payload or zero
                Amtrak-operated trains.
        """
        # Check cache first
        if self._is_cache_valid():
            logger.debug("returning_cached_amtrak_data")
            return self._cache

        # Use dateless API which reliably returns all active trains
        url = "https://api-v3.amtraker.com/v3/trains"

        raw_data = None

        try:
            logger.info("fetching_amtrak_trains", url=url)

            response = await self.session.get(url)
            response.raise_for_status()

            raw_data = response.json()

        except Exception as e:
            # A bare str(e) is empty for an argless httpx.ReadTimeout, which
            # left this entry with no diagnostic content at all beyond the URL
            # — it did not even name the exception class (issue #1725).
            logger.error(
                "amtrak_api_failed",
                error=str(e) or repr(e),
                error_type=type(e).__name__,
                url=url,
            )
            raise

        # Parse the response into our models
        if not isinstance(raw_data, dict) or not raw_data:
            logger.error(
                "no_amtrak_data_received",
                reason="empty_payload",
                payload_type=type(raw_data).__name__,
            )
            raise AmtrakEmptyFeedError("Amtraker API returned an empty payload")

        parsed_data: dict[str, list[AmtrakTrainData]] = {}
        non_amtrak_count = 0
        parse_error_count = 0

        for train_num, train_list in raw_data.items():
            if not isinstance(train_list, list):
                continue

            parsed_trains = []
            for train_dict in train_list:
                # Amtraker mixes VIA Rail and Brightline into /v3/trains.
                # Filter them out before validation so they never mask an empty
                # Amtrak scrape or collide with Amtrak train numbers (#2127).
                if (
                    isinstance(train_dict, dict)
                    and train_dict.get("provider", "Amtrak") != "Amtrak"
                ):
                    non_amtrak_count += 1
                    continue

                try:
                    train = AmtrakTrainData(**train_dict)
                    parsed_trains.append(train)
                except Exception as e:
                    parse_error_count += 1
                    # Pydantic ValidationError stringifies to a multi-line
                    # report that echoes the offending payload, so bound it
                    # the same way the upstream error bodies are (issue #1725).
                    logger.warning(
                        "failed_to_parse_train",
                        train_num=train_num,
                        error=bounded_text(
                            str(e) or repr(e), AMTRAK_PARSE_ERROR_MAX_CHARS
                        ),
                        error_type=type(e).__name__,
                    )
                    continue

            if parsed_trains:
                parsed_data[train_num] = parsed_trains

        if not parsed_data:
            logger.error(
                "no_amtrak_data_received",
                reason="no_amtrak_trains",
                raw_keys=len(raw_data),
                non_amtrak_count=non_amtrak_count,
                parse_error_count=parse_error_count,
            )
            raise AmtrakEmptyFeedError(
                f"Amtraker payload contained 0 Amtrak trains "
                f"(non_amtrak={non_amtrak_count}, parse_errors={parse_error_count})"
            )

        # Update cache
        self._cache = parsed_data
        self._cache_time = datetime.now()

        logger.info(
            "amtrak_data_fetched",
            train_count=len(parsed_data),
            total_instances=sum(len(trains) for trains in parsed_data.values()),
        )

        return parsed_data

    def _is_cache_valid(self) -> bool:
        """Check if the cache is still valid.

        Returns:
            True if cache exists and is not expired
        """
        if not self._cache or not self._cache_time:
            return False

        age = datetime.now() - self._cache_time
        return age < timedelta(seconds=self._cache_ttl)

    def get_train_by_id(self, train_id: str) -> AmtrakTrainData | None:
        """Get a specific train by its ID from cached data.

        Args:
            train_id: Amtrak train ID (e.g., "2150-4")

        Returns:
            Train data if found, None otherwise
        """
        if not self._is_cache_valid():
            return None

        for train_list in self._cache.values():
            for train in train_list:
                if train.trainID == train_id:
                    return train  # type: ignore[no-any-return]

        return None

    def clear_cache(self) -> None:
        """Clear the internal cache."""
        self._cache.clear()
        self._cache_time = None
        logger.debug("amtrak_cache_cleared")
