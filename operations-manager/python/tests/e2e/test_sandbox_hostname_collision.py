"""Live sandbox E2E: two deployments of one project never get the same web address (RC-591).

The save gate refuses a deployment that lands on the web address of another deployment of
the same project, and lets a collision that is already stored be saved again. The unit
tests in ``tests/test_webadres_botsing.py`` pin the decision; what they cannot show is the
route the caller walks: a real API key, the real upsert, and the project file in Forgejo as
the record of what was written.

One test walks the four steps of the acceptance in order (asking, refusing, repeating,
and the format with the deployment name in it). A second writes a collision straight into
the zad-projects repo, the way a hand edit in git would, and shows that a later write that
does not touch the address still goes through.

Skips without E2E_BASE_URL.

Running:

    E2E_BASE_URL=https://zad.sandbox.rijksapp.dev \
    E2E_SECRET_KEY=sandbox-dev-secret-key-fixed-for-stable-sessions-32min \
    uv run pytest tests/e2e/test_sandbox_hostname_collision.py -m "e2e and sandbox" -q -o addopts=""
"""

from __future__ import annotations

import base64
import contextlib
import os
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from opi.forms.editables.editable import SERVICE_VIRTUALIZE, apply_virtualize
from opi.services.catalog.publish_on_web.domain_config import DomainSetting, domain_setting_path
from opi.services.catalog.publish_on_web.editables import DOMAIN_REQUEST_SUBDOMAIN_EDITABLE
from tests.e2e.conftest import FORGEJO_PASSWORD, FORGEJO_PROJECTS_REPO, FORGEJO_URL, FORGEJO_USER, FORGEJO_VERIFY_SSL
from tests.e2e.helpers import sandbox_api
from tests.e2e.helpers.edit_modal import EditModalHelper
from tests.e2e.helpers.lifecycle import RUNNABLE_IMAGE, create_project_with_services

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from playwright.sync_api import BrowserContext
    from tests.e2e.helpers.forgejo import ForgejoClient

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.own_project(reason="writes a second deployment and a stored collision into the project it measures"),
]

_API_VERIFY_SSL = os.environ.get("E2E_API_VERIFY_SSL", "false").lower() in ("1", "true", "yes")
_USER_EMAIL = os.environ.get("E2E_SANDBOX_USER", "admin@sandbox.rijksapp.dev")

COMPONENT = "web"
#: The subdomain both deployments ask for; unique per run, so a leftover cannot colour this.
SUBDOMAIN = f"proef-{uuid.uuid4().hex[:6]}"
#: Where the portal screenshot lands, when a run asks for one.
_SHOTS = os.environ.get("E2E_SCREENSHOT_DIR")


def _domain_field(setting: DomainSetting, deployment_index: int) -> str:
    """The rendered field name of a web-address setting; derived, so a move cannot rot it."""
    return apply_virtualize(domain_setting_path(setting, deployment_index), SERVICE_VIRTUALIZE)


def _request_subdomain_field(deployment_index: int) -> str:
    """The rendered field name of the subdomain-request checkbox, read off its editable."""
    return DOMAIN_REQUEST_SUBDOMAIN_EDITABLE.yaml_path.replace("[*]", f"[{deployment_index}]")


def _upsert(sandbox_url: str, project: str, api_key: str, body: dict[str, Any]) -> httpx.Response:
    """The upsert as the caller sees it: the write is in this request, so is its refusal."""
    with httpx.Client(verify=_API_VERIFY_SSL, timeout=60.0) as client:
        return client.post(
            f"{sandbox_url.rstrip('/')}/api/v2/projects/{project}/:upsert-deployment?rollout=false",
            json=body,
            headers={"X-API-Key": api_key, "Content-Type": "application/json"},
        )


