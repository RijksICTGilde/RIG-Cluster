"""On the sandbox: a project delete whose pod is killed outright still finishes.

The hand-over on a clean shutdown is measured in ``test_sandbox_task_handover.py``. This is
the other end: no SIGTERM reaches the worker, so nothing hands the row back and the stale
recovery has to. Its own module because it creates and deletes a project of its own, which
the shared-project module may not do.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import subprocess
import time
from typing import TYPE_CHECKING

import pytest
from tests.e2e.helpers import cluster, sandbox_api
from tests.e2e.helpers.lifecycle import create_project_with_services

if TYPE_CHECKING:
    from playwright.sync_api import Page
    from tests.e2e.helpers.forgejo import ForgejoClient

logger = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.serial,
    pytest.mark.own_project(reason="force-kills the pod halfway through deleting this project"),
]

_API_VERIFY_SSL = os.environ.get("E2E_API_VERIFY_SSL", "false").lower() in ("1", "true", "yes")
_USER_EMAIL = os.environ.get("E2E_SANDBOX_USER", "admin@sandbox.rijksapp.dev")
_SECRET_KEY = os.environ.get("E2E_SECRET_KEY") or os.environ.get("ZAD_SECRET_KEY", "")
_ADMIN = {"sub": "sandbox-e2e-user", "email": sandbox_api.SANDBOX_ADMIN_EMAIL, "name": "Sandbox E2E User"}

#: Stale recovery hands the row over ``TASK_WORKER_STALE_THRESHOLD`` seconds after the last
#: heartbeat, and the new pod then has to start, claim and finish the teardown.
RECOVERY_BUDGET_SECONDS = 900.0

#: Reads one task row with OPI's own service, inside the pod: a project that is being
#: deleted loses its API key halfway, so ``GET /api/tasks/{id}`` cannot follow its own
#: deletion to the end.
_TASK_ROW_SCRIPT = """
import asyncio
import json
import sys

from opi.core.config import settings
from opi.services.tasks.async_task_service import AsyncTaskService


async def main():
    task = await AsyncTaskService(cluster=settings.CLUSTER_MANAGER).get_task(sys.argv[1])
    print("TASKROW:" + json.dumps(task, default=str))


asyncio.run(main())
"""


def _task_row(task_id: str) -> dict | None:
    """The task row as the database holds it, read in the OPI pod.

    ``None`` while no pod can answer: between the kill and the replacement being ready there
    is none, and that is the window this test deliberately creates.
    """
    encoded = base64.b64encode(_TASK_ROW_SCRIPT.encode()).decode()
    try:
        output = cluster.kubectl(
            "exec",
            cluster.opi_pod(),
            "-n",
            cluster.OPI_NAMESPACE,
            "--",
            "sh",
            "-c",
            f"cd /app && echo {encoded} | base64 -d > /tmp/read_task_row.py "
            f"&& PYTHONPATH=/app python /tmp/read_task_row.py {task_id}",
            timeout=300.0,
        )
    except AssertionError, RuntimeError, subprocess.SubprocessError:
        return None
    lines = [line for line in output.splitlines() if line.startswith("TASKROW:")]
    if not lines:
        return None
    row = json.loads(lines[-1][len("TASKROW:") :])
    assert row, f"task {task_id} is not in the database"
    return row


def _wait_for_row_status(task_id: str, wanted: set[str], *, budget: float) -> dict:
    """Poll the task row until its status is one of ``wanted``; answer that row."""
    deadline = time.monotonic() + budget
    last: dict | None = None
    while time.monotonic() < deadline:
        last = _task_row(task_id) or last
        if (last or {}).get("status") in wanted:
            return last or {}
        time.sleep(5.0)
    raise AssertionError(f"task {task_id} never reached {sorted(wanted)} within {budget:.0f}s (last: {last})")


#: The task id in the poll path of a progress fragment. On the id and not on the path
#: around it: the web routes and the wizard poll the same fragment over two different paths
#: (``/projects/{name}/task-progress/{id}`` and ``/projects/progress/{id}/fragment``).
_TASK_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _task_id_of(poll_path: str) -> str:
    """The task id out of the progress fragment's own poll path."""
    found = _TASK_ID.search(poll_path)
    assert found, f"the progress fragment does not poll a task: {poll_path!r}"
    return found.group(0)


def _force_kill_opi() -> str:
    """Kill the OPI pod without a grace period and answer the name it had."""
    pod = cluster.opi_pod()
    cluster.kubectl("delete", "pod", pod, "-n", cluster.OPI_NAMESPACE, "--grace-period=0", "--force", "--wait=false")
    return pod


@pytest.mark.timeout(2400)
def test_a_force_killed_delete_is_recovered_and_finishes(
    sandbox_page: Page, sandbox_url: str, forgejo: ForgejoClient
) -> None:
    """A delete whose pod is killed outright moves to another pod and still tears it down.

    No SIGTERM reaches the worker here, so nothing hands the row back: the stale recovery
    has to do it. A ``failed`` written by the killed pod shows up here too, because it ends
    the task on ``failed`` instead of ``completed``.
    """
    if not cluster.kubectl_available():
        pytest.skip("no kubectl access to the sandbox cluster")

    project = create_project_with_services(
        sandbox_page,
        sandbox_url,
        forgejo,
        "rc652del",
        user_email=_USER_EMAIL,
        services=["publish-on-web"],
        create_timeout=900.0,
    )

    try:
        poll_path = sandbox_api.start_verwijdering(
            sandbox_url, project.name, secret_key=_SECRET_KEY, gebruiker=_ADMIN, verify_ssl=_API_VERIFY_SSL
        )
        task_id = _task_id_of(poll_path)
        running = _wait_for_row_status(task_id, {"running"}, budget=180.0)
        attempts_before = running["attempt_count"]
        claimed_before = running["claimed_by"]

        pod_before = _force_kill_opi()

        terminal = _wait_for_row_status(task_id, {"completed", "failed", "cancelled"}, budget=RECOVERY_BUDGET_SECONDS)
        logger.info("delete task %s ended as '%s'", task_id, terminal.get("status"))
        assert terminal["status"] == "completed", f"the delete did not survive the kill: {terminal}"
        assert terminal["attempt_count"] == attempts_before + 1, (
            f"the row was not handed over, so nothing was measured: {terminal}"
        )
        assert terminal["claimed_by"] not in (None, claimed_before), (
            f"the delete was finished by the pod that was killed: {terminal}"
        )
        assert cluster.opi_pod() != pod_before, "the pod was not replaced, so nothing was measured"

        assert not cluster.namespace_exists(f"rig-{project.name}"), "the namespace is still there"
        left = cluster.resource_names("applications", cluster.OPI_NAMESPACE)
        assert [name for name in left if name.startswith(project.name)] == [], f"ArgoCD still has {left}"
        projects = cluster.resource_names("appprojects", cluster.OPI_NAMESPACE)
        assert [name for name in projects if name.startswith(project.name)] == [], f"AppProject left: {projects}"
    finally:
        sandbox_api.delete_project_via_api(sandbox_url, project.name, project.api_key, verify_ssl=_API_VERIFY_SSL)
