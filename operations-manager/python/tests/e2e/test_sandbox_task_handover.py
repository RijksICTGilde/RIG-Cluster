"""RC-643 on the sandbox: a running task survives a shutdown of its pod.

A pod that gets SIGTERM hands its running tasks back to the queue instead of leaving them
``running`` until the stale recovery picks them up two minutes later. This measures that on
a live cluster: start a task, shut the pod down while it runs, and follow the task.
"""

from __future__ import annotations

import logging
import os
import time

import httpx
import pytest
from opi.services.tasks.async_task_service import HANDOVER_MESSAGE
from tests.e2e.helpers import cluster, sandbox_api
from tests.e2e.helpers.lifecycle import RUNNABLE_IMAGE

logger = logging.getLogger(__name__)

pytestmark = [pytest.mark.e2e, pytest.mark.sandbox]

_API_VERIFY_SSL = os.environ.get("E2E_API_VERIFY_SSL", "false").lower() in ("1", "true", "yes")

#: The sandbox runs a single replica, so nothing answers the API between the shutdown and the
#: new pod being ready; measured at around 70s. The task has to finish well inside that plus a
#: refresh, and far inside the stale threshold's retry.
TERMINAL_BUDGET_SECONDS = 420.0


def _task(base_url: str, task_id: str, api_key: str) -> dict | None:
    """Answer the task record, or None while the API is down during the pod swap."""
    try:
        with httpx.Client(verify=_API_VERIFY_SSL, timeout=30.0) as client:
            response = client.get(f"{base_url.rstrip('/')}/api/tasks/{task_id}", headers={"X-API-Key": api_key})
    except httpx.HTTPError:
        return None
    if response.status_code not in (200, 202):
        return None
    return response.json()


def _wait_for_status(base_url: str, task_id: str, api_key: str, wanted: set[str], *, budget: float) -> dict:
    """Poll until the task's status is one of ``wanted``; answer that task record."""
    deadline = time.monotonic() + budget
    last: dict | None = None
    while time.monotonic() < deadline:
        answer = _task(base_url, task_id, api_key)
        if answer is not None:
            last = answer
            if last.get("status") in wanted:
                return last
        time.sleep(2.0)
    raise AssertionError(f"task {task_id} never reached {sorted(wanted)} within {budget:.0f}s (last: {last})")


def test_a_running_task_is_handed_back_when_its_pod_shuts_down(sandbox_url: str, shared_project) -> None:
    if not cluster.kubectl_available():
        pytest.skip("no kubectl access to the sandbox cluster")

    task_id = sandbox_api.start_task(
        sandbox_url,
        "POST",
        f"/api/v2/projects/{shared_project.name}/:refresh",
        shared_project.api_key,
        {},
        verify_ssl=_API_VERIFY_SSL,
    )

    _wait_for_status(sandbox_url, task_id, shared_project.api_key, {"running"}, budget=120.0)
    pod_before = cluster.opi_pod()

    cluster.kubectl("delete", "pod", pod_before, "-n", cluster.OPI_NAMESPACE, "--wait=false")

    terminal = _wait_for_status(
        sandbox_url,
        task_id,
        shared_project.api_key,
        {"completed", "failed", "cancelled"},
        budget=TERMINAL_BUDGET_SECONDS,
    )
    logger.info(
        "task %s ended as '%s' with reason '%s'", task_id, terminal.get("status"), terminal.get("error_message")
    )
    assert terminal["status"] == "completed", f"the task did not survive the shutdown: {terminal}"
    # Only the hand-over writes this reason, so it is the proof that the task was handed back
    # and not simply finished by the old pod before it went down.
    assert terminal.get("error_message") == HANDOVER_MESSAGE, (
        f"the task did not go through the hand-over, so nothing was measured: {terminal}"
    )
    assert cluster.opi_pod() != pod_before, "the pod was not replaced, so nothing was measured"


#: Stale recovery hands the row over ``TASK_WORKER_STALE_THRESHOLD`` seconds after the last
#: heartbeat, and the new pod then has to start, claim and finish the work.
RECOVERY_BUDGET_SECONDS = 900.0


@pytest.mark.serial
@pytest.mark.timeout(1800)
def test_an_interrupted_upsert_completes_and_the_app_runs(sandbox_url: str, shared_project) -> None:
    """An ``:upsert-deployment`` whose pod goes down finishes, and its pod runs.

    The shutdown is a plain pod delete, so the worker hands the row back itself. What this
    adds to the ``:refresh`` above is the work: a deployment that has to be written,
    committed and rolled out, and that is the half-finished state a hand-over may not leave.
    """
    if not cluster.kubectl_available():
        pytest.skip("no kubectl access to the sandbox cluster")

    preview = "rc652up"
    task_id = sandbox_api.start_task(
        sandbox_url,
        "POST",
        f"/api/v2/projects/{shared_project.name}/:upsert-deployment",
        shared_project.api_key,
        {
            "deploymentName": preview,
            "cloneFrom": shared_project.deployment_name,
            "components": [{"reference": "web", "image": RUNNABLE_IMAGE}],
        },
        verify_ssl=_API_VERIFY_SSL,
    )
    try:
        _wait_for_status(sandbox_url, task_id, shared_project.api_key, {"running"}, budget=180.0)
        pod_before = cluster.opi_pod()

        cluster.kubectl("delete", "pod", pod_before, "-n", cluster.OPI_NAMESPACE, "--wait=false")

        terminal = _wait_for_status(
            sandbox_url,
            task_id,
            shared_project.api_key,
            {"completed", "failed", "cancelled"},
            budget=RECOVERY_BUDGET_SECONDS,
        )
        logger.info(
            "upsert task %s ended as '%s' with reason '%s'",
            task_id,
            terminal.get("status"),
            terminal.get("error_message"),
        )
        assert terminal["status"] == "completed", f"the upsert did not survive the shutdown: {terminal}"
        assert cluster.opi_pod() != pod_before, "the pod was not replaced, so nothing was measured"

        namespace = f"rig-{shared_project.name}"
        assert cluster.wait_for(lambda: bool(cluster.running_pod_names(namespace, preview)), timeout=600.0), (
            f"no running pod for '{preview}' in {namespace}"
        )
    finally:
        removal = sandbox_api.start_task(
            sandbox_url,
            "DELETE",
            f"/api/v2/projects/{shared_project.name}/{preview}",
            shared_project.api_key,
            {},
            verify_ssl=_API_VERIFY_SSL,
        )
        logger.info(
            "removal of '%s': %s",
            preview,
            sandbox_api.task_outcome(
                sandbox_url, removal, shared_project.api_key, verify_ssl=_API_VERIFY_SSL, timeout=900.0
            ),
        )
