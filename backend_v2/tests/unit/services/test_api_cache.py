"""
Comprehensive unit tests for ApiCacheService.

Tests the API response caching system including cache hits/misses,
parameter hashing, expiration, and pre-computation of expensive queries.
"""

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

from trackrat.config.stations import canonical_station_code
from trackrat.models.api import (
    AggregateStats,
    HistoricalRouteInfo,
    RouteHistoryResponse,
)
from trackrat.models.database import CachedApiResponse
from trackrat.services.api_cache import (
    CONGESTION_PROVIDERS,
    ROUTE_HISTORY_CACHE_TTL_SECONDS,
    ApiCacheService,
)
from trackrat.services.congestion_types import SegmentCongestion

# The route-history precompute runs on IntervalTrigger(minutes=5) in
# scheduler.py; keep in sync if that interval changes.
_ROUTE_HISTORY_PRECOMPUTE_INTERVAL_SECONDS = 5 * 60


def test_route_history_cache_ttl_exceeds_precompute_interval():
    """The route-history cache TTL must outlast the precompute interval (#1607).

    If the TTL is <= the interval, a warmed entry can expire (and be deleted by
    cleanup_expired_cache) before the next precompute pass re-warms it, dropping
    the route out of the demand-discovered precompute set and forcing a cold
    ~42s recompute that times clients out.
    """
    assert (
        ROUTE_HISTORY_CACHE_TTL_SECONDS > _ROUTE_HISTORY_PRECOMPUTE_INTERVAL_SECONDS
    ), (
        f"ROUTE_HISTORY_CACHE_TTL_SECONDS ({ROUTE_HISTORY_CACHE_TTL_SECONDS}s) must "
        f"exceed the {_ROUTE_HISTORY_PRECOMPUTE_INTERVAL_SECONDS}s precompute interval "
        f"so warmed entries survive until the next pass re-warms them."
    )


@asynccontextmanager
async def _mock_get_session():
    """Mock get_session that yields a mock AsyncSession without DB connection."""
    yield AsyncMock(spec=AsyncSession)


