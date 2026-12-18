"""How many instances of a component one deployment runs.

The one place everything high availability switches on reads from: the pod-shape answer,
the topology spread, the rollout strategy and the PodDisruptionBudget. A later approval
(``service_use_approval()``) therefore needs one ``is_approved`` and not four.

Two inputs, in that order of precedence: the component's own count, and the deployment's
switch. The bound is a platform decision, so it lives here and not in the project file.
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


#: What the deployment's switch asks of a component that sets no count of its own. Two
#: instances cover maintenance on a node, which is the whole question the switch asks.
SWITCHED_ON_INSTANCES: Final = 2


def component_instances_override(deployment_component: dict[str, Any]) -> int | None:
    """The count this component sets itself, or None when it follows the deployment.

    The one read of the stored value: the resolver below, the pod-shape answer and the
    deployment page all need to know whether a count is the component's own, because an
    own count outranks the switch and does not yield to storage.
    """
    value = read_setting_value(_config_block(deployment_component), INSTANCES)
    if value is MISSING or value is None:
        return None
    return int(resolve_setting(INSTANCES, {ConfigLayer.DEPLOYMENT_COMPONENT: value}))


def deployment_high_availability(deployment: dict[str, Any]) -> bool:
    """Whether this deployment asks every component that can for a second instance."""
    services = deployment.get("services")
    if not isinstance(services, list):
        return False
    for entry in services:
        if service_entry_name(entry) != ServiceType.HIGH_AVAILABILITY.value:
            continue
        config = service_entry_config(entry)
        return bool(config.get("enabled")) if isinstance(config, dict) else False
    return False


def deployment_component_instances(deployment: dict[str, Any], deployment_component: dict[str, Any]) -> int:
    """The number of instances this deployment runs of this component.

    The component's own value when it has one, otherwise two if the deployment's switch is
    on and the platform default of one if it is not. The value is judged against the
    declaration on the way out, so a caller handing it to the manifests is handing over
    something the service declared it can live with.
    """
    own = component_instances_override(deployment_component)
    if own is not None:
        return own
    if deployment_high_availability(deployment):
        return int(resolve_setting(INSTANCES, {ConfigLayer.DEPLOYMENT_COMPONENT: SWITCHED_ON_INSTANCES}))
    return int(INSTANCES.default)


def instances_phrase(instances: int) -> str:
    """A count with its noun, for a sentence that names one component's instances."""
    return "1 instantie" if instances == 1 else f"{instances} instanties"
