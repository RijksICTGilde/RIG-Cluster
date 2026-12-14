"""RC-606 on a live sandbox: a pod never reads a secret this deployment does not write.

The normal course first: a project with postgresql-database and metrics-scraper gets both
secrets and a running pod. Then the refusal, with the cause that was seen in production
(Fundament, project ``test-ng8``): the cluster has no scrape token, so the service cannot
write ``<deployment>-metrics-auth`` while the pod's envFrom still asks for it.

Taking the token away is not enough to stage that on a project this suite just created.
A secret an earlier round wrote stays in the deployments repo (neither prune matches a
``<deployment>-<secret>-secret.sops.yaml``), and the guard counts it on purpose, so the
round passes. The state that breaks a pod is a render WITHOUT the secret, which in
production is a deployment rendered for the first time on a cluster that has no token.
Here that is staged by taking the token away and deleting the secret from the deployments
repo. Both are undone afterwards, the token in a ``finally``: an OPI without the token
would change what every following test measures.

Run with:

    eval "$(sandbox-gegevens --env)"
    uv run pytest tests/e2e/test_sandbox_env_from_secret_guard.py -m "e2e and sandbox" -v
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from opi.utils.sops import SOPS_SUFFIX
from tests.e2e.conftest import FORGEJO_PASSWORD, FORGEJO_URL, FORGEJO_USER, FORGEJO_VERIFY_SSL, SANDBOX_TEST_USER
from tests.e2e.helpers import cluster, sandbox_api
from tests.e2e.helpers.lifecycle import CreatedProject, create_project_with_services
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
    pytest.mark.serial,
    pytest.mark.own_project(reason="removes a cluster secret and token to stage a missing envFrom secret"),
]

_VERIFY_SSL = FORGEJO_VERIFY_SSL

OPI_NAMESPACE = "rig-system"
OPI_DEPLOYMENT = "operations-manager"
TOKEN_ENV = "PROMETHEUS_METRICS_AUTH_TOKEN"
DEPLOYMENTS_REPO = os.environ.get("FORGEJO_DEPLOYMENTS_REPO", "rig-admin/zad-deployments")
RENDER_CLUSTER = os.environ.get("E2E_RENDER_CLUSTER", "sandboxed-local")

#: The services this measures: the credential service of the plan's message, and the one
#: whose secret depends on a cluster setting.
SERVICES = ["publish-on-web", "postgresql-database", "metrics-scraper"]


def _kubectl(*args: str, timeout: float = 120.0, required: bool = True) -> str:
    result = subprocess.run(  # a fixed kubectl path with test-owned arguments
        ["kubectl", "--request-timeout=60s", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if result.returncode != 0 and not required:
        logger.warning("kubectl %s did not finish: %s", " ".join(args), result.stderr.strip())
        return result.stdout
    assert result.returncode == 0, f"kubectl {' '.join(args)} failed: {result.stderr.strip()}"
    return result.stdout


def _container_env() -> list[dict[str, Any]]:
    raw = _kubectl(
        "-n",
        OPI_NAMESPACE,
        "get",
        f"deployment/{OPI_DEPLOYMENT}",
        "-o",
        "jsonpath={.spec.template.spec.containers[0].env}",
    )
    return json.loads(raw or "[]")


def _deployments_repo_head() -> str:
    """The sha the deployments repo points at, so a refused round can be shown to add none."""
    url = f"{FORGEJO_URL.rstrip('/')}/api/v1/repos/{DEPLOYMENTS_REPO}/branches/main"
    with httpx.Client(verify=_VERIFY_SSL, timeout=30.0) as client:
        response = client.get(url, auth=(FORGEJO_USER, FORGEJO_PASSWORD))
    assert response.status_code == 200, f"Forgejo answered {response.status_code} for {url}: {response.text}"
    return str(response.json()["commit"]["id"])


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


def _await_terminal(sandbox_url: str, project: CreatedProject, task_id: str, timeout: float = 600.0) -> dict[str, Any]:
    base = sandbox_url.rstrip("/")
    deadline = time.monotonic() + timeout
    task: dict[str, Any] = {}
    while time.monotonic() < deadline:
        with httpx.Client(verify=_VERIFY_SSL, timeout=30.0) as client:
            response = client.get(f"{base}/api/tasks/{task_id}", headers={"X-API-Key": project.api_key})
        assert response.status_code in (200, 202), f"task poll answered {response.status_code}: {response.text}"
        task = response.json()
        if task.get("status") in ("completed", "failed", "cancelled"):
            return task
        time.sleep(5.0)
    raise AssertionError(f"task {task_id} did not finish within {timeout:.0f}s: {task.get('status')}")


def _secret_file_path(project: CreatedProject, secret_name: str) -> str:
    """Where a deployment's SOPS secret lives in the deployments repo."""
    return f"{RENDER_CLUSTER}/{project.name}/{project.deployment_name}/{secret_name}-secret{SOPS_SUFFIX}"


