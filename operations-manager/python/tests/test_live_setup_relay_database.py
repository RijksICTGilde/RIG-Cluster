"""The live setup leaves the database and role of the mail relay alone.

The task creates them before it starts the relay, with a password the test group does not
know. Dropping them under the running relay, or recreating the role with another password,
turns every management call of the relay into a 500 for the rest of the run.
"""

from __future__ import annotations

from typing import Any

import pytest
from tests.integration import postgres_live, startup_live


class RecordingConnection:
    """Records the statements of the setup instead of running them."""

    def __init__(self) -> None:
        self.statements: list[str] = []
        self.existing_roles: set[str] = set()

    async def fetchval(self, query: str, *args: Any) -> int | None:
        return 1 if "pg_roles" in query and args[0] in self.existing_roles else None

    async def execute(self, statement: str) -> None:
        self.statements.append(statement)

    async def close(self) -> None:
        return None


@pytest.fixture
def connection(monkeypatch: pytest.MonkeyPatch) -> RecordingConnection:
    recorded = RecordingConnection()

    async def _admin_connection() -> RecordingConnection:
        return recorded

    monkeypatch.setattr(postgres_live, "assert_local", lambda: None)
    monkeypatch.setattr(postgres_live, "admin_connection", _admin_connection)
    return recorded


def _touches_the_relay(statements: list[str]) -> list[str]:
    return [statement for statement in statements if f'"{startup_live.RELAY_DATABASE}"' in statement]


async def test_dropping_the_platform_databases_keeps_the_relay_database(connection: RecordingConnection) -> None:
    await startup_live.drop_platform_databases()

    assert connection.statements, "the drop ran no statement at all"
    assert _touches_the_relay(connection.statements) == []


async def test_preparing_the_platform_databases_does_not_recreate_the_relay_role(
    connection: RecordingConnection,
) -> None:
    await startup_live.prepare_platform_databases("setup-password")

    assert connection.statements, "the preparation ran no statement at all"
    assert _touches_the_relay(connection.statements) == []


async def test_dropping_an_existing_role_first_revokes_its_grants(connection: RecordingConnection) -> None:
    connection.existing_roles = {startup_live.PLATFORM_BACKUP_ROLE}

    await startup_live.drop_platform_databases()

    role = startup_live.PLATFORM_BACKUP_ROLE
    revoke = connection.statements.index(f'DROP OWNED BY "{role}"')
    assert revoke < connection.statements.index(f'DROP ROLE IF EXISTS "{role}"')
