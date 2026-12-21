"""Tests for the shared PostgreSQL servers a cluster-wide job walks.

A server that stayed silent is not a server without the resource: both ``holder`` and
``absent_everywhere`` have to keep those apart.
"""

from unittest.mock import AsyncMock

from opi.jobs.shared_postgres import SharedPostgresServer, SharedPostgresServers


def _server(version: str, databases: set[str] | None, roles: set[str] | None) -> SharedPostgresServer:
    return SharedPostgresServer(
        version=version,
        host=f"host-{version}",
        connector=AsyncMock(),
        databases=databases,
        roles=roles,
    )


class TestAbsentEverywhere:
    def test_no_server_configured_is_not_proof_of_absence(self) -> None:
        assert SharedPostgresServers().absent_everywhere("regel_k4c_pr104") is False

    def test_a_silent_server_is_not_proof_of_absence(self) -> None:
        servers = SharedPostgresServers(
            servers=[_server("17", {"other_db"}, {"other_role"}), _server("18", None, None)]
        )
        assert servers.absent_everywhere("regel_k4c_pr104") is False
        assert servers.absent_everywhere("regel_k4c_pr104", of_roles=True) is False

    def test_absent_on_every_answering_server(self) -> None:
        servers = SharedPostgresServers(
            servers=[_server("17", {"other_db"}, {"other_role"}), _server("18", {"third_db"}, {"third_role"})]
        )
        assert servers.absent_everywhere("regel_k4c_pr104") is True
        assert servers.absent_everywhere("regel_k4c_pr104", of_roles=True) is True

    def test_present_on_one_server_is_not_absent(self) -> None:
        servers = SharedPostgresServers(
            servers=[
                _server("17", {"other_db"}, {"other_role"}),
                _server("18", {"regel_k4c_pr104"}, {"regel_k4c_pr104"}),
            ]
        )
        assert servers.absent_everywhere("regel_k4c_pr104") is False
        assert servers.absent_everywhere("regel_k4c_pr104", of_roles=True) is False

    def test_a_silent_server_for_roles_only_blocks_the_role_conclusion(self) -> None:
        servers = SharedPostgresServers(servers=[_server("17", {"other_db"}, None)])
        assert servers.absent_everywhere("regel_k4c_pr104") is True
        assert servers.absent_everywhere("regel_k4c_pr104", of_roles=True) is False
