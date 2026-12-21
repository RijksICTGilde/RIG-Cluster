"""Sandbox acceptance for RC-602: an OOM of a sidecar raises the sidecar, not the app.

A component behind the web application firewall gets a memory limit on its FIREWALL
sidecar that is too small to start on, committed straight into the project file. The
firewall container then OOMs while the application container beside it is fine. What has
to happen:

* the pod watcher names ``web-application-firewall`` and not ``app``;
* the tune writes the increase under ``sidecar-resources`` for that sidecar, and leaves
  the resources of the application container as they were;
* the pod comes back Running with the raised limit on the firewall container.

The VPA route cannot be measured here: ``supports_vpa`` is false for ``sandboxed-local``.
The unit tests cover that one against a fixed VPA status.

Requires a running sandbox and E2E_BASE_URL. Run with:

    E2E_BASE_URL=https://zad.sandbox.rijksapp.dev \
    uv run pytest tests/e2e/test_sandbox_sidecar_tuning.py -m "e2e and sandbox" --timeout=1800
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from opi.services.resource_analyzer import _k8s_memory_to_mb
from tests.e2e.conftest import FORGEJO_VERIFY_SSL, SANDBOX_TEST_USER
from tests.e2e.helpers import cluster, sandbox_api
from tests.e2e.helpers.lifecycle import CreatedProject, create_project_with_services

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from collections.abc import Generator

    from playwright.sync_api import BrowserContext
    from tests.e2e.helpers.forgejo import ForgejoClient

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.own_project(reason="starves the firewall sidecar of the project it measures"),
]

SIDECAR = "web-application-firewall"
APP_CONTAINER = "app"

#: Too small for nginx plus ModSecurity to load the rule set, so the container is killed
#: while it starts. Well above the 25Mi cluster minimum, so it is a value the tuner may
#: actually write and not one a guard refuses.
_STARVED_LIMIT = "32Mi"

_USER_EMAIL = SANDBOX_TEST_USER["email"]


@pytest.fixture(scope="module")
def waf_project(sandbox_context: BrowserContext, sandbox_url: str, forgejo: ForgejoClient) -> Generator[CreatedProject]:
    """One project whose single component carries the firewall, created via the wizard."""
    page = sandbox_context.new_page()
    created = create_project_with_services(
        page,
        sandbox_url,
        forgejo,
        "rc602waf",
        user_email=_USER_EMAIL,
        services=["publish-on-web", "web-application-firewall"],
        create_timeout=900.0,
    )
    try:
        yield created
    finally:
        page.close()
        cluster.force_cleanup_project(created.name)


def _namespace(project: str) -> str:
    return f"rig-{project}"


def _deployment_component(project_yaml: dict[str, Any]) -> dict[str, Any]:
    return project_yaml["deployments"][0]["components"][0]


def _starve_the_sidecar(project_yaml: dict[str, Any]) -> None:
    """Give the firewall a limit it cannot start on, and nothing else."""
    _deployment_component(project_yaml)["sidecar-resources"] = {
        SIDECAR: {"requests": {"memory": _STARVED_LIMIT}, "limits": {"memory": _STARVED_LIMIT}}
    }


def _refresh(sandbox_url: str, project: CreatedProject) -> tuple[str, str | None]:
    """Let OPI process the committed file, the way a tenant's own commit is processed."""
    task_id = sandbox_api.start_task(
        sandbox_url,
        "POST",
        f"/api/v2/projects/{project.name}/:refresh",
        project.api_key,
        {},
        verify_ssl=FORGEJO_VERIFY_SSL,
    )
    return sandbox_api.task_outcome(sandbox_url, task_id, project.api_key, verify_ssl=FORGEJO_VERIFY_SSL, timeout=900.0)


def _rendered_limit(namespace: str, container: str) -> str | None:
    """The memory limit OPI rendered for that container, read off the Deployment.

    Not off a pod: while the firewall crashloops the previous replica set keeps a pod
    alive, and that one still carries the limit of the generation before.
    """
    for deployment in cluster.get_json("deployments", namespace).get("items", []):
        for spec in deployment.get("spec", {}).get("template", {}).get("spec", {}).get("containers", []):
            if spec["name"] == container:
                return spec.get("resources", {}).get("limits", {}).get("memory")
    return None


def _container_limit(namespace: str, container: str) -> str | None:
    """The memory limit the running pod has on that container."""
    for pod in cluster.get_json("pods", namespace).get("items", []):
        if pod.get("status", {}).get("phase") != "Running":
            continue
        for spec in pod.get("spec", {}).get("containers", []):
            if spec["name"] == container:
                return spec.get("resources", {}).get("limits", {}).get("memory")
    return None


