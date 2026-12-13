"""RC-585 on a live sandbox: a short outage is ridden out, a long one stays visible.

The production case of 02-11-2026: a ``PUT .../image`` wrote the new image, the kubectl
connection then fell away for about a minute, the rollout task ended as ``failed``, and
nothing said so. For three days the project file ran ahead of the cluster.

The outage is imitated with a NetworkPolicy on the OPI pod that blocks exactly the API
server and leaves everything else (git, DNS, Keycloak) alone. Setting it and taking it
away again belongs to the fixture, with the removal in a ``finally``: a policy left behind
would break every following test on the shared sandbox.

Run with:

    eval "$(sandbox-gegevens --env)"
    uv run pytest tests/e2e/test_sandbox_mislukte_uitrol.py -m "e2e and sandbox" -v
"""

from __future__ import annotations

import json
import logging
import subprocess
import time
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from tests.e2e.conftest import FORGEJO_VERIFY_SSL, SANDBOX_TEST_USER
from tests.e2e.helpers import cluster, sandbox_api
from tests.e2e.helpers.lifecycle import CreatedProject, create_project_via_wizard
from tests.e2e.helpers.wizard import unique_project_name

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator

    from playwright.sync_api import BrowserContext
    from tests.e2e.helpers.forgejo import ForgejoClient

logger = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.slow,
    pytest.mark.own_project(reason="blocks the API server and retries a failed rollout"),
]

_VERIFY_SSL = FORGEJO_VERIFY_SSL

OPI_NAMESPACE = "rig-system"
OPI_DEPLOYMENT = "operations-manager"
POLICY_NAME = "opi-acceptance-no-apiserver"

#: Two images that both exist and differ; each test writes the one the component does not
#: run now (``_other_image``), because an unchanged write has nothing to roll out.
IMAGE_A = "ghcr.io/minbzk/base-images/e2e-allservices:latest"
IMAGE_B = "nginxinc/nginx-unprivileged:1.27-alpine"
IMAGE_THAT_DOES_NOT_EXIST = "ghcr.io/rijksictgilde/zad-e2e-bestaat-niet:rc585"

#: How long the short outage lasts. Longer than one kubectl connection probe
#: (30s), shorter than the handler's first pause plus its next attempt.
SHORT_OUTAGE_SECONDS = 60

#: The handler gives up after about five and a half minutes, so the long outage has to
#: outlast that before the task may be read as failed.
LONG_OUTAGE_SECONDS = 420

WAIT_STEP_TEXT = "Wachten tot het cluster weer bereikbaar is"

#: How long to give the CNI before the policy is read as enforced.
_POLICY_ENFORCEMENT_SECONDS = 10.0


def _kubectl(*args: str, stdin: str | None = None, timeout: float = 60.0) -> str:
    result = subprocess.run(
        ["kubectl", "--request-timeout=60s", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        input=stdin,
    )
    assert result.returncode == 0, f"kubectl {' '.join(args[:3])} failed: {result.stderr.strip()}"
    return result.stdout


def _apiserver_addresses() -> list[str]:
    """The ClusterIP of kubernetes.default plus the endpoint it points at."""
    service = json.loads(_kubectl("get", "service", "kubernetes", "-n", "default", "-o", "json"))
    endpoints = json.loads(_kubectl("get", "endpoints", "kubernetes", "-n", "default", "-o", "json"))
    addresses = [service["spec"]["clusterIP"]]
    for subset in endpoints.get("subsets") or []:
        addresses += [address["ip"] for address in subset.get("addresses") or []]
    return addresses


def _policy(selector: dict[str, str], addresses: list[str]) -> dict[str, Any]:
    """Egress to everything except the API server, with DNS kept open explicitly."""
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {"name": POLICY_NAME, "namespace": OPI_NAMESPACE},
        "spec": {
            "podSelector": {"matchLabels": selector},
            "policyTypes": ["Egress"],
            "egress": [
                {"to": [{"ipBlock": {"cidr": "0.0.0.0/0", "except": [f"{ip}/32" for ip in addresses]}}]},
                {
                    "to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}}}],
                    "ports": [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}],
                },
            ],
        },
    }


