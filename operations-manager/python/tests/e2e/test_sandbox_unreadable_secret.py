"""A secret that cannot be read does not become a new password, measured on a live cluster.

The incident behind RC-583 was a ``kubectl get secret`` that timed out: ``get_secret``
answered ``None``, the caller read that as "the secret does not exist" and generated a new
superuser password, after which every run of that project failed to authenticate. A unit
test can prove the connector raises; only a cluster can prove that the run then STOPS
instead of writing a fresh credential into git.

The failure is staged by taking ``get`` on secrets away from the ClusterRole
``namespace-manager`` (the sandbox grants OPI its rights cluster-wide). That is a
``Forbidden`` rather than a timeout, which is the same branch of ``get_secret``: not a
``NotFound``, namespace present, so retry and then raise. The right is restored in a
fixture teardown, because every project on this shared cluster depends on it.
"""

from __future__ import annotations

import datetime
import logging
import os
import re
import uuid
from typing import TYPE_CHECKING

import httpx
import pytest
from tests.e2e.conftest import (
    FORGEJO_PASSWORD,
    FORGEJO_URL,
    FORGEJO_USER,
    FORGEJO_VERIFY_SSL,
    SANDBOX_TEST_USER,
)
from tests.e2e.helpers import cluster, sandbox_api
from tests.e2e.helpers.lifecycle import create_project_with_services

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator

    from playwright.sync_api import BrowserContext
    from tests.e2e.helpers.forgejo import ForgejoClient
    from tests.e2e.helpers.lifecycle import CreatedProject

logger = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.slow,
    pytest.mark.serial,
    pytest.mark.timeout(1800),
    pytest.mark.own_project(reason="takes a right away from the whole sandbox, serially"),
]

_VERIFY_SSL = os.environ.get("E2E_API_VERIFY_SSL", "false").lower() in ("1", "true", "yes")
_SERVICES = ["publish-on-web", "postgresql-database"]
_CLUSTER_ROLE = "namespace-manager"
_DEPLOYMENTS_REPO = os.environ.get("FORGEJO_DEPLOYMENTS_REPO", "rig-admin/zad-deployments")
_OPI_NAMESPACE = "rig-system"
_OPI_DEPLOYMENT = "operations-manager"


def _now() -> str:
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _opi_log_since(moment: str) -> str:
    result = cluster._run(
        ["logs", f"deployment/{_OPI_DEPLOYMENT}", "-n", _OPI_NAMESPACE, f"--since-time={moment}", "--tail=-1"],
        timeout=120.0,
    )
    assert result.returncode == 0, f"reading the OPI log failed: {result.stderr}"
    return result.stdout


def _secret_verbs() -> list[str]:
    role = cluster.get_json_strict("get", "clusterrole", _CLUSTER_ROLE)
    for rule in role["rules"]:
        if rule.get("resources") == ["secrets"]:
            return list(rule["verbs"])
    raise AssertionError(f"no rule for secrets in ClusterRole {_CLUSTER_ROLE}")


def _set_secret_verbs(verbs: list[str]) -> None:
    """Replace the verbs of the secrets rule, keeping the rest of the ClusterRole as is."""
    patch = f'[{{"op": "replace", "path": "/rules/{_secret_rule_index()}/verbs", "value": {verbs!r}}}]'.replace(
        "'", '"'
    )
    result = cluster._run(["patch", "clusterrole", _CLUSTER_ROLE, "--type=json", "-p", patch], timeout=60.0)
    assert result.returncode == 0, f"patching {_CLUSTER_ROLE} failed: {result.stderr}"


def _secret_rule_index() -> int:
    role = cluster.get_json_strict("get", "clusterrole", _CLUSTER_ROLE)
    for index, rule in enumerate(role["rules"]):
        if rule.get("resources") == ["secrets"]:
            return index
    raise AssertionError(f"no rule for secrets in ClusterRole {_CLUSTER_ROLE}")


