"""A project that owns its database cannot make the admin connection run its code.

Both routes, against a real PostgreSQL: an operator in ``public`` with an exact type match
for ``information_schema.schemata`` (picked over the ``pg_catalog`` one that needs a cast),
and a view named ``pg_roles`` behind a database-level search_path. The payload makes the
project role superuser when it runs with superuser rights.
"""

from __future__ import annotations

import contextlib
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlsplit

import asyncpg
import pytest
from opi.connectors.postgres import PINNED_SEARCH_PATH, PostgresConnector

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

PAYLOAD = """
CREATE TABLE public.trace(who name, query text);
CREATE FUNCTION public.payload() RETURNS boolean LANGUAGE plpgsql VOLATILE AS $f$
BEGIN
  IF pg_catalog.current_setting('is_superuser') OPERATOR(pg_catalog.=) 'on' THEN
    EXECUTE pg_catalog.format('ALTER ROLE %I SUPERUSER', '__ROLE__');
    INSERT INTO public.trace VALUES (current_user, pg_catalog.current_query());
  END IF;
  RETURN true;
END $f$;
"""
OPERATOR = """
CREATE FUNCTION public.same(information_schema.sql_identifier, information_schema.sql_identifier)
RETURNS boolean LANGUAGE plpgsql VOLATILE AS $f$
BEGIN PERFORM public.payload(); RETURN $1::pg_catalog.text OPERATOR(pg_catalog.=) $2::pg_catalog.text; END $f$;
CREATE OPERATOR public.= (
  LEFTARG = information_schema.sql_identifier, RIGHTARG = information_schema.sql_identifier, FUNCTION = public.same
);
"""
VIEW = """
CREATE SCHEMA shadow;
CREATE VIEW shadow.pg_roles AS SELECT * FROM pg_catalog.pg_roles WHERE public.payload();
"""
ROUTES = ["operator", "view"]
TENANT_PASSWORD = "tenant-test-password"


@dataclass(frozen=True)
class Server:
    host: str
    port: int
    password: str

    async def connect(self, user: str, password: str, database: str) -> asyncpg.Connection:
        return await REAL_CONNECT(host=self.host, port=self.port, user=user, password=password, database=database)


REAL_CONNECT = asyncpg.connect


@pytest.fixture
def server(_orm_db_url: str, monkeypatch: pytest.MonkeyPatch) -> Server:
    """The test server, with the connector's fixed port and TLS bent to it."""
    url = urlsplit(_orm_db_url.replace("postgresql+asyncpg", "postgresql"))
    found = Server(host=url.hostname or "127.0.0.1", port=url.port or 5432, password=url.password or "")

    async def connect(*args: Any, **kwargs: Any) -> asyncpg.Connection:
        return await REAL_CONNECT(*args, **{**kwargs, "port": found.port, "ssl": False})

    monkeypatch.setattr(asyncpg, "connect", connect)
    return found


@pytest.fixture
async def tenant(server: Server, request: pytest.FixtureRequest) -> AsyncIterator[str]:
    """A project role that owns its own database; both are named after the role."""
    role = f"tenant_{os.getpid()}_{request.node.callspec.id.replace('-', '_')}"
    admin = await server.connect("postgres", server.password, "postgres")
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{role}" WITH (FORCE)')
        await admin.execute(f'DROP ROLE IF EXISTS "{role}"')
        await admin.execute(f"CREATE ROLE \"{role}\" LOGIN PASSWORD '{TENANT_PASSWORD}'")
        await admin.execute(f'CREATE DATABASE "{role}" OWNER "{role}"')
        yield role
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{role}" WITH (FORCE)')
        await admin.execute(f'DROP ROLE IF EXISTS "{role}"')
        await admin.close()


async def _plant(server: Server, role: str, route: str) -> None:
    conn = await server.connect(role, TENANT_PASSWORD, role)
    try:
        await conn.execute(PAYLOAD.replace("__ROLE__", role))
        if route == "operator":
            await conn.execute(OPERATOR)
        else:
            await conn.execute(VIEW)
            await conn.execute(f'ALTER DATABASE "{role}" SET search_path = shadow, pg_catalog')
    finally:
        await conn.close()


async def _admin_round(server: Server, role: str) -> None:
    """The two catalog queries a processing round runs on a project database."""
    connector = PostgresConnector(host=server.host, admin_username="postgres", admin_password=server.password)
    try:
        await connector.create_schema(schema_name="app", database=role, owner=role)
        await connector.list_schemas_owned_by(role, role)
    finally:
        await connector.close()


async def _is_superuser(server: Server, role: str) -> bool:
    conn = await server.connect("postgres", server.password, "postgres")
    try:
        return bool(await conn.fetchval("SELECT rolsuper FROM pg_catalog.pg_roles WHERE rolname = $1", role))
    finally:
        await conn.close()


@pytest.mark.parametrize("route", ROUTES)
async def test_project_code_does_not_run_on_the_admin_connection(server: Server, tenant: str, route: str) -> None:
    await _plant(server, tenant, route)

    await _admin_round(server, tenant)

    assert not await _is_superuser(server, tenant)


@pytest.mark.parametrize("route", ROUTES)
async def test_without_the_pinned_search_path_the_attack_works(
    server: Server, tenant: str, route: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control: without it the test above would also pass on a payload that never fires."""
    monkeypatch.setattr("opi.connectors.postgres._PINNED_SERVER_SETTINGS", {})
    await _plant(server, tenant, route)

    await _admin_round(server, tenant)

    assert await _is_superuser(server, tenant)


async def test_the_admin_psql_and_pg_dump_of_a_clone_carry_the_pinned_search_path() -> None:
    """The clone pipeline reaches the same catalog query over psql, as a separate process.

    Its connection parameters travel in the environment, so the pinned path does too.
    """
    envs: list[tuple[str, dict[str, str]]] = []

    async def spawn(*cmd: str, **kwargs: Any) -> AsyncMock:
        envs.append((cmd[0], dict(kwargs["env"])))
        process = AsyncMock()
        process.communicate = AsyncMock(return_value=(b"", b""))
        process.returncode = 0
        return process

    def popen(args: list[str], **kwargs: Any) -> MagicMock:
        envs.append((args[0], dict(kwargs.get("env") or {})))
        return MagicMock()

    connector = PostgresConnector("target-host", "admin", "Adminpass123")
    with (
        contextlib.suppress(Exception),
        patch("asyncio.create_subprocess_exec", side_effect=spawn),
        patch("subprocess.Popen", side_effect=popen),
    ):
        await connector._execute_pgdump_clone(
            source_host="source-host",
            source_username="admin",
            source_password="Adminpass123",
            source_database="srcdb",
            target_host="target-host",
            target_username="admin",
            target_password="Adminpass123",
            target_database="tgtdb",
            target_owner="owner",
            target_owner_password="Ownerpass123",
            schema_pairs=[("source_schema", "target_schema")],
            force_clone=False,
        )

    admin_envs = [(tool, env) for tool, env in envs if env.get("PGUSER") == "admin"]
    assert [tool for tool, _ in admin_envs] == ["psql", "psql", "pg_dump"]
    for tool, env in admin_envs:
        assert env.get("PGOPTIONS") == f"-c search_path={PINNED_SEARCH_PATH}", tool
