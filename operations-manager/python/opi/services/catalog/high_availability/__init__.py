"""high-availability service: more than one instance of a component, spread over nodes.

A node drain goes through the Eviction API and knows no surge: the replacement pod only
starts once the old one is gone, so a slow image pull is an outage of the same length. Two
instances that are already running is the only answer that does not depend on the pull
time, so a project asks for them per deployment, per component.

Self-contained package: the instance count and its bound in ``instances.py``, the form
field in ``editables.py`` / ``visualizers.py``, the committed schema fragment beside them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar

from opi.services.catalog.base import (
    ConfigLayer,
    DeploymentManifestContext,
    DeploymentManifestSpec,
    DeploymentPageContext,
    DetailPageSection,
    PodShapeAnswer,
    PodShapeContext,
    Service,
)
from opi.services.catalog.events import on
from opi.services.catalog.high_availability.config_model import HighAvailabilityConfig
from opi.services.catalog.high_availability.editables import DEPLOYMENT_COMPONENT_INSTANCES_EDITABLE
from opi.services.catalog.high_availability.instances import INSTANCES, deployment_component_instances
from opi.services.services import ServiceDefinition
from opi.services.services_enums import ServiceType, UIEvent
from opi.utils.naming import generate_unique_name

if TYPE_CHECKING:
    from opi.forms.editables.editable import Editable
    from opi.forms.layout import LayoutChild
    from opi.forms.visualizers.visualizer import EditableVisualizer
    from opi.services.catalog.config_settings import ConfigSetting

SECTION_TEMPLATE = "high_availability/section-deployment.html.j2"


class HighAvailabilityService(Service):
    service_type = ServiceType.HIGH_AVAILABILITY
    definition = ServiceDefinition(
        name="Hoge beschikbaarheid",
        description="Meer dan een instantie per component, verdeeld over nodes, zodat onderhoud geen onderbreking geeft",
        help_template="high_availability/help.md",
        icon="applicatie",
        color="violet",
        variables=[],
    )
    component_selection_follows_config = True
    config_model = HighAvailabilityConfig
    config_schema_version = "1.0"
    config_api_write_layers: ClassVar[frozenset[ConfigLayer]] = frozenset({ConfigLayer.DEPLOYMENT_COMPONENT})
    config_component_order = 30

    def config_settings(self) -> tuple[ConfigSetting, ...]:
        return (INSTANCES,)

    def config_editables(self, layer: ConfigLayer) -> list[Editable]:
        if layer is ConfigLayer.DEPLOYMENT_COMPONENT:
            return [DEPLOYMENT_COMPONENT_INSTANCES_EDITABLE]
        return []

    def config_deployment_component_visualizers(self) -> list[EditableVisualizer]:
        from opi.services.catalog.high_availability.visualizers import DEPLOYMENT_COMPONENT_INSTANCES_FIELD

        return [DEPLOYMENT_COMPONENT_INSTANCES_FIELD]

    def config_deployment_component_layout(self) -> list[LayoutChild]:
        from opi.forms.layout import Fieldset

        return [
            Fieldset(
                legend="Hoge beschikbaarheid (alleen voor deze deployment)",
                description=(
                    "Twee instanties houden dit component in de lucht tijdens onderhoud aan een node. "
                    "Ze kosten wel twee keer het geheugen en de CPU van het component."
                ),
                children=[DEPLOYMENT_COMPONENT_INSTANCES_EDITABLE.yaml_path.split("/", 2)[2]],
            )
        ]

    def pod_shape(self, ctx: PodShapeContext) -> list[PodShapeAnswer]:
        """Ask for the number of instances this deployment set on this component."""
        instances = deployment_component_instances(ctx.deployment_component)
        if instances <= 1:
            return []
        return [PodShapeAnswer.at_least(self.service_type, instances)]

    def contribute_deployment_manifests(self, ctx: DeploymentManifestContext) -> list[DeploymentManifestSpec]:
        """One PodDisruptionBudget per component that runs more than one instance."""
        from opi.services.catalog.deployment_health.disabled import component_is_disabled
        from opi.services.pod_shape import derive_pod_shape

        specs: list[DeploymentManifestSpec] = []
        deployment_name = ctx.deployment.get("name", "")
        for entry in ctx.deployment.get("components", []) or []:
            # The same two skips the manifest build applies: no image means no Deployment to
            # protect, and ``disabled`` is read with its precedence (inline over definition).
            if not isinstance(entry, dict) or not entry.get("reference") or not entry.get("image"):
                continue
            shape = derive_pod_shape(
                ctx.project_data, ctx.deployment, entry, disabled=component_is_disabled(ctx.project_data, entry)
            )
            if not shape.is_highly_available:
                continue
            reference = entry["reference"]
            unique_name = generate_unique_name(deployment_name, reference)
            specs.append(
                DeploymentManifestSpec(
                    filename=f"{deployment_name}-{self.service_type.value}-{reference}-pdb",
                    template_path="pod-disruption-budget.yaml.jinja",
                    values={
                        "name": f"{unique_name}-pdb",
                        "namespace": ctx.namespace,
                        "pod_selector": {"app": unique_name, "component": "application"},
                    },
                )
            )
        return specs

    @on(UIEvent.DEPLOYMENT_SECTIONS)
    def instances_block(self, ctx: DeploymentPageContext) -> list[DetailPageSection]:
        """Per component of this deployment: how many instances it runs."""
        rows: list[dict[str, Any]] = []
        for entry in ctx.deployment.get("components", []) or []:
            if not isinstance(entry, dict) or not entry.get("reference"):
                continue
            rows.append({"reference": entry["reference"], "instances": deployment_component_instances(entry)})
        if not rows:
            return []
        return [DetailPageSection(template=SECTION_TEMPLATE, context={"components": rows})]