def _oom_killed_containers(namespace: str) -> set[str]:
    """Which containers the cluster reports as OOM-killed, read off the pod status."""
    killed: set[str] = set()
    for pod in cluster.get_json("pods", namespace).get("items", []):
        for status in pod.get("status", {}).get("containerStatuses", []) or []:
            terminated = status.get("lastState", {}).get("terminated", {})
            if terminated.get("reason") == "OOMKilled":
                killed.add(status["name"])
    return killed


def _memory_mi(resources: dict[str, Any]) -> float:
    """The memory limit of a resources block in Mi, 0 when it holds none."""
    value = (resources.get("limits") or {}).get("memory")
    return _k8s_memory_to_mb(str(value)) if value else 0.0


def _tune(sandbox_url: str, project: CreatedProject) -> dict[str, Any]:
    """The on-demand tune, the same core the nightly sweep and the OOM watcher run."""
    with httpx.Client(verify=FORGEJO_VERIFY_SSL, timeout=600.0) as client:
        response = client.post(
            f"{sandbox_url.rstrip('/')}/api/resources/{project.name}/tune",
            headers={"X-API-Key": project.api_key, "Content-Type": "application/json"},
        )
    assert response.status_code == 200, f"tune failed: {response.status_code} {response.text}"
    return response.json()


def test_an_oom_of_the_firewall_raises_the_firewall_and_leaves_the_app_alone(
    waf_project: CreatedProject, sandbox_url: str, forgejo: ForgejoClient
) -> None:
    namespace = _namespace(waf_project.name)
    before = forgejo.get_project_yaml(waf_project.name)
    assert before is not None

    forgejo.commit_project_yaml(waf_project.name, _starve_the_sidecar, "test: rc602 starves the firewall sidecar")
    status, reason = _refresh(sandbox_url, waf_project)
    logger.info("Refresh with a starved firewall -> %s: %s", status, reason)

    rendered = _rendered_limit(namespace, SIDECAR)
    assert rendered == _STARVED_LIMIT, f"the override did not reach the firewall container: {rendered}"

    # The container is killed while it starts, so the kill shows up within a few restarts.
    assert cluster.wait_for(lambda: SIDECAR in _oom_killed_containers(namespace), timeout=300.0, interval=10.0), (
        f"the firewall was not OOM-killed at {_STARVED_LIMIT}"
    )
    killed = _oom_killed_containers(namespace)
    assert APP_CONTAINER not in killed, f"the application container was killed too, so this proves nothing: {killed}"

    # The OOM metric only exists once kube-state-metrics has scraped the stopped container,
    # so the tune is retried until it has something to confirm rather than slept on.
    result: dict[str, Any] = {"changes": []}
    sidecar_changes: list[dict[str, Any]] = []
    for attempt in range(6):
        result = _tune(sandbox_url, waf_project)
        logger.info("Tune %d after the OOM of the firewall: %s", attempt + 1, result)
        sidecar_changes = [change for change in result["changes"] if change.get("container") == SIDECAR]
        if sidecar_changes:
            break
        time.sleep(30)

    assert sidecar_changes, f"the OOM of the firewall produced no change for the firewall: {result}"
    raised_by_oom = [change for change in result["changes"] if change.get("has_oom_kills") == "True"]
    assert [change["container"] for change in raised_by_oom] == [SIDECAR], (
        f"the OOM of the firewall was attributed to another container: {result}"
    )

    after = forgejo.get_project_yaml(waf_project.name)
    assert after is not None
    stored = _deployment_component(after)["sidecar-resources"][SIDECAR]
    assert stored["limits"]["memory"] != _STARVED_LIMIT, f"the firewall kept the limit it died on: {stored}"
    # The application container may still be tuned on its own measurement, which lowers it
    # here, but never upward on an OOM that was the sidecar's.
    for change in result["changes"]:
        if change["container"] != APP_CONTAINER:
            continue
        assert _memory_mi({"limits": {"memory": change["new_limits_memory"]}}) <= _memory_mi(
            {"limits": {"memory": change["previous_limits_memory"]}}
        ), f"the application container was raised for an OOM of the sidecar: {change}"

    assert cluster.wait_for_project_apps_healthy(waf_project.name, timeout=900.0), (
        f"{waf_project.name} did not become healthy again on the raised firewall limit"
    )
    assert _container_limit(namespace, SIDECAR) == stored["limits"]["memory"], (
        "the raised limit did not reach the firewall container"
    )
