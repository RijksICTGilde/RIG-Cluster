"""RC-608 on the sandbox: a delete that runs while the git server is away.

Forgejo is the git server of the sandbox, so scaling it to zero is the outage GitHub had on
13-10-2026. Two shapes are measured on one project: a SHORT outage, which the rounds inside
the task ride out, and a LONG one, after which the nightly run asks for the delete again.

The Application ``infrastructure`` owns the Forgejo statefulset, so its automatic sync is
switched off for the duration; the ``finally`` always puts both back.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import time
from typing import TYPE_CHECKING

import httpx
import pytest
from tests.e2e.helpers import cluster, sandbox_api
from tests.e2e.helpers.lifecycle import RUNNABLE_IMAGE, create_project_with_services

if TYPE_CHECKING:
    from collections.abc import Iterator

    from playwright.sync_api import Page
    from tests.e2e.helpers.forgejo import ForgejoClient

logger = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.own_project(reason="takes the git server of the whole sandbox down"),
]

_USER_EMAIL = os.environ.get("E2E_SANDBOX_USER", "admin@sandbox.rijksapp.dev")
_API_VERIFY_SSL = os.environ.get("E2E_API_VERIFY_SSL", "false").lower() in ("1", "true", "yes")

#: A bearer token of a platform admin with a fresh step-up. The admin trigger needs one and
#: nothing here can mint it, so the nightly step is measured only when it is handed in.
_PLATFORM_TOKEN = os.environ.get("E2E_PLATFORM_TOKEN", "")

_NAMESPACE = "rig-system"
_FORGEJO = "statefulset/forgejo"
_INFRASTRUCTURE = "application/infrastructure"

#: The step the progress panel shows while a round waits out the outage
#: (``progress_steps.waiting_for_cluster``).
_WAITING_STEP = "Wachten tot het cluster weer bereikbaar is"

#: Long enough for the rounds (30 + 60 + 120 + 120 s) plus the worker attempts on top.
_FAILURE_BUDGET_SECONDS = 1800.0


def _scale_forgejo(replicas: int) -> None:
    cluster.kubectl("scale", _FORGEJO, "-n", _NAMESPACE, f"--replicas={replicas}")


def _forgejo_ready() -> bool:
    status = cluster.get_json_strict("get", _FORGEJO, "-n", _NAMESPACE).get("status", {})
    return status.get("readyReplicas") == status.get("replicas") and bool(status.get("readyReplicas"))


def _sync_policy() -> dict:
    """The syncPolicy of the infrastructure Application as it stands now."""
    spec = cluster.get_json_strict("get", _INFRASTRUCTURE, "-n", _NAMESPACE).get("spec", {})
    return spec.get("syncPolicy") or {}


def _set_sync_policy(policy: dict | None) -> None:
    cluster.kubectl(
        "patch",
        _INFRASTRUCTURE,
        "-n",
        _NAMESPACE,
        "--type",
        "merge",
        "-p",
        json.dumps({"spec": {"syncPolicy": policy}}),
    )


@contextlib.contextmanager
def _forgejo_down() -> Iterator[None]:
    """Forgejo away for the block, with its replica count and the sync policy put back after."""
    policy = _sync_policy()
    # Self-heal would scale the statefulset straight back up.
    _set_sync_policy({key: value for key, value in policy.items() if key != "automated"} or None)
    _scale_forgejo(0)
    try:
        yield
    finally:
        _scale_forgejo(1)
        _set_sync_policy(policy or None)
        assert cluster.wait_for(_forgejo_ready, timeout=300.0), "Forgejo did not become Ready again"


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


def _task(sandbox_url: str, task_id: str, api_key: str) -> dict:
    with httpx.Client(verify=_API_VERIFY_SSL, timeout=30.0) as client:
        response = client.get(f"{sandbox_url.rstrip('/')}/api/tasks/{task_id}", headers={"X-API-Key": api_key})
    return response.json() if response.status_code in (200, 202) else {}


def _wait_until(sandbox_url: str, task_id: str, api_key: str, *, step: str, timeout: float) -> bool:
    """Poll the task until its progress carries ``step``. False means it never showed."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if step in json.dumps(_task(sandbox_url, task_id, api_key)):
            return True
        time.sleep(3.0)
    return False


def _wait_for_status(sandbox_url: str, task_id: str, api_key: str, *, status: str, timeout: float) -> str:
    """Poll the task until it reaches ``status``, and answer the status it ended on."""
    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        last = str(_task(sandbox_url, task_id, api_key).get("status", ""))
        if last == status:
            return last
        time.sleep(5.0)
    return last


def _add_preview(sandbox_url: str, project, name: str) -> None:
    """A preview deployment cloned from the one the wizard made."""
    task = sandbox_api.start_task(
        sandbox_url,
        "POST",
        f"/api/v2/projects/{project.name}/:upsert-deployment",
        project.api_key,
        {
            "deploymentName": name,
            "cloneFrom": project.deployment_name,
            "components": [{"reference": "web", "image": RUNNABLE_IMAGE}],
        },
        verify_ssl=_API_VERIFY_SSL,
    )
    sandbox_api.wait_for_task(sandbox_url, task, project.api_key, verify_ssl=_API_VERIFY_SSL, timeout=900)


