"""postInitSQL runs only on a dedicated cluster, and always with an explicit schema."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from opi.manager.database_manager import DatabaseManager
from opi.services.catalog.shared.postgres import with_extension_schema

SHARED_PROJECT: dict[str, Any] = {"name": "demo", "services": ["postgresql-database"]}
DEDICATED_PROJECT: dict[str, Any] = {"name": "demo", "services": ["namespace-postgresql-database"]}


def _manager(post_init_sql: list[str]) -> DatabaseManager:
    manager = DatabaseManager(MagicMock(), db_host="postgres", admin_username="admin", admin_password="admin")
    manager._get_database_service_config = MagicMock(return_value={"postInitSQL": post_init_sql})  # type: ignore[method-assign]
    return manager


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        ("CREATE EXTENSION IF NOT EXISTS vector;", "CREATE EXTENSION IF NOT EXISTS vector SCHEMA public;"),
        ("CREATE EXTENSION IF NOT EXISTS postgis", "CREATE EXTENSION IF NOT EXISTS postgis SCHEMA public;"),
        ('CREATE EXTENSION IF NOT EXISTS "uuid-ossp";', 'CREATE EXTENSION IF NOT EXISTS "uuid-ossp" SCHEMA public;'),
        ("CREATE EXTENSION IF NOT EXISTS unaccent SCHEMA ext;", "CREATE EXTENSION IF NOT EXISTS unaccent SCHEMA ext;"),
    ],
)
def test_an_extension_without_schema_gets_one(statement: str, expected: str) -> None:
    assert with_extension_schema(statement, "public") == expected


def test_shared_project_with_post_init_sql_is_refused() -> None:
    manager = _manager(["CREATE EXTENSION IF NOT EXISTS vector;"])

    with pytest.raises(ValueError, match="gedeelde server"):
        manager._post_init_sql(SHARED_PROJECT)


def test_shared_project_without_post_init_sql_passes() -> None:
    assert _manager([])._post_init_sql(SHARED_PROJECT) == []


def test_dedicated_project_gets_its_statements_with_schema() -> None:
    manager = _manager(["CREATE EXTENSION IF NOT EXISTS vector;"])

    assert manager._post_init_sql(DEDICATED_PROJECT) == ["CREATE EXTENSION IF NOT EXISTS vector SCHEMA public;"]


async def test_a_fresh_database_gets_its_post_init_sql_with_schema() -> None:
    """The non-clone path of ``_ensure_database_state``, which calls ``_post_init_sql`` directly
    rather than reading ``postInitSQL`` off the service config itself."""
    manager = DatabaseManager(MagicMock(), db_host="postgres", admin_username="admin", admin_password="admin")
    manager._get_database_service_config = MagicMock(  # type: ignore[method-assign]
        return_value={"postInitSQL": ["CREATE EXTENSION IF NOT EXISTS vector;"]}
    )
    connector = MagicMock()
    connector.create_database = AsyncMock(return_value={"status": "created"})
    connector.execute_init_sql = AsyncMock(return_value={"status": "success"})
    connector.create_schema = AsyncMock(return_value={"status": "created"})
    manager._postgres_connector = connector  # type: ignore[assignment]

    await manager._ensure_database_state(
        project_name="demo",
        deployment_name="staging",
        deployment={"name": "staging"},
        db_database="demo_staging",
        db_schema="demo_staging",
        db_username="demo_staging",
        db_password="secret",
        project_data=DEDICATED_PROJECT,
    )

    connector.execute_init_sql.assert_awaited_once_with(
        database_name="demo_staging",
        sql_statements=["CREATE EXTENSION IF NOT EXISTS vector SCHEMA public;"],
    )
