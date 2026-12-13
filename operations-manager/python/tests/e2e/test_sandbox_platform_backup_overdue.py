"""Measure the platform database backup's overdue reporting on a live cluster.

The CronJob rig-db-platform-backup runs outside OPI. This test measures that OPI detects
both failed runs (the same morning) and runs never attempted (after a day). It patches the
CronJob to a 3-minute schedule, breaks the backup, waits for the ERROR, then fixes it and
waits for the gauge to update. The fixture disables ArgoCD auto-sync so the patch survives.
"""

from __future__ import annotations

import datetime
import json
import logging
from typing import TYPE_CHECKING, Any

import pytest
from tests.e2e.helpers import cluster

if TYPE_CHECKING:
    from collections.abc import Generator

logger = logging.getLogger(__name__)

pytestmark = [pytest.mark.e2e, pytest.mark.sandbox, pytest.mark.serial, pytest.mark.slow, pytest.mark.timeout(2400)]

CRONJOB = "rig-db-platform-backup"
#: ArgoCD label naming the Application that owns the CronJob.
INSTANCE_LABEL = "app.kubernetes.io/instance"

#: 3-minute schedule so the test doesn't wait until 02:30.
TEST_SCHEDULE = "*/3 * * * *"
#: A host that doesn't exist; pg_dump fails and the run ends failed.
BROKEN_HOST = "rig-db-rw-does-not-exist"
GOOD_HOST = "rig-db-rw"

#: Two scheduler ticks (600s each) plus cluster latency.
TWO_TICKS = 1500.0
#: A 3-minute slot plus the run itself; backoffLimit 1 means two pods per failed run.
RUN_WAIT = 600.0


def _kubectl(*args: str, timeout: float = 60.0) -> str:
    result = cluster._run(list(args), timeout=timeout)
    assert result.returncode == 0, f"kubectl {' '.join(args[:4])} failed: {result.stderr.strip()[:300]}"
    return result.stdout


def _cronjob() -> dict[str, Any]:
    return cluster.get_json_strict("get", "cronjob", CRONJOB, "-n", cluster.OPI_NAMESPACE)


