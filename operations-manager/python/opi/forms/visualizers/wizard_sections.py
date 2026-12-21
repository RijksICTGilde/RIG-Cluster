"""Wizard section definitions for project forms.

Each FormSection groups related editables into a logical wizard step.
Step ordering is determined by the sections list in FormFlow, NOT by
any property on the section itself.
"""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING, Any

from opi.forms.editables.editable import Editable, WidgetType
from opi.forms.editables.enforcers import (
    ComponentServicesEnforcer,
    UniqueDeploymentNameEnforcer,
    UniqueReferencesEnforcer,
    UniqueSourceCodeUrlEnforcer,
    extract_service_names,
)
from opi.forms.layout import COMPONENT_IMAGE_SLOT, Fieldset, LayoutElement, Sequence, TemplatePartial
from opi.forms.visualizers.fields.components import COMPONENT_NAME, COMPONENT_SERVICES, COMPONENTS_SEQUENCE
from opi.forms.visualizers.fields.config_display import AGE_PRIVATE_KEY, AGE_PUBLIC_KEY
from opi.forms.visualizers.fields.deployments import (
    BACKUP_DEPLOYMENT_NAME,
    BACKUP_RESOURCE_TYPES,
    DEPLOYMENT_BACKUP_RESOURCE_TYPES,
    DEPLOYMENT_BACKUP_SCHEDULE,
    DEPLOYMENT_BACKUP_SCHEDULE_DAY,
    DEPLOYMENT_BACKUP_SCHEDULE_MONTHDAY,
    DEPLOYMENT_BACKUP_SCHEDULE_TIME,
    DEPLOYMENT_CERT_COMPONENTS_SEQ,
    DEPLOYMENT_CLONE_FROM,
    DEPLOYMENT_COMP_ATTACHMENT_USE_SEQUENCE,
    DEPLOYMENT_COMP_IMAGE,
    DEPLOYMENT_COMP_REFERENCE,
    DEPLOYMENT_COMPONENTS_SEQ,
    DEPLOYMENT_ENVIRONMENT,
    DEPLOYMENT_NAME,
    DEPLOYMENTS_SEQUENCE,
    PROJECT_BACKUP_OFFSITE,
    RESTORE_CONFIG_SOURCE,
)
from opi.forms.visualizers.fields.domains import (
    WIZARD_DEPLOYMENT_NAME,
)
from opi.forms.visualizers.fields.identity import CLUSTERS, DESCRIPTION, DISPLAY_NAME, SOURCE_CODE
from opi.forms.visualizers.fields.services import (
    SERVICES,
)
from opi.forms.visualizers.fields.team import USERS_SEQUENCE
from opi.forms.visualizers.providers import FilteredServiceOptionsProvider
from opi.forms.visualizers.sections import FormSection, SummaryItem
from opi.forms.visualizers.visualizer import EditableVisualizer
from opi.services import RestoreMode
from opi.services.catalog.base import ConfigLayer, Service, offers_component_checkbox
from opi.services.registry import (
    component_service_notices,
    deployment_component_service_visualizers,
    deployment_service_visualizers,
    get_service,
)
from opi.services.services import ServiceAdapter, service_entry_name
from opi.services.services_enums import ServiceKind, ServiceType

if TYPE_CHECKING:
    from starlette.requests import Request


def _extract_services(data: dict[str, Any]) -> list[str]:
    """Extract active service names from wizard form data."""
    services = data.get("services", [])
    if isinstance(services, str):
        return [services] if services else []
    if isinstance(services, list):
        return extract_service_names(services)
    return []


def _component_contributors() -> list[Service]:
    """Every service, in ``config_component_order``."""
    return sorted((get_service(service_type) for service_type in ServiceType), key=lambda s: s.config_component_order)


def _service_component_layouts(slot: str | None = None, contributors: list[Service] | None = None) -> list[Any]:
    """The per-component layout nodes each service hooks into the component form, in registry
    order. A component-level service (metrics-scraper and the like) owns its fieldset through
    ``config_component_layout()`` instead of it being hand-authored in COMPONENTS_SECTION.

    *slot* selects which PLACE in the component form is being filled. The form names
    its slots (``COMPONENT_IMAGE_SLOT``) and a service marks a layout node for one by
    setting ``slot=`` on it; a node without a slot keeps landing at the bottom, which
    is what ``slot=None`` (the default) collects. One node belongs to exactly one
    place, so the two calls together still yield every node exactly once. *contributors*
    narrows it to those services.
    """
    nodes: list[Any] = []
    for service in contributors if contributors is not None else _component_contributors():
        nodes.extend(node for node in service.config_component_layout() if getattr(node, "slot", None) == slot)
    return nodes


def _service_component_notices() -> list[Any]:
    """The layout places of the notice blocks from ``component_service_notices()``.

    Derived from the block's own path (its last segment), so the form knows no service name at
    all: a service that adds such a block appears by itself, and one that removes it
    disappears by itself. Separate from ``_service_component_layouts()``, which is the hook
    for CONFIGURATION and counts towards ``config_layers()``.
    """
    return [notice.editable.yaml_path.rsplit("/", 1)[-1] for notice in component_service_notices()]


def _service_deployment_layouts(deployment_index: int) -> list[Any]:
    """The layout nodes each service hooks into the deployment-edit form itself, in
    ``config_component_order``.

    The ``deployments[*]`` a service declares becomes this deployment's index, so a node
    names the same field its visualizers do.
    """
    from opi.forms.editables.reindex import materialize_wildcard_layout

    contributors = sorted(
        (get_service(service_type) for service_type in ServiceType),
        key=lambda s: s.config_component_order,
    )
    nodes: list[Any] = []
    for service in contributors:
        nodes.extend(materialize_wildcard_layout(list(service.config_deployment_layout()), deployment_index))
    return nodes


