"""The read-only role's rights on what the APPLICATION creates (RC-541).

``ALTER DEFAULT PRIVILEGES`` without ``FOR ROLE`` only covers objects created by the role
running the grant, so by ZAD's own admin connection. A table the application creates itself
fell outside it and stayed unreadable for the console until the next processing round. Next
to that: the schemas the application owns, which are not in the project file.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from opi.connectors.postgres import PostgresConnector


def _connector() -> tuple[PostgresConnector, AsyncMock]:
    connector = PostgresConnector("rig-db-rw", "postgres", "password")
    conn = AsyncMock()
    conn.fetchval.return_value = 1  # schema and user exist
    connector._get_or_create_connection = AsyncMock(return_value=conn)  # type: ignore[method-assign]
    return connector, conn


async def _statements(conn: AsyncMock) -> list[str]:
    return [call.args[0] for call in conn.execute.await_args_list]


@pytest.mark.asyncio
async def test_the_owners_default_privileges_are_set_as_well() -> None:
    connector, conn = _connector()
    await connector.grant_readonly_on_schema("proj_dep", "proj_dep", "proj_dep_ro", object_owner="proj_dep")

    statements = await _statements(conn)
    assert (
        'ALTER DEFAULT PRIVILEGES FOR ROLE "proj_dep" IN SCHEMA "proj_dep" '
        'GRANT SELECT ON TABLES TO "proj_dep_ro"' in statements
    )
    assert (
        'ALTER DEFAULT PRIVILEGES FOR ROLE "proj_dep" IN SCHEMA "proj_dep" '
        'GRANT SELECT ON SEQUENCES TO "proj_dep_ro"' in statements
    )


@pytest.mark.asyncio
async def test_without_an_owner_only_zads_own_default_privileges_are_set() -> None:
    """The old shape: it covers what ZAD creates, and nothing the application creates."""
    connector, conn = _connector()
    await connector.grant_readonly_on_schema("proj_dep", "proj_dep", "proj_dep_ro")

    statements = await _statements(conn)
    assert 'ALTER DEFAULT PRIVILEGES IN SCHEMA "proj_dep" GRANT SELECT ON TABLES TO "proj_dep_ro"' in statements
    assert not [statement for statement in statements if "FOR ROLE" in statement]


@pytest.mark.asyncio
async def test_an_owner_that_does_not_hold_up_is_refused() -> None:
    from opi.connectors.postgres import PostgresValidationError

    connector, conn = _connector()
    with pytest.raises(PostgresValidationError):
        await connector.grant_readonly_on_schema("proj_dep", "proj_dep", "proj_dep_ro", object_owner='x"; DROP ROLE y')

    conn.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_schemas_of_an_owner_come_from_the_catalog() -> None:
    connector, conn = _connector()
    conn.fetch.return_value = [{"schema_name": "proj_dep"}, {"schema_name": "eigen"}]

    assert await connector.list_schemas_owned_by("proj_dep", "proj_dep") == ["proj_dep", "eigen"]
    query, owner = conn.fetch.await_args.args
    assert "nspowner" in query
    assert owner == "proj_dep"


@pytest.mark.asyncio
async def test_a_schema_name_the_grant_cannot_address_is_left_out() -> None:
    """The application may create "my-schema"; granting on it would fail every round."""
    connector, conn = _connector()
    conn.fetch.return_value = [
        {"schema_name": "proj_dep"},
        {"schema_name": "my-schema"},
        {"schema_name": "2024_data"},
    ]

    assert await connector.list_schemas_owned_by("proj_dep", "proj_dep") == ["proj_dep"]


@pytest.mark.asyncio
async def test_a_reserved_word_as_a_schema_name_is_left_out() -> None:
    """``_validate_identifier`` also refuses a reserved word, so the filter has to as well."""
    connector, conn = _connector()
    conn.fetch.return_value = [{"schema_name": "proj_dep"}, {"schema_name": "user"}]

    assert await connector.list_schemas_owned_by("proj_dep", "proj_dep") == ["proj_dep"]
