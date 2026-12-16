"""RC-621: a marked PostgreSQL user that still owns clone databases.

``DROP USER`` refuses a role that owns a database, so the nightly purge reported the same
error every night. The run now marks the user's own clone databases and lets the user wait.
"""

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.jobs.shared_postgres import SharedPostgresServer, SharedPostgresServers
from opi.services.marked_for_deletion_service import MarkedForDeletionService


def _user_mark(name: str = "wies_pr_479") -> dict:
    return {
        "id": "mark-user-1",
        "resource_type": "postgresql_user",
        "resource_name": name,
        "project_name": "wies",
        "deployment_name": "pr-479",
        "cluster": "odcn-production",
    }


def _server(
    *,
    roles: set[str] | None = None,
    owners: dict[str, str] | None = None,
    silent: bool = False,
) -> SharedPostgresServer:
    connector = AsyncMock()
    connector.count_active_connections = AsyncMock(return_value=0)
    if silent:
        connector.list_databases = AsyncMock(side_effect=ConnectionError("geen antwoord"))
        connector.list_users = AsyncMock(side_effect=ConnectionError("geen antwoord"))
    else:
        connector.list_databases = AsyncMock(
            return_value=[{"name": name, "owner": owner} for name, owner in (owners or {}).items()]
        )
        connector.list_users = AsyncMock(return_value=[{"username": role} for role in roles or set()])
    return SharedPostgresServer(version="17", host="h17", connector=connector)


async def _purge(
    servers: SharedPostgresServers,
    marks: list[dict],
    service: Any,
    *,
    dry_run: bool = False,
    expected: dict[str, set[tuple[str, str]]] | None = None,
) -> dict[str, Any]:
    from opi.jobs.reconciliation import _purge_marks

    results: dict[str, Any] = {"purged": [], "errors": []}
    with (
        patch("opi.jobs.reconciliation.shared_postgres_servers", return_value=servers),
        patch("opi.jobs.reconciliation.record_mark_outcome", AsyncMock()),
    ):
        await _purge_marks(marks, service, results, dry_run, expected=expected or {})
    return results


def _service(existing_marks: list[dict] | None = None) -> Any:
    service = AsyncMock(spec=MarkedForDeletionService)
    service.get_all_marks = AsyncMock(return_value=existing_marks or [])
    return service


