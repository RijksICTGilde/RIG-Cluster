"""The off/on toggle in the deployment's Acties block.

Bound onto the service's ServiceDefinition (see ``__init__.py``) so the generic
deployment-actions template collects it like any other service's buttons. Exactly one
button shows, depending on the state: "Uitzetten" while the deployment runs, "Aanzetten"
while it is off. Both target the session-authenticated web routes, which are behind
``deployment.write`` on this deployment, as is the whole actions block.
"""

from __future__ import annotations

from typing import Any

from opi.services.catalog.deployment_shutdown.state import is_shut_down
from opi.services.project import Project
from opi.services.services import DeploymentAction


def shutdown_actions(project_data: dict[str, Any], deployment_name: str) -> list[DeploymentAction]:
    """The off/on toggle for a deployment, on every deployment.

    No service selection and no configuration gate it: switching a deployment off is a
    platform action, available on everything that is deployed.
    """
    if Project(project_data).find("deployments", name=deployment_name) is None:
        return []
    base = f"/projects/{project_data.get('name', '')}/deployments/{deployment_name}"
    if is_shut_down(project_data, deployment_name):
        return [
            DeploymentAction(
                label="Aanzetten",
                icon="power",
                kind="primary",
                endpoint=f"{base}/start",
                # Quote-free: rendered inline in a single-quoted JS string in the template.
                confirm_message=f"Deployment {deployment_name} weer aanzetten?",
            )
        ]
    return [
        DeploymentAction(
            label="Uitzetten",
            icon="power",
            # The same weight as deleting a deployment: it takes the application offline,
            # and only a person switching it back on undoes that.
            kind="warning",
            modal_endpoint=f"{base}/shutdown/modal",
            modal_title=f"Uitzetten - {deployment_name}",
        )
    ]
