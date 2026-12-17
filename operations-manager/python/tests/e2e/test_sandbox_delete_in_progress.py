"""RC-592 on the sandbox: what the project page shows while a delete is running.

A delete removes the ArgoCD applications and the namespace first and the project file
last. This measures, in a real browser against a live cluster, what a second tab sees in
that window: the notice, no ArgoCD problems, no action buttons, and after the project
delete a redirect to the project list instead of an error page.

Both phases run in ONE test on ONE project, in order: the deployment delete needs the
project the project delete then takes away.
"""

from __future__ import annotations

import contextlib
import logging
import os
import time
from typing import TYPE_CHECKING

import httpx
import pytest
from tests.e2e.helpers import cluster, sandbox_api
from tests.e2e.helpers.lifecycle import RUNNABLE_IMAGE, create_project_with_services

if TYPE_CHECKING:
    from playwright.sync_api import Page
    from tests.e2e.helpers.forgejo import ForgejoClient

logger = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.own_project(reason="deletes the project it measures"),
]

_USER_EMAIL = os.environ.get("E2E_SANDBOX_USER", "admin@sandbox.rijksapp.dev")
_API_VERIFY_SSL = os.environ.get("E2E_API_VERIFY_SSL", "false").lower() in ("1", "true", "yes")

#: The preview deployment that is added and then deleted first; the deployment the wizard
#: itself makes comes from the project file (``CreatedProject.deployment_name``).
PREVIEW = "pr-1"

#: How long a page reload may keep looking for the notice. A safety net, not a wait: the
#: loop stops as soon as the delete task ends.
WINDOW_BUDGET_SECONDS = 300.0

#: The portal admin whose session the web delete runs under, the same one
#: ``delete_project_via_api`` uses for its teardown.
_SECRET_KEY = os.environ.get("E2E_SECRET_KEY") or os.environ.get("ZAD_SECRET_KEY", "")
_ADMIN = {"sub": "sandbox-e2e-user", "email": sandbox_api.SANDBOX_ADMIN_EMAIL, "name": "Sandbox E2E User"}


def _delete_deployment(sandbox_url: str, project: str, deployment: str, api_key: str) -> str:
    """Fire the delete of one deployment and answer its task id."""
    with httpx.Client(verify=_API_VERIFY_SSL, timeout=60.0) as client:
        response = client.delete(
            f"{sandbox_url.rstrip('/')}/api/v2/projects/{project}/{deployment}",
            headers={"X-API-Key": api_key},
        )
    assert response.status_code == 202, f"the delete was not accepted: {response.status_code} {response.text}"
    location = response.headers.get("Location") or ""
    return location.rsplit("/", 1)[-1] or response.json()["task_id"]


def _reload_until(page: Page, url: str, needle: str, finished) -> str:
    """Reload ``url`` until ``needle`` is on the page, and answer that page's HTML.

    ``finished`` is asked right after a load and says whether the delete is over; there is
    no window left to catch then and the loop stops. Empty means the window was missed,
    which the caller reports as such instead of as a failing assertion about the page.
    """
    deadline = time.monotonic() + WINDOW_BUDGET_SECONDS
    while time.monotonic() < deadline:
        page.goto(url, wait_until="domcontentloaded")
        html = page.content()
        if needle in html:
            return html
        if finished():
            return ""
    return ""


def _task_ended(sandbox_url: str, task: str, api_key: str):
    """A predicate that says whether this task has reached a terminal state."""

    def ended() -> bool:
        status, _ = sandbox_api.task_outcome(sandbox_url, task, api_key, verify_ssl=_API_VERIFY_SSL, timeout=1)
        return status in ("completed", "failed", "cancelled", "superseded")

    return ended