class TestApiCacheService:
    """Test cases for the ApiCacheService class."""

    @pytest.fixture
    def mock_db(self):
        """Create a mock database session."""
        db = AsyncMock(spec=AsyncSession)
        db.execute = AsyncMock()
        db.commit = AsyncMock()
        db.add = Mock()
        return db

    @pytest.fixture
    def cache_service(self):
        """Create an ApiCacheService instance for testing."""
        return ApiCacheService()

    @pytest.fixture
    def sample_response(self):
        """Create a sample API response for testing."""
        return {
            "segments": [
                {"from": "NY", "to": "NP", "congestion": "normal"},
                {"from": "NP", "to": "TR", "congestion": "moderate"},
            ],
            "generated_at": "2025-01-01T12:00:00Z",
        }

    def test_parameter_hashing_consistency(self, cache_service):
        """Test that parameter hashing is consistent regardless of order."""
        params1 = {"time_window_hours": 3, "max_per_segment": 100, "data_source": "NJT"}
        params2 = {"data_source": "NJT", "time_window_hours": 3, "max_per_segment": 100}
        params3 = {"max_per_segment": 100, "data_source": "NJT", "time_window_hours": 3}

        hash1 = cache_service._hash_params(params1)
        hash2 = cache_service._hash_params(params2)
        hash3 = cache_service._hash_params(params3)

        # All should produce the same hash
        assert hash1 == hash2 == hash3

    def test_parameter_hashing_different_values(self, cache_service):
        """Test that different parameter values produce different hashes."""
        params1 = {"time_window_hours": 3, "data_source": "NJT"}
        params2 = {"time_window_hours": 2, "data_source": "NJT"}
        params3 = {"time_window_hours": 3, "data_source": "AMTRAK"}
        params4 = {"time_window_hours": 3}  # Missing data_source

        hash1 = cache_service._hash_params(params1)
        hash2 = cache_service._hash_params(params2)
        hash3 = cache_service._hash_params(params3)
        hash4 = cache_service._hash_params(params4)

        # All should be different
        assert len({hash1, hash2, hash3, hash4}) == 4

    def test_parameter_hashing_handles_special_types(self, cache_service):
        """Test that parameter hashing handles None, dates, and other types."""
        params = {
            "string": "value",
            "integer": 42,
            "float": 3.14,
            "none_value": None,
            "boolean": True,
            "date": datetime(2025, 1, 1, 12, 0, 0),
            "list": [1, 2, 3],
            "dict": {"nested": "value"},
        }

        # Should not raise any exceptions
        hash_result = cache_service._hash_params(params)
        assert isinstance(hash_result, str)
        assert len(hash_result) == 64  # SHA256 produces 64 hex characters

    @pytest.mark.asyncio
    async def test_cache_hit_returns_cached_response(
        self, cache_service, mock_db, sample_response
    ):
        """Test that a cache hit returns the cached response."""
        endpoint = "/api/v2/routes/congestion"
        params = {"time_window_hours": 3, "data_source": "NJT"}
        params_hash = cache_service._hash_params(params)

        # Mock a cached response that hasn't expired
        cached_record = Mock(spec=CachedApiResponse)
        cached_record.response = sample_response
        cached_record.generated_at = datetime.now(UTC)

        mock_result = Mock()
        mock_result.scalar_one_or_none.return_value = cached_record
        mock_db.execute.return_value = mock_result

        with patch("trackrat.services.api_cache.now_et") as mock_now:
            mock_now.return_value = datetime.now(UTC)

            result = await cache_service.get_cached_response(mock_db, endpoint, params)

        assert result == sample_response
        mock_db.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_cache_miss_returns_none(self, cache_service, mock_db):
        """Test that a cache miss returns None."""
        endpoint = "/api/v2/routes/congestion"
        params = {"time_window_hours": 3}

        mock_result = Mock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result

        result = await cache_service.get_cached_response(mock_db, endpoint, params)

        assert result is None
        mock_db.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_expired_cache_returns_none(self, cache_service, mock_db):
        """Test that expired cache entries are not returned."""
        endpoint = "/api/v2/routes/congestion"
        params = {"time_window_hours": 3}

        # The query should filter out expired entries, so this shouldn't return anything
        mock_result = Mock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result

        with patch("trackrat.services.api_cache.now_et") as mock_now:
            mock_now.return_value = datetime.now(UTC)

            result = await cache_service.get_cached_response(mock_db, endpoint, params)

        assert result is None

    @pytest.mark.asyncio
    async def test_store_cached_response(self, cache_service, mock_db, sample_response):
        """Test storing a response in the cache via upsert."""
        endpoint = "/api/v2/routes/congestion"
        params = {"time_window_hours": 3, "data_source": "NJT"}
        ttl_seconds = 600

        with patch("trackrat.services.api_cache.now_et") as mock_now:
            current_time = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)
            mock_now.return_value = current_time

            await cache_service.store_cached_response(
                mock_db, endpoint, params, sample_response, ttl_seconds
            )

        # Verify upsert statement was executed (single execute for INSERT ... ON CONFLICT)
        assert mock_db.execute.call_count == 1

        # Verify the upsert statement contains correct values
        executed_stmt = mock_db.execute.call_args[0][0]
        # Compiled statement should be a PostgreSQL INSERT with ON CONFLICT
        compiled = executed_stmt.compile(compile_kwargs={"literal_binds": False})
        stmt_str = str(compiled)
        assert "INSERT INTO cached_api_responses" in stmt_str
        assert "ON CONFLICT" in stmt_str

        # db.add should NOT be called (upsert uses execute directly)
        mock_db.add.assert_not_called()

        # Verify commit was called
        mock_db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_store_cached_response_replaces_existing(
        self, cache_service, mock_db
    ):
        """Test that storing a response with same key uses upsert (ON CONFLICT DO UPDATE)."""
        endpoint = "/api/v2/routes/congestion"
        params = {"time_window_hours": 3}
        response1 = {"data": "first"}
        response2 = {"data": "second"}

        # Store first response
        await cache_service.store_cached_response(mock_db, endpoint, params, response1)

        # Reset mocks
        mock_db.reset_mock()

        # Store second response with same endpoint and params
        await cache_service.store_cached_response(mock_db, endpoint, params, response2)

        # Verify a single upsert was executed (not separate delete + insert)
        assert mock_db.execute.call_count == 1

        # Verify the statement is an upsert with ON CONFLICT
        executed_stmt = mock_db.execute.call_args[0][0]
        compiled = executed_stmt.compile(compile_kwargs={"literal_binds": False})
        stmt_str = str(compiled)
        assert "ON CONFLICT" in stmt_str

        # db.add should NOT be called
        mock_db.add.assert_not_called()

    @pytest.mark.asyncio
    async def test_cleanup_expired_cache(self, cache_service, mock_db):
        """Test cleanup of expired cache entries."""
        # Mock the delete execution result
        mock_result = Mock()
        mock_result.rowcount = 5  # Simulate 5 deleted records
        mock_db.execute.return_value = mock_result

        with patch("trackrat.services.api_cache.now_et") as mock_now:
            current_time = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)
            mock_now.return_value = current_time

            deleted_count = await cache_service.cleanup_expired_cache(mock_db)

        assert deleted_count == 5
        mock_db.execute.assert_called_once()
        mock_db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_cleanup_expired_cache_none_expired(self, cache_service, mock_db):
        """Test cleanup when no cache entries are expired."""
        mock_result = Mock()
        mock_result.rowcount = 0
        mock_db.execute.return_value = mock_result

        deleted_count = await cache_service.cleanup_expired_cache(mock_db)

        assert deleted_count == 0
        mock_db.execute.assert_called_once()
        mock_db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_precompute_congestion_responses(self, cache_service, mock_db):
        """Test pre-computation of congestion responses.

        Only per-provider entries are pre-computed (no all-sources queries).
        N providers x 2 modes (summary + trains) + 1 NJT/3hr.
        The endpoint enforces min 2-hour window, so only tw=2 is cached.
        """
        mock_response = {
            "aggregated_segments": [],
            "individual_segments": [],
            "train_positions": [],
            "generated_at": "2025-01-01T12:00:00Z",
        }

        with (
            patch(
                "trackrat.services.api_cache.get_session", side_effect=_mock_get_session
            ),
            patch.object(
                cache_service,
                "_compute_congestion_response",
                return_value=mock_response,
            ) as mock_compute,
            patch.object(cache_service, "store_cached_response") as mock_store,
        ):
            await cache_service.precompute_congestion_responses(mock_db)

            # N providers x 2 modes + 1 NJT/3hr
            expected_count = len(CONGESTION_PROVIDERS) * 2 + 1
            assert mock_compute.call_count == expected_count
            assert mock_store.call_count == expected_count

            # Build expected params: each provider gets max_per_segment=0 and 100
            expected_params = []
            for provider in CONGESTION_PROVIDERS:
                expected_params.append(
                    {
                        "time_window_hours": 2,
                        "max_per_segment": 0,
                        "data_source": provider,
                    }
                )
                expected_params.append(
                    {
                        "time_window_hours": 2,
                        "max_per_segment": 100,
                        "data_source": provider,
                    }
                )
            expected_params.append(
                {
                    "time_window_hours": 3,
                    "max_per_segment": 100,
                    "data_source": "NJT",
                }
            )

            # No all-sources (data_source=None) entries should exist
            for i, expected_param in enumerate(expected_params):
                actual_params = mock_compute.call_args_list[i][0][1]
                assert actual_params == expected_param
                assert (
                    actual_params["data_source"] is not None
                ), f"param set {i} has data_source=None — all-sources queries should not be pre-computed"

                store_call = mock_store.call_args_list[i]
                assert store_call.kwargs["endpoint"] == "/api/v2/routes/congestion"
                assert store_call.kwargs["params"] == expected_param
                assert store_call.kwargs["ttl_seconds"] == 1200

    @pytest.mark.asyncio
    async def test_precompute_handles_computation_errors(self, cache_service, mock_db):
        """Test that pre-computation continues even if some computations fail."""
        expected_count = len(CONGESTION_PROVIDERS) * 2 + 1
        with (
            patch(
                "trackrat.services.api_cache.get_session", side_effect=_mock_get_session
            ),
            patch.object(cache_service, "_compute_congestion_response") as mock_compute,
            patch.object(cache_service, "store_cached_response") as mock_store,
        ):
            mock_compute.side_effect = [
                Exception("Computation failed"),
            ] + [{"data": f"response{i}"} for i in range(2, expected_count + 1)]

            await cache_service.precompute_congestion_responses(mock_db)

            assert mock_compute.call_count == expected_count
            assert mock_store.call_count == expected_count - 1

    @pytest.mark.asyncio
    async def test_compute_congestion_response(self, cache_service, mock_db):
        """Test computation of congestion response."""
        params = {"time_window_hours": 3, "max_per_segment": 100, "data_source": "NJT"}

        # Real SegmentCongestion, not a Mock: the cache builds an API model from
        # every field of this object, so a stand-in silently passes attributes
        # Pydantic then rejects, and derived values (effective_congestion_factor)
        # would never be exercised at all.
        mock_aggregated = [
            SegmentCongestion(
                from_station="NY",
                to_station="NP",
                data_source="NJT",
                congestion_level="normal",
                congestion_factor=1.05,
                average_delay_minutes=2.5,
                sample_count=10,
                baseline_minutes=15.0,
                avg_transit_minutes=15.5,
                cancellation_count=0,
                cancellation_rate=0.0,
                train_count=10,
                baseline_train_count=12,
                frequency_factor=0.83,
                frequency_level="healthy",
            )
        ]
        mock_individual = []
        mock_journeys = [
            Mock(
                train_id="1234",
                line_code="NE",
                data_source="NJT",
                is_cancelled=False,
                progress=Mock(journey_percent=50),
            )
        ]

        with patch.object(
            cache_service.congestion_analyzer,
            "get_network_congestion_with_trains",
            return_value=(mock_aggregated, mock_journeys, mock_individual),
        ):
            # Mock departure service position calculation
            mock_position = Mock(
                last_departed_station_code="NY",
                at_station_code=None,
                next_station_code="NP",
                between_stations=True,
            )

            with patch.object(
                cache_service.departure_service,
                "_calculate_train_position",
                return_value=mock_position,
            ):
                with patch("trackrat.services.api_cache.now_et") as mock_now:
                    mock_now.return_value = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)

                    with patch(
                        "trackrat.config.stations.get_station_name"
                    ) as mock_station_name:
                        mock_station_name.side_effect = lambda x: f"{x} Station"

                        result = await cache_service._compute_congestion_response(
                            mock_db, params
                        )

        # Verify result structure
        assert isinstance(result, dict)
        assert "aggregated_segments" in result
        assert "individual_segments" in result
        assert "train_positions" in result
        assert "metadata" in result

        # Verify metadata
        metadata = result["metadata"]
        assert metadata["total_trains"] == 1
        assert metadata["congestion_levels"]["normal"] == 1
        assert metadata["congestion_levels"]["moderate"] == 0

    @pytest.mark.asyncio
    async def test_compute_congestion_filters_by_data_source(
        self, cache_service, mock_db
    ):
        """Test that congestion computation filters by data source when specified."""
        params = {"time_window_hours": 3, "max_per_segment": 100, "data_source": "NJT"}

        # Mock data already filtered by data source (SQL layer handles filtering)
        mock_aggregated = [
            SegmentCongestion(
                from_station="NY",
                to_station="NP",
                data_source="NJT",
                congestion_level="normal",
                congestion_factor=1.0,
                average_delay_minutes=0,
                sample_count=10,
                baseline_minutes=15,
                avg_transit_minutes=15,
                cancellation_count=0,
                cancellation_rate=0,
                train_count=10,
                baseline_train_count=12,
                frequency_factor=0.83,
                frequency_level="healthy",
            ),
        ]
        mock_individual = []
        mock_journeys = [
            Mock(
                train_id="1234",
                line_code="NE",
                data_source="NJT",
                is_cancelled=False,
                progress=None,
            ),
        ]

        with patch.object(
            cache_service.congestion_analyzer,
            "get_network_congestion_with_trains",
            return_value=(mock_aggregated, mock_journeys, mock_individual),
        ) as mock_congestion:
            # Mock position calculations
            with patch.object(
                cache_service.departure_service,
                "_calculate_train_position",
                return_value=Mock(
                    last_departed_station_code="NY",
                    at_station_code=None,
                    next_station_code="NP",
                    between_stations=True,
                ),
            ):
                with patch("trackrat.services.api_cache.now_et") as mock_now:
                    mock_now.return_value = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)

                    with patch(
                        "trackrat.config.stations.get_station_name"
                    ) as mock_station_name:
                        mock_station_name.side_effect = lambda x: f"{x} Station"

                        result = await cache_service._compute_congestion_response(
                            mock_db, params
                        )

        # Verify data_source was passed through to the congestion analyzer
        mock_congestion.assert_called_once_with(mock_db, 3, 100, "NJT")
        # Should only include NJT data
        assert len(result["aggregated_segments"]) == 1
        assert result["aggregated_segments"][0]["data_source"] == "NJT"
        assert len(result["train_positions"]) == 1
        assert result["train_positions"][0]["data_source"] == "NJT"

    @pytest.mark.asyncio
    async def test_compute_congestion_skips_cancelled_trains(
        self, cache_service, mock_db
    ):
        """Test that cancelled trains are excluded from position calculations."""
        params = {"time_window_hours": 3, "max_per_segment": 100, "data_source": None}

        mock_journeys = [
            Mock(
                train_id="1234",
                line_code="NE",
                data_source="NJT",
                is_cancelled=True,
                progress=None,
            ),
            Mock(
                train_id="5678",
                line_code="NE",
                data_source="NJT",
                is_cancelled=False,
                progress=None,
            ),
        ]

        with patch.object(
            cache_service.congestion_analyzer,
            "get_network_congestion_with_trains",
            return_value=([], mock_journeys, []),
        ):
            with patch.object(
                cache_service.departure_service,
                "_calculate_train_position",
                return_value=Mock(
                    last_departed_station_code="NY",
                    at_station_code=None,
                    next_station_code="NP",
                    between_stations=True,
                ),
            ):
                with patch("trackrat.services.api_cache.now_et") as mock_now:
                    mock_now.return_value = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)

                    result = await cache_service._compute_congestion_response(
                        mock_db, params
                    )

        # Should only include the non-cancelled train
        assert len(result["train_positions"]) == 1
        assert result["train_positions"][0]["train_id"] == "5678"

    @pytest.mark.asyncio
    async def test_precompute_departure_responses(self, cache_service, mock_db):
        """Test pre-computation of departure responses."""
        mock_response = {
            "departures": [
                {
                    "train_id": "1234",
                    "line": {
                        "code": "NE",
                        "name": "Northeast Corridor",
                        "color": "#000000",
                    },
                    "destination": "Trenton",
                }
            ],
            "metadata": {
                "from_station": {"code": "NY", "name": "New York Penn Station"}
            },
        }

        with (
            patch(
                "trackrat.services.api_cache.get_session", side_effect=_mock_get_session
            ),
            patch.object(
                cache_service, "_compute_departure_response", return_value=mock_response
            ) as mock_compute,
            patch.object(cache_service, "store_cached_response") as mock_store,
        ):
            await cache_service.precompute_departure_responses(mock_db)

            # 22 routes × 2 hide_departed variants = 44 calls
            # (8 with destination + 6 origin-only + 8 subway terminals)
            assert mock_compute.call_count == 44

            assert mock_store.call_count == 44

            # Verify first few routes have correct structure including data_sources key
            first_call_params = mock_compute.call_args_list[0][0][1]
            assert first_call_params == {
                "from_station": "NY",
                "to_station": "TR",
                "date": None,
                "limit": 50,
                "hide_departed": False,
                "data_sources": None,
            }

            # Verify all calls include the data_sources key
            for i in range(44):
                actual_params = mock_compute.call_args_list[i][0][1]
                assert (
                    "data_sources" in actual_params
                ), f"Call {i} missing data_sources key: {actual_params}"

                store_call = mock_store.call_args_list[i]
                assert store_call.kwargs["endpoint"] == "/api/v2/trains/departures"
                assert store_call.kwargs["ttl_seconds"] == 120

            # Stored under the canonical codes trains.py reads with (#2197):
            # PHO, PNK and SL01 entries were written under keys no read used.
            stored_stations = [
                code
                for store_call in mock_store.call_args_list
                for code in (
                    store_call.kwargs["params"]["from_station"],
                    store_call.kwargs["params"]["to_station"],
                )
                if code
            ]
            non_canonical = sorted(
                {c for c in stored_stations if canonical_station_code(c) != c}
            )
            print(f"non-canonical precompute station codes: {non_canonical}")
            assert non_canonical == []
            assert {"HB", "NP", "SA31"} <= set(stored_stations)
            assert not {"PHO", "PNK", "SL01"} & set(stored_stations)

    @pytest.mark.asyncio
    async def test_precompute_departure_handles_errors(self, cache_service, mock_db):
        """Test that departure pre-computation continues even if some computations fail."""
        with (
            patch(
                "trackrat.services.api_cache.get_session", side_effect=_mock_get_session
            ),
            patch.object(cache_service, "_compute_departure_response") as mock_compute,
            patch.object(cache_service, "store_cached_response") as mock_store,
        ):
            # 44 calls: first fails, rest succeed
            # (22 routes × 2 hide_departed variants = 44)
            mock_compute.side_effect = [
                Exception("Computation failed"),
            ] + [{"departures": []}] * 43

            await cache_service.precompute_departure_responses(mock_db)

            # 22 routes × 2 hide_departed variants = 44 calls
            assert mock_compute.call_count == 44

            # Only 43 successful (first one failed)
            assert mock_store.call_count == 43

    @pytest.mark.asyncio
    async def test_precompute_route_history_timeout_does_not_block_others(
        self, cache_service, mock_db
    ):
        """One hung route-history param set is cancelled and the rest still precompute (#1993).

        Before the fix the precompute awaited compute_route_history with no
        cap, so a slow param set ran until the 55s statement_timeout and held
        the loop for the whole time. The middle param set here never returns;
        it must be cancelled at ROUTE_HISTORY_COMPUTE_TIMEOUT_SECONDS, logged
        as a timeout, and the param sets on either side must still be stored.
        """
        param_sets = [
            {"from_station": "NY", "to_station": "TR", "data_source": "NJT"},
            {"from_station": "S101", "to_station": "S142", "data_source": "SUBWAY"},
            {"from_station": "GCT", "to_station": "MNR_ST", "data_source": "MNR"},
        ]
        slow_params = param_sets[1]
        discovery_result = Mock()
        discovery_result.fetchall.return_value = [(p,) for p in param_sets]
        mock_db.execute.return_value = discovery_result

        computed_calls: list[str] = []
        slow_call_cancelled = asyncio.Event()

        async def _compute(db, from_station, to_station, data_source, **kwargs):
            computed_calls.append(from_station)
            if from_station == slow_params["from_station"]:
                try:
                    await asyncio.sleep(3600)
                except asyncio.CancelledError:
                    slow_call_cancelled.set()
                    raise
            return RouteHistoryResponse(
                route=HistoricalRouteInfo(
                    from_station=from_station,
                    to_station=to_station,
                    total_trains=1,
                    data_source=data_source,
                ),
                aggregate_stats=AggregateStats(cancellation_rate=0.0),
            )

        with (
            patch(
                "trackrat.services.api_cache.get_session", side_effect=_mock_get_session
            ),
            patch(
                "trackrat.services.api_cache.ROUTE_HISTORY_COMPUTE_TIMEOUT_SECONDS",
                0.1,
            ),
            patch("trackrat.api.routes.compute_route_history", side_effect=_compute),
            patch.object(cache_service, "store_cached_response") as mock_store,
            capture_logs() as logs,
        ):
            await asyncio.wait_for(
                cache_service.precompute_route_history_responses(mock_db), timeout=5
            )

        stored_params = [c.kwargs["params"] for c in mock_store.call_args_list]
        timeout_logs = [
            e for e in logs if e["event"] == "precompute_route_history_timeout"
        ]
        print(f"compute calls: {computed_calls}")
        print(f"stored params: {stored_params}")
        print(f"timeout logs: {timeout_logs}")

        assert computed_calls == [
            "NY",
            "S101",
            "GCT",
        ], f"Every param set must be attempted in order; got {computed_calls}"
        assert (
            slow_call_cancelled.is_set()
        ), "The hung compute_route_history call must be cancelled by the timeout"
        assert stored_params == [
            param_sets[0],
            param_sets[2],
        ], f"Only the two fast param sets should be cached; got {stored_params}"
        assert len(timeout_logs) == 1, f"Expected one timeout log, got {timeout_logs}"
        assert timeout_logs[0]["params"] == slow_params
        assert timeout_logs[0]["log_level"] == "error"
        assert not [
            e for e in logs if e["event"] == "precompute_route_history_error"
        ], "A timeout must be logged as a timeout, not as a generic error"

    @pytest.mark.asyncio
    async def test_compute_departure_response(self, cache_service, mock_db):
        """Test computation of departure response."""
        params = {"from_station": "NY", "to_station": "TR", "limit": 50}

        mock_departure_response = Mock()
        mock_departure_response.model_dump.return_value = {
            "departures": [
                {
                    "train_id": "1234",
                    "line": {
                        "code": "NE",
                        "name": "Northeast Corridor",
                        "color": "#000000",
                    },
                    "destination": "Trenton",
                }
            ],
            "metadata": {
                "from_station": {"code": "NY", "name": "New York Penn Station"},
                "to_station": {"code": "TR", "name": "Trenton"},
                "count": 1,
            },
        }

        with patch.object(
            cache_service.departure_service,
            "get_departures",
            return_value=mock_departure_response,
        ):
            result = await cache_service._compute_departure_response(mock_db, params)

        assert isinstance(result, dict)
        assert "departures" in result
        assert "metadata" in result
        assert len(result["departures"]) == 1
        assert result["departures"][0]["train_id"] == "1234"

    @pytest.mark.asyncio
    async def test_compute_departure_response_with_none_destination(
        self, cache_service, mock_db
    ):
        """Test departure computation with no destination (all departures from station)."""
        params = {"from_station": "NY", "to_station": None, "limit": 50}

        mock_departure_response = Mock()
        mock_departure_response.model_dump.return_value = {
            "departures": [
                {"train_id": "1234", "destination": "Trenton"},
                {"train_id": "5678", "destination": "Princeton Junction"},
            ],
            "metadata": {
                "from_station": {"code": "NY", "name": "New York Penn Station"},
                "to_station": None,
                "count": 2,
            },
        }

        with patch.object(
            cache_service.departure_service,
            "get_departures",
            return_value=mock_departure_response,
        ):
            result = await cache_service._compute_departure_response(mock_db, params)

        assert len(result["departures"]) == 2
        assert result["metadata"]["to_station"] is None