def _service_deployment_component_layouts() -> list[Any]:
    """The per-deployment-component layout nodes each service hooks into the deployment-edit
    form, in ``config_component_order``.

    The deployment-component counterpart of ``_service_component_layouts``.
    """
    contributors = sorted(
        (get_service(service_type) for service_type in ServiceType),
        key=lambda s: s.config_component_order,
    )
    nodes: list[Any] = []
    for service in contributors:
        nodes.extend(service.config_deployment_component_layout())
    return nodes


IDENTITY_SECTION = FormSection(
    section_id="identity",
    title="Projectgegevens",
    icon="document-blanco",
    description="Basisinformatie over je project",
    enforcer=UniqueSourceCodeUrlEnforcer(),
    editables=[DISPLAY_NAME, DESCRIPTION, SOURCE_CODE, CLUSTERS],
    layout=[
        "display-name",
        "description",
        Sequence(field_name="source-code"),
        "clusters",
    ],
)

SERVICES_SECTION = FormSection(
    section_id="services",
    title="Services",
    icon="applicatie",
    description="Selecteer de services die je wilt activeren",
    editables=[SERVICES],
    layout=["services"],
)

TEAM_SECTION = FormSection(
    section_id="team",
    title="Projectleden",
    icon="groep-3-personen",
    description="Beheer teamleden",
    editables=[USERS_SEQUENCE],
    layout=[Sequence(field_name="users")],
)

COMPONENTS_SECTION = FormSection(
    section_id="components",
    title="Componenten",
    icon="puzzel",
    description="Definieer de applicatiecomponenten",
    enforcer=ComponentServicesEnforcer(),
    editables=[COMPONENTS_SEQUENCE],
    layout=[
        Sequence(
            field_name="components",
            child_layout=[
                Fieldset(
                    legend="Identificatie",
                    children=[
                        "name",
                        "description",
                        "image",
                        *_service_component_layouts(COMPONENT_IMAGE_SLOT),
                        # The start command belongs with the image: it replaces that
                        # image's entrypoint, so the two are judged together.
                        "command",
                    ],
                ),
                Fieldset(
                    legend="Resources",
                    description="Geheugen limieten voor dit component. Gebruik de standaardwaarden als je niet zeker weet wat je nodig hebt. Dit kan later aangepast worden. "
                    "Deze waardes zijn een richtlijn, de waardes zullen aangepast worden aan het daadwerkelijke gebruik. "
                    "Zet je zo'n waarde later zelf, dan laat het platform dat veld met rust tot je het vastzetten opheft bij Componenten.",
                    children=[
                        "resources/requests/memory",
                        "resources/limits/memory",
                    ],
                ),
                Fieldset(
                    legend="Netwerk",
                    description="Poorten waarop het component luistert voor inkomend verkeer.",
                    children=[
                        Sequence(field_name="ports/inbound"),
                    ],
                ),
                Fieldset(
                    legend="Services",
                    description="Selecteer welke services dit component gebruikt.",
                    children=["services"],
                ),
                # What the chosen services have to SAY, each on its own card, right after the
                # choice it is about. Inside the fieldset above such a block reads as part of
                # the picker, while it is a notice about what was just switched on. Which
                # blocks these are the service decides; see Service.component_form_notices.
                *_service_component_notices(),
                Fieldset(
                    legend="Publicatie",
                    description=(
                        "Bij gedeelde domeinen bepaalt het pad welk component het verkeer ontvangt. "
                        "Bijvoorbeeld: / voor de frontend en /api voor de backend."
                    ),
                    children=[
                        Sequence(field_name="path"),
                    ],
                ),
                # Component-level services hook their fieldsets and sequences in here,
                # collected from the service catalog in config_component_order; the aliases
                # and user-env-vars system services sort first.
                *_service_component_layouts(),
            ],
        ),
    ],
)

DEPLOYMENTS_SECTION = FormSection(
    section_id="deployments",
    title="Deployments",
    icon="server",
    description="Configureer de deployment-omgevingen",
    editables=[DEPLOYMENTS_SEQUENCE],
    layout=[Sequence(field_name="deployments")],
)


def _components_create_section() -> FormSection:
    """The components step of the CREATE wizard, with the initial environment variables.

    The field is out of every generic form, because a stored value can hold a secret and
    belongs behind a step-up. While CREATING a project there is nothing to read back yet, so
    writing without a step-up is both useful and safe there; everything after that goes
    through the window in ``opi/web/router_env_vars.py``. The field itself stays the service's
    (same visualizer, same validator); only the choice "on create, not on edit" is made here.
    """
    from opi.services.catalog.user_env_vars.visualizers import COMPONENT_USER_ENV_VARS

    create_sequence = dataclasses.replace(
        COMPONENTS_SEQUENCE,
        children=[*(COMPONENTS_SEQUENCE.children or []), COMPONENT_USER_ENV_VARS],
    )
    base_layout = COMPONENTS_SECTION.layout[0]
    if not isinstance(base_layout, Sequence):
        raise TypeError("de componentenstap bestaat uit één Sequence")
    # At the end: the field fills the initial value and is an addition, not the core of the
    # step. The service layouts (aliases and the like) stay where they are.
    child_layout = [
        *base_layout.child_layout,
        Fieldset(
            legend="Eigen omgevingsvariabelen",
            description="Omgevingsvariabelen voor dit component. Worden versleuteld opgeslagen; bekijken en wijzigen kan straks achter een extra bevestiging.",
            children=["user-env-vars"],
        ),
    ]
    layout: list[LayoutElement | str] = [dataclasses.replace(base_layout, child_layout=child_layout)]
    return FormSection(
        section_id=COMPONENTS_SECTION.section_id,
        title=COMPONENTS_SECTION.title,
        icon=COMPONENTS_SECTION.icon,
        description=COMPONENTS_SECTION.description,
        enforcer=COMPONENTS_SECTION.enforcer,
        editables=[create_sequence],
        layout=layout,
    )


COMPONENTS_CREATE_SECTION = _components_create_section()

CONFIG_DISPLAY_SECTION = FormSection(
    section_id="config",
    title="Configuratie",
    icon="instellingen",
    description="Automatisch gegenereerde configuratie (alleen-lezen)",
    is_readonly=True,
    editables=[AGE_PUBLIC_KEY, AGE_PRIVATE_KEY],
    layout=[
        "config/age-public-key",
        "config/age-private-key",
    ],
)

