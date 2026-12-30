"""NJT daily-quota latch visibility (issue #2195).

While an NJT endpoint is latched for daily-quota exhaustion (#2192), every call
to it is skipped until ET midnight. /health still reported ``healthy`` the whole
time, because discovery and data_freshness keep looking fresh, and no alert
policy watched ``njt_daily_quota_exhausted``. So the 12-20..12-28
getTrainStopList exhaustion ran for a week without paging anyone. These tests
pin the three surfaces that now expose it:

* ``get_njt_quota_status`` and the ``checks.njt_quota`` block on /health,
* the non-fatal WARN in ``scripts/verify-deployment.sh``,
* the Terraform log metric and alert, coupled to the event name client.py logs.
"""

import socket
import subprocess
import threading
import time
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from pathlib import Path

import pytest
import uvicorn
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from tests.conftest import TEST_DATABASE_URL
from tests.unit.test_disk_alerting import _extract_block
from trackrat.api import health
from trackrat.collectors.njt import client as client_module
from trackrat.collectors.njt.client import get_njt_quota_status
from trackrat.db.engine import get_db
from trackrat.settings import get_settings
from trackrat.utils.time import now_et

STOP_LIST = "TrainData/getTrainStopList"
SCHEDULE = "TrainData/getTrainSchedule"

_REPO_ROOT = Path(__file__).resolve().parents[3]
_VERIFY_SCRIPT = _REPO_ROOT / "scripts" / "verify-deployment.sh"
_METRICS_TF = _REPO_ROOT / "infra_v2" / "terraform" / "metrics.tf"
_MONITORING_TF = _REPO_ROOT / "infra_v2" / "terraform" / "monitoring.tf"
_CLIENT_PY = (
    _REPO_ROOT / "backend_v2" / "src" / "trackrat" / "collectors" / "njt" / "client.py"
)


@pytest.fixture(autouse=True)
def _clean_latch() -> Iterator[None]:
    """The latch is module state shared by the whole process; isolate it."""
    client_module._njt_quota_exhausted_until.clear()
    yield
    client_module._njt_quota_exhausted_until.clear()


# --- get_njt_quota_status ---------------------------------------------------


def test_quota_status_is_empty_when_nothing_is_latched() -> None:
    status = get_njt_quota_status()
    print(f"quota status with empty latch: {status}")
    assert status == {}


def test_quota_status_reports_only_endpoints_still_latched() -> None:
    """Expired entries linger until their endpoint's next request deletes them.

    Reporting them would keep /health degraded after the quota had reset.
    """
    active_reset = now_et() + timedelta(hours=3)
    client_module._njt_quota_exhausted_until[STOP_LIST] = active_reset
    client_module._njt_quota_exhausted_until[SCHEDULE] = now_et() - timedelta(seconds=1)

    status = get_njt_quota_status()
    print(f"latch={client_module._njt_quota_exhausted_until} status={status}")

    assert status == {STOP_LIST: active_reset}
    # Read-only: the expired entry is left for the request path to clear.
    assert SCHEDULE in client_module._njt_quota_exhausted_until


# --- /health ----------------------------------------------------------------


def test_health_reports_healthy_njt_quota_when_not_latched(client) -> None:
    data = client.get("/health").json()
    quota = data["checks"]["njt_quota"]
    print(f"njt_quota check: {quota}")
    assert quota == {"status": "healthy", "exhausted_endpoints": {}}


def test_health_degrades_while_an_njt_endpoint_is_latched(client) -> None:
    reset_at = now_et() + timedelta(hours=5)
    client_module._njt_quota_exhausted_until[STOP_LIST] = reset_at

    data = client.get("/health").json()
    quota = data["checks"]["njt_quota"]
    print(f"overall={data['status']} njt_quota={quota}")

    assert quota == {
        "status": "warning",
        "exhausted_endpoints": {STOP_LIST: reset_at.isoformat()},
    }
    # A warning can only ever lower the overall status, never leave it healthy.
    assert data["status"] in ("degraded", "unhealthy")


def test_readiness_ignores_the_quota_latch(client) -> None:
    """A MIG restart would wipe the in-memory latch; /health/ready must not see it."""
    client_module._njt_quota_exhausted_until[STOP_LIST] = now_et() + timedelta(hours=5)
    response = client.get("/health/ready")
    print(f"/health/ready -> {response.status_code} {response.text}")
    assert "njt_quota" not in response.text


# --- scripts/verify-deployment.sh -------------------------------------------


@pytest.fixture
def health_server(test_settings, sync_engine) -> Iterator[str]:
    """The application's real health router over HTTP, on the test database.

    NullPool, so no connection outlives the request that opened it on the
    server thread's event loop.

    The latch is module state in this process, so a test arms it directly and
    the served /health reports it exactly as a deployment would.
    """
    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async def get_test_db() -> AsyncIterator[AsyncSession]:
        async with sessions() as session:
            yield session

    app = FastAPI()
    app.include_router(health.router)
    app.dependency_overrides[get_db] = get_test_db
    app.dependency_overrides[get_settings] = lambda: test_settings

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [sock]}, daemon=True
    )
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert (
            thread.is_alive() and time.monotonic() < deadline
        ), "uvicorn did not start"
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    finally:
        server.should_exit = True
        thread.join()
        sock.close()


def _verify(url: str) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["bash", str(_VERIFY_SCRIPT), url, "--no-wait"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    print(
        f"exit={result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
    return result


def test_verify_deployment_warns_but_passes_on_latched_quota(health_server) -> None:
    reset_at = now_et() + timedelta(hours=5)
    client_module._njt_quota_exhausted_until[STOP_LIST] = reset_at

    result = _verify(health_server)

    assert result.returncode == 0
    assert "WARN: NJT daily quota exhausted" in result.stdout
    assert f"{STOP_LIST} (until {reset_at.isoformat()})" in result.stdout
    assert "All critical checks passed" in result.stdout


def test_verify_deployment_reports_no_latch(health_server) -> None:
    result = _verify(health_server)

    assert result.returncode == 0
    assert "No NJT endpoint is latched for daily quota" in result.stdout
    assert "WARN: NJT daily quota exhausted" not in result.stdout


# --- Terraform metric + alert -----------------------------------------------


def test_quota_metric_matches_the_event_client_py_logs() -> None:
    """Renaming the log event would silently starve the metric and its alert."""
    metric = _extract_block(
        _METRICS_TF.read_text(),
        'resource "google_logging_metric" "njt_daily_quota_exhausted"',
    )
    print(metric)
    assert 'jsonPayload.event=\\"njt_daily_quota_exhausted\\"' in metric
    assert '"njt_daily_quota_exhausted",' in _CLIENT_PY.read_text()
    assert "cos_containers" in metric
    assert "^trackrat-${var.environment}-" in metric
    assert '"endpoint" = "EXTRACT(jsonPayload.endpoint)"' in metric


def test_quota_alert_is_production_only_and_fires_on_first_latch() -> None:
    policy = _extract_block(
        _MONITORING_TF.read_text(),
        'resource "google_monitoring_alert_policy" "njt_daily_quota_exhausted"',
    )
    print(policy)
    assert 'count = var.environment == "production" ? 1 : 0' in policy
    assert "google_logging_metric.njt_daily_quota_exhausted[0].name" in policy
    assert "threshold_value = 0" in policy
    assert 'comparison      = "COMPARISON_GT"' in policy
    assert "google_monitoring_notification_channel.email[0].name" in policy
    assert "time_sleep.wait_njt_quota_metric" in policy