def _contents(path: str) -> dict[str, Any] | None:
    """The Forgejo contents entry of one file, ``None`` when it is not there."""
    url = f"{FORGEJO_URL.rstrip('/')}/api/v1/repos/{DEPLOYMENTS_REPO}/contents/{path}"
    with httpx.Client(verify=_VERIFY_SSL, timeout=60.0) as client:
        response = client.get(url, auth=(FORGEJO_USER, FORGEJO_PASSWORD))
    if response.status_code == 404:
        return None
    assert response.status_code == 200, f"Forgejo answered {response.status_code} for {path}: {response.text}"
    return dict(response.json())


def _delete_file(path: str, message: str) -> None:
    """Remove one file from the deployments repo, to stage a render that lacks it."""
    entry = _contents(path)
    assert entry is not None, f"{path} is not in {DEPLOYMENTS_REPO}, so there is nothing to stage"
    url = f"{FORGEJO_URL.rstrip('/')}/api/v1/repos/{DEPLOYMENTS_REPO}/contents/{path}"
    with httpx.Client(verify=_VERIFY_SSL, timeout=60.0) as client:
        response = client.request(
            "DELETE",
            url,
            auth=(FORGEJO_USER, FORGEJO_PASSWORD),
            json={"sha": entry["sha"], "message": message},
        )
    assert response.status_code == 200, f"deleting {path} answered {response.status_code}: {response.text}"


@pytest.fixture(scope="module")
def guard_project(
    sandbox_context: BrowserContext,
    sandbox_url: str,
    forgejo: ForgejoClient,
) -> Generator[CreatedProject]:
    """A project whose component uses a database and the metrics scraper."""
    page = sandbox_context.new_page()
    created: CreatedProject | None = None
    try:
        created = create_project_with_services(
            page,
            sandbox_url,
            forgejo,
            unique_project_name(prefix="envf"),
            user_email=SANDBOX_TEST_USER["email"],
            services=SERVICES,
        )
        logger.info("Created project for the envFrom guard: %s", created.name)
        yield created
    finally:
        page.close()
        if created is not None:
            sandbox_api.delete_project_via_api(sandbox_url, created.name, created.api_key, verify_ssl=_VERIFY_SSL)


@pytest.fixture(scope="module")
def without_the_scrape_token() -> Iterator[None]:
    """Run OPI without PROMETHEUS_METRICS_AUTH_TOKEN, and put it back afterwards."""
    env = _container_env()
    index = next((i for i, entry in enumerate(env) if entry.get("name") == TOKEN_ENV), None)
    if index is None:
        pytest.skip(f"OPI on this sandbox has no {TOKEN_ENV} to take away")
    original = env[index]
    _kubectl(
        "-n",
        OPI_NAMESPACE,
        "patch",
        f"deployment/{OPI_DEPLOYMENT}",
        "--type=json",
        "-p",
        json.dumps([{"op": "remove", "path": f"/spec/template/spec/containers/0/env/{index}"}]),
    )
    try:
        _kubectl(
            "-n", OPI_NAMESPACE, "rollout", "status", f"deployment/{OPI_DEPLOYMENT}", "--timeout=300s", timeout=330
        )
        yield
    finally:
        _kubectl(
            "-n",
            OPI_NAMESPACE,
            "patch",
            f"deployment/{OPI_DEPLOYMENT}",
            "--type=json",
            "-p",
            json.dumps([{"op": "add", "path": "/spec/template/spec/containers/0/env/-", "value": original}]),
        )
        # The patch above is what restores the token; under cluster load the old pod can
        # linger past the wait, and failing teardown on that hides a green run.
        _kubectl(
            "-n",
            OPI_NAMESPACE,
            "rollout",
            "status",
            f"deployment/{OPI_DEPLOYMENT}",
            "--timeout=300s",
            timeout=330,
            required=False,
        )


