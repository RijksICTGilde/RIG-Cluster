"""Live sandbox E2E for the name rules (issues #384 and #382).

The unit tests weigh the guards on a dict. What only a real cluster proves is that a
refused name never reaches ``zad-projects``: the entrance, the use case and the store
together have to stop before the commit, and the accepted name has to roll out.

Skips when E2E_BASE_URL is unset.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import httpx
import pytest
from opi.utils.project_names import invalid_new_project_name
from tests.e2e.helpers import cluster, sandbox_api
from tests.e2e.helpers.lifecycle import RUNNABLE_IMAGE, create_project_via_wizard

if TYPE_CHECKING:
    from tests.e2e.helpers.forgejo import ForgejoClient

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.timeout(1800),
    pytest.mark.own_project(reason="checks the wizard-generated name and the whole project file"),
]

_VERIFY_SSL = os.environ.get("E2E_API_VERIFY_SSL", "false").lower() in ("1", "true", "yes")
_USER_EMAIL = os.environ.get("E2E_SANDBOX_USER", "admin@sandbox.rijksapp.dev")


@pytest.fixture(scope="module")
def name_rules_project(sandbox_context, sandbox_url: str, forgejo: ForgejoClient):
    """One project created through the real wizard, deleted afterwards."""
    page = sandbox_context.new_page()
    try:
        project = create_project_via_wizard(page, sandbox_url, forgejo, display_name="namen", user_email=_USER_EMAIL)
    finally:
        page.close()
    try:
        yield project
    finally:
        sandbox_api.delete_project_via_api(sandbox_url, project.name, project.api_key, verify_ssl=_VERIFY_SSL)


def _upsert_body(deployment_name: str) -> dict:
    return {"deploymentName": deployment_name, "components": [{"reference": "web", "image": RUNNABLE_IMAGE}]}


def _deployment_names(forgejo: ForgejoClient, project_name: str) -> list[str]:
    data = forgejo.get_project_yaml(project_name) or {}
    return [str(deployment.get("name")) for deployment in data.get("deployments") or []]


def test_a_generated_project_name_follows_the_rule(name_rules_project) -> None:
    """The wizard derives the technical name, so it may never need the stricter rule."""
    assert invalid_new_project_name(name_rules_project.name) is None


def test_an_uppercase_deployment_name_is_refused_without_a_commit(
    name_rules_project, sandbox_url: str, forgejo: ForgejoClient
) -> None:
    """Issue #384: every lookup on a deployment is case sensitive, so ``Prod`` is refused."""
    before = forgejo.get_project_file(name_rules_project.name)

    with httpx.Client(verify=_VERIFY_SSL, timeout=60.0) as client:
        response = client.post(
            f"{sandbox_url.rstrip('/')}/api/v2/projects/{name_rules_project.name}/:upsert-deployment",
            headers={"X-API-Key": name_rules_project.api_key, "Content-Type": "application/json"},
            json=_upsert_body("Prod"),
        )

    assert response.status_code == 400, f"HTTP {response.status_code}: {response.text}"
    assert "Suggested: prod" in response.text
    assert forgejo.get_project_file(name_rules_project.name) == before, "the refused name still changed the file"


def test_the_lowercase_deployment_name_is_written_and_rolls_out(
    name_rules_project, sandbox_url: str, forgejo: ForgejoClient
) -> None:
    """The same call with the suggested name is the one that goes through."""
    task_id = sandbox_api.start_task(
        sandbox_url,
        "POST",
        f"/api/v2/projects/{name_rules_project.name}/:upsert-deployment",
        name_rules_project.api_key,
        _upsert_body("prod"),
        verify_ssl=_VERIFY_SSL,
    )
    sandbox_api.wait_for_task(sandbox_url, task_id, name_rules_project.api_key, verify_ssl=_VERIFY_SSL, timeout=600.0)

    assert "prod" in _deployment_names(forgejo, name_rules_project.name)
    assert cluster.wait_for_project_apps_healthy(name_rules_project.name, timeout=600.0), (
        "the ArgoCD applications of the project did not become Healthy"
    )
