"""RC-621 on a running cluster: clone databases leave with their deployment.

Two statements a unit test cannot make, because there the database does not exist and the
name is a string: removing a deployment also marks the generations a ``forceClone`` left
behind, and a user that still owns a clone database no longer makes the nightly run fail but
has that database marked while the user waits.

The nightly run is executed inside the OPI pod instead of through
``POST /api/v2/admin/cleanup/trigger``: that route wants the bearer token of a platform
administrator with a fresh step-up, and that token cannot be made in this suite. It is the
same function with the same database and the same PostgreSQL servers; what the route adds
around it is auth and a JSON response.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from tests.e2e.conftest import SANDBOX_TEST_USER
from tests.e2e.helpers import cluster, sandbox_api
from tests.e2e.helpers.lifecycle import RUNNABLE_IMAGE, create_project_with_services
from tests.e2e.helpers.wizard import unique_project_name

if TYPE_CHECKING:
    from collections.abc import Generator

    from playwright.sync_api import BrowserContext
    from tests.e2e.helpers.forgejo import ForgejoClient
    from tests.e2e.helpers.lifecycle import CreatedProject

logger = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.slow,
    pytest.mark.serial,
    pytest.mark.timeout(2400),
    pytest.mark.own_project(reason="clones its own database into two generations and purges them"),
]

_VERIFY_SSL = os.environ.get("E2E_API_VERIFY_SSL", "false").lower() in ("1", "true", "yes")
_SERVICES = ["publish-on-web", "postgresql-database"]
_COMPONENT = "web"
_TARGET = "kopie"

#: Runs the nightly job and reads the marks, in the pod, with OPI's own environment.
_SCRIPT = """
import asyncio
import json
import re
import sys

from opi.jobs.reconciliation import cleanup_project
from opi.services.marked_for_deletion_service import MarkedForDeletionService

project, action = sys.argv[1], sys.argv[2]


async def main():
    service = MarkedForDeletionService()
    out = {}
    if action == "forget-generations":
        for mark in await service.get_marks_for_project(project):
            if mark["resource_type"] == "postgresql_database" and re.search(r"_v\\d+$", mark["resource_name"]):
                await service.delete_mark(mark["id"])
    elif action in ("dry", "real"):
        out["cleanup"] = await cleanup_project(project, grace_period_days=0, dry_run=action == "dry")
    out["marks"] = sorted(
        (mark["resource_type"], mark["resource_name"])
        for mark in await service.get_marks_for_project(project)
    )
    print("RC621:" + json.dumps(out, default=str))