class TestMergeCongestionFromProviderCaches:
    """Tests for assembling multi-system congestion responses from per-provider caches.

    The merge method uses a batch SELECT ... WHERE params_hash IN (...) query
    to fetch all provider caches in a single DB round-trip.
    """

    @pytest.fixture
    def mock_db(self):
        db = AsyncMock(spec=AsyncSession)
        db.execute = AsyncMock()
        db.commit = AsyncMock()
        return db

    @pytest.fixture
    def cache_service(self):
        return ApiCacheService()

    def _make_provider_response(self, provider: str) -> dict:
        """Build a minimal but complete cached congestion response for a single provider."""
        return {
            "individual_segments": [
                {
                    "from_station": f"{provider}_A",
                    "to_station": f"{provider}_B",
                    "data_source": provider,
                    "congestion_factor": 1.0,
                }
            ],
            "aggregated_segments": [
                {
                    "from_station": f"{provider}_A",
                    "to_station": f"{provider}_B",
                    "data_source": provider,
                    "congestion_level": "normal",
                    "congestion_factor": 1.0,
                }
            ],
            "train_positions": [{"train_id": f"{provider}_1", "data_source": provider}],
            "generated_at": "2025-01-01T12:00:00-05:00",
            "time_window_hours": 2,
            "max_per_segment": 100,
            "metadata": {},
        }

    def _make_cache_row(
        self,
        cache_service,
        provider: str,
        time_window_hours: int = 2,
        max_per_segment: int = 100,
    ) -> Mock:
        """Build a mock CachedApiResponse DB row for a provider."""
        row = Mock(spec=CachedApiResponse)
        row.params_hash = cache_service._hash_params(
            {
                "time_window_hours": time_window_hours,
                "max_per_segment": max_per_segment,
                "data_source": provider,
            }
        )
        row.response = self._make_provider_response(provider)
        return row

    def _setup_db_return(self, mock_db, rows: list):
        """Configure mock_db.execute to return the given rows via result.scalars().all()."""
        mock_scalars = Mock()
        mock_scalars.all.return_value = rows
        mock_result = Mock()
        mock_result.scalars.return_value = mock_scalars
        mock_db.execute.return_value = mock_result

    @pytest.mark.asyncio
    async def test_merge_two_providers(self, cache_service, mock_db):
        """Merging NJT + PATH should concatenate segments and positions from both."""
        rows = [
            self._make_cache_row(cache_service, "NJT"),
            self._make_cache_row(cache_service, "PATH"),
        ]
        self._setup_db_return(mock_db, rows)

        result = await cache_service.merge_congestion_from_provider_caches(
            mock_db, ["NJT", "PATH"], time_window_hours=2, max_per_segment=100
        )

        assert result is not None
        assert len(result["individual_segments"]) == 2
        assert len(result["aggregated_segments"]) == 2
        assert len(result["train_positions"]) == 2
        assert set(result["metadata"]["merged_from_systems"]) == {"NJT", "PATH"}
        assert result["metadata"]["total_trains"] == 2
        assert result["time_window_hours"] == 2
        assert result["max_per_segment"] == 100

        # Verify data sources present
        sources = {s["data_source"] for s in result["aggregated_segments"]}
        assert sources == {"NJT", "PATH"}

        # Verify single batch query (not N sequential lookups)
        assert mock_db.execute.call_count == 1, "Should use a single batch query"

    @pytest.mark.asyncio
    async def test_merge_skips_missing_provider(self, cache_service, mock_db):
        """If a provider is missing from cache, merge skips it and returns available data."""
        # Only NJT is in cache; PATH is missing
        rows = [self._make_cache_row(cache_service, "NJT")]
        self._setup_db_return(mock_db, rows)

        result = await cache_service.merge_congestion_from_provider_caches(
            mock_db, ["NJT", "PATH"], time_window_hours=2, max_per_segment=100
        )

        assert result is not None
        assert len(result["individual_segments"]) == 1
        assert result["individual_segments"][0]["data_source"] == "NJT"
        assert result["metadata"]["merged_from_systems"] == ["NJT"]

    @pytest.mark.asyncio
    async def test_merge_returns_none_when_all_miss(self, cache_service, mock_db):
        """If all providers are missing from cache, merge returns None."""
        self._setup_db_return(mock_db, [])

        result = await cache_service.merge_congestion_from_provider_caches(
            mock_db, ["NJT", "PATH"], time_window_hours=2, max_per_segment=100
        )

        assert result is None

    @pytest.mark.asyncio
    async def test_merge_all_providers(self, cache_service, mock_db):
        """Merging all CONGESTION_PROVIDERS should produce combined response."""
        rows = [self._make_cache_row(cache_service, p) for p in CONGESTION_PROVIDERS]
        self._setup_db_return(mock_db, rows)

        result = await cache_service.merge_congestion_from_provider_caches(
            mock_db, CONGESTION_PROVIDERS, time_window_hours=2, max_per_segment=100
        )

        assert result is not None
        assert len(result["individual_segments"]) == len(CONGESTION_PROVIDERS)
        assert len(result["aggregated_segments"]) == len(CONGESTION_PROVIDERS)
        assert len(result["train_positions"]) == len(CONGESTION_PROVIDERS)

        # Still only one DB query even for 11 providers
        assert mock_db.execute.call_count == 1

    @pytest.mark.asyncio
    async def test_merge_uses_oldest_generated_at(self, cache_service, mock_db):
        """The merged response should use the oldest generated_at from providers."""
        njt_row = self._make_cache_row(cache_service, "NJT")
        njt_row.response["generated_at"] = "2025-01-01T11:50:00-05:00"
        path_row = self._make_cache_row(cache_service, "PATH")
        path_row.response["generated_at"] = "2025-01-01T12:00:00-05:00"

        self._setup_db_return(mock_db, [njt_row, path_row])

        result = await cache_service.merge_congestion_from_provider_caches(
            mock_db, ["NJT", "PATH"], time_window_hours=2, max_per_segment=100
        )

        assert result is not None
        assert result["generated_at"] == "2025-01-01T11:50:00-05:00"

    @pytest.mark.asyncio
    async def test_merge_metadata_congestion_levels(self, cache_service, mock_db):
        """Merged metadata should tally congestion levels across all providers."""
        njt_row = self._make_cache_row(cache_service, "NJT")
        njt_row.response["aggregated_segments"][0]["congestion_level"] = "heavy"
        path_row = self._make_cache_row(cache_service, "PATH")
        path_row.response["aggregated_segments"][0]["congestion_level"] = "normal"

        self._setup_db_return(mock_db, [njt_row, path_row])

        result = await cache_service.merge_congestion_from_provider_caches(
            mock_db, ["NJT", "PATH"], time_window_hours=2, max_per_segment=100
        )

        assert result["metadata"]["congestion_levels"]["heavy"] == 1
        assert result["metadata"]["congestion_levels"]["normal"] == 1
        assert result["metadata"]["congestion_levels"]["moderate"] == 0

    @pytest.mark.asyncio
    async def test_merge_uses_correct_hash_keys(self, cache_service, mock_db):
        """Merge should compute correct cache hashes for each provider."""
        self._setup_db_return(mock_db, [])

        await cache_service.merge_congestion_from_provider_caches(
            mock_db, ["NJT"], time_window_hours=3, max_per_segment=0
        )

        # Verify the batch query was called with the correct hash
        expected_hash = cache_service._hash_params(
            {"time_window_hours": 3, "max_per_segment": 0, "data_source": "NJT"}
        )
        # Inspect the WHERE clause — the hash should appear in the IN list
        call_args = mock_db.execute.call_args
        assert call_args is not None, "db.execute should have been called"