def _trigger_reconciliation(sandbox_url: str, *, dry_run: bool) -> dict:
    """The admin trigger, and the ``requeued_deletes`` part of its answer."""
    with httpx.Client(verify=_API_VERIFY_SSL, timeout=300.0) as client:
        response = client.post(
            f"{sandbox_url.rstrip('/')}/api/v2/admin/reconciliation/trigger",
            params={"dry_run": str(dry_run).lower()},
            headers={"Authorization": f"Bearer {_PLATFORM_TOKEN}"},
        )
    assert response.status_code == 200, f"the trigger was refused: {response.status_code} {response.text}"
    return response.json().get("requeued_deletes") or {}


def test_a_short_outage_does_not_cost_the_delete(
    sandbox_page: Page,
    sandbox_url: str,
    forgejo: ForgejoClient,
) -> None:
    """Forgejo comes back while the task is still waiting: the delete finishes by itself."""
    project = create_project_with_services(
        sandbox_page,
        sandbox_url,
        forgejo,
        "rc608",
        user_email=_USER_EMAIL,
        services=["publish-on-web"],
        create_timeout=900.0,
    )
    try:
        _add_preview(sandbox_url, project, "pr-1")
        assert cluster.wait_for_project_apps_healthy(project.name, timeout=600.0), (
            "the ArgoCD applications did not become Healthy, so a delete would measure a half rollout"
        )

        with _forgejo_down():
            task = _delete_deployment(sandbox_url, project.name, "pr-1", project.api_key)
            waited = _wait_until(sandbox_url, task, project.api_key, step=_WAITING_STEP, timeout=600.0)
            assert waited, "the task never showed the step that waits out the outage"

        status = _wait_for_status(sandbox_url, task, project.api_key, status="completed", timeout=900.0)
        assert status == "completed", f"the delete ended on '{status}' after Forgejo came back"
        deployments = (forgejo.get_project_yaml(project.name) or {}).get("deployments", [])
        assert "pr-1" not in [deployment.get("name") for deployment in deployments]
    finally:
        with contextlib.suppress(Exception):
            sandbox_api.delete_project_via_api(
                sandbox_url, project.name, project.api_key, verify_ssl=_API_VERIFY_SSL, timeout=900
            )


@pytest.mark.skipif(not _PLATFORM_TOKEN, reason="E2E_PLATFORM_TOKEN (platform admin, fresh step-up) not set")
def test_a_long_outage_is_asked_for_again_by_the_nightly_run(
    sandbox_page: Page,
    sandbox_url: str,
    forgejo: ForgejoClient,
) -> None:
    """The delete runs out of its rounds; the trigger asks for it again, and the guard holds."""
    project = create_project_with_services(
        sandbox_page,
        sandbox_url,
        forgejo,
        "rc608b",
        user_email=_USER_EMAIL,
        services=["publish-on-web"],
        create_timeout=900.0,
    )
    try:
        _add_preview(sandbox_url, project, "pr-2")
        _add_preview(sandbox_url, project, "pr-3")

        with _forgejo_down():
            failing = _delete_deployment(sandbox_url, project.name, "pr-2", project.api_key)
            guarded = _delete_deployment(sandbox_url, project.name, "pr-3", project.api_key)
            for task in (failing, guarded):
                status = _wait_for_status(
                    sandbox_url, task, project.api_key, status="failed", timeout=_FAILURE_BUDGET_SECONDS
                )
                assert status == "failed", f"the delete ended on '{status}' instead of failing"

        # The CI puts pr-3 back: that delete must never be asked for again.
        _add_preview(sandbox_url, project, "pr-3")

        preview = _trigger_reconciliation(sandbox_url, dry_run=True)
        assert "pr-2" in [entry["deployment_name"] for entry in preview.get("requeued", [])]
        assert ("pr-3", "nieuwere taak") in [
            (entry["deployment_name"], entry["reason"]) for entry in preview.get("skipped", [])
        ]

        asked = _trigger_reconciliation(sandbox_url, dry_run=False)
        new_task = next(entry["task_id"] for entry in asked["requeued"] if entry["deployment_name"] == "pr-2")
        status = _wait_for_status(sandbox_url, new_task, project.api_key, status="completed", timeout=900.0)
        assert status == "completed", f"the delete that was asked for again ended on '{status}'"

        deployments = (forgejo.get_project_yaml(project.name) or {}).get("deployments", [])
        names = [deployment.get("name") for deployment in deployments]
        assert "pr-2" not in names, "pr-2 is still in the project file"
        assert "pr-3" in names, "the recreated pr-3 was deleted after all"

        again = _trigger_reconciliation(sandbox_url, dry_run=False)
        assert "pr-2" not in [entry["deployment_name"] for entry in again.get("requeued", [])], (
            "the delete was asked for a second time while it was already done"
        )
    finally:
        with contextlib.suppress(Exception):
            sandbox_api.delete_project_via_api(
                sandbox_url, project.name, project.api_key, verify_ssl=_API_VERIFY_SSL, timeout=900
            )