asyncio.run(main())
"""


def _in_pod(project: str, action: str) -> dict[str, Any]:
    """Run ``_SCRIPT`` in the OPI pod and return its JSON answer."""
    encoded = base64.b64encode(_SCRIPT.encode()).decode()
    output = cluster.kubectl(
        "exec",
        cluster.opi_pod(),
        "-n",
        cluster.OPI_NAMESPACE,
        "--",
        "sh",
        "-c",
        f"cd /app && echo {encoded} | base64 -d > /tmp/rc621.py "
        f"&& PYTHONPATH=/app python /tmp/rc621.py {project} {action}",
        timeout=600.0,
    )
    lines = [line for line in output.splitlines() if line.startswith("RC621:")]
    assert lines, f"no answer from the pod for action '{action}': {output[-800:]}"
    return json.loads(lines[-1][len("RC621:") :])


@pytest.fixture(scope="module")
def clone_project(
    sandbox_context: BrowserContext,
    sandbox_url: str,
    forgejo: ForgejoClient,
) -> Generator[CreatedProject]:
    page = sandbox_context.new_page()
    created: CreatedProject | None = None
    try:
        created = create_project_with_services(
            page,
            sandbox_url,
            forgejo,
            unique_project_name(prefix="kloonop"),
            user_email=SANDBOX_TEST_USER["email"],
            services=_SERVICES,
            create_timeout=900.0,
        )
        logger.info("project %s, source deployment %s", created.name, created.deployment_name)
        yield created
    finally:
        page.close()
        if created is not None:
            sandbox_api.delete_project_via_api(sandbox_url, created.name, created.api_key, verify_ssl=_VERIFY_SSL)
            _in_pod(created.name, "real")


@pytest.fixture(scope="module")
def prefix(clone_project: CreatedProject) -> str:
    return f"{clone_project.name.replace('-', '_')}_{_TARGET.replace('-', '_')}"


def _source_secret(project: CreatedProject) -> dict[str, str]:
    return cluster.deployment_database_secret(project.name, project.deployment_name)


def _databases(project: CreatedProject, pattern: str) -> list[str]:
    """Every database on the server whose name starts with ``pattern``."""
    secret = _source_secret(project)
    code, out = cluster.run_psql(
        f"SELECT datname FROM pg_database WHERE datname LIKE '{pattern}%' ORDER BY datname",
        host=secret["DATABASE_SERVER_HOST"],
        user=secret["DATABASE_SERVER_USER"],
        database="postgres",
        password=secret["DATABASE_PASSWORD"],
    )
    assert code == 0, f"reading pg_database failed: {out}"
    return [line.strip() for line in out.splitlines() if line.strip().startswith(pattern)]


def _clone(sandbox_url: str, project: CreatedProject) -> None:
    """Create the target deployment as a clone of the source."""
    task = sandbox_api.start_task(
        sandbox_url,
        "POST",
        f"/api/v2/projects/{project.name}/:upsert-deployment",
        project.api_key,
        {
            "deploymentName": _TARGET,
            "cloneFrom": project.deployment_name,
            "forceClone": True,
            "components": [{"reference": _COMPONENT, "image": RUNNABLE_IMAGE}],
        },
        verify_ssl=_VERIFY_SSL,
    )
    sandbox_api.wait_for_task(sandbox_url, task, project.api_key, verify_ssl=_VERIFY_SSL, timeout=900)


def _clone_again(sandbox_url: str, project: CreatedProject) -> None:
    """Clone the target deployment once more, which leaves a generation beside it.

    This goes through ``:refresh``, not through ``:upsert-deployment`` with ``forceClone``:
    that last one only writes ``clone-from`` into the project file and no ``force-clone``, so
    a second upsert strands on the clone that already ran. See the PR.
    """
    task = sandbox_api.start_task(
        sandbox_url,
        "POST",
        f"/api/v2/projects/{project.name}/deployments/{_TARGET}/:refresh?force_clone=true",
        project.api_key,
        {},
        verify_ssl=_VERIFY_SSL,
    )
    sandbox_api.wait_for_task(sandbox_url, task, project.api_key, verify_ssl=_VERIFY_SSL, timeout=900)


def _postgres_errors(cleanup: dict[str, Any]) -> list[str]:
    """The errors of a cleanup round that are about PostgreSQL.

    A sandbox without Kopia reports every round that it cannot purge the backup data. That is
    unrelated to this change, so the test looks at the databases and the role.
    """
    return [error for error in cleanup["errors"] if "PostgreSQL" in error]


def test_two_force_clones_leave_two_generations(sandbox_url: str, clone_project: CreatedProject, prefix: str) -> None:
    """The state production had: a target database with ``_v1`` and ``_v2`` beside it."""
    _clone(sandbox_url, clone_project)
    _clone_again(sandbox_url, clone_project)
    _clone_again(sandbox_url, clone_project)

    found = _databases(clone_project, prefix)
    missing = [name for name in (f"{prefix}_v1", f"{prefix}_v2") if name not in found]
    assert not missing, f"without generations beside the target database the rest measures nothing: {found}"


def test_the_removal_marks_every_generation(sandbox_url: str, clone_project: CreatedProject, prefix: str) -> None:
    """The marking path: the base name, every generation that exists, and the user."""
    with httpx.Client(verify=_VERIFY_SSL, timeout=60.0) as client:
        response = client.delete(
            f"{sandbox_url.rstrip('/')}/api/v2/projects/{clone_project.name}/{_TARGET}",
            headers={"X-API-Key": clone_project.api_key},
        )
    assert response.status_code == 202, f"the delete was not accepted: {response.status_code} {response.text}"
    task = (response.headers.get("Location") or "").rsplit("/", 1)[-1] or response.json()["task_id"]
    sandbox_api.wait_for_task(sandbox_url, task, clone_project.api_key, verify_ssl=_VERIFY_SSL, timeout=900)

    marks = {tuple(mark) for mark in _in_pod(clone_project.name, "read")["marks"]}
    assert ("postgresql_database", prefix) in marks
    assert ("postgresql_database", f"{prefix}_v1") in marks
    assert ("postgresql_database", f"{prefix}_v2") in marks
    assert ("postgresql_user", prefix) in marks


def test_the_nightly_run_heals_a_user_that_still_owns_its_clone(clone_project: CreatedProject, prefix: str) -> None:
    """The state before this change, replayed: only the base name and the user.

    The generation marks are removed again, so the run meets the same five users as
    production: an expired user mark above databases without a mark.
    """
    _in_pod(clone_project.name, "forget-generations")

    dry = _in_pod(clone_project.name, "dry")["cleanup"]
    assert _postgres_errors(dry) == [], f"the dry run reports an error: {dry['errors']}"
    assert [line["name"] for line in dry.get("waiting", [])] == [prefix], f"no waiting user: {dry}"

    first = _in_pod(clone_project.name, "real")
    marked = {line["name"] for line in first["cleanup"].get("marked", [])}
    assert marked == {f"{prefix}_v1", f"{prefix}_v2"}, f"the run marked something else: {first['cleanup']}"
    assert _postgres_errors(first["cleanup"]) == [], f"the run reports an error: {first['cleanup']['errors']}"
    assert [line["name"] for line in first["cleanup"].get("waiting", [])] == [prefix]

    second = _in_pod(clone_project.name, "real")
    assert _postgres_errors(second["cleanup"]) == [], f"the second run reports an error: {second['cleanup']['errors']}"
    leftovers = [name for kind, name in second["marks"] if kind.startswith("postgresql")]
    assert leftovers == [], f"database marks of the project are still there: {second['marks']}"
    assert _databases(clone_project, prefix) == [], "the target database or a generation is still there"


def test_the_source_database_is_never_touched(clone_project: CreatedProject) -> None:
    """The guard: only the databases of the expired user, not those of the source."""
    source = f"{clone_project.name.replace('-', '_')}_{clone_project.deployment_name.replace('-', '_')}"

    assert source in _databases(clone_project, source), "the source database is gone"
    marks = {tuple(mark) for mark in _in_pod(clone_project.name, "read")["marks"]}
    assert not any(name == source for _, name in marks), f"the source has a mark: {marks}"