# The keycloak service owns its config section (built by
# KeycloakService.config_form_section); re-exported here so flows, EDIT_SECTIONS and tests
# keep referring to it. The nested additional-clients editables stay in the forms layer; the
# service references them.


def _with_service_help(section: FormSection | None, service_type: ServiceType) -> FormSection:
    """Stamp the service's own explanation onto its config section.

    Done here, where the sections are collected, so a service declares its help once on its
    ServiceDefinition and every surface picks it up.

    ``config_form_section`` may legitimately answer None (a service with no fields at
    that layer), but every section that goes through here is listed as a step in a flow.
    A None would travel into ``FormFlow.sections`` and surface as an AttributeError
    halfway through the wizard; refusing it here says so at import time instead.
    """
    if section is None:
        msg = f"Dienst {service_type.value} heeft geen configuratiesectie op projectniveau"
        raise ValueError(msg)
    if section.help_template is None:
        section.help_template = ServiceAdapter.get_service_definition(service_type).help_template
    return section


KEYCLOAK_CONFIG_SECTION = _with_service_help(
    get_service(ServiceType.KEYCLOAK).config_form_section(ConfigLayer.PROJECT), ServiceType.KEYCLOAK
)

# The namespace-postgres service owns its config section (built by
# NamespacePostgresqlDatabaseService.config_form_section); re-exported here under the familiar
# name so flows, EDIT_SECTIONS and tests keep referring to it.
POSTGRESQL_CONFIG_SECTION = _with_service_help(
    get_service(ServiceType.NAMESPACE_POSTGRESQL_DATABASE).config_form_section(ConfigLayer.PROJECT),
    ServiceType.NAMESPACE_POSTGRESQL_DATABASE,
)

#: The "Webadres" step, built by the service that owns the fields. Kept under the familiar
#: name so flows, EDIT_SECTIONS and tests keep one place to refer to; the wildcard form (no
#: deployment index) is the layer description.
DOMAIN_SECTION = get_service(ServiceType.PUBLISH_ON_WEB).deployment_form_section()

WIZARD_DEPLOYMENT_SECTION = FormSection(
    section_id="deployment",
    title="Deployment",
    icon="server",
    description="Configureer de deployment voor je applicatie",
    editables=[WIZARD_DEPLOYMENT_NAME],
    layout=[
        TemplatePartial(template="wizard/partials/deployment_info.html.j2"),
        "deployments[*]/name",
    ],
)


def build_deployment_wizard_section(deployment_index: int) -> FormSection:
    """Build a deployment wizard section targeting a specific deployment.

    Materializes the WIZARD_DEPLOYMENT_SECTION wildcards (``[*]``) to
    ``[deployment_index]``.
    """
    from opi.forms.editables.reindex import materialize_wildcard_layout, materialize_wildcard_visualizer

    editables = [materialize_wildcard_visualizer(e, deployment_index) for e in WIZARD_DEPLOYMENT_SECTION.editables]
    base_layout = WIZARD_DEPLOYMENT_SECTION.layout if isinstance(WIZARD_DEPLOYMENT_SECTION.layout, list) else []
    layout = materialize_wildcard_layout(list(base_layout), deployment_index)

    return FormSection(
        section_id=WIZARD_DEPLOYMENT_SECTION.section_id,
        title=WIZARD_DEPLOYMENT_SECTION.title,
        icon=WIZARD_DEPLOYMENT_SECTION.icon,
        description=WIZARD_DEPLOYMENT_SECTION.description,
        editables=editables,
        layout=layout,
    )


# The authorization-wall service OWNS its config section: it is built by
# AuthorizationWallProvider.config_form_section() and merely re-exported here under the
# familiar name, so flows.py, EDIT_SECTIONS and tests keep referring to it.
AUTH_WALL_CONFIG_SECTION = _with_service_help(
    get_service(ServiceType.AUTHORIZATION_WALL).config_form_section(ConfigLayer.PROJECT), ServiceType.AUTHORIZATION_WALL
)

# sleep-mode owns its project-level config section (SleepModeService.config_form_section),
# re-exported here so the derived SERVICE_CONFIG_SECTIONS picks it up by config_section_id.
SLEEP_MODE_CONFIG_SECTION = _with_service_help(
    get_service(ServiceType.SLEEP_MODE).config_form_section(ConfigLayer.PROJECT), ServiceType.SLEEP_MODE
)

# postgresql-database owns its project-level schema-list section
# (PostgresqlDatabaseService.config_form_section), re-exported so the derived
# SERVICE_CONFIG_SECTIONS picks it up by config_section_id.
POSTGRESQL_SCHEMAS_SECTION = _with_service_help(
    get_service(ServiceType.POSTGRESQL_DATABASE).config_form_section(ConfigLayer.PROJECT),
    ServiceType.POSTGRESQL_DATABASE,
)

# invite owns its project-level config section (InviteService.config_form_section),
# re-exported here so the derived SERVICE_CONFIG_SECTIONS picks it up by config_section_id.
INVITE_CONFIG_SECTION = _with_service_help(
    get_service(ServiceType.INVITE).config_form_section(ConfigLayer.PROJECT), ServiceType.INVITE
)

# cross-domain-access owns its project-level config section
# (CrossDomainAccessService.config_form_section), re-exported here so the derived
# SERVICE_CONFIG_SECTIONS picks it up by config_section_id.
CROSS_DOMAIN_CONFIG_SECTION = _with_service_help(
    get_service(ServiceType.CROSS_DOMAIN_ACCESS).config_form_section(ConfigLayer.PROJECT),
    ServiceType.CROSS_DOMAIN_ACCESS,
)

