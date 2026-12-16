"""RC-646 on the sandbox: the project application leaves with the last deployment.

One project, two deployments. Removing the first leaves the project level alone, removing
the last takes the Application ``{project}-project``, its AppProject, the ``_project``
folder and the namespace with it. Before the fix those stayed behind while the namespace
went, so the Application stood on a ComparisonError forever (#600, kalis-orb on staging).

The orphan sweep is read along the way: the Applications of a live project are ``expected``,
and after the last removal the report names nothing of this project at all.
"""

from __future__ import annotations

import base64
import contextlib
import json
import logging
import os
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from tests.e2e.conftest import FORGEJO_PASSWORD, FORGEJO_URL, FORGEJO_USER, FORGEJO_VERIFY_SSL
from tests.e2e.helpers import cluster, sandbox_api
from tests.e2e.helpers.lifecycle import RUNNABLE_IMAGE, create_project_with_services

if TYPE_CHECKING:
    from collections.abc import Generator

    from playwright.sync_api import BrowserContext
    from tests.e2e.helpers.forgejo import ForgejoClient

logger = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.own_project(reason="removes both deployments of its own project, one by one"),
]

_USER_EMAIL = os.environ.get("E2E_SANDBOX_USER", "admin@sandbox.rijksapp.dev")
_API_VERIFY_SSL = FORGEJO_VERIFY_SSL

ARGO_REPO = os.environ.get("FORGEJO_ARGO_REPO", "rig-admin/zad-argo-user-applications")
DEPLOYMENTS_REPO = os.environ.get("FORGEJO_DEPLOYMENTS_REPO", "rig-admin/zad-deployments")
CLUSTER = os.environ.get("E2E_CLUSTER", "sandboxed-local")

#: The second deployment, cloned from the one the wizard made.
SECOND = "pr-1"


def _repo_entries(repo: str, path: str) -> list[str]:
    """The names directly under ``path`` in a Forgejo repo; empty when the path is not there."""
    url = f"{FORGEJO_URL}/api/v1/repos/{repo}/contents/{path}?ref=main"
    with httpx.Client(verify=FORGEJO_VERIFY_SSL, timeout=30.0) as client:
        response = client.get(url, auth=(FORGEJO_USER, FORGEJO_PASSWORD))
    if response.status_code == 404:
        return []
    assert response.status_code == 200, f"reading '{path}' in {repo} failed: HTTP {response.status_code}"
    return [str(entry["name"]) for entry in response.json()]


def _argo_files(project: str) -> list[str]:
    return _repo_entries(ARGO_REPO, f"{CLUSTER}/{project}")


def _argo_application_files(project: str) -> list[str]:
    """The Application and AppProject files in the argo folder of this project."""
    return [
        name for name in _argo_files(project) if name.endswith(("-argocd-application.yaml", "-argocd-appproject.yaml"))
    ]


def _argo_repository_files(project: str) -> list[str]:
    """The repository secrets in the argo folder of this project."""
    return [name for name in _argo_files(project) if "-argo-repository" in name]


def _application_names(project: str) -> list[str]:
    """The Applications ArgoCD holds for this project, by name."""
    items = (
        cluster.get_json_strict("get", "applications", "-n", "rig-system", "-l", f"project={project}").get("items")
        or []
    )
    return sorted(item["metadata"]["name"] for item in items)


def _delete_deployment(sandbox_url: str, project: str, deployment: str, api_key: str) -> str:
    """Fire the deployment delete and answer its task id."""
    with httpx.Client(verify=_API_VERIFY_SSL, timeout=60.0) as client:
        response = client.delete(
            f"{sandbox_url.rstrip('/')}/api/v2/projects/{project}/{deployment}",
            headers={"X-API-Key": api_key},
        )
    assert response.status_code == 202, f"delete of '{deployment}' was refused: {response.status_code} {response.text}"
    location = response.headers.get("Location") or ""
    return location.rsplit("/", 1)[-1] or response.json()["task_id"]


#: The sweep run inside the OPI pod. ``GET /api/v2/admin/orphans/report`` wants the bearer
#: token of a platform administrator with a fresh step-up, and that token cannot be made in
#: this suite; this is the same function on the same project files, and what the route adds
#: around it is auth and a JSON response.
_SWEEP_SCRIPT = """
import asyncio
import json

from opi.core.config import settings
from opi.jobs.service_orphan_sweep import sweep
from opi.services.project_store import get_project_store


async def main():
    store = get_project_store()
    await store.bootstrap()
    report = await sweep([p.data for p in store.get_all() if p.data], cluster=settings.CLUSTER_MANAGER)
    print("RC646:" + json.dumps({"argocd_applications": report["argocd_applications"], "errors": report["errors"]}))


asyncio.run(main())
"""


