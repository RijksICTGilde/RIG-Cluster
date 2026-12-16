"""RC-644: the marking path takes the read-only companion role along.

``handle_service_removal`` with a marking service used to mark the databases and the user
only, so the ``_ro`` role stayed behind on the shared server after the purge.
"""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from opi.manager.database_manager import DatabaseManager

CLUSTER = "odcn-production"


def _project() -> dict[str, Any]:
    return {
        "name": "proj",
        "clusters": [CLUSTER],
        "services": ["postgresql-database"],
        "deployments": [{"name": "dep", "cluster": CLUSTER}],
    }


def _manager() -> DatabaseManager:
    manager = DatabaseManager(
        project_manager=SimpleNamespace(),  # type: ignore[arg-type]
        db_host="rig-db",
        admin_username="a",
        admin_password="p",  # a test value, not a secret
    )
    manager._existing_databases_to_mark = AsyncMock(return_value=["proj_dep"])  # type: ignore[method-assign]
    return manager


class TestTheMarkingPath:
    @pytest.mark.asyncio
    async def test_the_read_only_role_is_marked_beside_the_database_and_the_user(self) -> None:
        service = AsyncMock()

        result = await _manager().handle_service_removal(
            project_name="proj",
            deployment_name="dep",
            deployment_data={"cluster": CLUSTER},
            project_data=_project(),
            marked_for_deletion_service=service,
        )

        marked = {
            (call.kwargs["resource_type"], call.kwargs["resource_name"]): call.kwargs
            for call in service.mark_resource.await_args_list
        }
        assert set(marked) == {
            ("postgresql_database", "proj_dep"),
            ("postgresql_user", "proj_dep"),
            ("postgresql_user", "proj_dep_ro"),
        }
        assert marked[("postgresql_user", "proj_dep_ro")]["metadata"] == {
            "server": "rig-db",
            "readonly_of": "proj_dep",
        }
        assert {
            (op["resource_type"], op["resource_name"])
            for op in result["operations"]
            if op["type"] == "mark_for_deletion"
        } == {("postgresql_database", "proj_dep"), ("postgresql_user", "proj_dep_ro")}

    @pytest.mark.asyncio
    async def test_without_a_marking_service_the_direct_path_still_deletes(self) -> None:
        manager = _manager()
        manager.delete_resources_for_deployment = AsyncMock(  # type: ignore[method-assign]
            return_value={"service": "database", "operations": [], "success": True, "errors": []}
        )

        result = await manager.handle_service_removal(
            project_name="proj",
            deployment_name="dep",
            deployment_data={"cluster": CLUSTER},
            project_data=_project(),
        )

        manager.delete_resources_for_deployment.assert_awaited_once()
        assert result["trigger"] == "service_removal"