# redis and minio-storage own project-level settings; their sections are built by the services
# and re-exported here so the derived SERVICE_CONFIG_SECTIONS picks them up by
# config_section_id.
REDIS_CONFIG_SECTION = _with_service_help(
    get_service(ServiceType.REDIS).config_form_section(ConfigLayer.PROJECT), ServiceType.REDIS
)
MINIO_CONFIG_SECTION = _with_service_help(
    get_service(ServiceType.MINIO_STORAGE).config_form_section(ConfigLayer.PROJECT), ServiceType.MINIO_STORAGE
)
SEAWEEDFS_CONFIG_SECTION = _with_service_help(
    get_service(ServiceType.SEAWEEDFS_STORAGE).config_form_section(ConfigLayer.PROJECT),
    ServiceType.SEAWEEDFS_STORAGE,
)
SEND_EMAIL_CONFIG_SECTION = _with_service_help(
    get_service(ServiceType.SEND_EMAIL).config_form_section(ConfigLayer.PROJECT), ServiceType.SEND_EMAIL
)

# Owned by ImageRegistriesService.config_form_section; re-exported so the derived
# SERVICE_CONFIG_SECTIONS picks it up by config_section_id.
IMAGE_REGISTRIES_CONFIG_SECTION = _with_service_help(
    get_service(ServiceType.IMAGE_REGISTRIES).config_form_section(ConfigLayer.PROJECT),
    ServiceType.IMAGE_REGISTRIES,
)

# Per-service config sections indexed by section_id, so the four service dicts are DERIVED
# from the provider registry (config_section_id) instead of hand-synced. Adding a service's
# config section means defining it here and declaring config_section_id on its provider.
_CONFIG_SECTIONS_BY_ID: dict[str, FormSection] = {
    section.section_id: section
    for section in (
        KEYCLOAK_CONFIG_SECTION,
        POSTGRESQL_CONFIG_SECTION,
        POSTGRESQL_SCHEMAS_SECTION,
        AUTH_WALL_CONFIG_SECTION,
        SLEEP_MODE_CONFIG_SECTION,
        INVITE_CONFIG_SECTION,
        CROSS_DOMAIN_CONFIG_SECTION,
        REDIS_CONFIG_SECTION,
        MINIO_CONFIG_SECTION,
        SEAWEEDFS_CONFIG_SECTION,
        SEND_EMAIL_CONFIG_SECTION,
        IMAGE_REGISTRIES_CONFIG_SECTION,
    )
}

# service name -> config FormSection, derived by iterating the provider registry.
SERVICE_CONFIG_SECTIONS: dict[str, FormSection] = {
    service_type.value: _CONFIG_SECTIONS_BY_ID[provider.config_section_id]
    for service_type in ServiceType
    if (provider := get_service(service_type)).config_section_id in _CONFIG_SECTIONS_BY_ID
}

IDENTITY_EDIT_SECTION = FormSection(
    section_id="identity-edit",
    title="Projectgegevens bewerken",
    icon="document-blanco",
    description="Wijzig de weergavenaam, projectomschrijving en broncodelinks",
    enforcer=UniqueSourceCodeUrlEnforcer(),
    editables=[DISPLAY_NAME, DESCRIPTION, SOURCE_CODE],
    layout=["display-name", "description", Sequence(field_name="source-code")],
    post_save_action="save_only",
)

COMPONENTS_EDIT_SECTION = FormSection(
    section_id="components-edit",
    title="Components beheren",
    icon="puzzel",
    description="Wijzig de applicatiecomponenten",
    enforcer=ComponentServicesEnforcer(),
    editables=COMPONENTS_SECTION.editables,
    layout=COMPONENTS_SECTION.layout,
    post_save_action="process_project",
)


def _strip_removed_services_from_components(
    project_data: dict[str, Any],
    _wizard_data: dict[str, Any],
) -> None:
    """Remove services from components that are no longer in the project services list.

    Removing a service from the root ``services`` list has to update the component-level
    ``services`` lists too, or the YAML goes inconsistent and the service-removal detection in
    ``cleanup_removed_services_from_yaml_change``, which checks component-level usage, never
    fires.

    Except for a service that declares ``component_selection_follows_config``: there the
    reference stays, so a ``validate_project`` guard still sees it. See
    features/image-registries.md, "De weg terug is geen stille weg".
    """
    project_services = set(_extract_services(project_data))
    for comp in project_data.get("components", []):
        if not isinstance(comp, dict):
            continue
        comp_services = comp.get("services")
        if not isinstance(comp_services, list):
            continue
        # The canonical helper, which resolves the component ``{reference: X, config: Y}``
        # two-key record too; a local reader returns None for it and strips a
        # config-carrying entry out as "not a project service".
        comp["services"] = [
            svc
            for svc in comp_services
            if service_entry_name(svc) in project_services or _selection_follows_config(service_entry_name(svc))
        ]


def _selection_follows_config(service_name: str | None) -> bool:
    """Whether this service carries its own component entry, so the value IS the selection."""
    if service_name is None:
        return False
    try:
        return get_service(ServiceType(service_name)).component_selection_follows_config
    except ValueError:
        return False


# The same component-reconciliation hook on the create-wizard services step. Wired here and
# not in the constructor at the top of the file, because the helper is declared below
# SERVICES_SECTION. Without it, deselecting a project service in the create wizard leaves
# orphaned component-level service config until the components step is submitted again.
SERVICES_SECTION.post_merge = _strip_removed_services_from_components


SERVICES_EDIT_SECTION = FormSection(
    section_id="services-edit",
    title="Services beheren",
    icon="applicatie",
    description="Voeg services toe aan je project",
    editables=[SERVICES],
    layout=["services"],
    post_save_action="process_project",
    post_merge=_strip_removed_services_from_components,
)


def _component_services_visible(data: dict[str, Any]) -> bool:
    """Whether the per-component picker has anything to offer for the selected services.

    Asked of the provider the picker itself renders from, so the step appears exactly when
    there is a box to tick.
    """
    return bool(FilteredServiceOptionsProvider(_extract_services(data)).get_options())