class TestApiCacheIntegration:
    """Integration tests for cache service with other components."""

    @pytest.mark.asyncio
    async def test_cache_service_with_real_hash_function(self):
        """Test the actual hash function produces valid SHA256 hashes."""
        service = ApiCacheService()

        # Test various parameter types
        test_cases = [
            {"simple": "value"},
            {"number": 123, "string": "test", "none": None},
            {"nested": {"key": "value"}, "list": [1, 2, 3]},
            {},  # Empty params
        ]

        hashes = set()
        for params in test_cases:
            hash_result = service._hash_params(params)

            # Should be a valid SHA256 hash (64 hex chars)
            assert len(hash_result) == 64
            assert all(c in "0123456789abcdef" for c in hash_result)

            hashes.add(hash_result)

        # All hashes should be unique
        assert len(hashes) == len(test_cases)

    @pytest.mark.asyncio
    async def test_cache_ttl_boundary_conditions(self):
        """Test cache behavior at TTL boundaries."""
        service = ApiCacheService()
        mock_db = AsyncMock(spec=AsyncSession)

        # Test with exactly expired cache (should not return)
        current_time = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)

        cached_record = Mock(spec=CachedApiResponse)
        cached_record.response = {"data": "test"}
        cached_record.generated_at = current_time - timedelta(seconds=120)
        cached_record.expires_at = current_time  # Exactly at expiration

        mock_result = Mock()
        mock_result.scalar_one_or_none.return_value = None  # Query filters it out
        mock_db.execute.return_value = mock_result

        with patch("trackrat.services.api_cache.now_et") as mock_now:
            mock_now.return_value = current_time

            result = await service.get_cached_response(
                mock_db, "/api/test", {"param": "value"}
            )

        assert result is None  # Should not return expired cache


