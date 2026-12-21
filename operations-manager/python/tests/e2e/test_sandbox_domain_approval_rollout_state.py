"""Live sandbox E2E: a domain approval leaves the same rollout state as an owner refresh (RC-604).

Ticket RijksICTGilde/RIG-Cluster#256 reported ``rolled_out_revision`` empty right after a
platform admin had approved a domain in the portal, while ``sync_revision`` was filled and
the deployment was Healthy. That measurement predates RC-530 (every write on one rollout
path) and it compared an approval on staging against an owner refresh on the sandbox, on two
different OPI versions.

This test puts both paths next to each other, on one project and one OPI: the owner asks for
a domain with ``rollout=false``, a platform admin approves it in the portal, and after that
rollout the owner saves a second component with ``rollout=false`` and refreshes the project,
so that second rollout has manifests of its own to apply. After each of the two rollouts it
records what ArgoCD says (the Application's uid, its operation and both revisions) and what
the API answers, and holds the ticket's expectation: the revision that was rolled out is the
revision ArgoCD compares against, and nothing is left pending.

One approval item, not two: a domain that no cluster zone supports records a domain request,
and a subdomain request is added only under a domain that restricts subdomains. The state
machine behind both is the same one.

Skips without E2E_BASE_URL.

Run:

    eval "$(sandbox-gegevens --env)"
    uv run pytest tests/e2e/test_sandbox_domain_approval_rollout_state.py -m "e2e and sandbox" -q
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import subprocess
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from tests.e2e.helpers import sandbox_api
from tests.e2e.helpers.lifecycle import RUNNABLE_IMAGE, create_project_with_services
from tests.e2e.helpers.step_up import context_with_fresh_step_up

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from playwright.sync_api import Browser, BrowserContext, Page
    from tests.e2e.helpers.forgejo import ForgejoClient
    from tests.e2e.helpers.lifecycle import CreatedProject

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.timeout(2400),
    pytest.mark.own_project(reason="changes a domain and an approval state on the project it measures"),
]

logger = logging.getLogger(__name__)

_API_VERIFY_SSL = os.environ.get("E2E_API_VERIFY_SSL", "false").lower() in ("1", "true", "yes")
_USER_EMAIL = os.environ.get("E2E_SANDBOX_USER", "admin@sandbox.rijksapp.dev")

ARGOCD_NAMESPACE = "rig-system"

#: Outside every zone the sandbox manages, so the request needs a platform admin and no DNS
#: record or certificate is involved.
REQUESTED_DOMAIN = "rc604-approval.example"
REQUESTED_SUBDOMAIN = "rc604"

#: The deferred change that gives the refresh path a rollout of its own.
SECOND_COMPONENT = "rc604-extra"

#: The task that both paths queue; its own ArgoCD wait is what makes a reading afterwards
#: meaningful instead of a race.
ROLLOUT_TIMEOUT_S = 900.0


def _kubectl_json(args: list[str]) -> dict[str, Any]:
    """One read-only kubectl call against the active context, parsed."""
    result = subprocess.run(
        ["kubectl", *args, "-o", "json", "--request-timeout=60s"],
        capture_output=True,
        text=True,
        timeout=90.0,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(f"kubectl {' '.join(args)} failed: {result.stderr.strip()[:400]}")
    return json.loads(result.stdout)


def _api_get(sandbox_url: str, path: str, api_key: str) -> dict[str, Any]:
    with httpx.Client(verify=_API_VERIFY_SSL, timeout=60.0) as client:
        response = client.get(f"{sandbox_url.rstrip('/')}{path}", headers={"X-API-Key": api_key})
    assert response.status_code == 200, f"GET {path} gave {response.status_code}: {response.text[:400]}"
    return response.json()


def _observe(sandbox_url: str, project: CreatedProject, label: str) -> dict[str, Any]:
    """What ArgoCD and the API say about this deployment right now, as one row."""
    application = _kubectl_json(
        ["-n", ARGOCD_NAMESPACE, "get", "application", f"{project.name}-{project.deployment_name}"]
    )
    status = application.get("status") or {}
    operation_state = status.get("operationState") or {}
    history = status.get("history") or []
    detail = _api_get(
        sandbox_url, f"/api/v2/projects/{project.name}/deployments/{project.deployment_name}", project.api_key
    )
    row = {
        "label": label,
        "uid": (application.get("metadata") or {}).get("uid"),
        "created": (application.get("metadata") or {}).get("creationTimestamp"),
        "phase": operation_state.get("phase"),
        "started_at": operation_state.get("startedAt"),
        "finished_at": operation_state.get("finishedAt"),
        "sync_result_revision": (operation_state.get("syncResult") or {}).get("revision"),
        "operation_message": operation_state.get("message"),
        "sync_revision": (status.get("sync") or {}).get("revision"),
        "last_history_revision": (history[-1] or {}).get("revision") if history else None,
        "api_rolled_out_revision": detail.get("rolled_out_revision"),
        "api_sync_revision": detail.get("sync_revision"),
        "api_status": detail.get("status"),
        "api_pending_count": (detail.get("pending_rollout") or {}).get("count"),
    }
    logger.info("RC-604 observation %s: %s", label, row)
    return row


def _assert_rolled_out_revision_is_reported(row: dict[str, Any]) -> None:
    """The ticket's expectation on one reading, after the rollout task has ended."""
    assert row["api_pending_count"] == 0, f"{row['label']}: there is still a rollout pending: {row}"
    assert row["api_rolled_out_revision"], f"{row['label']}: rolled_out_revision is empty: {row}"
    assert row["api_rolled_out_revision"] == row["api_sync_revision"], (
        f"{row['label']}: the rolled out revision is not the compared one: {row}"
    )


