"""The deployment-card button for the per-deployment key list.

The service owns its own button: a ``{% if 'vault' in ... %}`` in the general project
templates would be this service's knowledge written down somewhere it cannot be kept true
(``test_the_general_templates_name_no_service`` refuses exactly that).
"""

from __future__ import annotations

from typing import Any

from opi.services.services import DeploymentAction, deployment_modal_action
from opi.services.services_enums import ServiceType


def vault_actions(project_data: dict[str, Any], deployment_name: str) -> list[DeploymentAction]:
    """The key-list button, or nothing when this project does not use the vault."""
    action = deployment_modal_action(
        project_data,
        deployment_name,
        service=ServiceType.VAULT,
        modal_prefix="modal-edit-vault-deployment-",
        label="Sleutels uit de vault",
        icon="sleutel",
    )
    return [action] if action else []