def build_component_services_section(component_count: int) -> FormSection:
    """The services-modal step that ticks the project's services per existing component.

    Per component: the selection plus the fields and notices those services hook into the
    component form, so a ticked service shows its configuration right away. Indexed per
    component (``components[N]/...``) rather than one sequence over ``components``: a bare
    ``components`` editable owns the whole list, and this step carries only part of it.
    """
    from opi.forms.editables.reindex import materialize_wildcard_visualizer

    ticked = [
        service
        for service in _component_contributors()
        if offers_component_checkbox(service) and service.definition.kind is not ServiceKind.SYSTEM
    ]
    per_component = [
        dataclasses.replace(COMPONENT_NAME, readonly=True),
        dataclasses.replace(COMPONENT_SERVICES, description="Vink aan welke services dit component gebruikt."),
        *(vis for service in ticked for vis in service.config_component_visualizers()),
        *component_service_notices(),
    ]
    child_layout = [
        Fieldset(legend="Component", children=["name", "services"]),
        *_service_component_notices(),
        *_service_component_layouts(contributors=ticked),
    ]
    editables: list[EditableVisualizer] = []
    layout: list[LayoutElement | str] = []
    for index in range(component_count):
        editables.extend(materialize_wildcard_visualizer(vis, index) for vis in per_component)
        layout.extend(_prefix_layout_children(child_layout, f"components[{index}]"))

    return FormSection(
        section_id="component-services",
        title="Componenten",
        icon="puzzel",
        description="Kies per component welke services het gebruikt",
        visible=_component_services_visible,
        editables=editables,
        layout=layout,
        post_save_action="process_project",
    )


# The sections available for detail-page editing: the edit-specific ones and the config
# sections.
EDIT_SECTIONS: dict[str, FormSection] = {
    "identity-edit": IDENTITY_EDIT_SECTION,
    "team-edit": TEAM_SECTION,
    "components-edit": COMPONENTS_EDIT_SECTION,
    "services-edit": SERVICES_EDIT_SECTION,
    # Per-service config sections, derived from the registry (keyed by section_id).
    **{section.section_id: section for section in SERVICE_CONFIG_SECTIONS.values()},
}


def build_domain_section(deployment_index: int, *, edit_mode: bool = False) -> FormSection:
    """The "Webadres" section for one deployment.

    Delegates to the service, which owns the fields, their display and the step they sit in.
    In edit mode the section triggers a project reprocess on save; in create mode the wizard
    handles the submission as a whole.
    """
    return get_service(ServiceType.PUBLISH_ON_WEB).deployment_form_section(deployment_index, edit_mode=edit_mode)


def _prefix_layout_children(items: list, prefix: str) -> list:
    """Prefix relative paths in a layout with an absolute path prefix.

    Turns ``"name"`` into ``"components[0]/name"`` when *prefix* is
    ``"components[0]"``.  Recurses into Fieldset and Sequence children.
    """
    result: list = []
    for item in items:
        if isinstance(item, str):
            result.append(f"{prefix}/{item}")
        elif isinstance(item, Fieldset):
            replaced = dataclasses.replace(item, children=_prefix_layout_children(list(item.children), prefix))
            if replaced.depends_on:
                replaced = dataclasses.replace(replaced, depends_on=f"{prefix}/{replaced.depends_on}")
            result.append(replaced)
        elif isinstance(item, Sequence):
            child_layout = item.child_layout
            if isinstance(child_layout, list):
                child_layout = _prefix_layout_children(child_layout, prefix)
            result.append(
                dataclasses.replace(
                    item,
                    field_name=f"{prefix}/{item.field_name}" if item.field_name else item.field_name,
                    child_layout=child_layout,
                )
            )
        elif hasattr(item, "children"):
            # Every other node that carries children, such as the Div of a slot. Going by
            # TYPE leaves those children unprefixed, and then a field in a modal looks in the
            # root of the project file instead of in this component and stays empty.
            result.append(dataclasses.replace(item, children=_prefix_layout_children(list(item.children), prefix)))
        else:
            result.append(item)
    return result


def build_component_edit_section(component_index: int, is_new: bool = False) -> FormSection:
    """Build a component edit section targeting a specific component.

    Extracts child editables from COMPONENTS_SEQUENCE, materialises
    ``[*]`` wildcards to ``[component_index]``, and prefixes layout
    paths so the form reads/writes to the correct component slot.

    When *is_new* is True, the name field is made editable despite
    the modal wizard running in edit_mode (same pattern as add-deployment).
    """
    from opi.forms.editables.reindex import materialize_wildcard_visualizer

    editables = [materialize_wildcard_visualizer(e, component_index) for e in (COMPONENTS_SEQUENCE.children or [])]

    if is_new:
        for i, vis in enumerate(editables):
            if vis.editable.yaml_path.endswith("/name"):
                editables[i] = dataclasses.replace(vis, readonly_on_edit=False)
                break

    child_layout: list = []
    section_layout = COMPONENTS_SECTION.layout
    if isinstance(section_layout, list) and section_layout:
        first_element = section_layout[0]
        if isinstance(first_element, Sequence):
            raw = first_element.child_layout
            if isinstance(raw, list):
                child_layout = list(raw)

    prefix = f"components[{component_index}]"
    layout = _prefix_layout_children(child_layout, prefix)

    title = "Component toevoegen" if is_new else "Component bewerken"
    description = "Configureer het nieuwe component" if is_new else "Wijzig de instellingen van dit component"

    return FormSection(
        section_id=f"component-edit-{component_index}",
        title=title,
        icon="puzzel",
        description=description,
        enforcer=ComponentServicesEnforcer(),
        editables=editables,
        layout=layout,
        post_save_action="process_project",
    )


