"""A failed staging deploy must not leave staging scaled to 0 (issue #1992).

``infra_v2/cloudbuild-staging.yaml`` scales the staging MIG to 0 (to free the
data disk for a fresh production clone) and only its last step,
``start-staging``, scales it back to 1. Cloud Build has no ``finally`` step, so
any failure in between used to end the build with staging at size 0 -- dark
until the next *successful* push to ``main``, which can be weeks away.

Two guards close that window, and these tests pin both against the real file:

* **Ordering.** The image build, both pushes and both compose uploads finish
  before ``prepare-staging-disk`` scales down, so a broken Dockerfile or a
  registry hiccup fails the deploy while the old instance keeps serving.
* **Restore on failure.** ``prepare-staging-disk`` itself (snapshot, disk
  delete/create) traps its exit and scales the MIG back to 1 when it fails --
  unless the staging disk no longer exists, since a new instance could not
  attach it and would only crash-loop.

The restore tests **execute** the real step script under ``bash``. The one
stand-in is ``gcloud``: Cloud Build runs it against the live project, which a
test cannot touch. It records every call and keeps disk existence in a marker
file so delete/create/describe behave like the real API (same decision as for
``toolbox`` in ``test_compose_download_fallback.py``). Cloud Build's own
substitution (``${_VAR}`` and ``$$`` -> ``$``) is applied first, exactly as the
builder does before handing the script to bash.
"""

import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

# backend_v2/tests/unit/<this file> -> repo root is parents[3]
_REPO_ROOT = Path(__file__).resolve().parents[3]
_CLOUDBUILD = _REPO_ROOT / "infra_v2" / "cloudbuild-staging.yaml"

_SCALE_DOWN_STEP = "prepare-staging-disk"
_SCALE_UP_STEP = "start-staging"
# Everything that can fail for reasons unrelated to the disk clone.
_PUBLISH_STEPS = {
    "build",
    "push-sha",
    "push-latest",
    "upload-compose",
    "upload-compose-tunnel",
}

# Emulates the gcloud calls prepare-staging-disk makes. Disk existence lives in
# "$STUB_STATE/<disk>.exists"; FAIL_ON names the one subcommand that fails.
_GCLOUD_STAND_IN = r"""#!/bin/bash
echo "gcloud $*" >> "$STUB_CALL_LOG"
sub="$2 $3"
case "$*" in
  *"$FAIL_ON"*) [ -n "$FAIL_ON" ] && { echo "stub: forced failure of $FAIL_ON" >&2; exit 1; } ;;
esac
case "$sub" in
  "instance-groups managed")
    exit 0 ;;   # resize / list-instances (no instances listed = terminated)
  "disks describe")
    [ -e "$STUB_STATE/$4.exists" ] ;;   # --format=value(users) prints nothing
  "disks delete")
    rm -f "$STUB_STATE/$4.exists" ;;
  "disks create")
    touch "$STUB_STATE/$4.exists" ;;
  "snapshots create"|"snapshots delete")
    exit 0 ;;
  *)
    echo "stub: unexpected gcloud call: $*" >&2; exit 2 ;;
esac
"""


def _steps(source: str) -> dict[str, list[str]]:
    """Map each step id to its waitFor list, in file order."""
    blocks = re.split(r"\n  - name: ", source.split("\nsteps:\n", 1)[1])
    steps: dict[str, list[str]] = {}
    for block in blocks:
        step_id = re.search(r"\n    id: '([^']+)'", "\n" + block)
        if not step_id:
            continue
        wait = re.search(r"\n    waitFor: \[([^\]]*)\]", block)
        # No waitFor means "after every earlier step" in Cloud Build.
        steps[step_id.group(1)] = (
            re.findall(r"'([^']+)'", wait.group(1)) if wait else list(steps)
        )
    return steps


def _ancestors(steps: dict[str, list[str]], step_id: str) -> set[str]:
    seen: set[str] = set()
    stack = list(steps[step_id])
    while stack:
        dep = stack.pop()
        if dep != "-" and dep not in seen:
            seen.add(dep)
            stack.extend(steps[dep])
    return seen


