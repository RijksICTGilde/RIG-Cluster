"""How many instances of a component one deployment runs.

The one place everything high availability switches on reads from: the pod-shape answer,
the topology spread, the rollout strategy and the PodDisruptionBudget. A later approval
(``service_use_approval()``) therefore needs one ``is_approved`` and not four.

The bound is a platform decision, so it lives here and not in the project file.
"""

from __future__ import annotations

from typing import Any, Final

from opi.services.catalog.base import ConfigLayer
from opi.services.catalog.config_settings import MISSING, IntegerSetting, read_setting_value, resolve_setting
from opi.services.services import service_entry_config, service_entry_name
from opi.services.services_enums import ServiceType

INSTANCES: Final = IntegerSetting(
    path="instances",
    layers=(ConfigLayer.DEPLOYMENT_COMPONENT,),
    default=1,
    minimum=1,
    maximum=2,
    label="Aantal instanties",
    reason="Twee instanties dekken onderhoud aan een node; meer dan twee kan dit platform nog niet.",
)


def _config_block(deployment_component: dict[str, Any]) -> Any:  # noqa: ANN401  # a project-file value
    """This service's config block on one ``deployments[*]/components[*]``, or None.

    Both shapes this layer carries: the map keyed by service name, and the service-entry
    list that ``iter_service_config_blocks`` also walks there.
    """
    services = deployment_component.get("services")
    if isinstance(services, dict):
        body = services.get(ServiceType.HIGH_AVAILABILITY.value)
        return body.get("config") if isinstance(body, dict) else None
    if isinstance(services, list):
        for entry in services:
            if service_entry_name(entry) == ServiceType.HIGH_AVAILABILITY.value:
                return service_entry_config(entry)
    return None


def deployment_component_instances(deployment_component: dict[str, Any]) -> int:
    """The number of instances this deployment runs of this component.

    The component's own value when it has one, otherwise the platform default of one. The
    value is judged against the declaration on the way out, so a caller handing it to the
    manifests is handing over something the service declared it can live with.
    """
    value = read_setting_value(_config_block(deployment_component), INSTANCES)
    return resolve_setting(INSTANCES, {ConfigLayer.DEPLOYMENT_COMPONENT: None if value is MISSING else value})