class TestUserWithOwnedDatabases:
    @pytest.mark.asyncio
    async def test_an_owned_clone_database_is_marked_and_the_user_waits(self) -> None:
        servers = SharedPostgresServers(
            servers=[_server(roles={"wies_pr_479"}, owners={"wies_pr_479_v1": "wies_pr_479"})]
        )
        service = _service()

        results = await _purge(servers, [_user_mark()], service)

        servers.servers[0].connector.delete_user.assert_not_called()
        assert results["errors"] == []
        assert results["marked"] == [
            {"type": "postgresql_database", "name": "wies_pr_479_v1", "cluster": "odcn-production"}
        ]
        assert results["waiting"][0]["name"] == "wies_pr_479"
        service.mark_resource.assert_awaited_once()
        assert service.mark_resource.await_args.kwargs["resource_name"] == "wies_pr_479_v1"
        assert service.mark_resource.await_args.kwargs["metadata"]["marked_by"] == "reconciliation"

    @pytest.mark.asyncio
    async def test_a_database_in_the_expected_set_is_never_marked(self) -> None:
        servers = SharedPostgresServers(
            servers=[_server(roles={"wies_pr_479"}, owners={"wies_pr_479_v1": "wies_pr_479"})]
        )
        service = _service()

        results = await _purge(
            servers,
            [_user_mark()],
            service,
            expected={"postgresql_database": {("wies_pr_479_v1", "odcn-production")}},
        )

        service.mark_resource.assert_not_called()
        servers.servers[0].connector.delete_user.assert_not_called()
        assert results.get("marked", []) == []
        assert results["waiting"][0]["databases_owned"] == 1

    @pytest.mark.asyncio
    async def test_a_user_in_the_expected_set_is_unmarked_before_any_of_this(self) -> None:
        servers = SharedPostgresServers(
            servers=[_server(roles={"wies_pr_479"}, owners={"wies_pr_479_v1": "wies_pr_479"})]
        )
        service = _service()

        results = await _purge(
            servers,
            [_user_mark()],
            service,
            expected={"postgresql_user": {("wies_pr_479", "odcn-production")}},
        )

        service.mark_resource.assert_not_called()
        assert results.get("waiting", []) == []
        assert results["unmarked"][0]["name"] == "wies_pr_479"

    @pytest.mark.asyncio
    async def test_a_database_with_another_name_is_left_for_a_human(self) -> None:
        servers = SharedPostgresServers(servers=[_server(roles={"wies_pr_479"}, owners={"wies_other": "wies_pr_479"})])
        service = _service()

        results = await _purge(servers, [_user_mark()], service)

        service.mark_resource.assert_not_called()
        servers.servers[0].connector.delete_user.assert_not_called()
        assert results.get("marked", []) == []
        assert results["waiting"][0]["databases_owned"] == 1

    @pytest.mark.asyncio
    async def test_a_database_of_another_owner_does_not_hold_the_user(self) -> None:
        servers = SharedPostgresServers(
            servers=[_server(roles={"wies_pr_479"}, owners={"wies_pr_479_v1": "someone_else"})]
        )
        service = _service()

        results = await _purge(servers, [_user_mark()], service)

        service.mark_resource.assert_not_called()
        servers.servers[0].connector.delete_user.assert_awaited_once_with("wies_pr_479")
        assert results.get("waiting", []) == []

    @pytest.mark.asyncio
    async def test_a_database_that_already_has_a_mark_is_not_marked_again(self) -> None:
        servers = SharedPostgresServers(
            servers=[_server(roles={"wies_pr_479"}, owners={"wies_pr_479_v1": "wies_pr_479"})]
        )
        service = _service(
            [
                {
                    "resource_type": "postgresql_database",
                    "resource_name": "wies_pr_479_v1",
                    "cluster": "odcn-production",
                }
            ]
        )

        results = await _purge(servers, [_user_mark()], service)

        service.mark_resource.assert_not_called()
        assert results.get("marked", []) == []
        assert results["waiting"][0]["databases_owned"] == 1

    @pytest.mark.asyncio
    async def test_a_database_purged_in_the_same_run_lets_the_user_go(self) -> None:
        servers = SharedPostgresServers(
            servers=[_server(roles={"wies_pr_479"}, owners={"wies_pr_479_v1": "wies_pr_479"})]
        )
        service = _service()
        db_mark = {
            "id": "mark-db-1",
            "resource_type": "postgresql_database",
            "resource_name": "wies_pr_479_v1",
            "project_name": "wies",
            "deployment_name": "pr-479",
            "cluster": "odcn-production",
        }

        results = await _purge(servers, [db_mark, _user_mark()], service)

        servers.servers[0].connector.delete_database.assert_awaited_once_with("wies_pr_479_v1")
        servers.servers[0].connector.delete_user.assert_awaited_once_with("wies_pr_479")
        assert results.get("waiting", []) == []
        assert results["errors"] == []

    @pytest.mark.asyncio
    async def test_a_dry_run_marks_nothing_but_still_reports_the_wait(self) -> None:
        servers = SharedPostgresServers(
            servers=[_server(roles={"wies_pr_479"}, owners={"wies_pr_479_v1": "wies_pr_479"})]
        )
        service = _service()

        results = await _purge(servers, [_user_mark()], service, dry_run=True)

        service.mark_resource.assert_not_called()
        assert results["marked"] == [
            {"type": "postgresql_database", "name": "wies_pr_479_v1", "cluster": "odcn-production"}
        ]
        assert results["waiting"][0]["name"] == "wies_pr_479"

    @pytest.mark.asyncio
    async def test_a_silent_server_leaves_the_user_alone_as_before(self) -> None:
        servers = SharedPostgresServers(servers=[_server(silent=True)])
        service = _service()

        results = await _purge(servers, [_user_mark()], service)

        service.mark_resource.assert_not_called()
        servers.servers[0].connector.delete_user.assert_not_called()
        assert results.get("waiting", []) == []