def _opi_reaches_apiserver() -> bool:
    """Whether the OPI pod can still talk to the API server, so an outage is really an outage."""
    pod = _kubectl("get", "pods", "-n", OPI_NAMESPACE, "-l", "app=operations-manager", "-o", "name").split()[0]
    probe = subprocess.run(
        [
            "kubectl",
            "--request-timeout=60s",
            "-n",
            OPI_NAMESPACE,
            "exec",
            pod,
            "-c",
            OPI_DEPLOYMENT,
            "--",
            "timeout",
            "10",
            "kubectl",
            "get",
            "--raw",
            "/version",
        ],
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    return probe.returncode == 0


@pytest.fixture
def apiserver_outage() -> Generator[Any]:
    """A callable that cuts the OPI pod off from the API server, and always restores it."""
    if not cluster.kubectl_available():
        pytest.skip("kubectl cannot reach the sandbox cluster")

    deployment = json.loads(_kubectl("get", "deployment", OPI_DEPLOYMENT, "-n", OPI_NAMESPACE, "-o", "json"))
    selector = deployment["spec"]["selector"]["matchLabels"]

    def start() -> None:
        _kubectl("apply", "-f", "-", stdin=json.dumps(_policy(selector, _apiserver_addresses())))
        time.sleep(_POLICY_ENFORCEMENT_SECONDS)
        if _opi_reaches_apiserver():
            _kubectl("delete", "networkpolicy", POLICY_NAME, "-n", OPI_NAMESPACE, "--ignore-not-found")
            pytest.skip(
                "the policy does not cut OPI off from the API server on this cluster: on single-node kind "
                "the API server is the node itself, and egress to the node bypasses NetworkPolicy"
            )
        logger.info("NetworkPolicy %s applied: OPI cannot reach the API server", POLICY_NAME)

    def stop() -> None:
        _kubectl("delete", "networkpolicy", POLICY_NAME, "-n", OPI_NAMESPACE, "--ignore-not-found")
        logger.info("NetworkPolicy %s removed", POLICY_NAME)

    try:
        yield start
    finally:
        stop()
        remaining = _kubectl("get", "networkpolicy", "-n", OPI_NAMESPACE, "-o", "name")
        assert POLICY_NAME not in remaining, f"the acceptance policy is still there: {remaining}"


@pytest.fixture(scope="module")
def uitrolproject(
    sandbox_context: BrowserContext,
    sandbox_url: str,
    forgejo: ForgejoClient,
) -> Iterator[CreatedProject]:
    """One project with one deployment and one component, torn down afterwards."""
    page = sandbox_context.new_page()
    created: CreatedProject | None = None
    try:
        created = create_project_via_wizard(
            page,
            sandbox_url,
            forgejo,
            unique_project_name(),
            user_email=SANDBOX_TEST_USER["email"],
        )
        yield created
    finally:
        page.close()
        if created is not None:
            sandbox_api.delete_project_via_api(sandbox_url, created.name, created.api_key, verify_ssl=_VERIFY_SSL)


def _project_state(sandbox_url: str, project: CreatedProject) -> dict[str, Any]:
    base = sandbox_url.rstrip("/")
    with httpx.Client(verify=_VERIFY_SSL, timeout=30.0) as client:
        response = client.get(f"{base}/api/v2/projects/{project.name}", headers={"X-API-Key": project.api_key})
    assert response.status_code == 200, response.text
    return dict(response.json())


def _component_name(sandbox_url: str, project: CreatedProject) -> str:
    state = _project_state(sandbox_url, project)
    components = state.get("components") or []
    assert components, f"no components in {project.name}: {state}"
    return str(components[0]["name"])


def _other_image(sandbox_url: str, project: CreatedProject, component: str) -> str:
    """The one of the pair the component does not run now, so the write is a real change.

    Read per test instead of fixed per test: an unchanged write gets an empty scope and
    there is no rollout left to measure, and the tests share one project.
    """
    current = ""
    for deployment in _project_state(sandbox_url, project).get("deployments") or []:
        if deployment.get("name") != project.deployment_name:
            continue
        for entry in deployment.get("components") or []:
            if entry.get("reference") == component:
                current = str(entry.get("image") or "")
    return IMAGE_B if current == IMAGE_A else IMAGE_A


def _put_image(sandbox_url: str, project: CreatedProject, component: str, image: str) -> str:
    """Replace the image of one component and return the rollout task id."""
    base = sandbox_url.rstrip("/")
    with httpx.Client(verify=_VERIFY_SSL, timeout=60.0) as client:
        response = client.put(
            f"{base}/api/v2/projects/{project.name}/deployments/{project.deployment_name}/image",
            json={"componentName": component, "newImageUrl": image},
            headers={"X-API-Key": project.api_key, "Content-Type": "application/json"},
        )
    assert response.status_code == 202, f"image PUT answered {response.status_code}: {response.text}"
    location = response.headers.get("Location")
    task_id = location.rsplit("/", 1)[-1] if location else response.json().get("task_id")
    assert task_id, f"no task id in the image answer: {response.text}"
    return str(task_id)


def _task(sandbox_url: str, project: CreatedProject, task_id: str) -> dict[str, Any]:
    base = sandbox_url.rstrip("/")
    with httpx.Client(verify=_VERIFY_SSL, timeout=30.0) as client:
        response = client.get(f"{base}/api/tasks/{task_id}", headers={"X-API-Key": project.api_key})
    assert response.status_code in (200, 202), f"task poll answered {response.status_code}: {response.text}"
    return response.json()


def _await_terminal(sandbox_url: str, project: CreatedProject, task_id: str, timeout: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    task: dict[str, Any] = {}
    while time.monotonic() < deadline:
        task = _task(sandbox_url, project, task_id)
        if task.get("status") in ("completed", "failed", "cancelled"):
            return task
        time.sleep(5.0)
    raise AssertionError(f"task {task_id} did not finish within {timeout:.0f}s: {task.get('status')}")


def _step_names(task: dict[str, Any]) -> list[str]:
    return [str(step.get("name", "")) for step in task.get("subtasks") or []]


def _pending_rollout(sandbox_url: str, project: CreatedProject) -> dict[str, Any]:
    base = sandbox_url.rstrip("/")
    with httpx.Client(verify=_VERIFY_SSL, timeout=30.0) as client:
        response = client.get(
            f"{base}/api/v2/projects/{project.name}/pending-rollout",
            headers={"X-API-Key": project.api_key},
        )
    assert response.status_code == 200, response.text
    return response.json()


def _refresh(sandbox_url: str, project: CreatedProject) -> str:
    base = sandbox_url.rstrip("/")
    with httpx.Client(verify=_VERIFY_SSL, timeout=60.0) as client:
        response = client.post(
            f"{base}/api/v2/projects/{project.name}/:refresh",
            headers={"X-API-Key": project.api_key, "Content-Type": "application/json"},
        )
    assert response.status_code == 202, f":refresh answered {response.status_code}: {response.text}"
    location = response.headers.get("Location")
    return str(location.rsplit("/", 1)[-1] if location else response.json()["task_id"])


@pytest.mark.timeout(1200)
def test_a_short_outage_does_not_break_the_rollout(
    uitrolproject: CreatedProject,
    sandbox_url: str,
    apiserver_outage: Any,
) -> None:
    """An outage of a minute is waited out: the task still succeeds and nothing is left waiting."""
    project = uitrolproject
    component = _component_name(sandbox_url, project)

    target = _other_image(sandbox_url, project, component)

    apiserver_outage()
    task_id = _put_image(sandbox_url, project, component, target)
    time.sleep(SHORT_OUTAGE_SECONDS)
    _kubectl("delete", "networkpolicy", POLICY_NAME, "-n", OPI_NAMESPACE, "--ignore-not-found")

    task = _await_terminal(sandbox_url, project, task_id, timeout=900.0)

    assert task["status"] == "completed", f"the rollout did not survive the outage: {task}"
    assert any(WAIT_STEP_TEXT in name for name in _step_names(task)), (
        f"no waiting step in the progress panel: {_step_names(task)}"
    )
    assert _pending_rollout(sandbox_url, project)["count"] == 0


@pytest.mark.timeout(1800)
def test_a_long_outage_stays_visible_and_can_be_retried(
    uitrolproject: CreatedProject,
    sandbox_url: str,
    sandbox_context: BrowserContext,
    apiserver_outage: Any,
) -> None:
    """An outage that outlasts the attempts ends as failed, and the page says so.

    This is the production case: the change is in the project file, the cluster never got
    it. It has to be visible, and "Nu verwerken" has to be the way out.
    """
    project = uitrolproject
    component = _component_name(sandbox_url, project)

    target = _other_image(sandbox_url, project, component)
    apiserver_outage()
    task_id = _put_image(sandbox_url, project, component, target)
    task = _await_terminal(sandbox_url, project, task_id, timeout=float(LONG_OUTAGE_SECONDS))

    assert task["status"] == "failed", f"an outage of {LONG_OUTAGE_SECONDS}s should have ended the task: {task}"
    pending = _pending_rollout(sandbox_url, project)
    assert pending["count"] == 1, pending
    assert pending["failed"] == 1, pending

    page = sandbox_context.new_page()
    try:
        page.goto(f"{sandbox_url.rstrip('/')}/projects/{project.name}", wait_until="domcontentloaded")
        body = page.locator("body").inner_text()
        assert "Uitrollen mislukt" in body, body[:2000]
        assert "Nu verwerken" in body, body[:2000]
    finally:
        page.close()

    _kubectl("delete", "networkpolicy", POLICY_NAME, "-n", OPI_NAMESPACE, "--ignore-not-found")
    refreshed = _await_terminal(sandbox_url, project, _refresh(sandbox_url, project), timeout=900.0)

    assert refreshed["status"] == "completed", refreshed
    assert _pending_rollout(sandbox_url, project)["count"] == 0


@pytest.mark.timeout(900)
def test_a_failure_that_is_not_an_outage_is_not_tried_again(
    uitrolproject: CreatedProject,
    sandbox_url: str,
) -> None:
    """An image that does not exist does not start existing, so the round is not repeated.

    The outcome of the task is up to ArgoCD (a pod that cannot pull is not a failed
    rollout); what is measured here is that no waiting step appears, because waiting only
    makes sense for an outage.
    """
    project = uitrolproject
    component = _component_name(sandbox_url, project)

    task_id = _put_image(sandbox_url, project, component, IMAGE_THAT_DOES_NOT_EXIST)
    task = _await_terminal(sandbox_url, project, task_id, timeout=900.0)

    assert not any(WAIT_STEP_TEXT in name for name in _step_names(task)), (
        f"a failure that is not an outage was waited on: {_step_names(task)}"
    )