def _deployment_config(data: dict[str, Any], deployment_name: str) -> dict[str, Any]:
    """The publish-on-web config of one deployment, as the file holds it."""
    for deployment in data.get("deployments") or []:
        if deployment.get("name") != deployment_name:
            continue
        for entry in deployment.get("services") or []:
            if isinstance(entry, dict) and entry.get("reference") == "publish-on-web":
                return dict(entry.get("config") or {})
    return {}


@pytest.fixture
def project(sandbox_context: BrowserContext, sandbox_url: str, forgejo: ForgejoClient) -> Generator[Any]:
    """A project with publish-on-web and one component; removed again afterwards."""
    page = sandbox_context.new_page()
    try:
        created = create_project_with_services(
            page,
            sandbox_url,
            forgejo,
            "rc591botsing",
            user_email=_USER_EMAIL,
            services=["publish-on-web"],
            component_name=COMPONENT,
            create_timeout=600.0,
        )
    finally:
        page.close()
    try:
        yield created
    finally:
        with contextlib.suppress(Exception):
            sandbox_api.delete_project_via_api(
                sandbox_url, created.name, created.api_key, verify_ssl=_API_VERIFY_SSL, timeout=600
            )


def test_the_four_steps_of_the_acceptance(sandbox_url: str, forgejo: ForgejoClient, project: Any) -> None:
    first = project.deployment_name
    components = [{"reference": COMPONENT, "image": RUNNABLE_IMAGE}]

    # 1. The first deployment asks for the subdomain: written.
    asked = _upsert(
        sandbox_url,
        project.name,
        project.api_key,
        {"deploymentName": first, "components": components, "domain_format": "subdomain", "subdomain": SUBDOMAIN},
    )
    assert asked.status_code == 202, asked.text
    assert _deployment_config(forgejo.get_project_yaml(project.name) or {}, first).get("subdomain") == SUBDOMAIN

    # 2. A second deployment on that very address: refused, and the file is untouched.
    before = forgejo.get_project_file(project.name)
    refused = _upsert(
        sandbox_url,
        project.name,
        project.api_key,
        {"deploymentName": "b", "components": components, "domain_format": "subdomain", "subdomain": SUBDOMAIN},
    )
    assert refused.status_code == 422, refused.text
    message = refused.text
    assert SUBDOMAIN in message
    assert f"'{first}'" in message
    assert forgejo.get_project_file(project.name) == before

    # 3. The first deployment saved again with the same fields: its own address is free.
    again = _upsert(
        sandbox_url,
        project.name,
        project.api_key,
        {"deploymentName": first, "components": components, "domain_format": "subdomain", "subdomain": SUBDOMAIN},
    )
    assert again.status_code == 202, again.text

    # 4. The preview format carries the deployment name, so the same subdomain is free.
    preview = _upsert(
        sandbox_url,
        project.name,
        project.api_key,
        {
            "deploymentName": "b",
            "components": components,
            "domain_format": "deployment-subdomain",
            "subdomain": SUBDOMAIN,
        },
    )
    assert preview.status_code == 202, preview.text

    stored = forgejo.get_project_yaml(project.name) or {}
    assert _deployment_config(stored, "b").get("domain-format") == "deployment-subdomain"
    assert _deployment_config(stored, first).get("domain-format") == "subdomain"


def test_a_collision_written_by_hand_stays_saveable(sandbox_url: str, forgejo: ForgejoClient, project: Any) -> None:
    """The path staging and production need: a stored collision may not lock the project out."""
    first = project.deployment_name
    components = [{"reference": COMPONENT, "image": RUNNABLE_IMAGE}]

    written = _upsert(
        sandbox_url,
        project.name,
        project.api_key,
        {"deploymentName": first, "components": components, "domain_format": "subdomain", "subdomain": SUBDOMAIN},
    )
    assert written.status_code == 202, written.text
    second = _upsert(
        sandbox_url,
        project.name,
        project.api_key,
        {
            "deploymentName": "b",
            "components": components,
            "domain_format": "deployment-subdomain",
            "subdomain": SUBDOMAIN,
        },
    )
    assert second.status_code == 202, second.text

    _rewrite_in_git(
        project.name,
        lambda text: text.replace("domain-format: deployment-subdomain", "domain-format: subdomain"),
    )

    # A change that does not touch the web address: the collision is pre-existing, so the
    # guard lets it through (OPI logs a WARNING naming both deployments).
    image_only = _upsert(
        sandbox_url,
        project.name,
        project.api_key,
        {"deploymentName": first, "components": [{"reference": COMPONENT, "image": RUNNABLE_IMAGE}]},
    )
    assert image_only.status_code == 202, image_only.text

    stored = forgejo.get_project_yaml(project.name) or {}
    assert _deployment_config(stored, "b").get("domain-format") == "subdomain"