def build_component_deployment_select_section(component_index: int) -> FormSection:
    """Build a section for selecting which deployments receive the new component.

    Shows a checkbox group with all deployment names (all checked by default).
    The ``post_merge`` hook distributes the component reference to each
    selected deployment using ``ListDistributor``.
    """
    from opi.forms.editables.distributors import ListDistributor

    target_deployments_editable = Editable(
        yaml_path="_target_deployments",
        transient=True,
        values_provider="DeploymentSelectOptionsProvider",
    )
    target_deployments_vis = EditableVisualizer(
        editable=target_deployments_editable,
        widget=WidgetType.CHECKBOX_GROUP,
        label="Deployments",
        description="Selecteer de deployments waaraan dit component wordt toegevoegd.",
    )

    distributor = ListDistributor(
        source_key="_component_refs",
        target_path="deployments",
        match_field="name",
        merge_field="components",
    )

    def post_merge(project_data: dict[str, Any], wizard_data: dict[str, Any]) -> None:
        """Build component references and distribute to selected deployments."""
        selected = wizard_data.get("_target_deployments", [])
        if not isinstance(selected, list) or not selected:
            return

        components = project_data.get("components", [])
        if component_index >= len(components):
            return
        component = components[component_index]
        comp_name = component.get("name")
        # What an image means here is not settled; see
        # features/component-image-field-clarification.md.
        comp_image = component.get("image")
        if not comp_name:
            return

        ref: dict[str, Any] = {"reference": comp_name}
        if comp_image:
            ref["image"] = comp_image

        wizard_data["_component_refs"] = [{"name": dep_name, "components": [ref.copy()]} for dep_name in selected]
        distributor(project_data, wizard_data)

    return FormSection(
        section_id="component-deployment-select",
        title="Deployments",
        icon="raket",
        description="Kies in welke deployments dit component wordt opgenomen.",
        editables=[target_deployments_vis],
        layout=["_target_deployments"],
        post_merge=post_merge,
    )


def build_deployment_edit_section(
    deployment_index: int,
    component_count: int | None = None,
    *,
    include_environment: bool = True,
) -> FormSection:
    """Build a deployment edit section for editing component images and env vars.

    Takes the DEPLOYMENT_COMPONENTS_SEQ visualizer and replaces the ``deployments[*]`` segment
    with the concrete deployment index, keeping ``components[*]`` as a sequence wildcard so
    the items stay iterable.

    ``component_count`` is the number of project-level components, and caps the sequence: a
    deployment cannot have more components than are defined. With ``include_environment``
    False the environment is omitted, which is what the add flow needs: it asks for it in its
    own info step.
    """
    from opi.forms.editables.reindex import replace_segment_visualizer

    old_seg = "deployments[*]"
    new_seg = f"deployments[{deployment_index}]"

    ref_vis = replace_segment_visualizer(DEPLOYMENT_COMP_REFERENCE, old_seg, new_seg)
    image_vis = replace_segment_visualizer(DEPLOYMENT_COMP_IMAGE, old_seg, new_seg)
    # The deployment-component fields the services own, instead of this function naming them
    # one by one.
    service_vis = [
        replace_segment_visualizer(vis, old_seg, new_seg) for vis in deployment_component_service_visualizers()
    ]
    attach_vis = replace_segment_visualizer(DEPLOYMENT_COMP_ATTACHMENT_USE_SEQUENCE, old_seg, new_seg)

    seq_vis = replace_segment_visualizer(DEPLOYMENT_COMPONENTS_SEQ, old_seg, new_seg)

    if component_count is not None:
        seq_ed = dataclasses.replace(seq_vis.editable, max_items=component_count)
        seq_vis = dataclasses.replace(seq_vis, editable=seq_ed)

    seq_vis = dataclasses.replace(seq_vis, children=[ref_vis, image_vis, *service_vis, attach_vis])

    environment_vis = [replace_segment_visualizer(DEPLOYMENT_ENVIRONMENT, old_seg, new_seg)]
    environment_layout: list[LayoutElement | str] = [f"deployments[{deployment_index}]/environment"]
    if not include_environment:
        environment_vis, environment_layout = [], []

    # The fields the services own on the deployment itself, above the components they apply to.
    deployment_vis = [replace_segment_visualizer(vis, old_seg, new_seg) for vis in deployment_service_visualizers()]

    return FormSection(
        section_id=f"deployment-edit-{deployment_index}",
        title="Deployment bewerken",
        icon="server",
        description="Wijzig de omgeving, container images en omgevingsvariabelen per component",
        enforcer=UniqueReferencesEnforcer(),
        editables=[*environment_vis, *deployment_vis, seq_vis],
        layout=[
            *environment_layout,
            *_service_deployment_layouts(deployment_index),
            Sequence(
                field_name=f"deployments[{deployment_index}]/components",
                child_layout=[
                    "reference",
                    "image",
                    *_service_deployment_component_layouts(),
                    Sequence(field_name="services/attachments/config"),
                ],
            ),
        ],
        post_save_action="process_project",
    )


def build_domain_cert_section(deployment_index: int) -> FormSection:
    """Per-component TLS-mode step for the domain wizard (modal-edit-domain).

    Lists the deployment's components (reference read-only, no add/remove) with a
    per-component TLS-mode override (erven/standard/passthrough/provided) and, for
    'provided', a certificate-attachment picker. Saves to
    deployments[N].components[*].publish-on-web.config.
    """
    from opi.forms.editables.reindex import replace_segment_visualizer

    old_seg = "deployments[*]"
    new_seg = f"deployments[{deployment_index}]"
    seq_vis = replace_segment_visualizer(DEPLOYMENT_CERT_COMPONENTS_SEQ, old_seg, new_seg)

    return FormSection(
        section_id=f"domain-cert-{deployment_index}",
        title="Certificaten per component",
        icon="sleutel",
        description="Kies per component hoe het TLS-certificaat geregeld wordt",
        editables=[seq_vis],
        layout=[
            Sequence(
                field_name=f"deployments[{deployment_index}]/components",
                child_layout=[
                    "reference",
                    Fieldset(
                        legend="Certificaat",
                        children=[
                            "services/publish-on-web/config/tls",
                            "services/publish-on-web/config/attachment",
                        ],
                    ),
                ],
            ),
        ],
        post_save_action="process_project",
    )