@pytest.mark.timeout(900)
def test_a_deployment_gets_both_secrets_and_runs(guard_project: CreatedProject, forgejo: ForgejoClient) -> None:
    """The normal course: both secrets are in the namespace and the pod runs."""
    if not cluster.kubectl_available():
        pytest.skip("kubectl cannot reach a cluster - this check needs the sandbox host")
    deployment = forgejo.get_first_deployment_name(guard_project.name)
    namespace = f"rig-{guard_project.name}"

    secrets = cluster.resource_names("secret", namespace)
    assert f"{deployment}-database" in secrets, f"no database secret in {namespace}: {secrets}"
    assert f"{deployment}-metrics-auth" in secrets, f"no metrics-auth secret in {namespace}: {secrets}"
    assert cluster.running_pod_names(namespace, deployment), f"no running pod in {namespace}"


@pytest.mark.timeout(900)
def test_reprocessing_passes_the_guard(guard_project: CreatedProject, sandbox_url: str) -> None:
    """A project that is reprocessed unchanged comes through, and writes nothing new."""
    before = _deployments_repo_head()

    task = _await_terminal(sandbox_url, guard_project, _refresh(sandbox_url, guard_project))

    assert task.get("status") == "completed", f"reprocessing failed: {task}"
    assert _deployments_repo_head() == before, "an unchanged reprocess still wrote to the deployments repo"


@pytest.mark.timeout(900)
def test_a_secret_of_an_earlier_round_is_counted(
    guard_project: CreatedProject,
    sandbox_url: str,
    forgejo: ForgejoClient,
    without_the_scrape_token: None,
) -> None:
    """With the secret still in git the round passes, even though this round writes none.

    The behaviour the guard was designed for: neither prune removes
    ``<deployment>-<secret>-secret.sops.yaml``, so what git carries is what the pod gets.
    """
    deployment = forgejo.get_first_deployment_name(guard_project.name)
    assert _contents(_secret_file_path(guard_project, f"{deployment}-metrics-auth")) is not None, (
        "this check needs the secret of the creating round to still be there"
    )

    task = _await_terminal(sandbox_url, guard_project, _refresh(sandbox_url, guard_project))

    assert task.get("status") == "completed", f"a round with the earlier secret was refused: {task}"


@pytest.mark.timeout(1200)
def test_a_render_without_the_secret_refuses_the_round(
    guard_project: CreatedProject,
    sandbox_url: str,
    forgejo: ForgejoClient,
    without_the_scrape_token: None,
) -> None:
    """A render that cannot write the secret is refused, commits nothing, and leaves the pod."""
    if not cluster.kubectl_available():
        pytest.skip("kubectl cannot reach a cluster - this check needs the sandbox host")
    deployment = forgejo.get_first_deployment_name(guard_project.name)
    namespace = f"rig-{guard_project.name}"
    secret_name = f"{deployment}-metrics-auth"

    # Without the token the service writes no secret, and without the file of the earlier
    # round there is none in the render either: the state of a first render on a cluster
    # that has no token.
    _delete_file(_secret_file_path(guard_project, secret_name), f"RC-606 e2e: stage a render without {secret_name}")
    before = _deployments_repo_head()

    task = _await_terminal(sandbox_url, guard_project, _refresh(sandbox_url, guard_project))

    reported = json.dumps(task)
    assert task.get("status") == "failed", f"the round was not refused: {task}"
    assert secret_name in reported, f"the refusal does not name the secret: {reported}"
    assert "metrics-scraper" in reported, f"the refusal does not name the service: {reported}"
    assert _deployments_repo_head() == before, "the refused round still wrote to the deployments repo"
    assert cluster.running_pod_names(namespace, deployment), "the pod that was already running went away"
