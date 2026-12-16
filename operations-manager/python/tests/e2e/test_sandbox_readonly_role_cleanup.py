"""RC-644 on a running cluster: the read-only role leaves with its deployment.

Three statements a unit test cannot make, because there a role is a string and ``DROP ROLE``
an expected call: removing the database service marks the ``_ro`` role too, the purge drops
it only after its owner is gone, and a role that stayed behind in an earlier round is
reported as an orphan candidate and can be confirmed for deletion.

Everything runs inside the OPI pod, with OPI's own settings and connectors, for the same
reason as ``test_sandbox_kloon_opruimen.py``: ``POST /api/v2/admin/cleanup/trigger`` and
``GET /api/v2/admin/orphans/report`` want the bearer token of a platform administrator with a
fresh step-up, and that token cannot be made in this suite. The functions, the database and
the PostgreSQL servers are the real ones; what the routes add around them is auth and a JSON
response.

The fixture does not create a project through the wizard: the subject is a pair of roles on
the shared server, and building that pair directly is the same end state in seconds instead
of in a quarter of an hour of browser round.
"""

from __future__ import annotations

import base64
import json
import logging
from typing import TYPE_CHECKING, Any

import pytest
from tests.e2e.helpers import cluster

if TYPE_CHECKING:
    from collections.abc import Generator

logger = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.serial,
    pytest.mark.timeout(900),
]

#: Project and deployment of the subject; the names its database resources derive from are
#: ``rc644ro_leeft`` (user and database) and ``rc644ro_leeft_ro`` (read-only role).
PROJECT = "rc644ro"
DEPLOYMENT = "leeft"
OWNER = "rc644ro_leeft"
READONLY = "rc644ro_leeft_ro"
#: What the sweep calls a role it wants confirmation for (``CONFIRMABLE`` in the job).
CANDIDATE = "orphan_candidate"

#: A role of a deployment that is already gone: no owner, no mark. The orphan the sweep sees.
STRAY = "rc644ro_weg_ro"

#: Builds the subject, drives the real marking and purge, and reads back what is on the
#: server. One script so the pod is entered once per step with OPI's own environment.
_SCRIPT = """
import asyncio
import json
import sys

from opi.core.cluster_config import get_database_server
from opi.core.config import settings
from opi.connectors.postgres import create_postgres_connector
from opi.jobs.reconciliation import cleanup_project
from opi.jobs.service_orphan_sweep import sweep
from opi.manager.database_manager import DatabaseManager
from opi.manager.project_manager import ProjectManager
from opi.services.marked_for_deletion_service import MarkedForDeletionService
from opi.services.project_store import get_project_store
from opi.utils.passwords import generate_secure_password

PROJECT, DEPLOYMENT, OWNER, READONLY, STRAY = sys.argv[2:7]
CLUSTER = settings.CLUSTER_MANAGER
PROJECT_DATA = {
    "name": PROJECT,
    "clusters": [CLUSTER],
    "services": ["postgresql-database"],
    "deployments": [{"name": DEPLOYMENT, "cluster": CLUSTER}],
}


def connector():
    return create_postgres_connector(
        get_database_server(CLUSTER), settings.DATABASE_ADMIN_NAME, settings.DATABASE_ADMIN_PASSWORD
    )


async def roles_and_databases(conn):
    roles = sorted(r["username"] for r in await conn.list_users() if r["username"].startswith(PROJECT))
    databases = sorted(
        name
        for db in await conn.list_databases()
        if (name := db.get("name") or db.get("datname")) and name.startswith(PROJECT)
    )
    return {"roles": roles, "databases": databases}


async def marks(service):
    return sorted(
        (mark["resource_type"], mark["resource_name"], (mark["metadata"] or {}).get("readonly_of", ""))
        for mark in await service.get_marks_for_project(PROJECT)
    )


async def main():
    action = sys.argv[1]
    service = MarkedForDeletionService()
    conn = connector()
    out = {}

    if action == "setup":
        # The real shape: an owner with its database, and a read-only role with SELECT in it.
        for role in (OWNER, READONLY, STRAY):
            await conn.create_user(username=role, password=generate_secure_password(), connection_limit=5)
        await conn.create_database(OWNER, owner=OWNER)
        await conn.grant_readonly_on_schema(OWNER, "public", READONLY, object_owner=OWNER)
    elif action == "mark":
        manager = DatabaseManager(
            # Only used for the generation lookup in the project file, no git access.
            project_manager=ProjectManager(),
            db_host=get_database_server(CLUSTER),
            admin_username=settings.DATABASE_ADMIN_NAME,
            admin_password=settings.DATABASE_ADMIN_PASSWORD,
        )
        out["removal"] = await manager.handle_service_removal(
            project_name=PROJECT,
            deployment_name=DEPLOYMENT,
            deployment_data={"name": DEPLOYMENT, "cluster": CLUSTER},
            project_data=PROJECT_DATA,
            marked_for_deletion_service=service,
        )
    elif action in ("dry", "real"):
        out["cleanup"] = await cleanup_project(PROJECT, grace_period_days=0, dry_run=action == "dry")
    elif action == "sweep":
        yamls = [p.data for p in get_project_store().get_all() if p.data]
        report = await sweep(yamls, cluster=CLUSTER)
        out["roles"] = [entry for entry in report["postgresql_roles"]]
        out["sweep_errors"] = report["errors"]
    elif action == "confirm":
        # What POST /orphans/confirm does once the classification holds: mark the role with
        # the owner it reported, so the purge can order it after that owner.
        from opi.api.admin_router import _confirm_mark_fields
        from opi.jobs.service_orphan_sweep import CONFIRMABLE

        yamls = [p.data for p in get_project_store().get_all() if p.data]
        report = await sweep(yamls, cluster=CLUSTER)
        entry = next(e for e in report["postgresql_roles"] if e["name"] == STRAY)
        assert entry["classification"] == CONFIRMABLE, entry
        _, metadata = _confirm_mark_fields("postgresql_user", {}, entry)
        await service.mark_resource(
            resource_type="postgresql_user",
            resource_name=STRAY,
            project_name=PROJECT,
            deployment_name="weg",
            cluster=CLUSTER,
            metadata=metadata,
        )
    elif action == "teardown":
        for mark in await service.get_marks_for_project(PROJECT):
            await service.delete_mark(mark["id"])
        await conn.delete_database(OWNER)
        for role in (READONLY, STRAY, OWNER):
            await conn.delete_user(role)

    out["marks"] = await marks(service)
    out["server"] = await roles_and_databases(conn)
    await conn.close()
    print("RC644:" + json.dumps(out, default=str))


asyncio.run(main())
"""


