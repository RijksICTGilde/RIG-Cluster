"""Vault service: a per-project password store in OpenBao.

Teams store external secrets and read them via the UI (OIDC behind a wall) or pods (JWT, init
container as files). OPI writes policies and roles but cannot read values. The keys belong to
a deployment; which of its components may read them is a per-component tick.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, ClassVar

from opi.connectors.openbao import KV_MOUNT
from opi.core.authz.actions import Action
from opi.core.config import settings
from opi.services.catalog.base import (
    ConfigLayer,
    DeploymentManifestContext,
    DeploymentManifestSpec,
    DetailPageSection,
    ManifestContext,
    ManifestContribution,
    PlatformStartupContext,
    ProjectPageContext,
    ProvisionContext,
    Service,
    VolumeMountSpec,
    config_path,
)
from opi.services.catalog.events import on
from opi.services.catalog.vault.actions import vault_actions
from opi.services.catalog.vault.config_model import VaultDeploymentConfig
from opi.services.catalog.vault.endpoint import vault_endpoint
from opi.services.catalog.vault.policies import JWT_MOUNT, pod_role_name
from opi.services.project import Project
from opi.services.services import ServiceDefinition, service_entry_config, service_entry_name
from opi.services.services_enums import ActionEvent, CleanupStrategy, ManagerKey, ServiceType, UIEvent
from opi.utils.naming import generate_network_policy_name, generate_unique_name

if TYPE_CHECKING:
    from pydantic import BaseModel

    from opi.forms.editables.editable import Editable
    from opi.forms.visualizers.sections import FormSection

logger = logging.getLogger(__name__)

#: Name of the init container and of its template (``init-vault.yaml.jinja``), and of the
#: volume the keys land in. One constant per name that two places have to agree on.
INIT_CONTAINER_NAME = "vault"
SECRETS_VOLUME_NAME = "vault-secrets"
TOKEN_VOLUME_NAME = "vault-token"  # noqa: S105  # the name of a volume, not a secret

#: Where the projected service-account token is mounted in the init container. Its own
#: path, away from the keys, so the application container's read-only mount of the keys
#: never carries the pod's login token with it.
TOKEN_MOUNT_PATH = "/vault/token"  # noqa: S105  # a mount path, not a secret

#: Path where the init container writes keys (not where the app reads them: OPENBAO_SECRETS_PATH).
SECRETS_WRITE_PATH = "/vault/secrets"

#: Env var naming where the app finds its keys. Not VAULT_ADDR or VAULT_TOKEN.
SECRETS_DIR_ENV_VAR = "VAULT_SECRETS_DIR"


def deployment_keys(deployment: dict[str, Any]) -> list[str]:
    """The key names this deployment mounts, in the order the project file holds them.

    THE reader of the field: the manifest contribution, the NetworkPolicy and the detail
    page all ask this, so "does this deployment use the vault" is one question with one
    answer.
    """
    for entry in deployment.get("services", []) or []:
        if service_entry_name(entry) != ServiceType.VAULT.value:
            continue
        config = service_entry_config(entry)
        keys = config.get("keys") if isinstance(config, dict) else None
        return [str(key) for key in keys] if isinstance(keys, list) else []
    return []


def project_keys(project_data: dict[str, Any], cluster: str) -> list[str]:
    """Every key name this project mounts on *cluster*, sorted and without repeats.

    The vault path of a key holds no deployment segment, so the union over the deployments
    of one cluster is the set of keys that exists in that cluster's vault. Every cluster has
    its own OpenBao, so a deployment elsewhere keeps its keys elsewhere.
    """
    found: set[str] = set()
    for deployment in project_data.get("deployments", []) or []:
        if isinstance(deployment, dict) and deployment.get("cluster") == cluster:
            found.update(deployment_keys(deployment))
    return sorted(found)


class VaultService(Service):
    service_type = ServiceType.VAULT
    definition = ServiceDefinition(
        name="Vault",
        description=(
            "Een kluis voor je project, waarin je team zelf secrets bewaart: externe "
            "API-keys en wachtwoorden die jullie met elkaar delen. Je beheert ze in de "
            "vault-webpagina, en je applicatie kan ze als bestanden lezen."
        ),
        help_template="vault/help.md",
        icon="sleutel",
        color="violet",
        selectable_per_component=True,
        variables=[],
        # Policies, groups, entities and the login role are server side, and they are
        # recreatable, so they go the moment the service does.
        cleanup_strategy=CleanupStrategy.IMMEDIATE,
        actions_provider=vault_actions,
    )
    config_model = VaultDeploymentConfig
    config_schema_version = "1.0"
    cleanup_manager_key = ManagerKey.VAULT
    # The vault belongs to the project, not to a deployment, so deleting the project is what
    # exports and wipes it; the per-deployment removal above only stops mounting its keys.
    project_cleanup_manager_key = ManagerKey.VAULT
    # After keycloak (50): the entities are keyed on the email of a member of the platform
    # realm, so the realm side has to be in place first.
    provision_order = 60
    # Before every other contributor: the init container that fetches the keys has to be the
    # first one in the list, so a later init container finds the files already there. Lower
    # than the lowest one in use (10), because a tie leaves the order to the registry.
    manifest_order = 5

    def available_on_cluster(self, cluster: str) -> bool:
        """Only where the cluster configuration knows an OpenBao.

        Read from the configuration rather than from a cluster name, so bringing the vault
        to another cluster is a configuration change and not a code change. Both the wizard
        card and the save-time refusal go through here.

        That block is the whole answer: OPI logs in with its own service account, so there
        is no second credential to be missing. A cluster that has the block but no working
        OpenBao refuses the processing of a vault project with the reason, and never
        silently skips it.
        """
        return vault_endpoint(cluster) is not None

    def config_model_for(self, layer: ConfigLayer) -> type[BaseModel] | None:
        return VaultDeploymentConfig if layer is ConfigLayer.DEPLOYMENT else None

    def config_api_fields(self, layer: ConfigLayer) -> list[str]:
        return self.config_model_field_names(layer) if layer is ConfigLayer.DEPLOYMENT else []

    def config_editables(self, layer: ConfigLayer) -> list[Editable]:
        if layer is not ConfigLayer.DEPLOYMENT:
            return []
        from opi.services.catalog.vault.editables import VAULT_DEPLOYMENT_EDITABLES

        return list(VAULT_DEPLOYMENT_EDITABLES)

    def config_form_section(self, layer: ConfigLayer) -> FormSection | None:
        if layer is ConfigLayer.DEPLOYMENT:
            return self._deployment_form_section()
        return super().config_form_section(layer)

    def _deployment_form_section(self, deployment_index: int | None = None) -> FormSection:
        """The key list of ONE deployment; without an index it describes the layer."""
        from opi.forms.editables.reindex import materialize_wildcard_visualizer
        from opi.forms.layout import Fieldset, Sequence
        from opi.forms.visualizers.sections import FormSection
        from opi.services.catalog.vault.visualizers import VAULT_DEPLOYMENT_VISUALIZERS

        index = 0 if deployment_index is None else deployment_index
        visualizers = [materialize_wildcard_visualizer(field, index) for field in VAULT_DEPLOYMENT_VISUALIZERS]
        suffix = "" if deployment_index is None else f"-{deployment_index}"
        keys_path = config_path(ConfigLayer.DEPLOYMENT, self.service_type, "config", "keys").replace(
            "deployments[*]", f"deployments[{index}]"
        )
        return FormSection(
            section_id=f"vault-deployment-config{suffix}",
            title="Sleutels uit de vault",
            icon="sleutel",
            description=(
                "De sleutels die de pods van deze deployment als bestand lezen. De waarden zet je "
                "zelf in de vault; staat een sleutel daar nog niet, dan meldt de pod dat bij het "
                "starten en start hij niet."
            ),
            post_save_action="process_project",
            editables=visualizers,
            layout=[Fieldset(legend="Sleutels", children=[Sequence(field_name=keys_path)])],
        )

    def deployment_form_section(self, deployment_index: int) -> FormSection:
        """The key list materialized for one deployment; the modal flow's single step."""
        return self._deployment_form_section(deployment_index)

    async def provision(self, ctx: ProvisionContext) -> None:
        manager = await ctx.get_manager(ManagerKey.VAULT)
        await manager.create_resources_for_project(ctx.project_data)

    @on(ActionEvent.PLATFORM_STARTUP)
    async def install_platform_access(self, ctx: PlatformStartupContext) -> list[str]:
        """The OIDC login of the people and the Secret of the wall, at every boot.

        Without this the vault only got its human side when some project with the vault
        happened to be processed, so the wall had no client secret and its URL answered a
        503 (RC-556).
        """
        # Local import: the vault manager imports this package's endpoint and policies.
        from opi.manager.vault_manager import ensure_platform_setup, vault_connector

        await ensure_platform_setup(vault_connector())
        return ["de OIDC-login en de wall-client staan klaar"]

    def contribute_manifest_context(self, ctx: ManifestContext) -> ManifestContribution:
        """Init container and subPath mount per key (never the directory itself, as that
        hides the service-account token). Nothing when the deployment names no keys.
        """
        deployment = Project(ctx.project_data).find("deployments", name=ctx.deployment_name) or {}
        keys = deployment_keys(deployment)
        endpoint = vault_endpoint(ctx.cluster)
        if not keys or endpoint is None:
            return ManifestContribution()
        project = str(ctx.project_data.get("name", ""))
        return ManifestContribution(
            init_containers=[INIT_CONTAINER_NAME],
            volume_mounts=[
                VolumeMountSpec(
                    name=SECRETS_VOLUME_NAME,
                    mount_path=f"{settings.OPENBAO_SECRETS_PATH}/{key}",
                    read_only=True,
                    sub_path=key,
                )
                for key in keys
            ],
            env_vars={SECRETS_DIR_ENV_VAR: settings.OPENBAO_SECRETS_PATH},
            template_vars={
                "vault": {
                    "address": endpoint.address,
                    "image": settings.OPENBAO_IMAGE,
                    "jwt_mount": JWT_MOUNT,
                    # Not "keys": in Jinja ``vault.keys`` finds the dict method first.
                    "key_names": keys,
                    "kv_mount": KV_MOUNT,
                    "kv_path": f"projects/{project}",
                    "role": pod_role_name(project),
                    "secrets_path": SECRETS_WRITE_PATH,
                    "secrets_volume": SECRETS_VOLUME_NAME,
                    "token_audience": settings.OPENBAO_TOKEN_AUDIENCE,
                    "token_path": TOKEN_MOUNT_PATH,
                    "token_volume": TOKEN_VOLUME_NAME,
                }
            },
        )

    def contribute_deployment_manifests(self, ctx: DeploymentManifestContext) -> list[DeploymentManifestSpec]:
        """One egress NetworkPolicy towards OpenBao, per component that ticked the vault.

        The ingress side sits with OpenBao itself (the platform component). Without a rule
        here a pod resolves OpenBao and then hangs on connect. The prune keys on the
        filename, so unticking a component or dropping the last key takes the policy away.
        """
        keys = deployment_keys(ctx.deployment)
        endpoint = vault_endpoint(ctx.cluster)
        if not keys or endpoint is None:
            return []

        deployment_name = ctx.deployment["name"]
        components = self.components_using_service(ctx)
        return [
            DeploymentManifestSpec(
                filename=f"{deployment_name}-{self.service_type.value}-{component}-network-policy",
                template_path="service-network-policy.yaml.jinja",
                values={
                    "name": generate_network_policy_name(f"{self.service_type.value}-{component}", deployment_name),
                    "namespace": ctx.namespace,
                    "pod_selector": {"app": generate_unique_name(deployment_name, component)},
                    "ingress": [],
                    "egress": [
                        {
                            "peer": {"namespace": endpoint.namespace, "pod_labels": endpoint.pod_labels},
                            "ports": [endpoint.port],
                        }
                    ],
                },
            )
            for component in components
        ]

    @on(UIEvent.PROJECT_SECTIONS)
    def vault_block(self, ctx: ProjectPageContext) -> list[DetailPageSection]:
        """The link to the project's own vault, and nothing out of it.

        No list of keys in ZAD: reading them would need OPI to have access, which is exactly
        what it does not have. Whoever may not even see the names gets no link either, read
        off the same action the policies are generated from.
        """
        # The cluster this OPI manages: the vault it links to is the one it provisions in,
        # and ``ProjectPageContext`` carries no cluster of its own.
        endpoint = vault_endpoint(settings.CLUSTER_MANAGER)
        if endpoint is None or not ctx.can(Action.VAULT_LIST):
            return []
        project = ctx.project_data.get("name", "")
        return [
            DetailPageSection(
                template="vault/section-detail.html.j2",
                context={
                    "url": f"{endpoint.ui_url}/ui/vault/secrets/{KV_MOUNT}/list/projects/{project}/",
                },
            )
        ]

    form_exempt_layers: ClassVar[dict[ConfigLayer, str]] = {}