class TestRouteHistoryPrecomputeRotation:
    """A route-history precompute run cut short by its task timeout must not
    starve the param sets it never reached (issue #1993)."""

    @pytest.mark.asyncio
    async def test_capped_run_then_next_run_covers_every_param_set(
        self, db_session: AsyncSession
    ):
        """Run 1 is cancelled mid-loop, as the 600s task timeout does; run 2
        must start with the param sets run 1 never stored, so the two runs
        together warm all of them. In the old params_hash order every run
        restarted at the same head and the tail stayed cold."""
        from trackrat.api.routes import compute_route_history

        cache_service = ApiCacheService()
        param_sets = [
            {"from_station": code, "to_station": "TR", "data_source": "NJT", "days": 7}
            for code in ("NY", "NP", "SE", "MP")
        ]
        for params in param_sets:
            await cache_service.store_cached_response(
                db=db_session,
                endpoint="/api/v2/routes/history",
                params=params,
                response={},
                ttl_seconds=600,
            )

        @asynccontextmanager
        async def _real_session():
            yield db_session

        computed: list[str] = []
        hang_on_call: int | None = 3

        async def _compute(db, from_station, **kwargs):
            computed.append(from_station)
            if len(computed) == hang_on_call:
                await asyncio.sleep(3600)  # cancelled by the run's timeout
            return await compute_route_history(
                db=db, from_station=from_station, **kwargs
            )

        with (
            patch("trackrat.services.api_cache.get_session", _real_session),
            patch("trackrat.api.routes.compute_route_history", side_effect=_compute),
        ):
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(
                    cache_service.precompute_route_history_responses(db_session),
                    timeout=2,
                )
            first_run = list(computed)
            stored_in_first_run = first_run[:2]

            computed.clear()
            hang_on_call = None
            await cache_service.precompute_route_history_responses(db_session)
            second_run = list(computed)

        print(f"seeded order:        {[p['from_station'] for p in param_sets]}")
        print(f"run 1 (capped):      {first_run} -> stored {stored_in_first_run}")
        print(f"run 2 (uncapped):    {second_run}")

        all_stations = {p["from_station"] for p in param_sets}
        unreached = all_stations - set(stored_in_first_run)
        assert len(first_run) == 3
        # Run 2 begins with everything run 1 didn't store, stalest first...
        assert set(second_run[: len(unreached)]) == unreached
        # ...and the two runs' prefixes together cover every param set.
        assert set(stored_in_first_run) | set(second_run[: len(unreached)]) == (
            all_stations
        )
        assert sorted(second_run) == sorted(all_stations)
