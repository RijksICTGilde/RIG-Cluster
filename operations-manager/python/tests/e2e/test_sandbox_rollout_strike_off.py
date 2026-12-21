"""Measured on the cluster: a waiting rollout gives way to a newer one that covers it.

A running task gives way in its ArgoCD wait (`features/task-supersede.md`). A task still in
the queue can give way right away: generating manifests and committing for work the newer
round redoes costs a whole round. This exercises that on a real cluster, with three writes
in quick succession of which the middle one is struck off at the claim.

The scopes are nested on purpose, so the order does not depend on timing: the middle task
overlaps with the running one and therefore cannot run beside it, and is still waiting when
the third arrives.

Running it (needs a sandbox on this commit)::

    E2E_BASE_URL=https://zad.sandbox.rijksapp.dev \
    E2E_SECRET_KEY=<SECRET_KEY of the sandbox> \
    uv run pytest tests/e2e/test_sandbox_rollout_strike_off.py -m "e2e and sandbox" -v -o addopts=""
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import httpx
import pytest
from tests.e2e.conftest import FORGEJO_VERIFY_SSL, SANDBOX_TEST_USER
from tests.e2e.helpers import sandbox_api
from tests.e2e.helpers.lifecycle import RUNNABLE_IMAGE, CreatedProject, create_project_via_wizard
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
    pytest.mark.timeout(1800),
    pytest.mark.own_project(reason="queues three rollouts of its own and reads their task records"),
]

_VERIFY_SSL = FORGEJO_VERIFY_SSL
_COMPONENT = "web"
_SECOND_DEPLOYMENT = "tweede"
#: Generous: a rollout on the busy Kind sandbox waits on ArgoCD.
_TASK_TIMEOUT = 900.0


@pytest.fixture(scope="module")
def project(
    sandbox_context: BrowserContext,
    sandbox_url: str,
    forgejo: ForgejoClient,
) -> Generator[CreatedProject]:
    """A project of its own with the component in two deployments; it cleans itself up."""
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
        sandbox_api.wait_for_task(
            sandbox_url,
            sandbox_api.start_task(
                sandbox_url,
                "POST",
                f"/api/v2/projects/{created.name}/:upsert-deployment",
                created.api_key,
                {
                    "deploymentName": _SECOND_DEPLOYMENT,
                    "components": [{"reference": _COMPONENT, "image": RUNNABLE_IMAGE}],
                },
                verify_ssl=_VERIFY_SSL,
            ),
            created.api_key,
            verify_ssl=_VERIFY_SSL,
            timeout=_TASK_TIMEOUT,
        )
        yield created
    finally:
        page.close()
        if created is not None:
            sandbox_api.delete_project_via_api(sandbox_url, created.name, created.api_key, verify_ssl=_VERIFY_SSL)


def _add_env(project: CreatedProject, sandbox_url: str, path: str, name: str) -> str:
    """Add one env var and return the task id of the rollout, without waiting for it.

    POST, not PATCH: PATCH only changes a name that is already there.
    """
    return sandbox_api.start_task(
        sandbox_url, "POST", path, project.api_key, {"values": {name: "rc645"}}, verify_ssl=_VERIFY_SSL
    )


def _task(project: CreatedProject, sandbox_url: str, task_id: str) -> dict:
    with httpx.Client(verify=_VERIFY_SSL, timeout=30.0) as client:
        response = client.get(f"{sandbox_url.rstrip('/')}/api/tasks/{task_id}", headers={"X-API-Key": project.api_key})
    assert response.status_code in (200, 202), f"task {task_id}: HTTP {response.status_code}: {response.text}"
    return response.json()


def test_a_waiting_rollout_gives_way_to_a_newer_one_that_covers_it(project: CreatedProject, sandbox_url: str) -> None:
    base = f"/api/v2/projects/{project.name}/services/user-env-vars/values"
    component_wide = f"{base}/component/{_COMPONENT}"
    one_deployment = f"{base}/deployment/{project.deployment_name}/component/{_COMPONENT}"

    running = _add_env(project, sandbox_url, component_wide, "RC645_FIRST")
    waiting = _add_env(project, sandbox_url, one_deployment, "RC645_SECOND")
    newest = _add_env(project, sandbox_url, component_wide, "RC645_THIRD")

    # A running rollout may already have read the project file, so the third change gets a
    # task of its own instead of the id of the first.
    assert newest != running, "the third change was handed the id of the rollout that was already running"
    assert newest != waiting, "the third change should not join a waiting rollout of a narrower scope"

    sandbox_api.wait_for_task(sandbox_url, newest, project.api_key, verify_ssl=_VERIFY_SSL, timeout=_TASK_TIMEOUT)

    struck = _task(project, sandbox_url, waiting)
    logger.info("RC-645 struck off: %s", struck)
    assert struck["status"] == "completed"
    assert struck["result"]["status"] == "superseded"
    assert struck["superseded_by"]["task_id"] == newest
    assert struck["started_at"] is None, "a task struck off in the queue was never started"

    # The first one was already running, so it gave way on the other route: same shape, and
    # it may just as well have finished its own round before the third arrived.
    first = _task(project, sandbox_url, running)
    assert first["status"] == "completed", f"the running rollout ended as {first['status']}: {first}"
    if (first.get("result") or {}).get("status") == "superseded":
        assert first["superseded_by"]["task_id"]

    # The values themselves never come back (they may hold secrets); the names do, and they
    # are what tells whether every change survived the hand-overs.
    with httpx.Client(verify=_VERIFY_SSL, timeout=30.0) as client:
        component_names = client.get(
            f"{sandbox_url.rstrip('/')}{component_wide}", headers={"X-API-Key": project.api_key}
        ).json()["values"]
        deployment_names = client.get(
            f"{sandbox_url.rstrip('/')}{one_deployment}", headers={"X-API-Key": project.api_key}
        ).json()["values"]

    assert {"RC645_FIRST", "RC645_THIRD"} <= set(component_names), sorted(component_names)
    assert "RC645_SECOND" in deployment_names, sorted(deployment_names)
