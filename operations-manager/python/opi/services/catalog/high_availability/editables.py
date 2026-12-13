"""Editable for the ``high-availability`` instance count, derived from its declaration."""

from __future__ import annotations

from opi.forms.visualizers.config_setting_fields import setting_field
from opi.services.catalog.base import ConfigLayer
from opi.services.catalog.high_availability.instances import INSTANCES
from opi.services.services_enums import ServiceType

#: ``inherits=True``: an untouched field on a deployment writes nothing, so a component
#: that was never set stays on the platform default instead of getting a stored 1.
#: ``virtualize=None``: the ``services`` of a deployment-component is a real map keyed by
#: service name, so the path resolves by plain traversal.
DEPLOYMENT_COMPONENT_INSTANCES = setting_field(
    INSTANCES,
    ServiceType.HIGH_AVAILABILITY,
    ConfigLayer.DEPLOYMENT_COMPONENT,
    inherits=True,
    virtualize=None,
)

DEPLOYMENT_COMPONENT_INSTANCES_EDITABLE = DEPLOYMENT_COMPONENT_INSTANCES.editable