def _approve_every_item(page: Page, sandbox_url: str, project_name: str) -> str:
    """Approve every pending item of ``project_name`` in the portal; return the rollout task id."""
    page.goto(f"{sandbox_url.rstrip('/')}/admin/approvals")
    page.wait_for_load_state("networkidle")
    page.locator(f"[data-project='{project_name}']").first.click()
    page.locator("#approval-modal.is-open").wait_for(state="visible")
    page.locator("#modal-wizard-form").wait_for(state="visible")

    selects = page.locator("#modal-wizard-form select[name^='_approval_items']")
    assert selects.count() > 0, "the approval dialog shows no decision to take"
    for index in range(selects.count()):
        selects.nth(index).select_option("approved")

    page.locator("#modal-wizard-form button[type='submit']").last.click()
    container = page.locator("#modal-progress-container")
    container.wait_for(state="attached")
    poll_url = container.get_attribute("hx-get") or ""
    task_id = re.search(r"/progress/([0-9a-f-]+)", poll_url)
    assert task_id, f"no task id in the progress fragment: {poll_url!r}"
    return task_id.group(1)


@pytest.fixture(scope="module")
def approval_project(
    sandbox_context: BrowserContext, sandbox_url: str, forgejo: ForgejoClient
) -> Generator[CreatedProject]:
    """A one-component project with publish-on-web, on the cluster's own address."""
    page = sandbox_context.new_page()
    try:
        project = create_project_with_services(
            page, sandbox_url, forgejo, "rc604", user_email=_USER_EMAIL, services=["publish-on-web"]
        )
    finally:
        page.close()
    try:
        yield project
    finally:
        with contextlib.suppress(Exception):
            sandbox_api.delete_project_via_api(sandbox_url, project.name, project.api_key, verify_ssl=_API_VERIFY_SSL)


def test_an_approved_domain_and_an_owner_refresh_report_the_same_rollout_state(
    approval_project: CreatedProject,
    sandbox_url: str,
    sandbox_page: Page,
    browser: Browser,
    artifact_dir: Path,
) -> None:
    rows = [_observe(sandbox_url, approval_project, "before the request")]

    asked = httpx.post(
        f"{sandbox_url.rstrip('/')}/api/v2/projects/{approval_project.name}/:upsert-deployment",
        params={"rollout": "false"},
        json={
            "deploymentName": approval_project.deployment_name,
            "components": [],
            "base_domain": REQUESTED_DOMAIN,
            "subdomain": REQUESTED_SUBDOMAIN,
        },
        headers={"X-API-Key": approval_project.api_key},
        verify=_API_VERIFY_SSL,
        timeout=120.0,
    )
    assert asked.status_code == 202, f"asking for the domain gave {asked.status_code}: {asked.text[:400]}"
    assert asked.json().get("approvals"), f"the write recorded no approval request: {asked.text[:400]}"

    approver_context = context_with_fresh_step_up(browser, sandbox_url)
    approver = approver_context.new_page()
    try:
        approval_task = _approve_every_item(approver, sandbox_url, approval_project.name)
    finally:
        approver.close()
        approver_context.close()
    sandbox_api.wait_for_task(
        sandbox_url, approval_task, approval_project.api_key, verify_ssl=_API_VERIFY_SSL, timeout=ROLLOUT_TIMEOUT_S
    )
    rows.append(_observe(sandbox_url, approval_project, "after the approval"))

    added = httpx.post(
        f"{sandbox_url.rstrip('/')}/api/v2/projects/{approval_project.name}/components",
        params={"rollout": "false"},
        json={
            "name": SECOND_COMPONENT,
            "image": RUNNABLE_IMAGE,
            "deployment_names": [approval_project.deployment_name],
        },
        headers={"X-API-Key": approval_project.api_key},
        verify=_API_VERIFY_SSL,
        timeout=120.0,
    )
    assert added.status_code == 202, f"adding the second component gave {added.status_code}: {added.text[:400]}"
    rows.append(_observe(sandbox_url, approval_project, "after the deferred change"))

    refresh_task = sandbox_api.start_task(
        sandbox_url,
        "POST",
        f"/api/v2/projects/{approval_project.name}/:refresh",
        approval_project.api_key,
        {},
        verify_ssl=_API_VERIFY_SSL,
    )
    sandbox_api.wait_for_task(
        sandbox_url, refresh_task, approval_project.api_key, verify_ssl=_API_VERIFY_SSL, timeout=ROLLOUT_TIMEOUT_S
    )
    rows.append(_observe(sandbox_url, approval_project, "after the refresh"))

    (artifact_dir / "rc604-observations.json").write_text(json.dumps(rows, indent=2), encoding="utf-8")

    # The owner's own two pages, as proof that nothing is announced as still to be rolled out.
    for label, path in (
        ("project", f"/projects/{approval_project.name}/details"),
        ("deployment", f"/projects/{approval_project.name}/deployments/{approval_project.deployment_name}"),
    ):
        sandbox_page.goto(f"{sandbox_url.rstrip('/')}{path}")
        sandbox_page.wait_for_load_state("networkidle")
        sandbox_page.screenshot(path=str(artifact_dir / f"rc604-owner-{label}.png"), full_page=True)

    _assert_rolled_out_revision_is_reported(rows[1])
    _assert_rolled_out_revision_is_reported(rows[-1])
    assert rows[-1]["api_sync_revision"] != rows[1]["api_sync_revision"], (
        f"the refresh rolled out nothing new, so it says nothing about its own path: {rows}"
    )
