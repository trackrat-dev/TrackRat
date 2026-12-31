"""
Test configuration and fixtures for TrackRat V2.
"""

import asyncio
import logging
import os
import pytest
import structlog
from typing import AsyncGenerator, Generator
from unittest.mock import AsyncMock, Mock, patch

# Set required environment variables before importing trackrat modules
# This is needed because main.py calls get_settings() at module import time
os.environ.setdefault(
    "TRACKRAT_DATABASE_URL",
    os.getenv(
        "TRACKRAT_TEST_DATABASE_URL",
        "postgresql+asyncpg://trackratuser:password@localhost:5434/trackratdb_test",
    ),
)
os.environ.setdefault("TRACKRAT_NJT_API_TOKEN", "test_token")

from starlette.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker

from trackrat.settings import Settings, get_settings
from trackrat.main import app
from trackrat.db.engine import get_db
from trackrat.models.database import Base
from trackrat.collectors.njt.client import NJTransitClient

# Test database URL - use environment variable or fallback to default
TEST_DATABASE_URL = os.getenv(
    "TRACKRAT_TEST_DATABASE_URL",
    "postgresql+asyncpg://trackratuser:password@localhost:5434/trackratdb_test",
)


@pytest.fixture(autouse=True, scope="session")
def setup_logging_for_tests():
    """Configure structlog to work with pytest's caplog fixture."""
    # Configure structlog once per session to avoid conflicts
    structlog.configure(
        processors=[
            structlog.stdlib.add_log_level,
            structlog.stdlib.add_logger_name,
            structlog.stdlib.PositionalArgumentsFormatter(),
            structlog.processors.format_exc_info,
            structlog.dev.ConsoleRenderer(),  # Use console renderer for test-friendly format
        ],
        context_class=dict,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=False,  # Don't cache to ensure fresh config
    )

    # Set the logging level to DEBUG for all tests
    logging.getLogger().setLevel(logging.DEBUG)


@pytest.fixture(autouse=True)
def clear_implausible_track_memo():
    """Reset ``validate_track``'s once-per-process rejection memo around each test.

    ``utils.sanitize._implausible_track_warned`` suppresses a repeat
    ``track_value_implausible`` warning for a ``(station, source, track)`` it has
    already reported (issue #1792). It is process-global and is populated by any
    test that drives a collector over a feed carrying an implausible track — the
    LIRR, MNR and SUBWAY clients all call ``validate_track`` during ingest — so a
    later test asserting on that warning would otherwise pass or fail depending
    on what ran before it. Lives here rather than beside those tests so the
    guarantee covers the whole suite.
    """
    from trackrat.utils import sanitize as sanitize_module

    sanitize_module._implausible_track_warned.clear()
    yield
    sanitize_module._implausible_track_warned.clear()


@pytest.fixture(autouse=True)
def reset_njt_upstream_cooldown():
    """Reset the NJT client's process-global upstream-5xx cooldown around each test.

    ``collectors.njt.client`` counts 5xx responses module-wide (issue #2007), so
    any test that drives a few 5xx through ``_make_request`` would otherwise
    leave the cooldown armed or open, and an unrelated later test calling the
    client would be short-circuited depending on test order. The daily-quota
    latch (issue #2192) is process-global for the same reason.
    """
    from trackrat.collectors.njt import client as njt_client_module

    njt_client_module._njt_recent_5xx_times.clear()
    njt_client_module._njt_cooldown_until = None
    njt_client_module._njt_quota_exhausted_until.clear()
    yield
    njt_client_module._njt_recent_5xx_times.clear()
    njt_client_module._njt_cooldown_until = None
    njt_client_module._njt_quota_exhausted_until.clear()


@pytest.fixture(autouse=True)
def reset_njt_board_refresh_cooldown():
    """Reset the per-board getTrainSchedule cooldown around each test.

    ``services.departure`` records each NJT board's last bulk refresh
    process-wide (issue #2197), so a test refreshing "NY" would otherwise put
    the next test's first "NY" refresh inside the 60s cooldown.
    """
    from trackrat.services import departure as departure_module

    departure_module._njt_board_refreshed_at.clear()
    yield
    departure_module._njt_board_refreshed_at.clear()