def _last_commit(path: str) -> str:
    """The sha of the last commit on ``path`` in the deployments repo, "" when absent."""
    url = f"{FORGEJO_URL.rstrip('/')}/api/v1/repos/{_DEPLOYMENTS_REPO}/commits"
    with httpx.Client(verify=FORGEJO_VERIFY_SSL, timeout=60.0) as client:
        response = client.get(url, params={"path": path, "limit": 1}, auth=(FORGEJO_USER, FORGEJO_PASSWORD))
    if response.status_code != 200:
        return ""
    commits = response.json()
    return commits[0]["sha"] if commits else ""


def _database_secret_path(project: CreatedProject) -> str:
    return (
        f"sandboxed-local/{project.name}/{project.deployment_name}/{project.deployment_name}-database-secret.sops.yaml"
    )


@pytest.fixture(scope="module")
def project(
    sandbox_context: BrowserContext,
    sandbox_url: str,
    forgejo: ForgejoClient,
) -> Generator[CreatedProject]:
    if not cluster.kubectl_available():
        pytest.skip("kubectl cannot reach the sandbox cluster")
    page = sandbox_context.new_page()
    created: CreatedProject | None = None
    try:
        created = create_project_with_services(
            page,
            sandbox_url,
            forgejo,
            f"e2e-{uuid.uuid4().hex[:5]}-rc583",
            user_email=SANDBOX_TEST_USER["email"],
            services=_SERVICES,
            create_timeout=600.0,
        )
        yield created
    finally:
        page.close()
        if created:
            sandbox_api.delete_project_via_api(sandbox_url, created.name, created.api_key, verify_ssl=_VERIFY_SSL)


@pytest.fixture
def without_read_access() -> Iterator[None]:
    """Take ``get`` on secrets away from OPI, and give it back whatever the test does."""
    original = _secret_verbs()
    assert "get" in original, f"ClusterRole {_CLUSTER_ROLE} has no 'get' on secrets to take away"
    _set_secret_verbs([verb for verb in original if verb != "get"])
    try:
        yield
    finally:
        _set_secret_verbs(original)
        assert _secret_verbs() == original, f"ClusterRole {_CLUSTER_ROLE} was not restored"


def _refresh(project: CreatedProject, base_url: str) -> tuple[str, str | None]:
    task_id = sandbox_api.start_task(
        base_url, "POST", f"/api/v2/projects/{project.name}/:refresh", project.api_key, {}, verify_ssl=_VERIFY_SSL
    )
    return sandbox_api.task_outcome(base_url, task_id, project.api_key, verify_ssl=_VERIFY_SSL, timeout=600.0)


def test_unreadable_secret_fails_the_run_without_a_new_password(
    project: CreatedProject,
    sandbox_url: str,
    without_read_access: None,
) -> None:
    """A refresh that cannot read a secret fails, and writes no credential to git."""
    before = _last_commit(_database_secret_path(project))
    moment = _now()

    status, reason = _refresh(project, sandbox_url)

    assert status == "failed", f"the refresh was expected to fail while secrets are unreadable, got '{status}'"
    assert reason, "a failed refresh must say why it failed"
    assert not re.search(r"not found", reason, re.IGNORECASE), (
        f"the failure must not read as a missing secret: {reason}"
    )
    log = _opi_log_since(moment)
    assert "retrying in" in log, "the connector did not retry the unreadable secret"
    assert "generating new credentials" not in log, "a new credential was generated for an unreadable secret"
    assert _last_commit(_database_secret_path(project)) == before, (
        "the database secret was rewritten while it could not be read"
    )


def test_refresh_succeeds_again_once_the_secret_is_readable(
    project: CreatedProject,
    sandbox_url: str,
) -> None:
    """With the right restored the project reprocesses, still on its existing credential."""
    before = _last_commit(_database_secret_path(project))

    status, reason = _refresh(project, sandbox_url)

    assert status in ("completed", "superseded"), f"the refresh failed with readable secrets: {reason}"
    assert _last_commit(_database_secret_path(project)) == before, (
        "the database secret was rewritten by a refresh that could read it"
    )