def _patch_pghost(host: str) -> None:
    """Patch PGHOST in the backup container's env list."""
    env = _cronjob()["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["env"]
    index = next(i for i, pair in enumerate(env) if pair["name"] == "PGHOST")
    patch = [{"op": "replace", "path": _pghost_path(index), "value": host}]
    _kubectl("patch", "cronjob", CRONJOB, "-n", cluster.OPI_NAMESPACE, "--type", "json", "-p", json.dumps(patch))


def _pghost_path(index: int) -> str:
    return f"/spec/jobTemplate/spec/template/spec/containers/0/env/{index}/value"


def _patch_schedule(schedule: str) -> None:
    _kubectl(
        "patch",
        "cronjob",
        CRONJOB,
        "-n",
        cluster.OPI_NAMESPACE,
        "--type",
        "merge",
        "-p",
        json.dumps({"spec": {"schedule": schedule}}),
    )


def _infra_application() -> str:
    """The Application that owns the CronJob, by instance label. Name varies per cluster."""
    name = (_cronjob()["metadata"].get("labels") or {}).get(INSTANCE_LABEL)
    assert name, f"CronJob {CRONJOB} has no {INSTANCE_LABEL} label, so its owner is unknown"
    return name


def _automated() -> dict[str, Any] | None:
    """Return syncPolicy.automated from the Application (what causes self-heal)."""
    app = cluster.get_json_strict("get", "application", _infra_application(), "-n", cluster.OPI_NAMESPACE)
    return (app["spec"].get("syncPolicy") or {}).get("automated")


def _set_automated(automated: dict[str, Any] | None) -> None:
    """Set or clear syncPolicy.automated, leaving syncOptions untouched."""
    _kubectl(
        "patch",
        "application",
        _infra_application(),
        "-n",
        cluster.OPI_NAMESPACE,
        "--type",
        "merge",
        "-p",
        json.dumps({"spec": {"syncPolicy": {"automated": automated}}}),
    )


def _gauge(name: str) -> float:
    value = cluster.opi_metric(name)
    assert value is not None, f"{name} is not on /metrics"
    return value


def _overdue_lines(since: str) -> list[str]:
    return [line for line in cluster.opi_log_since(since).splitlines() if "Platform database backup overdue" in line]


@pytest.fixture(scope="module")
def detached_cronjob() -> Generator[dict[str, Any]]:
    """The CronJob on a 3-minute schedule, with ArgoCD auto-sync disabled."""
    if not cluster.kubectl_available():
        pytest.skip("kubectl not available; this measurement runs on the sandbox")

    previous_automated = _automated()
    previous_schedule = _cronjob()["spec"]["schedule"]
    try:
        _set_automated(None)
        assert _automated() is None, "auto-sync reappeared; stop before patching"
        _patch_schedule(TEST_SCHEDULE)
        yield {"previous_schedule": previous_schedule}
    finally:
        _patch_pghost(GOOD_HOST)
        _patch_schedule(previous_schedule)
        _set_automated(previous_automated)


def test_a_failed_run_becomes_an_error(detached_cronjob: dict[str, Any]) -> None:
    """A failed run reports as ERROR the same morning."""
    since = cluster.now_rfc3339()
    _patch_pghost(BROKEN_HOST)

    def _run_failed() -> bool:
        status = _cronjob().get("status", {})
        latest = status.get("lastScheduleTime")
        return bool(latest) and not status.get("active") and latest != status.get("lastSuccessfulTime")

    assert cluster.wait_for(_run_failed, timeout=RUN_WAIT, interval=15.0), "no failed scheduled run observed"
    assert cluster.wait_for(lambda: bool(_overdue_lines(since)), timeout=TWO_TICKS, interval=30.0), (
        "OPI did not log an ERROR about the platform backup within two ticks"
    )

    lines = _overdue_lines(since)
    assert len(lines) == 1, f"at most one ERROR per interval, got: {lines}"
    assert "did not succeed" in lines[0], lines[0]
    assert _gauge("opi_platform_backup_unknown") == 0.0, "CronJob should have been readable"


def test_a_successful_run_sets_the_gauge_and_stays_quiet(detached_cronjob: dict[str, Any]) -> None:
    """A successful run updates the gauge and suppresses further errors."""
    since = cluster.now_rfc3339()
    _patch_pghost(GOOD_HOST)

    def _run_succeeded() -> bool:
        """The run belongs to the last schedule slot, and is not older.
        Not checking equality: lastScheduleTime is the slot (12:09:00), lastSuccessfulTime
        is when the run finished (12:09:16).
        """
        status = _cronjob().get("status", {})
        success, slot = status.get("lastSuccessfulTime"), status.get("lastScheduleTime")
        return bool(success) and bool(slot) and success >= slot

    assert cluster.wait_for(_run_succeeded, timeout=RUN_WAIT, interval=15.0), "no successful scheduled run observed"

    # Back to the daily schedule, so no further run moves lastSuccessfulTime while the gauge
    # catches up on the next tick (600s); that is what lets the wait below measure equality.
    _patch_schedule(detached_cronjob["previous_schedule"])
    assert cluster.wait_for(lambda: not _cronjob().get("status", {}).get("active"), timeout=RUN_WAIT, interval=15.0), (
        "a backup run was still active after the schedule went back to daily"
    )

    expected = _cronjob()["status"]["lastSuccessfulTime"]
    moment = datetime.datetime.fromisoformat(expected).timestamp()
    assert cluster.wait_for(
        lambda: _gauge("opi_platform_backup_last_success_timestamp_seconds") == moment,
        timeout=TWO_TICKS,
        interval=30.0,
    ), f"gauge did not follow lastSuccessfulTime ({expected})"
    assert _overdue_lines(since) == [], "no new ERROR after a successful run"