def _measure_deployment_delete(page: Page, sandbox_url: str, name: str, api_key: str, first: str, capture) -> None:
    """Delete the preview and read the pages of both deployments while it runs."""
    preview_page = f"{sandbox_url.rstrip('/')}/projects/{name}/deployments/{PREVIEW}"
    first_page = f"{sandbox_url.rstrip('/')}/projects/{name}/deployments/{first}"
    task = _delete_deployment(sandbox_url, name, PREVIEW, api_key)

    html = _reload_until(
        page, preview_page, "Deze deployment wordt verwijderd", _task_ended(sandbox_url, task, api_key)
    )
    if not html:
        pytest.fail(
            "the delete of the preview was over before a reload caught it; give the test project "
            "more to clean up, or repeat the measurement"
        )
    capture(page, "deployment-wordt-verwijderd")
    assert "probleem gevonden" not in html, "the ArgoCD card reports the delete as a problem"
    assert "Deployment verwijderen" not in html, "the actions of a deployment on its way out are still there"
    assert "Images bewerken" not in html

    page.goto(first_page, wait_until="domcontentloaded")
    other = page.content()
    assert "Deze deployment wordt verwijderd" not in other, f"the notice of {PREVIEW} stands on the page of {first}"
    assert "Deployment verwijderen" in other, "the other deployment lost its own actions"

    status, reason = sandbox_api.task_outcome(sandbox_url, task, api_key, verify_ssl=_API_VERIFY_SSL, timeout=900)
    assert status == "completed", f"the delete of the preview ended {status}: {reason}"

    # After it: the page of a deployment that is gone lands on one that exists.
    page.goto(preview_page, wait_until="domcontentloaded")
    assert f"/projects/{name}/deployments/" in page.url
    assert PREVIEW not in page.url.rsplit("/", 1)[-1]


def _measure_project_delete(page: Page, sandbox_url: str, name: str, capture) -> None:
    """Delete the project and read its page while it runs, then after it."""
    # Through the WEB route and not the API: a project token does not open project.delete
    # (RC-392), and this is also the way a person deletes.
    poll_path = sandbox_api.start_verwijdering(
        sandbox_url, name, secret_key=_SECRET_KEY, gebruiker=_ADMIN, verify_ssl=_API_VERIFY_SSL
    )
    overview = f"{sandbox_url.rstrip('/')}/projects/{name}/details"

    # The redirect to the project list IS the end of the delete, as far as this page knows.
    html = _reload_until(
        page, overview, "Dit project wordt verwijderd", lambda: page.url.rstrip("/").endswith("/projects")
    )
    if not html:
        pytest.fail(
            "the delete of the project was over before a reload caught it; give the test project "
            "more to clean up, or repeat the measurement"
        )
    capture(page, "project-wordt-verwijderd")
    assert "Volg de voortgang op het tabblad Taken" in html
    assert "nog niet uitgerold" not in html
    assert "Niet in ArgoCD" not in html
    assert "Wordt verwijderd" in html, "the status column of the deployment table"
    assert "Project herverwerken" not in html
    assert "Projectgegevens bewerken" not in html
    assert "Project verwijderen" not in html

    outcome = sandbox_api.wacht_tot_de_taak_klaar_is(
        sandbox_url, poll_path, secret_key=_SECRET_KEY, gebruiker=_ADMIN, verify_ssl=_API_VERIFY_SSL, timeout=1800
    )
    logger.info("Delete of project %s: %s", name, outcome)

    # After it: no error page but the project list.
    page.goto(overview, wait_until="domcontentloaded")
    capture(page, "na-het-verwijderen")
    assert page.url.rstrip("/").endswith("/projects"), f"ended up on {page.url}"


def test_the_page_while_a_deployment_and_then_the_project_are_deleted(
    sandbox_page: Page,
    sandbox_url: str,
    forgejo: ForgejoClient,
    capture,
) -> None:
    project = create_project_with_services(
        sandbox_page,
        sandbox_url,
        forgejo,
        "rc592",
        user_email=_USER_EMAIL,
        # Storage so the delete has enough to clean up to reload the page inside its
        # window. No database: cloning its schema needs pg_dump, and OPI ships 17.12
        # against a sandbox server of 18.6, so the clone fails before the measurement.
        services=["publish-on-web", "seaweedfs-storage"],
        create_timeout=900.0,
    )
    name, api_key = project.name, project.api_key
    try:
        task = sandbox_api.start_task(
            sandbox_url,
            "POST",
            f"/api/v2/projects/{name}/:upsert-deployment",
            api_key,
            {
                "deploymentName": PREVIEW,
                "cloneFrom": project.deployment_name,
                "components": [{"reference": "web", "image": RUNNABLE_IMAGE}],
            },
            verify_ssl=_API_VERIFY_SSL,
        )
        sandbox_api.wait_for_task(sandbox_url, task, api_key, verify_ssl=_API_VERIFY_SSL, timeout=900)
        assert cluster.wait_for_project_apps_healthy(name, timeout=600.0), (
            "the ArgoCD applications did not become Healthy, so a delete would measure a half rollout"
        )

        _measure_deployment_delete(sandbox_page, sandbox_url, name, api_key, project.deployment_name, capture)
        _measure_project_delete(sandbox_page, sandbox_url, name, capture)
    finally:
        with contextlib.suppress(Exception):
            sandbox_api.delete_project_via_api(sandbox_url, name, api_key, verify_ssl=_API_VERIFY_SSL, timeout=900)