def _backup_summary(data: dict[str, Any]) -> list[SummaryItem]:
    """Build review summary for backup wizard."""
    dep = data.get("deployment_name", "-")
    types = data.get("resource_types", [])
    if isinstance(types, str):
        types = [types]
    types_str = ", ".join(str(t).upper() for t in types) if types else "alle"
    return [("Deployment", str(dep)), ("Resource types", types_str)]


def _restore_select_summary(data: dict[str, Any]) -> list[SummaryItem]:
    """Build review summary for backup run selection."""
    run_id = data.get("backup_run_id", "-")
    return [("Backup run", str(run_id))]


def _restore_target_summary(data: dict[str, Any]) -> list[SummaryItem]:
    """Build review summary for restore target selection."""
    restore_mode = data.get("restore_mode", RestoreMode.EXISTING.value)
    if restore_mode == RestoreMode.NEW.value:
        return [("Modus", "Nieuwe deployment")]
    target = data.get("target_deployment", "-")
    return [("Doel deployment", str(target))]


BACKUP_SELECT_SECTION = FormSection(
    section_id="backup-select",
    title="Backup configuratie",
    icon="database",
    description="Selecteer een deployment en welke resources je wilt back-uppen",
    editables=[BACKUP_DEPLOYMENT_NAME, BACKUP_RESOURCE_TYPES],
    layout=["deployment_name", "resource_types"],
    post_save_action="trigger_backup",
    summary_fn=_backup_summary,
)

RESTORE_SELECT_SECTION = FormSection(
    section_id="restore-select",
    title="Backup selecteren",
    icon="database",
    description="Selecteer een backup run om te herstellen",
    editables=[],
    layout=[TemplatePartial(template="wizard/partials/restore_select_backup.html.j2")],
    summary_fn=_restore_select_summary,
)

RESTORE_TARGET_SECTION = FormSection(
    section_id="restore-target",
    title="Doel selecteren",
    icon="applicatie",
    description="Kies waar de backup naartoe hersteld moet worden",
    editables=[],
    layout=[TemplatePartial(template="wizard/partials/restore_select_target.html.j2")],
    post_save_action="trigger_restore",
    summary_fn=_restore_target_summary,
)

# The attachments service owns its "Bijlagen" upload section (built by
# AttachmentsService.config_form_section, including the hidden read-only services carrier);
# re-exported here so flows and tests keep referring to it.
ATTACHMENTS_SECTION = _with_service_help(
    get_service(ServiceType.ATTACHMENTS).config_form_section(ConfigLayer.PROJECT), ServiceType.ATTACHMENTS
)


def _new_deployment_summary(data: dict[str, Any], deployment_index: int = 0) -> list[SummaryItem]:
    """Build review summary for new deployment configuration."""
    deployments = data.get("deployments", [])
    name = deployments[deployment_index].get("name", "-") if deployment_index < len(deployments) else "-"
    items: list[SummaryItem] = [("Deployment", str(name))]
    if "config_source" in data:
        items.append(("Config overnemen van", str(data["config_source"]) or "Geen (lege deployment)"))
    return items


def _materialize_new_deployment_fields(
    deployment_index: int,
    visualizers: list,
) -> list:
    """Materialize deployment[*] visualizers to a concrete deployment index.

    Shared helper used by both the restore-new-deployment section and the
    add-deployment wizard.
    """
    from opi.forms.editables.reindex import materialize_wildcard_visualizer

    return [materialize_wildcard_visualizer(vis, deployment_index) for vis in visualizers]


# The base set of visualizers for creating a new deployment (info + domain).
_NEW_DEPLOYMENT_INFO_VISUALIZERS = [DEPLOYMENT_NAME, DEPLOYMENT_ENVIRONMENT, DEPLOYMENT_CLONE_FROM]


def _restore_new_visible(data: dict[str, Any]) -> bool:
    return data.get("restore_mode") == "new"


def build_restore_new_deployment_sections(deployment_index: int = 0) -> list[FormSection]:
    """Build sections for the restore-to-new-deployment flow.

    Reuses the add-deployment builders (info, components, domain). The clone-from field is
    replaced by the config source: the backup is always the data source, so the choice here is
    which deployment's configuration the new one inherits. Every section is visible only while
    ``restore_mode == "new"``.

    ``deployment_index`` is the index of the new deployment slot, set at init time to
    ``len(deployments)`` so it targets an empty slot and not an existing deployment.
    """
    base_info = build_deployment_add_info_section(deployment_index, include_clone_from=False)
    info = dataclasses.replace(
        base_info,
        description="Kies een naam en van welke deployment de config wordt overgenomen",
        editables=[*base_info.editables, RESTORE_CONFIG_SOURCE],
        layout=[*base_info.layout, RESTORE_CONFIG_SOURCE.editable.yaml_path],
    )
    components = build_deployment_add_components_section(deployment_index)
    domain = build_deployment_add_domain_section(deployment_index)

    return [
        dataclasses.replace(info, visible=_restore_new_visible),
        dataclasses.replace(components, visible=_restore_new_visible),
        dataclasses.replace(domain, visible=_restore_new_visible),
    ]


def build_deployment_add_info_section(
    deployment_index: int,
    *,
    include_clone_from: bool = True,
) -> FormSection:
    """Build the info section for adding a new deployment.

    Overrides readonly_on_edit on the name visualizer, so the name field is editable even
    though the modal wizard runs with edit_mode=True. With ``include_clone_from`` False the
    clone-from field is omitted, which is what the restore flow needs: its source is already
    selected.
    """
    visualizers = _NEW_DEPLOYMENT_INFO_VISUALIZERS if include_clone_from else [DEPLOYMENT_NAME, DEPLOYMENT_ENVIRONMENT]
    editables = _materialize_new_deployment_fields(deployment_index, visualizers)

    # The name visualizer carries readonly_on_edit=True, which an add flow overrides.
    name_vis = editables[0]
    editables[0] = dataclasses.replace(name_vis, readonly_on_edit=False)

    layout: list[LayoutElement | str] = [
        f"deployments[{deployment_index}]/name",
        f"deployments[{deployment_index}]/environment",
    ]
    if include_clone_from:
        layout.append(f"deployments[{deployment_index}]/clone-from")

    return FormSection(
        section_id=f"add-deployment-info-{deployment_index}",
        title="Deployment informatie",
        icon="server",
        description="Kies een naam en optioneel een bron-deployment om van te klonen"
        if include_clone_from
        else "Kies een naam voor de nieuwe deployment",
        enforcer=UniqueDeploymentNameEnforcer(deployment_index=deployment_index),
        editables=editables,
        layout=layout,
        summary_fn=lambda data, idx=deployment_index: _new_deployment_summary(data, idx),
    )