def _orphan_report() -> dict[str, Any]:
    """The ``argocd_applications`` section of the sweep, read in the OPI pod."""
    encoded = base64.b64encode(_SWEEP_SCRIPT.encode()).decode()
    output = cluster.kubectl(
        "exec",
        cluster.opi_pod(),
        "-n",
        cluster.OPI_NAMESPACE,
        "--",
        "sh",
        "-c",
        f"cd /app && echo {encoded} | base64 -d > /tmp/rc646_sweep.py && PYTHONPATH=/app python /tmp/rc646_sweep.py",
        timeout=600.0,
    )
    lines = [line for line in output.splitlines() if line.startswith("RC646:")]
    assert lines, f"no answer from the pod: {output[-800:]}"
    return json.loads(lines[-1][len("RC646:") :])


@pytest.fixture(scope="module")
def project_with_two_deployments(
    sandbox_context: BrowserContext, sandbox_url: str, forgejo: ForgejoClient
) -> Generator[tuple[str, str, str]]:
    """A project with the wizard's deployment plus a second one cloned from it."""
    page = sandbox_context.new_page()
    try:
        project = create_project_with_services(
            page,
            sandbox_url,
            forgejo,
            "rc646",
            user_email=_USER_EMAIL,
            services=["publish-on-web"],
            create_timeout=600.0,
        )
    finally:
        page.close()

    first = forgejo.get_first_deployment_name(project.name)
    try:
        task = sandbox_api.start_task(
            sandbox_url,
            "POST",
            f"/api/v2/projects/{project.name}/:upsert-deployment",
            project.api_key,
            {
                "deploymentName": SECOND,
                "cloneFrom": first,
                "components": [{"reference": "web", "image": RUNNABLE_IMAGE}],
            },
            verify_ssl=_API_VERIFY_SSL,
        )
        sandbox_api.wait_for_task(sandbox_url, task, project.api_key, verify_ssl=_API_VERIFY_SSL, timeout=900)
        assert cluster.wait_for_project_apps_healthy(project.name, timeout=600.0), (
            f"the ArgoCD applications of '{project.name}' did not become Healthy, so a removal would "
            f"measure a half rollout instead of the project level"
        )
        yield project.name, first, project.api_key
    finally:
        with contextlib.suppress(Exception):
            sandbox_api.delete_project_via_api(sandbox_url, project.name, "", verify_ssl=_API_VERIFY_SSL, timeout=900)
        with contextlib.suppress(Exception):
            cluster.force_cleanup_project(project.name)


def test_the_project_level_leaves_with_the_last_deployment(
    sandbox_url: str, project_with_two_deployments: tuple[str, str, str]
) -> None:
    """The acceptance of RC-646, in one walk: the first removal keeps the project level,
    the last one takes it along with its AppProject, folders and namespace."""
    project, first, api_key = project_with_two_deployments
    project_application = f"{project}-project"

    report = _orphan_report()
    ours = [entry for entry in report["argocd_applications"] if entry["project"] == project]
    assert {entry["classification"] for entry in ours} == {"expected"}, ours
    assert project_application in {entry["name"] for entry in ours}, ours

    task = _delete_deployment(sandbox_url, project, first, api_key)
    sandbox_api.wait_for_task(sandbox_url, task, api_key, verify_ssl=_API_VERIFY_SSL, timeout=1800)

    assert project_application in _application_names(project), (
        f"'{project_application}' left while '{SECOND}' still deploys into its namespace"
    )
    assert f"{project_application}-argocd-application.yaml" in _argo_files(project)

    task = _delete_deployment(sandbox_url, project, SECOND, api_key)
    sandbox_api.wait_for_task(sandbox_url, task, api_key, verify_ssl=_API_VERIFY_SSL, timeout=1800)

    assert cluster.wait_for(lambda: _application_names(project) == [], timeout=300.0), (
        f"these Applications of '{project}' are still standing: {_application_names(project)}"
    )
    assert cluster.wait_for(lambda: not _argo_application_files(project), timeout=300.0), (
        f"the argo folder of '{project}' still holds: {_argo_application_files(project)}"
    )
    assert cluster.wait_for(lambda: not _argo_repository_files(project), timeout=300.0), (
        f"the argo folder of '{project}' still holds: {_argo_repository_files(project)}"
    )
    assert "_project" not in _repo_entries(DEPLOYMENTS_REPO, f"{CLUSTER}/{project}")
    assert cluster.wait_for(lambda: not cluster._project_namespaces(project), timeout=300.0), (
        f"these namespaces of '{project}' are still standing: {cluster._project_namespaces(project)}"
    )

    report = _orphan_report()
    assert [entry for entry in report["argocd_applications"] if entry["project"] == project] == []
