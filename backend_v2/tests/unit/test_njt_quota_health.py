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

import json
import subprocess
import threading
from collections.abc import Iterator
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tests.unit.test_disk_alerting import _extract_block
from trackrat.collectors.njt import client as client_module
from trackrat.collectors.njt.client import get_njt_quota_status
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


def _health_body(njt_quota: dict | None) -> dict:
    checks: dict = {
        "gtfs_feeds": {
            "status": "healthy",
            "lapsed_sources": [],
            "not_yet_active_sources": [],
        }
    }
    if njt_quota is not None:
        checks["njt_quota"] = njt_quota
    return {"status": "healthy", "checks": checks}


@pytest.fixture
def health_server() -> Iterator[tuple[str, dict]]:
    """Serves the given /health JSON; every other path 404s (non-fatal there)."""
    state: dict = {"body": _health_body(None)}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server API
            if self.path != "/health":
                self.send_response(404)
                self.end_headers()
                return
            payload = json.dumps(state["body"]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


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
    url, state = health_server
    state["body"] = _health_body(
        {
            "status": "warning",
            "exhausted_endpoints": {STOP_LIST: "2026-12-30T00:00:00-05:00"},
        }
    )

    result = _verify(url)

    assert result.returncode == 0
    assert "WARN: NJT daily quota exhausted" in result.stdout
    assert f"{STOP_LIST} (until 2026-12-30T00:00:00-05:00)" in result.stdout
    assert "All critical checks passed" in result.stdout


@pytest.mark.parametrize(
    "njt_quota",
    [
        {"status": "healthy", "exhausted_endpoints": {}},
        None,  # a deployment predating the check
    ],
    ids=["not-latched", "no-njt_quota-block"],
)
def test_verify_deployment_reports_no_latch(health_server, njt_quota) -> None:
    url, state = health_server
    state["body"] = _health_body(njt_quota)

    result = _verify(url)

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
