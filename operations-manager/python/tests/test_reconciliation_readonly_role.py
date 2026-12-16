"""RC-644: purging the read-only companion role of a deployment's database user.

The role holds SELECT in the owner's databases, so it can only go after the owner. An open
connection on the role means the administration is out of sync, and the mark is kept.
"""

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from opi.jobs.shared_postgres import SharedPostgresServer, SharedPostgresServers
from opi.services.marked_for_deletion_service import MarkedForDeletionService


def _mark(name: str, *, readonly_of: str | None = None, mark_id: str = "mark-1") -> dict:
    return {
        "id": mark_id,
        "resource_type": "postgresql_user",
        "resource_name": name,
        "project_name": "wies",
        "deployment_name": "pr-479",
        "cluster": "odcn-production",
        "metadata": {"server": "h17", **({"readonly_of": readonly_of} if readonly_of else {})},
    }


def _server(
    *,
    roles: set[str] | None = None,
    owners: dict[str, str] | None = None,
    role_connections: int = 0,
    silent: bool = False,
) -> SharedPostgresServer:
    connector = AsyncMock()
    connector.count_active_connections = AsyncMock(return_value=0)
    connector.count_role_connections = AsyncMock(return_value=role_connections)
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


def _service() -> Any:
    service = AsyncMock(spec=MarkedForDeletionService)
    service.get_all_marks = AsyncMock(return_value=[])
    return service


class TestReadonlyRolePurge:
    @pytest.mark.asyncio
    async def test_the_owner_goes_first_and_the_role_after_it(self) -> None:
        servers = SharedPostgresServers(servers=[_server(roles={"wies_pr_479", "wies_pr_479_ro"})])
        marks = [
            _mark("wies_pr_479_ro", readonly_of="wies_pr_479", mark_id="mark-ro"),
            _mark("wies_pr_479", mark_id="mark-owner"),
        ]

        results = await _purge(servers, marks, _service())

        assert results["errors"] == []
        dropped = [call.args[0] for call in servers.servers[0].connector.delete_user.await_args_list]
        assert dropped == ["wies_pr_479", "wies_pr_479_ro"]
        assert [p["name"] for p in results["purged"]] == ["wies_pr_479", "wies_pr_479_ro"]

    @pytest.mark.asyncio
    async def test_the_role_waits_while_its_owner_still_owns_a_database(self) -> None:
        servers = SharedPostgresServers(
            servers=[
                _server(
                    roles={"wies_pr_479", "wies_pr_479_ro"},
                    owners={"wies_pr_479_v1": "wies_pr_479"},
                )
            ]
        )
        marks = [
            _mark("wies_pr_479", mark_id="mark-owner"),
            _mark("wies_pr_479_ro", readonly_of="wies_pr_479", mark_id="mark-ro"),
        ]

        results = await _purge(servers, marks, _service())

        servers.servers[0].connector.delete_user.assert_not_called()
        assert results["errors"] == []
        waiting = {entry["name"]: entry for entry in results["waiting"]}
        assert waiting["wies_pr_479_ro"]["waiting_for"] == "owner"

    @pytest.mark.asyncio
    async def test_a_role_with_an_open_connection_is_refused(self) -> None:
        servers = SharedPostgresServers(servers=[_server(roles={"wies_pr_479_ro"}, role_connections=2)])

        results = await _purge(servers, [_mark("wies_pr_479_ro", readonly_of="wies_pr_479")], _service())

        servers.servers[0].connector.delete_user.assert_not_called()
        assert results["purged"] == []
        assert results["refused"][0]["name"] == "wies_pr_479_ro"

    @pytest.mark.asyncio
    async def test_a_dry_run_drops_nothing(self) -> None:
        servers = SharedPostgresServers(servers=[_server(roles={"wies_pr_479_ro"})])

        results = await _purge(servers, [_mark("wies_pr_479_ro", readonly_of="wies_pr_479")], _service(), dry_run=True)

        servers.servers[0].connector.delete_user.assert_not_called()
        assert [p["name"] for p in results["purged"]] == ["wies_pr_479_ro"]

    @pytest.mark.asyncio
    async def test_a_silent_server_leaves_the_role_alone(self) -> None:
        servers = SharedPostgresServers(servers=[_server(silent=True)])

        results = await _purge(servers, [_mark("wies_pr_479_ro", readonly_of="wies_pr_479")], _service())

        servers.servers[0].connector.delete_user.assert_not_called()
        assert results["purged"] == []

    @pytest.mark.asyncio
    async def test_a_role_back_in_the_expected_set_is_unmarked(self) -> None:
        servers = SharedPostgresServers(servers=[_server(roles={"wies_pr_479_ro"})])
        expected = {"postgresql_user": {("wies_pr_479_ro", "odcn-production")}}

        results = await _purge(
            servers, [_mark("wies_pr_479_ro", readonly_of="wies_pr_479")], _service(), expected=expected
        )

        servers.servers[0].connector.delete_user.assert_not_called()
        assert results["unmarked"][0]["name"] == "wies_pr_479_ro"
