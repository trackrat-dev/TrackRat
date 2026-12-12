"""Structural guards for CI hygiene and staging uptime alerting (issue #2101).

Pins four repo-level invariants that have no compiler linking them:
1. ``ci-cd-v2.yml`` runs on ``scripts/**`` changes so script unit tests execute.
2. ``ci-cd-v2.yml`` runs ``poetry run mypy src`` in ``test-backend``.
3. Poetry versions in ``ci-cd-v2.yml`` and ``backend_v2/Dockerfile`` stay aligned
   on Poetry 2.x.
4. ``infra_v2/terraform/monitoring.tf`` enables the ``/health/ready`` uptime
   check and ``api_unavailable`` alert policy in both staging and production,
   with environment-scoped staging display names so the shared GCP project
   never collides with production.
"""

import re
from pathlib import Path

import pytest
import yaml

from tests.unit.test_disk_alerting import _extract_block

_REPO_ROOT = Path(__file__).resolve().parents[3]
_CI_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "ci-cd-v2.yml"
_DOCKERFILE = _REPO_ROOT / "backend_v2" / "Dockerfile"
_MONITORING_TF = _REPO_ROOT / "infra_v2" / "terraform" / "monitoring.tf"


@pytest.fixture(scope="module")
def ci_workflow() -> dict:
    return yaml.safe_load(_CI_WORKFLOW.read_text())


@pytest.fixture(scope="module")
def monitoring_tf() -> str:
    return _MONITORING_TF.read_text()


class TestCIWorkflowHygiene:
    def test_scripts_changes_trigger_ci(self, ci_workflow):
        # PyYAML parses unquoted YAML `on:` as boolean True.
        triggers = ci_workflow.get("on", ci_workflow.get(True))
        assert isinstance(triggers, dict)
        for event in ("push", "pull_request"):
            paths = triggers[event]["paths"]
            assert "scripts/**" in paths, (
                f"ci-cd-v2.yml on.{event}.paths is missing 'scripts/**'; "
                "PRs editing scripts/ would skip their unit tests"
            )

    def test_backend_job_runs_mypy(self, ci_workflow):
        steps = ci_workflow["jobs"]["test-backend"]["steps"]
        run_commands = [step.get("run", "") for step in steps]
        assert any(
            "poetry run mypy src" in cmd for cmd in run_commands
        ), "test-backend job does not run 'poetry run mypy src'"

    def test_poetry_version_pinned_and_aligned_across_ci_and_dockerfile(
        self, ci_workflow
    ):
        steps = ci_workflow["jobs"]["test-backend"]["steps"]
        poetry_steps = [
            step
            for step in steps
            if str(step.get("uses", "")).startswith("snok/install-poetry@")
        ]
        assert len(poetry_steps) == 1
        ci_version = str(poetry_steps[0]["with"]["version"])
        assert re.match(
            r"^2\.\d+\.\d+$", ci_version
        ), f"CI must pin a Poetry 2.x version matching lock-version 2.1, got {ci_version!r}"

        dockerfile_text = _DOCKERFILE.read_text()
        docker_match = re.search(r"poetry==(\d+\.\d+\.\d+)", dockerfile_text)
        assert docker_match, "backend_v2/Dockerfile does not pin poetry==<version>"
        assert docker_match.group(1) == ci_version, (
            f"Dockerfile pins Poetry {docker_match.group(1)}, but CI installs "
            f"Poetry {ci_version}"
        )


class TestStagingUptimeAlerting:
    @pytest.mark.parametrize(
        ("resource_header", "prod_display_name"),
        [
            (
                'resource "google_monitoring_notification_channel" "email"',
                "TrackRat Alerts",
            ),
            (
                'resource "google_monitoring_uptime_check_config" "api_health"',
                "trackrat-api-health",
            ),
            (
                'resource "google_monitoring_alert_policy" "api_unavailable"',
                "API Unavailable",
            ),
        ],
    )
    def test_uptime_resources_enabled_for_both_envs_and_scoped(
        self, monitoring_tf, resource_header, prod_display_name
    ):
        body = _extract_block(monitoring_tf, resource_header)
        # count = 1 enables staging while preserving production's [0] state address.
        assert re.search(
            r"^\s*count\s*=\s*1\s*$", body, re.MULTILINE
        ), f"{resource_header} must set count = 1 so staging gets uptime alerting without recreating production state"
        assert (
            f'"{prod_display_name}"' in body
        ), f"{resource_header} must preserve production display_name {prod_display_name!r}"
        assert (
            "${var.environment}" in body
        ), f"{resource_header} must environment-scope staging display_name to avoid shared-project collisions"

    def test_staging_alert_duration_tolerates_deploys_and_spot_preemptions(
        self, monitoring_tf
    ):
        body = _extract_block(
            monitoring_tf,
            'resource "google_monitoring_alert_policy" "api_unavailable"',
        )
        match = re.search(
            r'duration\s*=\s*var\.environment\s*==\s*"production"\s*\?\s*"(\d+)s"\s*:\s*"(\d+)s"',
            body,
        )
        assert (
            match
        ), "api_unavailable duration must differentiate production vs staging"
        prod_secs, staging_secs = int(match.group(1)), int(match.group(2))
        assert prod_secs == 120
        assert staging_secs >= 600, (
            f"staging duration is {staging_secs}s; needs >= 600s so deploys "
            "and SPOT VM preemptions do not false-page"
        )
