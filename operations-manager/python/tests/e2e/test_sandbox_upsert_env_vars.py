"""Measured on the cluster: an upsert sets an image and its env vars in one call (RC-624).

The unit tests prove the storage shape and the rights on a project dict. What only a
cluster proves is the part in between: the endpoint, the rollout task, the manifest
generation and ArgoCD together put the variables in the running container, and the
project file holds ONE extra commit instead of two.

The assertions of record are the project YAML in Forgejo and ``/proc/1/environ`` in the
pod, never the HTTP response alone.

Running it (needs a sandbox on this commit)::

    eval "$(sandbox-gegevens --env)"
    uv run pytest tests/e2e/test_sandbox_upsert_env_vars.py -m "e2e and sandbox" -v -o addopts=""
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import httpx
import pytest
from tests.e2e.conftest import FORGEJO_VERIFY_SSL
from tests.e2e.helpers import cluster, sandbox_api

if TYPE_CHECKING:
    from tests.e2e.helpers.forgejo import ForgejoClient

logger = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.slow,
    pytest.mark.timeout(1200),
]

_VERIFY_SSL = FORGEJO_VERIFY_SSL
_COMPONENT = "web"
_AGE_ARMOR = "-----BEGIN AGE ENCRYPTED FILE-----"

#: The variables this test writes; distinctive enough to find anywhere in the repo.
_FIRST = {"A_ONE": "1", "A_TWO": "twee"}
#: Generous: a rollout on the busy Kind sandbox waits for ArgoCD.
_POD_TIMEOUT = 420.0


@pytest.fixture(autouse=True, scope="module")
def _clean_up_the_values(shared_project, sandbox_url: str):
    """Leave the shared project as it was found: the names written here are removed again."""
    yield
    base = sandbox_url.rstrip("/")
    path = (
        f"/api/v2/projects/{shared_project.name}/services/user-env-vars/values"
        f"/deployment/{shared_project.deployment_name}/component/{_COMPONENT}?rollout=false"
    )
    with httpx.Client(verify=_VERIFY_SSL, timeout=30.0) as client:
        client.delete(f"{base}{path}", headers={"X-API-Key": shared_project.api_key})


def _upsert(project, sandbox_url: str, body: dict, *, rollout: bool = True) -> dict:
    """One upsert through the real endpoint, waited out; returns the task."""
    query = "" if rollout else "?rollout=false"
    path = f"/api/v2/projects/{project.name}/:upsert-deployment{query}"
    task_id = sandbox_api.start_task(sandbox_url, "POST", path, project.api_key, body, verify_ssl=_VERIFY_SSL)
    return sandbox_api.wait_for_task(sandbox_url, task_id, project.api_key, verify_ssl=_VERIFY_SSL, timeout=600.0)


def _refused(project, sandbox_url: str, body: dict) -> httpx.Response:
    """An upsert that is expected to be refused; returns the response as it came."""
    base = sandbox_url.rstrip("/")
    headers = {"X-API-Key": project.api_key, "Content-Type": "application/json"}
    with httpx.Client(verify=_VERIFY_SSL, timeout=30.0) as client:
        return client.post(f"{base}/api/v2/projects/{project.name}/:upsert-deployment", json=body, headers=headers)


def _names(project, sandbox_url: str) -> dict[str, str]:
    """The names the values endpoint shows for this deployment component (values masked)."""
    base = sandbox_url.rstrip("/")
    path = (
        f"/api/v2/projects/{project.name}/services/user-env-vars/values"
        f"/deployment/{project.deployment_name}/component/{_COMPONENT}"
    )
    with httpx.Client(verify=_VERIFY_SSL, timeout=30.0) as client:
        response = client.get(f"{base}{path}", headers={"X-API-Key": project.api_key})
    assert response.status_code == 200, response.text
    return response.json().get("values") or {}


def _stored(forgejo: ForgejoClient, project) -> str:
    """The raw ``user-env-vars`` of the deployment component, as the project file holds it."""
    data = forgejo.get_project_yaml(project.name) or {}
    for deployment in data.get("deployments") or []:
        if deployment.get("name") != project.deployment_name:
            continue
        for component in deployment.get("components") or []:
            if component.get("reference") == _COMPONENT:
                return str(component.get("user-env-vars") or "")
    return ""


def _body(env_vars: dict[str, str] | None, image: str, deployment: str = "") -> dict:
    component: dict = {"reference": _COMPONENT, "image": image}
    if env_vars is not None:
        component["env_vars"] = env_vars
    return {"deploymentName": deployment, "components": [component]}


def test_an_image_with_env_vars_lands_in_one_commit_and_in_the_container(
    shared_project, sandbox_url: str, forgejo: ForgejoClient
) -> None:
    """The whole point: a new image plus its configuration, one call, one rollout."""
    image = _current_image(forgejo, shared_project)
    deployment = shared_project.deployment_name
    body = _body(_FIRST, image, deployment)
    commits_before = len(forgejo.project_commits(shared_project.name))

    _upsert(shared_project, sandbox_url, body)

    stored = _stored(forgejo, shared_project)
    assert _AGE_ARMOR in stored, f"user-env-vars is not AGE-encrypted: {stored[:60]}"
    assert stored.count("BEGIN AGE ENCRYPTED FILE") == 1, "one block for the set, not one per entry"
    assert "A_TWO" not in stored, "the names live inside the block, not next to it"
    assert _names(shared_project, sandbox_url).keys() == _FIRST.keys()
    commits_after = len(forgejo.project_commits(shared_project.name))
    assert commits_after == commits_before + 1, "the image and its values are one commit, not two"

    if not cluster.kubectl_available():
        pytest.skip("kubectl not available; the project file is verified")
    namespaces = cluster._project_namespaces(shared_project.name)
    assert namespaces, f"No namespace for project '{shared_project.name}'"
    measured = _wait_for_env(namespaces[0], f"{shared_project.deployment_name}-{_COMPONENT}")
    assert measured == _FIRST, f"The container got other values than written: {measured}"


def test_a_second_upsert_sets_one_name_and_a_third_changes_nothing(
    shared_project, sandbox_url: str, forgejo: ForgejoClient
) -> None:
    """Setting, not replacing, and idempotent: the promises a pipeline leans on."""
    image = _current_image(forgejo, shared_project)
    deployment = shared_project.deployment_name
    _upsert(shared_project, sandbox_url, _body(_FIRST, image, deployment), rollout=False)
    body = _body({"A_TWO": "2"}, image, deployment)

    _upsert(shared_project, sandbox_url, body, rollout=False)

    assert _names(shared_project, sandbox_url).keys() == {"A_ONE", "A_TWO"}, "A_ONE was dropped"
    commits_before = len(forgejo.project_commits(shared_project.name))

    _upsert(shared_project, sandbox_url, body, rollout=False)

    assert len(forgejo.project_commits(shared_project.name)) == commits_before, (
        "an unchanged set was re-encrypted and committed again"
    )


def test_a_value_that_would_not_read_back_is_refused_without_a_commit(
    shared_project, sandbox_url: str, forgejo: ForgejoClient
) -> None:
    """Edge whitespace does not survive the encrypted storage, so it never gets there."""
    image = _current_image(forgejo, shared_project)
    deployment = shared_project.deployment_name
    body = _body({"A_THREE": " padded "}, image, deployment)
    commits_before = len(forgejo.project_commits(shared_project.name))

    response = _refused(shared_project, sandbox_url, body)

    assert response.status_code == 422, response.text
    assert "A_THREE" in response.text
    assert len(forgejo.project_commits(shared_project.name)) == commits_before


def _current_image(forgejo: ForgejoClient, project) -> str:
    """The image this component already runs, so only the values move."""
    data = forgejo.get_project_yaml(project.name) or {}
    for deployment in data.get("deployments") or []:
        if deployment.get("name") != project.deployment_name:
            continue
        for component in deployment.get("components") or []:
            if component.get("reference") == _COMPONENT:
                return str(component.get("image"))
    raise AssertionError(f"Component '{_COMPONENT}' is not in deployment '{project.deployment_name}'")


def _wait_for_env(namespace: str, pod_prefix: str) -> dict[str, str | None]:
    """Both variables as the process in a running pod received them."""
    found: list[str] = []

    def _check() -> bool:
        for pod in cluster.running_pod_names(namespace, pod_prefix):
            if cluster.env_in_pod(namespace, pod, "A_ONE", probe="rc624a") == _FIRST["A_ONE"]:
                found.append(pod)
                return True
        return False

    assert cluster.wait_for(_check, timeout=_POD_TIMEOUT, interval=10), (
        f"No pod in {namespace} with A_ONE=1. Pods now: {cluster.running_pod_names(namespace, pod_prefix)}"
    )
    pod = found[-1]
    measured = {
        name: cluster.env_in_pod(namespace, pod, name, probe=f"rc624{index}") for index, name in enumerate(_FIRST)
    }
    logger.info("RC-624 env vars in pod %s: %s", pod, measured)
    return measured