def _step_script(source: str, step_id: str) -> str:
    """Return a step's bash script with Cloud Build substitutions applied."""
    start = source.index(f"    id: '{step_id}'")
    body = source[start:].split("      - |\n", 1)[1].split("\n    waitFor:", 1)[0]
    script = textwrap.dedent(body)
    subs = dict(re.findall(r"\n  (_[A-Z_]+): (\S+)", source))
    subs["BUILD_ID"] = "test-build"
    for key, value in subs.items():
        script = script.replace("${" + key + "}", value)
    return script.replace("$$", "$")


def _run_scale_down(tmp_path: Path, fail_on: str = "") -> tuple[int, str, str]:
    """Run prepare-staging-disk; return (exit code, output, gcloud call log)."""
    source = _CLOUDBUILD.read_text()
    subs = dict(re.findall(r"\n  (_[A-Z_]+): (\S+)", source))
    bin_dir = tmp_path / "bin"
    state = tmp_path / "state"
    bin_dir.mkdir()
    state.mkdir()
    stub = bin_dir / "gcloud"
    stub.write_text(_GCLOUD_STAND_IN)
    stub.chmod(0o755)
    for disk in (subs["_PROD_DISK"], subs["_STAGING_DISK"]):
        (state / f"{disk}.exists").touch()
    call_log = tmp_path / "gcloud-calls.log"
    call_log.touch()

    proc = subprocess.run(
        ["bash", "-c", _step_script(source, _SCALE_DOWN_STEP)],
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "STUB_CALL_LOG": str(call_log),
            "STUB_STATE": str(state),
            "FAIL_ON": fail_on,
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    output = proc.stdout + proc.stderr
    calls = call_log.read_text()
    print(f"--- exit {proc.returncode} (FAIL_ON={fail_on!r}) ---\n{output}")
    print(f"--- gcloud calls ---\n{calls}")
    return proc.returncode, output, calls


def _resizes(calls: str) -> list[str]:
    return re.findall(r"resize \S+ --size=(\d+)", calls)


def test_publish_steps_finish_before_staging_is_scaled_down():
    steps = _steps(_CLOUDBUILD.read_text())
    print(f"steps and waitFor: {steps}")
    before_scale_down = _ancestors(steps, _SCALE_DOWN_STEP)
    missing = _PUBLISH_STEPS - before_scale_down
    assert not missing, (
        f"{sorted(missing)} can still fail after {_SCALE_DOWN_STEP} has scaled "
        f"staging to 0, leaving it dark until the next push (issue #1992). "
        f"{_SCALE_DOWN_STEP} waits on: {sorted(before_scale_down)}"
    )


def test_scale_up_runs_last_after_the_disk_step():
    steps = _steps(_CLOUDBUILD.read_text())
    assert _SCALE_DOWN_STEP in _ancestors(steps, _SCALE_UP_STEP)
    # Nothing else may run after start-staging and fail with staging restarting.
    dependents = [s for s in steps if _SCALE_UP_STEP in _ancestors(steps, s)]
    assert dependents == [], f"steps after {_SCALE_UP_STEP}: {dependents}"


@pytest.mark.parametrize(
    "fail_on",
    ["snapshots create", "disks delete"],
    ids=["snapshot-fails", "disk-delete-fails"],
)
def test_disk_step_failure_restores_staging_while_the_disk_exists(tmp_path, fail_on):
    code, output, calls = _run_scale_down(tmp_path, fail_on=fail_on)
    assert code != 0, "the step must still fail the build"
    assert _resizes(calls) == ["0", "1"], (
        f"expected scale to 0 then restore to 1 after '{fail_on}' failed, "
        f"got resizes {_resizes(calls)}"
    )
    assert "restoring staging MIG to size 1" in output


def test_disk_step_does_not_restore_when_the_staging_disk_is_gone(tmp_path):
    # Old disk deleted, new one failed to create: an instance could not attach
    # anything, so scaling up would only crash-loop the MIG.
    code, output, calls = _run_scale_down(tmp_path, fail_on="disks create")
    assert code != 0
    assert _resizes(calls) == ["0"], f"got resizes {_resizes(calls)}"
    assert "does not exist - staging left at size 0" in output
    assert "Manual fix:" in output


def test_successful_disk_step_leaves_scale_up_to_start_staging(tmp_path):
    code, output, calls = _run_scale_down(tmp_path)
    assert code == 0, output
    assert _resizes(calls) == [
        "0"
    ], f"the trap must not fire on success; got resizes {_resizes(calls)}"
    assert "Staging disk cloned from production" in output


def test_bash_is_available():
    assert shutil.which("bash"), "bash is required to execute the deploy step"
