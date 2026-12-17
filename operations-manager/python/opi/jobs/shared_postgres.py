"""The shared PostgreSQL servers of the managed cluster, for jobs that walk all of them.

A project's database lives on the shared cluster of its version, so a job that inventories
or purges databases WITHOUT a project in hand has to ask every version: the inventory would
otherwise miss everything on PostgreSQL 18, and the purge would delete the administration of
a database it never saw.

A server that does not answer is not the same as a server that does not have the resource.
``holder`` keeps those apart on purpose: acting on the default server because a silent one
could not be consulted would drop the mark of a database that is still running.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from opi.connectors.postgres import PostgresConnector, create_postgres_connector
from opi.core.cluster_config import get_postgres_servers
from opi.core.config import settings

logger = logging.getLogger(__name__)


@dataclass
class SharedPostgresServer:
    """One shared PostgreSQL instance, with what it answered about its own content.

    ``databases``, ``database_owners`` and ``roles`` stay None until something asks for them,
    and stay None when the server could not be reached. The reason is in ``error``, which the
    caller reports.
    """

    version: str
    host: str
    connector: PostgresConnector
    databases: set[str] | None = None
    database_owners: dict[str, str] | None = None
    roles: set[str] | None = None
    error: str | None = None

    async def load_inventory(self) -> None:
        """Read the database names with their owners and the role names, or record why that failed."""
        try:
            databases = await self.connector.list_databases()
            self.databases = {name for db in databases if (name := db.get("name") or db.get("datname"))}
            self.database_owners = {
                name: owner
                for db in databases
                if (name := db.get("name") or db.get("datname")) and (owner := db.get("owner"))
            }
            self.roles = {name for role in await self.connector.list_users() if (name := role.get("username"))}
        except Exception as e:
            self.databases = None
            self.database_owners = None
            self.roles = None
            self.error = f"PostgreSQL {self.version} op {self.host} antwoordde niet: {e}"
            logger.exception(f"Shared PostgreSQL {self.version} inventory failed on {self.host}")


@dataclass
class SharedPostgresServers:
    """Every shared PostgreSQL of this cluster, oldest version first."""

    servers: list[SharedPostgresServer] = field(default_factory=list)

    @property
    def errors(self) -> list[str]:
        return [server.error for server in self.servers if server.error]

    async def load_inventory(self) -> None:
        for server in self.servers:
            await server.load_inventory()

    def _inventories(self, of_roles: bool) -> list[set[str] | None]:
        return [server.roles if of_roles else server.databases for server in self.servers]

    def holder(self, name: str, *, of_roles: bool = False) -> SharedPostgresServer | None:
        """The server that has ``name``, or the default one when every server answered.

        None when a server stayed silent: the resource may be there, so the caller leaves it
        alone rather than acting on a server that certainly does not have it.
        """
        inventories = self._inventories(of_roles)
        for server, names in zip(self.servers, inventories, strict=True):
            if names is not None and name in names:
                return server
        if any(names is None for names in inventories):
            return None
        return self.servers[0]

    def absent_everywhere(self, name: str, *, of_roles: bool = False) -> bool:
        """Whether every server answered and none of them has ``name``.

        False when a server stayed silent or no server is configured: the resource may be
        there, so the caller must not conclude it is gone.
        """
        inventories = self._inventories(of_roles)
        if not inventories or any(names is None for names in inventories):
            return False
        return all(name not in names for names in inventories if names is not None)


def shared_postgres_servers() -> SharedPostgresServers:
    """Connector per shared PostgreSQL, using the superuser. Unconfigured cluster raises."""
    servers = get_postgres_servers(settings.CLUSTER_MANAGER)
    return SharedPostgresServers(
        servers=[
            SharedPostgresServer(
                version=version,
                host=servers[version]["host"],
                connector=create_postgres_connector(
                    host=servers[version]["host"],
                    admin_username=settings.DATABASE_ADMIN_NAME,
                    admin_password=settings.DATABASE_ADMIN_PASSWORD,
                ),
            )
            for version in sorted(servers, key=int)
        ]
    )
