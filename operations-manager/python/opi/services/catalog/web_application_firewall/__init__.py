"""web-application-firewall service: nginx sidecar with ModSecurity and OWASP CRS."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from opi.services.catalog.base import ConfigLayer, ManifestContext, ManifestContribution, Service, SidecarSpec
from opi.services.catalog.web_application_firewall.config_model import WebApplicationFirewallConfig
from opi.services.services import ServiceDefinition, service_entry_config, service_entry_name
from opi.services.services_enums import ServiceType

if TYPE_CHECKING:
    from opi.forms.editables.editable import Editable
    from opi.forms.layout import LayoutChild
    from opi.forms.visualizers.visualizer import EditableVisualizer

#: The conf files the sidecar template includes into the ConfigMap, so part of its revision.
WAF_CONF_DIR = Path(__file__).resolve().parents[4] / "manifests" / "waf"

#: The port the sidecar listens on, and with that the port the Service and the route target.
WAF_PORT = 8095

#: TLS mode the sidecar cannot serve: with passthrough the pod gets the TLS stream itself,
#: so there is no request for the rules to read.
_UNSUPPORTED_TLS = "passthrough"

#: What the sidecar renders when the component left the field out.
DEFAULT_MODE = "block"
DEFAULT_RATE_LIMIT = 20

#: The burst nginx allows on top of the rate, as a multiple of it. Without a burst a browser
#: loading a page with a handful of assets at once already trips the limit.
RATE_LIMIT_BURST_FACTOR = 2.5


class WebApplicationFirewallService(Service):
    service_type = ServiceType.WEB_APPLICATION_FIREWALL
    definition = ServiceDefinition(
        name="Web Application Firewall",
        description=(
            "Sidecar met nginx, ModSecurity en de OWASP Core Rule Set die bekende aanvallen en "
            "scans weert voordat ze bij je applicatie komen, en verzoeken per IP-adres begrenst."
        ),
        icon="schild-met-vinkje-erop",
        color="oranje",
        help_template="web_application_firewall/help.md",
        variables=[],
        # Without a route there is no traffic from outside to refuse.
        requires=["services/publish-on-web"],
    )
    config_model = WebApplicationFirewallConfig
    config_schema_version = "1.0"
    # May enrol itself: the firewall is configured on the component and there is nothing at
    # project level to choose.
    allows_implicit_project_selection = True
    # In front of the authorization wall (60): a scan has to be refused before it reaches
    # the login flow.
    manifest_order = 70
    front_port = WAF_PORT
    # The resources the sidecar runs on without an override, and the floor the resource
    # tuner stays above. Rendered through ``sidecar_resources``, so the template has no
    # second copy of them.
    sidecars = (
        SidecarSpec(
            name="web-application-firewall",
            resources={
                "requests_memory": "64Mi",
                "requests_cpu": "50m",
                "limits_memory": "256Mi",
                "limits_cpu": "500m",
            },
        ),
    )
    config_component_order = 50

    def config_api_fields(self, layer: ConfigLayer) -> list[str]:
        return self.config_model_field_names() if layer is ConfigLayer.COMPONENT else []

    def config_editables(self, layer: ConfigLayer) -> list[Editable]:
        if layer is not ConfigLayer.COMPONENT:
            return []
        from opi.services.catalog.web_application_firewall.editables import (
            WAF_DISABLED_RULES_EDITABLE,
            WAF_MODE_EDITABLE,
            WAF_RATE_LIMIT_EDITABLE,
        )

        return [WAF_MODE_EDITABLE, WAF_DISABLED_RULES_EDITABLE, WAF_RATE_LIMIT_EDITABLE]

    def config_component_visualizers(self) -> list[EditableVisualizer]:
        from opi.services.catalog.web_application_firewall.visualizers import (
            WAF_DISABLED_RULES,
            WAF_MODE,
            WAF_RATE_LIMIT,
        )

        return [WAF_MODE, WAF_DISABLED_RULES, WAF_RATE_LIMIT]

    def config_component_layout(self) -> list[LayoutChild]:
        from opi.forms.layout import Fieldset

        svc = self.service_type.value
        return [
            Fieldset(
                legend="Web application firewall configuratie",
                depends_on="services",
                show_when={"contains": svc},
                children=[
                    f"services{{{svc}}}/config/mode",
                    f"services{{{svc}}}/config/disabled-rules",
                    f"services{{{svc}}}/config/rate-limit",
                ],
            )
        ]

    def validate_project(self, project_data: dict[str, Any]) -> list[str]:
        """Two rules the config model cannot judge from its own block.

        Runs for EVERY project, including one that does not name this service, so neither
        rule can be dodged by publishing straight to the project file instead of using the
        form.
        """
        from opi.services.project_file_handler import ProjectFileHandler, extract_service_names_from_component

        handler = ProjectFileHandler()
        errors: list[str] = []
        for component in project_data.get("components", []) or []:
            name = component.get("name")
            if not name or self.service_type.value not in extract_service_names_from_component(component):
                continue
            errors.extend(self._tls_errors(handler, project_data, component_name=name))
            errors.extend(self._port_errors(component, component_name=name))
        return errors

    def _tls_errors(
        self, handler: ProjectFileHandler, project_data: dict[str, Any], *, component_name: str
    ) -> list[str]:
        """``tls: passthrough`` and the firewall cannot be combined, on any deployment.

        Checked per deployment because the mode is resolved per deployment (the cascade in
        ``extract_component_publish_on_web_tls``), plus once without one for the component's
        own setting, so a component that is not deployed anywhere yet is refused too.
        """
        deployment_names = [deployment.get("name") for deployment in project_data.get("deployments", []) or []]
        for deployment_name in [None, *deployment_names]:
            tls = handler.extract_component_publish_on_web_tls(project_data, component_name, deployment_name)
            if tls != _UNSUPPORTED_TLS:
                continue
            where = f" op deployment '{deployment_name}'" if deployment_name else ""
            return [
                f"Component '{component_name}' gebruikt de web-application-firewall met tls "
                f"'passthrough'{where}. De sidecar krijgt dan een versleutelde stroom en kan de "
                "verzoeken niet lezen. Kies 'standard' of 'provided', of zet de firewall uit."
            ]
        return []

    def _port_errors(self, component: dict[str, Any], *, component_name: str) -> list[str]:
        """No inbound port may collide with a port a fronting sidecar claims.

        The Service publishes every inbound port, so a component listening on one of these
        would take the sidecar's entry and the route would reach the application unfiltered.
        """
        from opi.services.registry import fronting_service_ports

        inbound = [port for port in (component.get("ports") or {}).get("inbound") or [] if isinstance(port, int)]
        claimed = fronting_service_ports(component)
        collisions = sorted({port for port in inbound if port in claimed})
        if not collisions:
            return []
        ports = ", ".join(str(port) for port in collisions)
        return [
            f"Component '{component_name}' heeft inbound-poort {ports} en gebruikt de "
            "web-application-firewall. Die poorten horen bij de sidecars die voor de pod staan, "
            "dus de applicatie zou de ingang van een sidecar overnemen. Kies een andere "
            "inbound-poort."
        ]

    def contribute_manifest_context(self, ctx: ManifestContext) -> ManifestContribution:
        config: dict[str, Any] = {}
        for service_item in (ctx.component_def or {}).get("services", []) or []:
            if service_entry_name(service_item) == self.service_type.value:
                candidate = service_entry_config(service_item)
                if isinstance(candidate, dict):
                    config = candidate
                break

        rate_limit = config.get("rate-limit")
        if rate_limit is None:
            rate_limit = DEFAULT_RATE_LIMIT
        sidecar_config = {
            "port": WAF_PORT,
            "blocking": (config.get("mode") or DEFAULT_MODE) == "block",
            "disabled_rules": sorted(config.get("disabled-rules") or []),
            "rate_limit": rate_limit,
            "rate_limit_burst": int(rate_limit * RATE_LIMIT_BURST_FACTOR),
        }
        # The sidecar reads its ConfigMap only at startup, and a ConfigMap-only change does
        # not replace the pod. Carrying the revision as an env var does.
        sidecar_config["revision"] = config_revision(sidecar_config)
        return ManifestContribution(
            template_vars={"web_application_firewall": sidecar_config},
            front_port=self.front_port,
            sidecars=self.sidecar_names,
        )


def config_revision(sidecar_config: dict[str, Any]) -> str:
    """Short digest of what ends up in the sidecar's ConfigMap: the config of the component
    and the conf files the template includes.

    Deterministic, so an unchanged config renders an unchanged Deployment.
    """
    digest = hashlib.sha256(json.dumps(sidecar_config, sort_keys=True).encode())
    for conf in sorted(WAF_CONF_DIR.glob("*.conf")):
        digest.update(conf.read_bytes())
    return digest.hexdigest()[:12]