@pytest.fixture(autouse=True)
def reset_amtrak_client_state():
    """Reset the Amtrak client's process-global cache, cooldown, and lock around each test.

    ``collectors.amtrak.client`` shares the /v3/trains cache, fetch lock, and
    5xx cooldown module-wide (issue #2128), so any test driving the client
    would otherwise leak cached payloads or an armed/open cooldown into later
    tests.
    """
    from trackrat.collectors.amtrak import client as amtrak_client_module

    def _reset() -> None:
        amtrak_client_module._amtrak_cache = {}
        amtrak_client_module._amtrak_cache_time = None
        amtrak_client_module._amtrak_recent_5xx_times.clear()
        amtrak_client_module._amtrak_cooldown_until = None
        amtrak_client_module._amtrak_fetch_lock = None
        amtrak_client_module._amtrak_fetch_lock_loop = None

    _reset()
    yield
    _reset()


# Remove custom event_loop fixture to avoid deprecation warning
# pytest-asyncio will provide the default one


@pytest.fixture
def test_settings() -> Settings:
    """Override settings for testing."""
    return Settings(
        environment="testing",
        database_url=TEST_DATABASE_URL,
        njt_api_token="test_token",
        debug=False,
        discovery_interval_minutes=60,
        journey_update_interval_minutes=15,
        data_staleness_seconds=60,
    )


@pytest.fixture
async def db_engine(test_settings):
    """Create a test database engine."""
    engine = create_async_engine(
        TEST_DATABASE_URL,
        poolclass=None,
    )

    # Create tables
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)

    yield engine

    # Clean up
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest.fixture
async def db_session(db_engine) -> AsyncGenerator[AsyncSession, None]:
    """Create a test database session."""
    async_session_maker = async_sessionmaker(
        db_engine,
        expire_on_commit=False,
        class_=AsyncSession,
    )

    async with async_session_maker() as session:
        yield session


@pytest.fixture(autouse=True)
def _no_background_jit_refresh():
    """Prevent background JIT refresh tasks from firing in tests.

    Background tasks created via asyncio.create_task outlive individual tests
    and cause 'Event loop is closed' errors. Tests that need to verify the
    refresh logic should call _ensure_fresh_station_data directly.
    """
    with patch(
        "trackrat.services.departure._background_refresh_station",
        new_callable=AsyncMock,
    ):
        yield


@pytest.fixture
def client(test_settings) -> TestClient:
    """Create a test client with dependency overrides."""
    # Clear settings cache and override settings
    get_settings.cache_clear()
    app.dependency_overrides[get_settings] = lambda: test_settings

    # Create a mock async db session with specific return values
    from unittest.mock import AsyncMock, Mock

    mock_db = AsyncMock()

    # Mock the result object that SQLAlchemy returns
    mock_result = Mock()
    # Handle the full chain: result.scalars().unique().all()
    mock_scalars = Mock()
    mock_scalars.unique.return_value.all.return_value = []  # Empty list for no data
    mock_scalars.all.return_value = []  # For direct .scalars().all() calls
    mock_result.scalars.return_value = mock_scalars
    mock_result.scalar.return_value = None

    mock_db.execute = AsyncMock(return_value=mock_result)
    mock_db.scalar = AsyncMock(return_value=None)
    mock_db.commit = AsyncMock()

    # Configure scalar_one_or_none for cache lookups (should return None = cache miss)
    mock_result.scalar_one_or_none.return_value = None

    # Override database dependency with async mock
    async def get_test_db():
        yield mock_db

    app.dependency_overrides[get_db] = get_test_db

    # Disable scheduler and database initialization for tests
    with (
        patch("trackrat.main.get_scheduler") as mock_scheduler,
        patch("trackrat.main.init_database", new_callable=AsyncMock) as mock_init_db,
        patch(
            "trackrat.main.shutdown_database", new_callable=AsyncMock
        ) as mock_shutdown_db,
        patch(
            "trackrat.main.close_engine", new_callable=AsyncMock
        ) as mock_close_engine,
        patch("trackrat.api.health.get_scheduler") as mock_health_scheduler,
        patch("trackrat.api.trains.NJTransitClient") as mock_njt_client,
    ):
        scheduler = Mock()
        scheduler.start = AsyncMock()
        scheduler.stop = AsyncMock()
        scheduler.get_status = Mock(
            return_value={"running": True, "jobs_count": 0, "active_tasks": []}
        )
        scheduler.scheduler = Mock()
        scheduler.scheduler.running = True
        mock_scheduler.return_value = scheduler
        mock_health_scheduler.return_value = scheduler

        # Mock NJTransit client
        mock_client = AsyncMock(spec=NJTransitClient)
        mock_client.close = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=None)
        mock_njt_client.return_value = mock_client

        with TestClient(app) as client:
            yield client

    # Clean up dependency overrides and cache
    app.dependency_overrides.clear()
    get_settings.cache_clear()


