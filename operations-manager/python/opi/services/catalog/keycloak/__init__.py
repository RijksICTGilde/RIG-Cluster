"""keycloak service.

Owns its project-level config section (template + access restriction + additional
clients). The nested sequences (additional-clients, realm-roles) stay hand-authored as
editables/visualizers in the forms layer; the service references them. Its API surface
(config_api_fields, from KeycloakConfig) is broader than the UI section.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from opi.core.authz.actions import Action
from opi.services.catalog.base import (
    ConfigLayer,
    DetailPageSection,
    ProjectPageContext,
    ProvisionContext,
    Service,
    config_path,
)
from opi.services.catalog.events import on
from opi.services.catalog.keycloak.config_model import KeycloakConfig
from opi.services.catalog.keycloak.variables import KeycloakVariables
from opi.services.secrets import KeycloakSecret
from opi.services.services import ConfigAdvice, ServiceDefinition, service_entry_name
from opi.services.services_enums import CleanupStrategy, ManagerKey, ServiceType, UIEvent

if TYPE_CHECKING:
    from opi.forms.editables.editable import Editable
    from opi.forms.visualizers.sections import FormSection


class KeycloakService(Service):
    service_type = ServiceType.KEYCLOAK
    definition = ServiceDefinition(
        name="Keycloak Authentication",
        description="Inloggen via SSO Rijk en via lokale Keycloak-accounts in een eigen realm voor dit project",
        help_template="keycloak/help.md",
        icon="sleutel",
        color="groen",
        secret_class="KeycloakSecret",  # noqa: S106  # the name of the key or the secret class, not a secret
        variables=[var.value for var in KeycloakVariables],
        requires=["services/publish-on-web"],
        # An authorization wall authenticates, it does not authorize: without restrict-access
        # every account in the realm gets through. A valid state, so a warning and not a
        # requirement, declared here because keycloak owns the field.
        config_advice=[
            ConfigAdvice(
                when=config_path(ConfigLayer.PROJECT, ServiceType.AUTHORIZATION_WALL),
                expects=config_path(ConfigLayer.PROJECT, ServiceType.KEYCLOAK, "config", "restrict-access", "enabled"),
                expects_true=True,
                message=(
                    "Zonder toegangsbeperking kan iedereen met een SSO Rijk-account inloggen achter de "
                    "authorization wall. Zet toegang beperken aan als alleen gekozen gebruikers erin mogen."
                ),
            )
        ],
        cleanup_strategy=CleanupStrategy.IMMEDIATE,
    )
    cleanup_manager_key = ManagerKey.KEYCLOAK
    config_model = KeycloakConfig
    config_schema_version = "1.0"
    config_section_id = "keycloak-config"
    modal_flow_id = "modal-edit-keycloak-config"
    provision_order = 30
    manifest_secret_class = KeycloakSecret
    manifest_order = 30

    async def provision(self, ctx: ProvisionContext) -> None:
        await ctx.keycloak_manager.create_resources_for_deployment(
            ctx.project_data,
            ctx.deployment,
            rotate_client_secret=self.service_type.value in ctx.rotate_credentials,
        )

    def _config_selected(self, project_data: dict[str, Any]) -> bool:
        return self.service_type.value in [
            service_entry_name(entry) for entry in project_data.get("services", []) or []
        ]

    def config_api_fields(self, layer: ConfigLayer) -> list[str]:
        # The full KeycloakConfig surface, broader than the UI section.
        return self.config_model_field_names() if layer is ConfigLayer.PROJECT else []

    def config_editables(self, layer: ConfigLayer) -> list[Editable]:
        if layer is not ConfigLayer.PROJECT:
            return []
        from opi.services.catalog.keycloak.editables import (
            KEYCLOAK_ACCOUNT_LINK_EDITABLE,
            KEYCLOAK_ADDITIONAL_CLIENTS_EDITABLE,
            KEYCLOAK_LOGOUT_PATH_EDITABLE,
            KEYCLOAK_REDIRECT_URIS_EDITABLE,
            KEYCLOAK_RESTRICT_ACCESS_CLIENT_ROLE_EDITABLE,
            KEYCLOAK_RESTRICT_ACCESS_EDITABLE,
            KEYCLOAK_RESTRICT_ACCESS_ERROR_MSG_EDITABLE,
            KEYCLOAK_RESTRICT_ACCESS_ROLE_EDITABLE,
            KEYCLOAK_TEMPLATE_EDITABLE,
        )

        return [
            KEYCLOAK_TEMPLATE_EDITABLE,
            KEYCLOAK_REDIRECT_URIS_EDITABLE,
            KEYCLOAK_RESTRICT_ACCESS_EDITABLE,
            KEYCLOAK_RESTRICT_ACCESS_ROLE_EDITABLE,
            KEYCLOAK_RESTRICT_ACCESS_CLIENT_ROLE_EDITABLE,
            KEYCLOAK_RESTRICT_ACCESS_ERROR_MSG_EDITABLE,
            KEYCLOAK_ADDITIONAL_CLIENTS_EDITABLE,
            KEYCLOAK_ACCOUNT_LINK_EDITABLE,
            KEYCLOAK_LOGOUT_PATH_EDITABLE,
        ]

    @on(UIEvent.PROJECT_SECTIONS)
    def realm_block(self, ctx: ProjectPageContext) -> list[DetailPageSection]:
        # Realm admin details (host / realm / admin credentials) for the detail page.
        # Admin-only, and only when realms exist. Read from the service config, which is where
        # they live; owning the block here keeps it pinned to that location.
        if not ctx.can(Action.PROJECT_KEY_READ):
            return []
        from opi.services.project import Project

        realms = (
            Project(ctx.project_data).get(config_path(ConfigLayer.PROJECT, self.service_type, "config", "realms")) or []
        )
        if not realms:
            return []
        return [DetailPageSection(template="keycloak/section-detail.html.j2", context={"realms": realms})]

    def config_form_section(self, layer: ConfigLayer) -> FormSection | None:
        if layer is not ConfigLayer.PROJECT:
            return None
        cached = getattr(self, "_config_section_cache", None)
        if cached is None:
            from opi.forms.layout import Fieldset, Sequence
            from opi.forms.visualizers.sections import FormSection
            from opi.services.catalog.keycloak.visualizers import (
                KEYCLOAK_ACCOUNT_LINK,
                KEYCLOAK_ADDITIONAL_CLIENTS,
                KEYCLOAK_LOGOUT_PATH,
                KEYCLOAK_REDIRECT_URIS,
                KEYCLOAK_RESTRICT_ACCESS,
                KEYCLOAK_RESTRICT_ACCESS_CLIENT_ROLE,
                KEYCLOAK_RESTRICT_ACCESS_ERROR_MSG,
                KEYCLOAK_RESTRICT_ACCESS_ROLE,
                KEYCLOAK_TEMPLATE,
            )

            def cp(*segments: str) -> str:
                return config_path(ConfigLayer.PROJECT, self.service_type, "config", *segments)

            cached = FormSection(
                section_id="keycloak-config",
                title="Keycloak configuratie",
                icon="sleutel",
                description="Instellingen voor inloggen via SSO Rijk en lokale Keycloak-accounts",
                visible=self._config_selected,
                post_save_action="process_project",
                editables=[
                    KEYCLOAK_TEMPLATE,
                    KEYCLOAK_REDIRECT_URIS,
                    KEYCLOAK_RESTRICT_ACCESS,
                    KEYCLOAK_RESTRICT_ACCESS_ROLE,
                    KEYCLOAK_RESTRICT_ACCESS_CLIENT_ROLE,
                    KEYCLOAK_RESTRICT_ACCESS_ERROR_MSG,
                    KEYCLOAK_ADDITIONAL_CLIENTS,
                    KEYCLOAK_ACCOUNT_LINK,
                    KEYCLOAK_LOGOUT_PATH,
                ],
                layout=[
                    Fieldset(legend="Template", children=[cp("template")]),
                    Fieldset(
                        legend="Extra redirect URI's",
                        description=(
                            "Naast de URL's van de deployments zelf. Nodig voor lokale ontwikkeling "
                            "of voor externe integraties die op een eigen adres terugkomen."
                        ),
                        children=[Sequence(field_name=cp("additional_redirect_uris"))],
                    ),
                    Fieldset(
                        legend="Toegangsbeperking",
                        description="Beperk toegang tot de applicatie op basis van Keycloak realm-rollen.",
                        children=[
                            cp("restrict-access", "enabled"),
                            cp("restrict-access", "realm-role"),
                            cp("restrict-access", "role"),
                            cp("restrict-access", "error-message"),
                        ],
                    ),
                    Fieldset(
                        legend="Inloggen via SSO Rijk",
                        description=(
                            "Wat er gebeurt met een bestaand account in dit realm wanneer iemand "
                            "via een identity provider inlogt."
                        ),
                        children=[cp("account-link")],
                    ),
                    Fieldset(
                        legend="Uitloggen",
                        description=(
                            "Keycloak roept dit pad op de deployment aan zodra iemand uitlogt, zodat de "
                            "applicatie haar eigen sessie beëindigt."
                        ),
                        children=[cp("logout-path")],
                    ),
                    Fieldset(
                        legend="Extra Keycloak clients",
                        description=(
                            "Voeg extra clients toe als er externe applicaties zijn "
                            "die het Keycloak realm van dit project gebruiken. Elke client krijgt een eigen client-ID "
                            "en redirect URI's."
                        ),
                        children=[Sequence(field_name=cp("additional-clients"))],
                    ),
                ],
            )
            self._config_section_cache = cached
        return cached