def build_deployment_add_components_section(
    deployment_index: int,
    component_count: int | None = None,
) -> FormSection:
    """Build the components section for adding a new deployment.

    Reuses the same logic as build_deployment_edit_section.
    """
    section = build_deployment_edit_section(
        deployment_index, component_count=component_count, include_environment=False
    )
    return dataclasses.replace(
        section,
        section_id=f"add-deployment-components-{deployment_index}",
        title="Components",
        description="Selecteer de components en container images voor deze deployment",
    )


def build_deployment_add_domain_section(deployment_index: int) -> FormSection:
    """Build the domain section for adding a new deployment.

    Reuses build_domain_section which already has the full DOMAIN_SECTION
    with URL preview, info partial, root-component, and DomainConfigEnforcer.
    """
    return build_domain_section(deployment_index, edit_mode=True)


def _apply_approval_to_project(
    project_data: dict[str, Any],
    wizard_data: dict[str, Any],
) -> None:
    """Apply the submitted approval verdicts back onto the project (catalog-driven).

    Delegates to the generic approver interface, which routes each item to the service
    spec that owns it (``record``) instead of a hard-coded domain/subdomain switch.
    """
    from opi.services.approvals import apply_approval_verdicts

    items = wizard_data.get("_approval_items", [])
    if not items:
        return
    admin_email = wizard_data.get("_admin_email", "admin")
    apply_approval_verdicts(project_data, items, admin_email)


def build_domain_approval_section() -> FormSection:
    """Build the admin approval section: every approval a service declares.

    Uses the same pattern as backup/restore: no editables, a TemplatePartial
    for the UI, and raw form data stored directly. The post_merge callback
    maps the submitted data back to the project YAML.
    """
    return FormSection(
        section_id="domain-approval",
        title="Goedkeuring van aanvragen",
        icon="vinkje",
        description="Keur de aanvragen van dit project goed of af",
        editables=[],
        layout=[TemplatePartial(template="wizard/partials/approval_items.html.j2")],
        post_save_action="process_project",
        post_merge=_apply_approval_to_project,
    )


def build_backup_schedule_section(deployment_index: int) -> FormSection:
    """Build a backup schedule section targeting a specific deployment.

    Materializes deployment[*] to the concrete deployment index for the
    backup schedule SELECT field.
    """
    from opi.forms.editables.reindex import materialize_wildcard_visualizer

    # The transient fields are processed BEFORE the main schedule field, so
    # RRuleFrequencyConverter.write() can read time, day and monthday from the result dict
    # while building the combined RRULE. The `layout` list below sets the display order.
    editables = [
        materialize_wildcard_visualizer(DEPLOYMENT_BACKUP_SCHEDULE_TIME, deployment_index),
        materialize_wildcard_visualizer(DEPLOYMENT_BACKUP_SCHEDULE_DAY, deployment_index),
        materialize_wildcard_visualizer(DEPLOYMENT_BACKUP_SCHEDULE_MONTHDAY, deployment_index),
        materialize_wildcard_visualizer(DEPLOYMENT_BACKUP_RESOURCE_TYPES, deployment_index),
        materialize_wildcard_visualizer(DEPLOYMENT_BACKUP_SCHEDULE, deployment_index),
        PROJECT_BACKUP_OFFSITE,
    ]

    def _has_backupable_services(yaml_data: dict[str, Any], idx: int = deployment_index) -> bool:
        from opi.services.project_file_handler import create_project_file_handler

        deployments = yaml_data.get("deployments", [])
        if not isinstance(deployments, list) or idx >= len(deployments):
            return True
        dep = deployments[idx]
        dep_name = dep.get("name", "") if isinstance(dep, dict) else ""
        if not dep_name:
            return True
        pfh = create_project_file_handler()
        return bool(pfh.get_deployment_backup_labels(yaml_data, dep_name))

    async def _notify_backup_scheduler(request: Request) -> None:
        scheduler = getattr(request.app.state, "backup_scheduler", None)
        if scheduler:
            await scheduler.trigger_check()

    return FormSection(
        section_id=f"backup-schedule-{deployment_index}",
        title="Backup schema instellen",
        icon="database",
        description="Configureer automatische backups voor deze deployment. Tijden zijn een indicatie.",
        editables=editables,
        layout=[
            f"deployments[{deployment_index}]/backup/schedule",
            f"deployments[{deployment_index}]/backup/schedule:time",
            f"deployments[{deployment_index}]/backup/schedule:day",
            f"deployments[{deployment_index}]/backup/schedule:monthday",
            f"deployments[{deployment_index}]/backup/resource_types",
            "backup/offsite",
        ],
        guard=_has_backupable_services,
        guard_message="Deze deployment gebruikt geen services die geback-upt kunnen worden.",
        post_save_action="save_only",
        after_save=_notify_backup_scheduler,
    )


ALL_SECTIONS: list[FormSection] = [
    IDENTITY_SECTION,
    SERVICES_SECTION,
    KEYCLOAK_CONFIG_SECTION,
    POSTGRESQL_CONFIG_SECTION,
    POSTGRESQL_SCHEMAS_SECTION,
    AUTH_WALL_CONFIG_SECTION,
    TEAM_SECTION,
    COMPONENTS_SECTION,
    DOMAIN_SECTION,
    WIZARD_DEPLOYMENT_SECTION,
    DEPLOYMENTS_SECTION,
    CONFIG_DISPLAY_SECTION,
]