def _in_pod(action: str) -> dict[str, Any]:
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
        f"cd /app && echo {encoded} | base64 -d > /tmp/rc644.py "
        f"&& PYTHONPATH=/app python /tmp/rc644.py {action} {PROJECT} {DEPLOYMENT} {OWNER} {READONLY} {STRAY}",
        timeout=600.0,
    )
    lines = [line for line in output.splitlines() if line.startswith("RC644:")]
    assert lines, f"no answer from the pod for action '{action}': {output[-800:]}"
    answer = json.loads(lines[-1][len("RC644:") :])
    answer["marks"] = [tuple(mark) for mark in answer["marks"]]
    return answer


@pytest.fixture(scope="module")
def subject() -> Generator[None]:
    """The owner with its database, its read-only role, and a stray role beside them."""
    try:
        state = _in_pod("setup")
        assert state["server"]["roles"] == sorted([OWNER, READONLY, STRAY]), state["server"]
        assert state["server"]["databases"] == [OWNER], state["server"]
        yield
    finally:
        left = _in_pod("teardown")
        assert left["server"] == {"roles": [], "databases": []}, left["server"]
        assert left["marks"] == [], left["marks"]


class TestTheReadonlyRoleLeavesWithItsDeployment:
    def test_removing_the_service_marks_the_role_beside_the_user(self, subject: None) -> None:
        state = _in_pod("mark")

        assert state["removal"]["errors"] == []
        assert state["marks"] == [
            ("postgresql_database", OWNER, ""),
            ("postgresql_user", OWNER, ""),
            ("postgresql_user", READONLY, OWNER),
        ]

    def test_a_dry_run_drops_nothing(self, subject: None) -> None:
        state = _in_pod("dry")

        assert sorted(state["server"]["roles"]) == sorted([OWNER, READONLY, STRAY])
        assert state["server"]["databases"] == [OWNER]
        assert state["marks"] != []

    def test_a_role_without_its_owner_is_a_candidate_and_a_live_one_is_not(self, subject: None) -> None:
        state = _in_pod("sweep")

        # The shared sandbox has its own errors (a mail inventory of another project); only
        # an error about this project would be one of ours.
        assert [error for error in state["sweep_errors"] if PROJECT in error] == []
        by_name = {entry["name"]: entry for entry in state["roles"]}
        assert by_name[STRAY]["classification"] == CANDIDATE
        assert by_name[STRAY]["readonly_of"] == "rc644ro_weg"
        # The role whose owner is still there is not a candidate. Roles of other projects are
        # left out: earlier tasks left orphans of their own on this server.
        assert by_name[READONLY]["classification"] == "expected"
        ours = [name for name, e in by_name.items() if name.startswith(PROJECT) and e["classification"] == CANDIDATE]
        assert ours == [STRAY]

    def test_one_run_takes_the_database_the_user_and_the_role(self, subject: None) -> None:
        state = _in_pod("real")

        assert state["cleanup"]["errors"] == []
        assert state["server"]["roles"] == [STRAY]
        assert state["server"]["databases"] == []
        assert state["marks"] == []


class TestTheStrayRole:
    def test_a_confirmed_role_is_marked_with_its_owner_and_then_purged(self, subject: None) -> None:
        marked = _in_pod("confirm")
        assert ("postgresql_user", STRAY, "rc644ro_weg") in marked["marks"]

        purged = _in_pod("real")
        assert purged["cleanup"]["errors"] == []
        assert purged["server"]["roles"] == []
        assert purged["marks"] == []
