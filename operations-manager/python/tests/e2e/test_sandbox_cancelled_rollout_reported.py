"""Measured on the cluster: a cancelled rollout keeps reporting the change it left behind.

A cancelled `rollout_project` has saved but not rolled out, so the project file runs ahead of
the cluster. `pending_rollout` keeps counting it: a client following `superseded_by` ends on
that `cancelled` task and has to see that work is left behind.

Two writes in a row: the first runs, the second waits, and that second one is cancelled. The
counter must keep reporting it until a run has read the project file again.

Running it (needs a sandbox on this commit)::

    eval "$(sandbox-gegevens --env)"
    uv run pytest tests/e2e/test_sandbox_cancelled_rollout_reported.py -m "e2e and sandbox" -v
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import httpx
import pytest
from tests.e2e.conftest import FORGEJO_VERIFY_SSL, SANDBOX_TEST_USER
from tests.e2e.helpers import sandbox_api
from tests.e2e.helpers.cluster import wait_for
from tests.e2e.helpers.lifecycle import CreatedProject, create_project_via_wizard
from tests.e2e.helpers.wizard import unique_project_name

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from collections.abc import Generator

    from playwright.sync_api import BrowserContext
    from tests.e2e.helpers.forgejo import ForgejoClient

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.slow,
    pytest.mark.timeout(1500),
    pytest.mark.own_project(reason="queues and cancels rollouts of its own project"),
]

_VERIFY_SSL = FORGEJO_VERIFY_SSL
_COMPONENT = "web"
#: Generous: a rollout on the busy Kind sandbox waits for ArgoCD.
_TASK_TIMEOUT = 420.0


@pytest.fixture(scope="module")
def project(
    sandbox_context: BrowserContext,
    sandbox_url: str,
    forgejo: ForgejoClient,
) -> Generator[CreatedProject]:
    page = sandbox_context.new_page()
    created: CreatedProject | None = None
    try:
        created = create_project_via_wizard(
            page,
            sandbox_url,
            forgejo,
            unique_project_name(),
            user_email=SANDBOX_TEST_USER["email"],
            component_name=_COMPONENT,
        )
        yield created
    finally:
        page.close()
        if created is not None:
            sandbox_api.delete_project_via_api(sandbox_url, created.name, created.api_key, verify_ssl=_VERIFY_SSL)


def _add_values(project: CreatedProject, sandbox_url: str, path: str, values: dict[str, str]) -> str:
    # POST adds a name, PATCH changes one that already exists. Both writes here are new names.
    return sandbox_api.start_task(
        sandbox_url,
        "POST",
        f"/api/v2/projects/{project.name}/services/user-env-vars/values{path}",
        project.api_key,
        {"values": values},
        verify_ssl=_VERIFY_SSL,
    )


def _get(project: CreatedProject, sandbox_url: str, path: str) -> httpx.Response:
    with httpx.Client(verify=_VERIFY_SSL, timeout=60.0) as client:
        return client.get(f"{sandbox_url.rstrip('/')}{path}", headers={"X-API-Key": project.api_key})


def _task(project: CreatedProject, sandbox_url: str, task_id: str) -> dict:
    return _get(project, sandbox_url, f"/api/tasks/{task_id}").json()


def _pending_rollout(project: CreatedProject, sandbox_url: str) -> dict:
    response = _get(project, sandbox_url, f"/api/v2/projects/{project.name}/pending-rollout")
    assert response.status_code == 200, f"pending-rollout returned {response.status_code}: {response.text}"
    return response.json()


def _cancel(project: CreatedProject, sandbox_url: str, task_id: str) -> httpx.Response:
    with httpx.Client(verify=_VERIFY_SSL, timeout=60.0) as client:
        return client.post(
            f"{sandbox_url.rstrip('/')}/api/tasks/{task_id}/:cancel", headers={"X-API-Key": project.api_key}
        )


def test_a_cancelled_rollout_stays_reported(project: CreatedProject, sandbox_url: str) -> None:
    """Cancel the waiting one of two rollouts, and read what the counter says afterwards.

    One test and not three, because it is a chain: the second rollout can only wait while the
    first runs, and cancelling only works while it waits.
    """
    running = _add_values(
        project,
        sandbox_url,
        f"/deployment/{project.deployment_name}/component/{_COMPONENT}",
        {"CANCELLED_DEPLOYMENT": "one"},
    )
    waiting = _add_values(project, sandbox_url, f"/component/{_COMPONENT}", {"CANCELLED_COMPONENT": "two"})
    assert waiting != running, "The second write should get a task of its own"

    assert _task(project, sandbox_url, waiting)["status"] == "pending", (
        f"The second rollout is not waiting, so there is nothing to cancel: {_task(project, sandbox_url, waiting)}"
    )

    cancelled = _cancel(project, sandbox_url, waiting)
    assert cancelled.status_code == 200, f"Cancelling returned {cancelled.status_code}: {cancelled.text}"

    task = _task(project, sandbox_url, waiting)
    logger.info("Cancelled task: %s", task)
    assert task["status"] == "cancelled", task
    assert task["pending_rollout"]["count"] >= 1, (
        f"The task response reports no pending change after cancelling: {task['pending_rollout']}"
    )

    pending = _pending_rollout(project, sandbox_url)
    assert pending["count"] >= 1, f"pending-rollout reports nothing after cancelling: {pending}"
    logger.info("Cancelled rollout reported: %s", pending)

    # Cancelling a task that is already running is not a cancellation.
    refused = _cancel(project, sandbox_url, running)
    assert refused.status_code == 409, f"Cancelling the running one returned {refused.status_code}: {refused.text}"

    sandbox_api.finished_task(sandbox_url, running, project.api_key, verify_ssl=_VERIFY_SSL, timeout=_TASK_TIMEOUT)
    # The running one read the project file before the cancellation, so it does not clear it.
    assert _pending_rollout(project, sandbox_url)["count"] >= 1

    sandbox_api.wait_for_task(
        sandbox_url,
        sandbox_api.start_task(
            sandbox_url,
            "POST",
            f"/api/v2/projects/{project.name}/:refresh",
            project.api_key,
            {},
            verify_ssl=_VERIFY_SSL,
        ),
        project.api_key,
        verify_ssl=_VERIFY_SSL,
        timeout=_TASK_TIMEOUT,
    )
    assert wait_for(lambda: _pending_rollout(project, sandbox_url)["count"] == 0, timeout=120.0, interval=5), (
        f"The counter stays up after reprocessing: {_pending_rollout(project, sandbox_url)}"
    )
