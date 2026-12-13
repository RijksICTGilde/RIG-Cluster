"""Two deployments of one project may not share a hostname.

A hostname belongs to one deployment: two Ingresses on one host leave it to
ingress-nginx which deployment answers. The formats without ``{deployment}`` make that
easy to ask for, so the save gate refuses it here, in the service that owns the address.

Only a collision that is NEW is refused. One that is already stored stays saveable and
logs a warning on every save, the same choice the composite-name guard makes: a project
must not be locked out of its own file by a state it did not create in this write.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from opi.services.catalog.publish_on_web.hostnames import requested_deployment_hostnames

if TYPE_CHECKING:
    from opi.services.project_file_handler import ProjectFileHandler

logger = logging.getLogger(__name__)


def _deployments_per_hostname(
    project_data: dict[str, Any], project_file_handler: ProjectFileHandler
) -> dict[str, list[str]]:
    """Hostname -> the deployments of this project that ask for it, in file order."""
    per_hostname: dict[str, list[str]] = {}
    project_name = str(project_data.get("name", ""))
    for deployment in project_data.get("deployments", []) or []:
        if not isinstance(deployment, dict):
            continue
        name = deployment.get("name")
        if not isinstance(name, str) or not name:
            continue
        for hostname in requested_deployment_hostnames(project_data, deployment, project_name, project_file_handler):
            per_hostname.setdefault(hostname, []).append(name)
    return per_hostname


def hostname_collision_refusal(
    project_data: dict[str, Any],
    previous: dict[str, Any] | None,
    project_file_handler: ProjectFileHandler,
) -> str | None:
    """Why this project may not be saved as it stands, or None when every hostname is free.

    Args:
        project_data: The project as it would be saved.
        previous: The stored version, when the caller has one. Without it every collision
            counts as new, which is what a create is.
        project_file_handler: Reader for the components that publish on the web.
    """
    collisions = {
        hostname: deployments
        for hostname, deployments in _deployments_per_hostname(project_data, project_file_handler).items()
        if len(deployments) > 1
    }
    if not collisions:
        return None

    stored = (
        _deployments_per_hostname(previous, project_file_handler)
        if previous is not None and previous.get("name") == project_data.get("name")
        else {}
    )
    project_name = project_data.get("name", "")

    for hostname, deployments in sorted(collisions.items()):
        added = [name for name in deployments if name not in stored.get(hostname, [])]
        if not added:
            logger.warning(
                "Project '%s': deployments %s share the web address '%s'",
                project_name,
                ", ".join(deployments),
                hostname,
            )
            continue
        others = [name for name in deployments if name not in added] or added[1:]
        return (
            f"Deployment '{added[0]}' krijgt het webadres '{hostname}', en dat heeft "
            f"deployment {' en '.join(repr(name) for name in others)} van dit project al. Twee deployments "
            f"kunnen geen webadres delen: kies een domeinvorm met de deploymentnaam erin, of een ander subdomein."
        )
    return None
