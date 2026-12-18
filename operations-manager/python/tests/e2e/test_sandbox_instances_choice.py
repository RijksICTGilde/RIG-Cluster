"""The instance count as a choice, in a real browser against the sandbox.

Three things a unit test cannot say: the field really renders as a select with the values
the declaration allows, a choice saved through the modal lands in the project file in
Forgejo, and the "HA" tag on the deployment card carries the per-component count as its
hover. The crafted write with text goes through the API, because the select itself can no
longer produce one.
"""

from __future__ import annotations

import contextlib
import logging
import os
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from opi.services.catalog.high_availability.instances import INSTANCES
from tests.e2e.conftest import FORGEJO_VERIFY_SSL
from tests.e2e.helpers import sandbox_api
from tests.e2e.helpers.edit_modal import EditModalHelper
from tests.e2e.helpers.lifecycle import create_project_with_services

if TYPE_CHECKING:
    from playwright.sync_api import Page
    from tests.e2e.helpers.forgejo import ForgejoClient

logger = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.own_project(reason="the walk writes an instance count on a component of its deployment"),
]

_USER_EMAIL = os.environ.get("E2E_SANDBOX_USER", "admin@sandbox.rijksapp.dev")
_API_VERIFY_SSL = FORGEJO_VERIFY_SSL
_COMPONENT = "web"

#: What the select posts under: the deployment-component services map is a real map, so the
#: path has no virtualized segment.
_FIELD = "deployments[{index}]/components[0]/services/high-availability/config/instances"


def _instances_in_the_file(forgejo: ForgejoClient, project: str, deployment: str) -> Any:
    data = forgejo.get_project_yaml(project) or {}
    for dep in data.get("deployments") or []:
        if dep.get("name") != deployment:
            continue
        for entry in dep.get("components") or []:
            if entry.get("reference") == _COMPONENT:
                services = entry.get("services") or {}
                return ((services.get("high-availability") or {}).get("config") or {}).get("instances")
    return None


def _save_the_count(page: Page, sandbox_url: str, project: str, index: int, value: str) -> None:
    modal = EditModalHelper(page, sandbox_url, project, action_timeout_ms=30_000)
    modal.open_detail_page()
    modal.open_edit_modal(f"modal-edit-deployment-{index}", "Deployment bewerken")
    page.select_option(f'select[name="{_FIELD.format(index=index)}"]', value)
    modal.submit_step_expect_progress()
    modal.wait_for_progress_complete(timeout=900_000)


def test_the_instance_count_is_a_choice(sandbox_page: Page, sandbox_url: str, forgejo: ForgejoClient) -> None:
    page = sandbox_page
    created = create_project_with_services(
        page,
        sandbox_url,
        forgejo,
        "rc660inst",
        user_email=_USER_EMAIL,
        services=["publish-on-web"],
        create_timeout=900.0,
    )
    project, api_key = created.name, created.api_key
    try:
        deployment = forgejo.get_first_deployment_name(project)
        sandbox_api.start_task(
            sandbox_url,
            "POST",
            f"/api/v2/projects/{project}/services",
            api_key,
            {"service": "high-availability", "components": [_COMPONENT]},
            verify_ssl=_API_VERIFY_SSL,
        )
        index = 0
        modal = EditModalHelper(page, sandbox_url, project, action_timeout_ms=30_000)
        modal.open_detail_page()
        modal.open_edit_modal(f"modal-edit-deployment-{index}", "Deployment bewerken")

        field = _FIELD.format(index=index)
        options = page.locator(f'select[name="{field}"] option')
        options.first.wait_for(state="attached", timeout=30_000)
        values = [options.nth(i).get_attribute("value") for i in range(options.count())]
        assert values == ["", *[str(n) for n in range(INSTANCES.minimum, INSTANCES.maximum + 1)]], values
        assert "Volgt de deployment" in (options.first.text_content() or "")
        page.screenshot(path="/tmp/rc660-keuzelijst.png")
        modal.close_modal()

        _save_the_count(page, sandbox_url, project, index, str(INSTANCES.maximum))
        assert _instances_in_the_file(forgejo, project, deployment) == INSTANCES.maximum

        # The tag on the deployment card, with the count per component as its hover. Straight
        # at the fragment the detail page lazy-loads, so the card is there without a tab.
        page.goto(
            f"{sandbox_url.rstrip('/')}/projects/details/{project}/argocd-status/{deployment}",
            wait_until="networkidle",
            timeout=60_000,
        )
        # With the title in the selector: the deployments table carries an "HA" tag of its
        # own, and the hover is what the CARD adds.
        hover = f"{_COMPONENT}: {INSTANCES.maximum} instanties"
        tag = page.locator(f'nldd-tag[text="HA"][title="{hover}"]').first
        # Attached and not visible: the fragment renders without the page's stylesheet, so
        # the custom element has no box. The hover itself is the browser's own tooltip on
        # ``title`` and lives outside the page, so there is nothing further to assert here.
        tag.wait_for(state="attached", timeout=120_000)

        _save_the_count(page, sandbox_url, project, index, "")
        assert _instances_in_the_file(forgejo, project, deployment) is None

        # Text through the API: refused, and the file is untouched.
        base = sandbox_url.rstrip("/")
        path = (
            f"/api/v2/projects/{project}/services/high-availability"
            f"/config/deployment/{deployment}/component/{_COMPONENT}"
        )
        with httpx.Client(verify=_API_VERIFY_SSL, timeout=60.0) as client:
            refusal = client.put(f"{base}{path}", headers={"X-API-Key": api_key}, json={"instances": "abc"})
            too_many = client.put(
                f"{base}{path}", headers={"X-API-Key": api_key}, json={"instances": INSTANCES.maximum + 1}
            )
        assert 400 <= refusal.status_code < 500, refusal.text
        assert 400 <= too_many.status_code < 500, too_many.text
        assert f"tussen {INSTANCES.minimum} en {INSTANCES.maximum}" in too_many.text
        assert _instances_in_the_file(forgejo, project, deployment) is None
    finally:
        with contextlib.suppress(Exception):
            sandbox_api.delete_project_via_api(sandbox_url, project, api_key, verify_ssl=_API_VERIFY_SSL)
