"""Editables for the ``high-availability`` service: the deployment switch and the override."""

from __future__ import annotations

from opi.forms.editables.converters import BooleanConverter
from opi.forms.editables.editable import SERVICE_VIRTUALIZE, Editable, WidgetType
from opi.forms.visualizers.config_setting_fields import setting_field
from opi.services.catalog.base import ConfigLayer, config_path
from opi.services.catalog.high_availability.instances import INSTANCES
from opi.services.services_enums import ServiceType

#: ``inherits=True``: an untouched field on a deployment writes nothing, so a component
#: that was never set follows the deployment's switch instead of getting a stored 1.
#: ``virtualize=None``: the ``services`` of a deployment-component is a real map keyed by
#: service name, so the path resolves by plain traversal.
#: A select, because the whole declared range fits in a list; the numbers come from
#: ``INSTANCES`` through the provider, so a raised maximum lengthens the list by itself.
DEPLOYMENT_COMPONENT_INSTANCES = setting_field(
    INSTANCES,
    ServiceType.HIGH_AVAILABILITY,
    ConfigLayer.DEPLOYMENT_COMPONENT,
    widget=WidgetType.SELECT,
    values_provider="InstancesOptionsProvider",
    inherits=True,
    virtualize=None,
)

DEPLOYMENT_COMPONENT_INSTANCES_EDITABLE = DEPLOYMENT_COMPONENT_INSTANCES.editable

DEPLOYMENT_ENABLED_EDITABLE = Editable(
    yaml_path=config_path(ConfigLayer.DEPLOYMENT, ServiceType.HIGH_AVAILABILITY, "config", "enabled"),
    converter=BooleanConverter(),
    # An unticked box leaves no key and no entry, so a save on a deployment that never
    # asked about high availability does not write ``enabled: false`` into every one of them.
    remove_when_none=True,
    # Only offered once the project selected the service; without the selection there is
    # nothing to switch on.
    depends_on="services",
    show_when={"contains": ServiceType.HIGH_AVAILABILITY.value},
    virtualize=SERVICE_VIRTUALIZE,
)
