"""Measured on the cluster: the rollout contract says what the API says.

The contract is in ``docs/development/wanneer-een-wijziging-live-is.md``. This exercises the
two cases the unit tests cannot: an ordinary rollout, where R1's three facts have to line up
on a real Application, and a rollout that cannot succeed, where D8 says the task still passes
with a warning.

A rollout that is superseded is already measured by
``tests/e2e/test_sandbox_rollout_strike_off.py``; the later phases of the contract extend this
file with an outage, two rollouts close together and a wake.

Running it (needs a sandbox on this commit)::

    eval "$(sandbox-gegevens --env)"
    uv run pytest tests/e2e/test_sandbox_rollout_contract.py -m "e2e and sandbox" -v -o addopts=""
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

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
    pytest.mark.serial,
    pytest.mark.timeout(2400),
    pytest.mark.own_project(reason="rolls out a broken image on purpose and reads the Application behind it"),
]

_VERIFY_SSL = FORGEJO_VERIFY_SSL
_COMPONENT = "web"
#: Generous: a rollout on the busy Kind sandbox waits on ArgoCD.
_TASK_TIMEOUT = 900.0
#: A tag that does not exist, so the pods can never pull it.
_MISSING_IMAGE = f"{RUNNABLE_IMAGE.split(':')[0]}:deze-tag-bestaat-niet"


@pytest.fixture(scope="module")
def project(
    sandbox_context: BrowserContext,
    sandbox_url: str,
    forgejo: ForgejoClient,
) -> Generator[CreatedProject]:
    """A project of its own with one component; it cleans itself up."""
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


def _get(project: CreatedProject, sandbox_url: str, path: str) -> dict[str, Any]:
    with httpx.Client(verify=_VERIFY_SSL, timeout=30.0) as client:
        response = client.get(f"{sandbox_url.rstrip('/')}{path}", headers={"X-API-Key": project.api_key})
    assert response.status_code in (200, 202), f"GET {path}: HTTP {response.status_code}: {response.text}"
    return response.json()


def _set_env(project: CreatedProject, sandbox_url: str, name: str) -> str:
    """Add one env var on the component in this deployment; returns the rollout's task id."""
    path = (
        f"/api/v2/projects/{project.name}/services/user-env-vars/values"
        f"/deployment/{project.deployment_name}/component/{_COMPONENT}"
    )
    return sandbox_api.start_task(
        sandbox_url, "POST", path, project.api_key, {"values": {name: "contract"}}, verify_ssl=_VERIFY_SSL
    )


def _set_image(project: CreatedProject, sandbox_url: str, image: str) -> str:
    """Point the component at ``image``; returns the rollout's task id."""
    return sandbox_api.start_task(
        sandbox_url,
        "POST",
        f"/api/v2/projects/{project.name}/:upsert-deployment",
        project.api_key,
        {"deploymentName": project.deployment_name, "components": [{"reference": _COMPONENT, "image": image}]},
        verify_ssl=_VERIFY_SSL,
    )


def test_an_ordinary_rollout_reports_rolled_out_and_nothing_pending(project: CreatedProject, sandbox_url: str) -> None:
    """R1: a fresh Healthy on our own revision, with no change left waiting."""
    task_id = _set_env(project, sandbox_url, "CONTRACT_ORDINARY")
    task = sandbox_api.finished_task(
        sandbox_url, task_id, project.api_key, verify_ssl=_VERIFY_SSL, timeout=_TASK_TIMEOUT
    )
    assert task is not None, "the rollout did not reach a terminal state"
    logger.info("rollout contract, ordinary rollout: %s", task)
    assert task["status"] == "completed", task

    status = _get(project, sandbox_url, f"/api/v2/projects/{project.name}/deployments/{project.deployment_name}")
    logger.info("rollout contract, deployment status: %s", status)
    assert status["status"] == "Healthy", status
    assert status["rolled_out_revision"], "nothing says which revision was rolled out"
    assert status["running_sync"] is None, status

    pending = _get(project, sandbox_url, f"/api/v2/projects/{project.name}/pending-rollout")
    assert pending["count"] == 0, pending


def test_an_image_that_does_not_exist_completes_the_rollout_with_a_warning(
    project: CreatedProject, sandbox_url: str
) -> None:
    """D8: the task passes, the deployment is not healthy, and nothing stays pending."""
    try:
        broken = _set_image(project, sandbox_url, _MISSING_IMAGE)
        task = sandbox_api.finished_task(
            sandbox_url, broken, project.api_key, verify_ssl=_VERIFY_SSL, timeout=_TASK_TIMEOUT
        )
        assert task is not None, "the rollout did not reach a terminal state"
        logger.info("rollout contract, broken image rollout: %s", task)
        assert task["status"] == "completed", task

        # The processing result carries the per-component reasons, not the task result.
        failures = ((task.get("result") or {}).get("processing") or {}).get("component_failures") or []
        assert any(row.get("failure_type") == "image_pull" for row in failures), failures

        status = _get(project, sandbox_url, f"/api/v2/projects/{project.name}/deployments/{project.deployment_name}")
        assert status["status"] in ("Progressing", "Degraded"), status

        pending = _get(project, sandbox_url, f"/api/v2/projects/{project.name}/pending-rollout")
        assert pending["count"] == 0, pending
    finally:
        repaired = _set_image(project, sandbox_url, RUNNABLE_IMAGE)
        sandbox_api.finished_task(sandbox_url, repaired, project.api_key, verify_ssl=_VERIFY_SSL, timeout=_TASK_TIMEOUT)
