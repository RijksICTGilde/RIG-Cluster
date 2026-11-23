"""The database-console modal, owned by the PostgreSQL services.

The console exists because the deployment has a database: it attaches a tool to it.

Both PostgreSQL services share this module: each returns the same button and the same
router, and the collectors keep one of each, so a project that has both does not get a
double button or double routes.
"""

from __future__ import annotations

from typing import Any

from opi.services.services import DeploymentAction, service_entry_name
from opi.services.services_enums import ServiceType

#: The services that put a database on a deployment.
DATABASE_SERVICES = (ServiceType.POSTGRESQL_DATABASE.value, ServiceType.NAMESPACE_POSTGRESQL_DATABASE.value)


def _uses_a_database(project_data: dict[str, Any]) -> bool:
    entries = list(project_data.get("services", []) or [])
    for component in project_data.get("components", []) or []:
        entries.extend(component.get("services", []) or [])
    return any(service_entry_name(entry) in DATABASE_SERVICES for entry in entries)


def database_actions(project_data: dict[str, Any], deployment_name: str) -> list[DeploymentAction]:
    """The console button for a deployment, or nothing without a database.

    ``collect_deployment_actions`` asks every service with an ``actions_provider``, so the
    check whether the project uses a database lives here and the page does not know the two
    service names.
    """
    if not _uses_a_database(project_data):
        return []
    project_name = project_data.get("name", "")
    return [
        DeploymentAction(
            label="Databaseconsole",
            icon="database",
            kind="secondary",
            modal_endpoint=f"/projects/{project_name}/db-console/{deployment_name}/modal",
            modal_title=f"Databaseconsole - {deployment_name}",
        ),
    ]


class DatabasePagesMixin:
    """Mixed into both PostgreSQL services: it brings the console modal's routes.

    Imported lazily so the catalog is not pulled into the manager imports those route
    modules need; the collector mounts each distinct router once. Cooperative
    (``super()``), because these services also carry ``BackupsPageMixin``.
    """

    def web_routers(self) -> list[Any]:
        from opi.services.catalog.shared.db_console import db_console_router

        return [*super().web_routers(), db_console_router]  # type: ignore[misc]