class TestInventoryKeepsOwners:
    @pytest.mark.asyncio
    async def test_load_inventory_keeps_the_owner_per_database(self) -> None:
        connector = MagicMock()
        connector.list_databases = AsyncMock(
            return_value=[{"name": "wies_pr_479_v1", "owner": "wies_pr_479"}, {"name": "other", "owner": "postgres"}]
        )
        connector.list_users = AsyncMock(return_value=[{"username": "wies_pr_479"}])
        server = SharedPostgresServer(version="17", host="h17", connector=connector)

        await server.load_inventory()

        assert server.database_owners == {"wies_pr_479_v1": "wies_pr_479", "other": "postgres"}

    @pytest.mark.asyncio
    async def test_a_silent_server_keeps_the_owners_at_none(self) -> None:
        connector = MagicMock()
        connector.list_databases = AsyncMock(side_effect=ConnectionError("geen antwoord"))
        connector.list_users = AsyncMock(side_effect=ConnectionError("geen antwoord"))
        server = SharedPostgresServer(version="17", host="h17", connector=connector)

        await server.load_inventory()

        assert server.database_owners is None
        assert server.databases is None


class TestServiceRemovalMarksGenerations:
    """RC-621: the marking path marks the generational databases that exist, not only the base."""

    def _manager(self, *, generation: int | None = None, databases: list[str] | None = None, fails: bool = False):
        from opi.connectors.postgres import PostgresExecutionError
        from opi.manager.database_manager import DatabaseManager

        project_manager = MagicMock()
        project_manager._project_file_handler.get_deployment_service_generation = MagicMock(return_value=generation)
        manager = DatabaseManager(project_manager, db_host="h17", admin_username="a", admin_password="p")
        connector = AsyncMock()
        if fails:
            connector.list_databases = AsyncMock(side_effect=PostgresExecutionError("server weg"))
        else:
            connector.list_databases = AsyncMock(return_value=[{"name": name} for name in databases or []])
        manager._postgres_connector = connector
        return manager

    async def _remove(self, manager, service) -> dict:
        return await manager.handle_service_removal(
            project_name="myproject",
            deployment_name="staging",
            deployment_data={"name": "staging", "cluster": "odcn-production"},
            project_data={"name": "myproject", "services": ["postgresql-database"]},
            marked_for_deletion_service=service,
        )

    @pytest.mark.asyncio
    async def test_every_generation_on_the_server_is_marked(self) -> None:
        manager = self._manager(
            generation=2, databases=["myproject_staging", "myproject_staging_v1", "myproject_staging_v2", "other_db"]
        )
        service = AsyncMock(spec=MarkedForDeletionService)

        result = await self._remove(manager, service)

        marked = {
            (call.kwargs["resource_type"], call.kwargs["resource_name"])
            for call in service.mark_resource.await_args_list
        }
        assert marked == {
            ("postgresql_database", "myproject_staging"),
            ("postgresql_database", "myproject_staging_v1"),
            ("postgresql_database", "myproject_staging_v2"),
            ("postgresql_user", "myproject_staging"),
            ("postgresql_user", "myproject_staging_ro"),
        }
        assert len([op for op in result["operations"] if op["type"] == "mark_for_deletion"]) == 4

    @pytest.mark.asyncio
    async def test_a_database_of_another_deployment_is_not_marked(self) -> None:
        manager = self._manager(generation=1, databases=["myproject_staging", "myproject_productie"])
        service = AsyncMock(spec=MarkedForDeletionService)

        await self._remove(manager, service)

        marked = {call.kwargs["resource_name"] for call in service.mark_resource.await_args_list}
        assert marked == {"myproject_staging", "myproject_staging_ro"}

    @pytest.mark.asyncio
    async def test_an_unlistable_server_marks_the_base_name_and_the_user(self) -> None:
        manager = self._manager(generation=2, fails=True)
        service = AsyncMock(spec=MarkedForDeletionService)

        result = await self._remove(manager, service)

        marked = {
            (call.kwargs["resource_type"], call.kwargs["resource_name"])
            for call in service.mark_resource.await_args_list
        }
        assert marked == {
            ("postgresql_database", "myproject_staging"),
            ("postgresql_user", "myproject_staging"),
            ("postgresql_user", "myproject_staging_ro"),
        }
        assert result["success"] is True

    def test_the_candidate_names_run_past_the_recorded_generation(self) -> None:
        manager = self._manager(generation=2)

        names = manager._database_names_with_generations(
            {"name": "myproject", "services": ["postgresql-database"]}, "myproject", "staging"
        )

        assert names[:3] == ["myproject_staging", "myproject_staging_v1", "myproject_staging_v2"]
        assert names[-1] == "myproject_staging_v11"