@pytest.fixture
def sync_engine(test_settings):
    """Create a synchronous database engine for e2e tests."""
    from sqlalchemy import create_engine

    # Convert async URL to sync URL
    sync_url = TEST_DATABASE_URL.replace("+asyncpg", "+psycopg2")
    engine = create_engine(sync_url)

    # Create tables
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)

    yield engine

    # Clean up
    Base.metadata.drop_all(engine)
    engine.dispose()


@pytest.fixture
def sync_session(sync_engine):
    """Create a synchronous database session for e2e tests."""
    from sqlalchemy.orm import sessionmaker

    Session = sessionmaker(bind=sync_engine)
    session = Session()

    yield session

    session.close()


@pytest.fixture
def e2e_client(test_settings, sync_engine):
    """Create a test client for e2e tests that uses real database but sync operations."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    # Clear settings cache and override settings
    get_settings.cache_clear()
    app.dependency_overrides[get_settings] = lambda: test_settings

    # Create async engine for the app to use
    async_engine = create_async_engine(TEST_DATABASE_URL, poolclass=None)
    sessionmaker = async_sessionmaker(
        async_engine, expire_on_commit=False, class_=AsyncSession
    )

    # Override database dependency with real async session maker
    async def get_e2e_test_db():
        async with sessionmaker() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[get_db] = get_e2e_test_db

    # Disable scheduler and migrations for tests
    with (
        patch("trackrat.main.get_scheduler") as mock_scheduler,
        patch("trackrat.api.health.get_scheduler") as mock_health_scheduler,
        patch("trackrat.api.trains.NJTransitClient") as mock_njt_client,
        patch(
            "trackrat.services.departure.NJTransitClient"
        ) as mock_departure_njt_client,
        patch("trackrat.main.init_database") as mock_init_db,
    ):
        mock_init_db.return_value = AsyncMock()

        scheduler = Mock()
        scheduler.start = AsyncMock()
        scheduler.stop = AsyncMock()
        scheduler.get_status = Mock(
            return_value={"running": True, "jobs_count": 0, "active_tasks": []}
        )
        scheduler.scheduler = Mock()
        scheduler.scheduler.running = True

        mock_scheduler.return_value = scheduler
        mock_health_scheduler.return_value = scheduler

        # Mock NJTransit client for API layer
        mock_client = AsyncMock(spec=NJTransitClient)
        mock_client.close = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=None)
        mock_njt_client.return_value = mock_client

        # Mock NJTransit client for DepartureService (JIT refresh)
        mock_departure_client = AsyncMock(spec=NJTransitClient)
        mock_departure_client.get_train_schedule_with_stops = AsyncMock(
            return_value={"ITEMS": []}
        )
        mock_departure_client.close = AsyncMock()
        mock_departure_njt_client.return_value = mock_departure_client

        with TestClient(app) as client:
            yield client

    # Clean up
    app.dependency_overrides.clear()
    get_settings.cache_clear()


@pytest.fixture
def mock_njt_client():
    """Create a mock NJ Transit client."""
    client = AsyncMock(spec=NJTransitClient)

    # Mock responses
    client.get_train_schedule_with_stops.return_value = {
        "ITEMS": [
            {
                "TRAIN_ID": "3840",
                "LINE": "NE",
                "LINE_NAME": "Northeast Corridor",
                "DESTINATION": "Trenton",
                "SCHED_DEP_DATE": "05-Jul-2025 02:30:00 PM",
                "BACKCOLOR": "#F7505E",
            }
        ]
    }

    stop_list_response = Mock(
        TRAIN_ID="3840",
        LINECODE="NE",
        BACKCOLOR="#F7505E",
        FORECOLOR="white",
        SHADOWCOLOR="black",
        DESTINATION="Trenton",
        TRANSFERAT="",
        STOPS=[
            Mock(
                STATION_2CHAR="NY",
                STATIONNAME="New York Penn Station",
                TIME="05-Jul-2025 02:30:00 PM",
                PICKUP="",
                DROPOFF="",
                DEPARTED="NO",
                STOP_STATUS="OnTime",
                DEP_TIME="05-Jul-2025 02:30:00 PM",
                TIME_UTC_FORMAT="05-Jul-2025 06:30:00 PM",
                TRACK="7",
            ),
            Mock(
                STATION_2CHAR="NP",
                STATIONNAME="Newark Penn Station",
                TIME="05-Jul-2025 02:45:00 PM",
                PICKUP="",
                DROPOFF="",
                DEPARTED="NO",
                STOP_STATUS="OnTime",
                DEP_TIME="05-Jul-2025 02:47:00 PM",
                TIME_UTC_FORMAT="05-Jul-2025 06:45:00 PM",
                TRACK=None,
            ),
            Mock(
                STATION_2CHAR="TR",
                STATIONNAME="Trenton",
                TIME="05-Jul-2025 03:45:00 PM",
                PICKUP="",
                DROPOFF="",
                DEPARTED="NO",
                STOP_STATUS="OnTime",
                DEP_TIME="05-Jul-2025 03:45:00 PM",
                TIME_UTC_FORMAT="05-Jul-2025 07:45:00 PM",
                TRACK=None,
            ),
        ],
    )

    # Make dict() return a proper dictionary
    stop_list_response.dict.return_value = {
        "TRAIN_ID": "3840",
        "LINECODE": "NE",
        "BACKCOLOR": "#F7505E",
        "FORECOLOR": "white",
        "SHADOWCOLOR": "black",
        "DESTINATION": "Trenton",
        "TRANSFERAT": "",
        "STOPS": [
            {
                "STATION_2CHAR": "NY",
                "STATIONNAME": "New York Penn Station",
                "TIME": "05-Jul-2025 02:30:00 PM",
                "PICKUP": "",
                "DROPOFF": "",
                "DEPARTED": "NO",
                "STOP_STATUS": "OnTime",
                "DEP_TIME": "05-Jul-2025 02:30:00 PM",
                "TIME_UTC_FORMAT": "05-Jul-2025 06:30:00 PM",
                "TRACK": "7",
            },
            {
                "STATION_2CHAR": "NP",
                "STATIONNAME": "Newark Penn Station",
                "TIME": "05-Jul-2025 02:45:00 PM",
                "PICKUP": "",
                "DROPOFF": "",
                "DEPARTED": "NO",
                "STOP_STATUS": "OnTime",
                "DEP_TIME": "05-Jul-2025 02:47:00 PM",
                "TIME_UTC_FORMAT": "05-Jul-2025 06:45:00 PM",
                "TRACK": None,
            },
            {
                "STATION_2CHAR": "TR",
                "STATIONNAME": "Trenton",
                "TIME": "05-Jul-2025 03:45:00 PM",
                "PICKUP": "",
                "DROPOFF": "",
                "DEPARTED": "NO",
                "STOP_STATUS": "OnTime",
                "DEP_TIME": "05-Jul-2025 03:45:00 PM",
                "TIME_UTC_FORMAT": "05-Jul-2025 07:45:00 PM",
                "TRACK": None,
            },
        ],
    }

    client.get_train_stop_list.return_value = stop_list_response
    client.close = AsyncMock()

    # Make it work as async context manager
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)

    return client