def _rewrite_in_git(project_name: str, rewrite: Callable[[str], str]) -> None:
    """Commit a change to the project file straight into zad-projects, as a hand edit does.

    The guard judges what is STORED against what is being written, so a collision has to
    arrive the way one really did: outside OPI.
    """
    path = f"projects/{project_name}.yaml"
    url = f"{FORGEJO_URL.rstrip('/')}/api/v1/repos/{FORGEJO_PROJECTS_REPO.strip('/')}/contents/{path}"
    auth = (FORGEJO_USER, FORGEJO_PASSWORD)
    with httpx.Client(verify=FORGEJO_VERIFY_SSL, timeout=30.0) as client:
        current = client.get(url, auth=auth)
        current.raise_for_status()
        meta = current.json()
        text = base64.b64decode(meta["content"]).decode()
        updated = client.put(
            url,
            auth=auth,
            json={
                "content": base64.b64encode(rewrite(text).encode()).decode(),
                "sha": meta["sha"],
                "message": f"test: botsend webadres in {project_name}",
            },
        )
        updated.raise_for_status()


def test_the_portal_shows_the_refusal(
    sandbox_context: BrowserContext, sandbox_url: str, forgejo: ForgejoClient, project: Any
) -> None:
    """The portal route: the refusal has to be readable on the page, not a generic error."""
    first = project.deployment_name
    components = [{"reference": COMPONENT, "image": RUNNABLE_IMAGE}]

    for body in (
        {"deploymentName": first, "domain_format": "subdomain", "subdomain": SUBDOMAIN},
        {"deploymentName": "b", "domain_format": "deployment-subdomain", "subdomain": SUBDOMAIN},
    ):
        written = _upsert(sandbox_url, project.name, project.api_key, {**body, "components": components})
        assert written.status_code == 202, written.text

    stored = forgejo.get_project_yaml(project.name) or {}
    index = [deployment["name"] for deployment in stored["deployments"]].index("b")
    before = forgejo.get_project_file(project.name)

    page = sandbox_context.new_page()
    try:
        modal = EditModalHelper(page, sandbox_url, project.name)
        modal.open_detail_page()
        modal.open_edit_modal(f"modal-edit-domain-{index}", "Webadres bewerken")

        # The same form as the first deployment, on the subdomain it already holds.
        field = f"select[name='{_domain_field(DomainSetting.DOMAIN_FORMAT, index)}']"
        page.locator(field).wait_for(state="visible", timeout=30000)
        modal.select_with_rerender(page.locator(field), "subdomain")

        # The format change puts the subdomain on a shape that needs approval, so the
        # required request checkbox appears; leaving it unchecked blocks the step.
        request = page.locator(f"input[name='{_request_subdomain_field(index)}']")
        if request.count() > 0:
            request.first.check()

        modal.advance_to_review()
        modal.confirm_review()

        shown = modal.get_body_text()
        if _SHOTS:
            modal.screenshot("rc591-portaal-weigering", Path(_SHOTS))
    finally:
        page.close()

    assert SUBDOMAIN in shown, shown[:2000]
    assert f"'{first}'" in shown, shown[:2000]
    assert forgejo.get_project_file(project.name) == before
