"""metrics-scraper service."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from opi.core.config import settings
from opi.services.catalog.base import (
    ConfigLayer,
    ManifestContext,
    ManifestContribution,
    SecretFileSpec,
    Service,
)
from opi.services.catalog.metrics_scraper.config_model import MetricsScraperConfig
from opi.services.catalog.metrics_scraper.editables import METRICS_PATH_EDITABLE, METRICS_PORT_EDITABLE
from opi.services.catalog.metrics_scraper.variables import MetricsScraperVariables
from opi.services.secrets import MetricsAuthSecret
from opi.services.services import ServiceDefinition, service_entry_config, service_entry_name
from opi.services.services_enums import ServiceType

if TYPE_CHECKING:
    from opi.forms.editables.editable import Editable
    from opi.forms.layout import LayoutChild
    from opi.forms.visualizers.visualizer import EditableVisualizer

logger = logging.getLogger(__name__)


class MetricsScraperService(Service):
    service_type = ServiceType.METRICS_SCRAPER
    definition = ServiceDefinition(
        name="Prometheus Metrics Scraper",
        description="Zorgt dat prometheus scraping op het component wordt ingeschakeld",
        help_template="metrics_scraper/help.md",
        icon="grafiek",
        color="hemelblauw",
        variables=[v.value for v in MetricsScraperVariables],
    )
    config_model = MetricsScraperConfig
    config_schema_version = "1.0"
    # May enrol itself: scraping is configured on the component and there is
    # nothing at project level to choose.
    allows_implicit_project_selection = True
    manifest_secret_class = MetricsAuthSecret
    manifest_order = 50
    config_component_order = 40

    # metrics-scraper is a component-level service: no standalone wizard step. It hooks
    # its port/path fieldset into the per-component form via config_component_layout().

    def config_api_fields(self, layer: ConfigLayer) -> list[str]:
        # port/path live on the component reference's config.
        return self.config_model_field_names() if layer is ConfigLayer.COMPONENT else []

    def config_editables(self, layer: ConfigLayer) -> list[Editable]:
        if layer is not ConfigLayer.COMPONENT:
            return []
        return [METRICS_PORT_EDITABLE, METRICS_PATH_EDITABLE]

    def config_component_visualizers(self) -> list[EditableVisualizer]:
        from opi.services.catalog.metrics_scraper.visualizers import METRICS_PATH, METRICS_PORT

        return [METRICS_PORT, METRICS_PATH]

    def config_component_layout(self) -> list[LayoutChild]:
        from opi.forms.layout import Fieldset

        svc = self.service_type.value
        return [
            Fieldset(
                legend="Prometheus metrics scraper configuratie",
                depends_on="services",
                show_when={"contains": svc},
                children=[f"services{{{svc}}}/port", f"services{{{svc}}}/path"],
            )
        ]

    # NO block on UIEvent.DEPLOYMENT_SECTIONS. The Metrics tab shows these charts for every
    # project with deployments, including projects without this service, because usage is not
    # a per-service extra; a block here would be the same fragment on a second tab, and two
    # views of the same data drift apart (see project-tabs.html.j2). The two messages that
    # belong with the charts live in the fragment itself (opi/web/router.py).

    def available_on_cluster(self, cluster: str) -> bool:
        """Only when this OPI has a scrape token.

        OPI manages one cluster, so a setting of this instance is a property of that
        cluster: without the token there is no secret to put behind the pod's envFrom, and
        a component that enabled scraping anyway would never start.
        """
        return bool(settings.PROMETHEUS_METRICS_AUTH_TOKEN)

    def contribute_manifest_context(self, ctx: ManifestContext) -> ManifestContribution:
        # Contribute the scrape port/path as a template var so the deployment's
        # prometheus.io annotations point at the app's real metrics endpoint. The
        # template falls back to the application port / "/metrics" when either is None.
        contribution = super().contribute_manifest_context(ctx)  # envFrom + secret file
        port, path = None, None
        for service_item in (ctx.component_def or {}).get("services", []):
            if service_entry_name(service_item) == ServiceType.METRICS_SCRAPER.value:
                config = service_entry_config(service_item)
                if isinstance(config, dict):
                    port, path = config.get("port"), config.get("path")
                break
        contribution.template_vars["metrics_config"] = {"port": port, "path": path}
        return contribution

    def build_secret_files(self, ctx: ManifestContext) -> list[SecretFileSpec]:
        token = settings.PROMETHEUS_METRICS_AUTH_TOKEN
        # Unreachable while available_on_cluster refuses a project without the token; kept
        # as a net, with the envFrom guard behind it.
        if not token:
            logger.warning(
                f"Deployment '{ctx.deployment_name}' uses metrics-scraper but "
                f"PROMETHEUS_METRICS_AUTH_TOKEN is not configured"
            )
            return []
        return [
            SecretFileSpec(
                secret_name=MetricsAuthSecret.get_secret_name(ctx.deployment_name),
                secret_pairs=MetricsAuthSecret(token=token).to_k8s_secret_data(),
                secret_type="metrics",  # noqa: S106  # the name of the key or the secret class, not a secret
            )
        ]
