"""
Centralized service handling adapter for OPI.

This module provides a consistent interface for handling services across
the entire application, from form submission to project processing.
"""

import logging
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar

from pydantic import ValidationError

from opi.forms.buttons import check_button_variant
from opi.services.config_lists import find_patchable_list
from opi.services.services_enums import CleanupStrategy, ServiceKind, ServiceType

if TYPE_CHECKING:
    from opi.services.catalog.base import ConfigLayer

logger = logging.getLogger(__name__)


class ServiceValidationError(ValueError):
    """Raised for user-facing service validation failures."""


@dataclass
class DeploymentAction:
    """A deployment-level action button a service contributes to the UI.

    ``section-deployment-actions.html.j2`` renders one button per action. This is the
    generic hook so a service (sleep-mode's wake/sleep toggle, the database console,
    the job runner) owns its own button instead of the template deriving the condition
    itself.

    An action either POSTs (``endpoint``) or opens the shared modal shell on a fragment
    URL (``modal_endpoint`` + ``modal_title``) -- exactly one of the two.
    """

    label: str
    icon: str
    #: LOTC button variant: "primary" | "secondary" | "warning" | "subtle" | ...
    #: The template puts it straight into ``type``, and the component skips a word it does
    #: not know quietly; see ``check_button_variant`` in __post_init__.
    kind: str
    #: Web-route path the POST targets (CSRF handled by the template).
    endpoint: str | None = None
    #: Web-route path whose HTML is loaded into the shared edit-modal shell.
    modal_endpoint: str | None = None
    #: Heading for that modal; required with ``modal_endpoint``.
    modal_title: str | None = None
    #: Optional confirm dialog text; None means no confirmation.
    confirm_message: str | None = None
    #: Whether the button should render for this deployment.
    visible: bool = True

    def __post_init__(self) -> None:
        check_button_variant(self.kind, f"DeploymentAction '{self.label}'")
        if bool(self.endpoint) == bool(self.modal_endpoint):
            raise ValueError(f"DeploymentAction '{self.label}' needs exactly one of endpoint / modal_endpoint")
        if self.modal_endpoint and not self.modal_title:
            raise ValueError(f"DeploymentAction '{self.label}' has a modal_endpoint but no modal_title")


#: A service's action provider: given (project_data, deployment_name) it returns the
#: deployment-level buttons that service wants shown. Kept as a plain callable so
#: services.py stays free of forms/web imports.
ActionsProvider = Callable[[dict[str, Any], str], list[DeploymentAction]]


def deployment_index(project_data: dict[str, Any], deployment_name: str) -> int | None:
    deployments = project_data.get("deployments") or []
    return next(
        (i for i, d in enumerate(deployments) if isinstance(d, dict) and d.get("name") == deployment_name),
        None,
    )


def deployment_modal_action(
    project_data: dict[str, Any],
    deployment_name: str,
    *,
    service: ServiceType,
    modal_prefix: str,
    label: str,
    icon: str,
) -> DeploymentAction | None:
    """The button that loads ``modal-wizard/<modal_prefix><index>`` into the shared modal, or
    None when the project does not use ``service`` or does not know the deployment."""
    names = [service_entry_name(entry) for entry in project_data.get("services") or []]
    if service.value not in names:
        return None
    index = deployment_index(project_data, deployment_name)
    if index is None:
        return None
    return DeploymentAction(
        label=label,
        icon=icon,
        kind="secondary",
        modal_endpoint=f"/projects/{project_data.get('name', '')}/modal-wizard/{modal_prefix}{index}",
        modal_title=f"{label} - {deployment_name}",
    )


def service_entry_name(entry: Any) -> str | None:  # noqa: ANN401  # a project-file value
    """Return the service name from a ``services``-list entry, format-agnostic.

    Handles every form a services list may hold (RC-5 A):
    - bare string: ``"publish-on-web"``
    - new record (project): ``{"name": "keycloak", "config": {...}}``
    - new record (component reference): ``{"reference": "keycloak", "config": ...}``
    - legacy single-key dict: ``{"keycloak": {"config": {...}}}``

    Returns None for an unrecognisable entry. The ``name``/``reference`` keys take
    precedence, so a two-key record is handled where the legacy single-key logic
    (``next(iter(dict))``) would break.
    """
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        name = entry.get("name") or entry.get("reference")
        if name is not None:
            return name
        # Legacy: the service name is the sole key (excluding record metadata).
        keys = [key for key in entry if key not in ("config", "schema-version")]
        if len(keys) == 1:
            return keys[0]
    return None


def service_entry_schema_version(entry: Any) -> str | None:  # noqa: ANN401  # a project-file value
    """Return the ``schema-version`` stamped on a service entry, or None.

    The version is a sibling of ``config`` on the entry record
    (``{"name": "keycloak", "config": {...}, "schema-version": "2.0"}``). It tells
    the provider which config version the stored block is at, so ``validate_config``
    can migrate it forward before validating. None means the entry predates
    versioning (treated as the service's current version).
    """
    if isinstance(entry, dict):
        version = entry.get("schema-version")
        if version is not None:
            return str(version)
    return None


def service_entry_type(entry: Any) -> str | None:  # noqa: ANN401  # a project-file value
    """Return the ``type`` of a service entry, format-agnostic (None if none).

    ``type`` marks a service as externally provided (e.g. keycloak ``type: external``)
    and sits next to ``config``, not inside it. New record: on the entry itself. Legacy
    ``{X: {type: ..., config: ...}}``: inside the name-keyed body, which is why this
    cannot simply read the top level the way ``service_entry_schema_version`` does.
    """
    if not isinstance(entry, dict):
        return None
    if "name" in entry or "reference" in entry:
        value = entry.get("type")
        return str(value) if value is not None else None
    name = service_entry_name(entry)
    body = entry.get(name) if name is not None else None
    if isinstance(body, dict) and body.get("type") is not None:
        return str(body["type"])
    return None


def service_entry_body(entry: Any, name: str | None = None) -> Any:  # noqa: ANN401  # a project-file value
    """Return the config-carrying sub-dict of a service entry, format-agnostic.

    New record (``{name/reference: X, config: ...}``) carries ``config`` and its
    siblings on the entry itself, so the body IS the entry. Legacy
    ``{X: {config: ...}}`` carries them under the service-name key.

    The returned dict is the live sub-dict, not a copy: writing to it writes to the
    entry, in whichever form that entry happens to use. That is what lets a caller
    merge into an entry without first knowing its shape. *name* is accepted as a
    hint; when omitted it is derived with ``service_entry_name``.
    """
    if not isinstance(entry, dict):
        return None
    if "name" in entry or "reference" in entry:
        return entry
    key = name if name is not None else service_entry_name(entry)
    return entry.get(key) if key is not None else None


def service_entry_config(entry: Any) -> Any:  # noqa: ANN401  # a project-file value
    """Return the ``config`` of a service entry, format-agnostic (None if none).

    New record: the ``config`` field on the entry. Legacy ``{X: {config: ...}}``: the
    ``config`` under the name key, or -- for services whose legacy value carries the
    config inline without a ``config`` wrapper (e.g. metrics-scraper
    ``{metrics-scraper: {port, path}}``) -- that inline body itself.
    """
    if not isinstance(entry, dict):
        return None
    if "name" in entry or "reference" in entry:
        return entry.get("config")
    name = service_entry_name(entry)
    body = entry.get(name) if name is not None else None
    if isinstance(body, dict):
        return body.get("config", body) if "config" in body else body
    return body


def service_entry_data(entry: Any) -> Any:  # noqa: ANN401  # a project-file value
    """Return the ``data`` of a service entry, format-agnostic (None if none).

    The DEFINE-side counterpart of :func:`service_entry_config`. A definition (today:
    the attachments catalog) sits under ``data`` rather than ``config``, because it is
    not configuration of a use -- it is the thing being used. Both entry shapes are
    handled: the record form (``{"name": "attachments", "data": [...]}``) and the legacy
    single-key form (``{"attachments": {"data": [...]}}``).
    """
    if not isinstance(entry, dict):
        return None
    if "name" in entry or "reference" in entry:
        return entry.get("data")
    name = service_entry_name(entry)
    body = entry.get(name) if name is not None else None
    if isinstance(body, dict):
        return body.get("data")
    return None


def unmet_service_requirements(project_data: dict[str, Any], requires: Iterable[str]) -> list[str]:
    """The entries of a ``ServiceDefinition.requires`` this project does not satisfy yet.

    ``requires`` is a list of yaml paths into the project-level ``services`` block, one
    level (``services/keycloak``, the service must be selected) or deeper
    (``services/keycloak/config/restrict-access``, that config key must be set). The
    wizard resolves the one-level form by auto-selecting the dependency; nothing checked
    the deeper form, and nothing reported either of them to an API caller, so an unmet
    requirement surfaced as a later failure rather than as part of the refusal.

    Identity comes from ``service_entry_name``, so a dependency that carries config is
    found as readily as a bare one. Paths outside ``services/`` are skipped rather than
    guessed at: this function reads that one block and says so instead of reporting a
    requirement it never looked for as unmet.
    """
    entries = project_data.get("services") or []
    by_name = {service_entry_name(entry): entry for entry in entries}
    unmet: list[str] = []
    for requirement in requires:
        if not requirement.startswith("services/"):
            continue
        name, _, rest = requirement.removeprefix("services/").partition("/")
        node: Any = by_name.get(name)
        if node is None:
            unmet.append(requirement)
            continue
        for segment in rest.split("/") if rest else []:
            if not isinstance(node, dict) or segment not in node:
                unmet.append(requirement)
                break
            node = node[segment]
    return unmet


@dataclass(frozen=True)
class ConfigAdvice:
    """A field that is only *worth* filling in because of a setting somewhere else.

    ``requires`` is the unconditional, blocking form of a cross-service dependency: the
    auth wall cannot work without keycloak, so binding it without keycloak is refused.
    This is the conditional, non-blocking form, and it needs both halves of that
    sentence to be different. An invite without a realm role is a perfectly valid
    invitation -- it hands out a bare account -- right up to the moment keycloak's
    ``restrict-access`` is switched on, because from then on only a role holder gets in.
    The same file is correct or useless depending on a value in another service's config,
    and until now nobody found out until someone tried the link.

    So: a warning, never a refusal, and it is declared on the service that owns the
    FIELD (invite), not on the service that owns the condition. That is what keeps the
    advice discoverable from the thing you are editing, and it is why the shape is two
    yaml paths rather than a service name -- generic code evaluates these without
    knowing which services exist.

    ``when``    a path anywhere in the project; the advice applies while it holds a
                truthy value. A boolean toggle and a "this key is set" check therefore
                read the same way, and ``enabled: false`` correctly says nothing.
    ``expects`` a path this service owns that should then carry a value. One ``[*]``
                per list level is expanded, so one advice covers every entry of a list
                and the warning names the entry it is about
                (``services/invite/config/active[0]/realm-roles``).
    ``message`` what the user is told, in Dutch, at that field.

    ``expects_true`` reads ``expects`` as a toggle that should be ON, so a missing key and
                an explicit ``false`` both warn. Off by default, which keeps the plain
                reading "this field should carry a value", where ``False`` is an answer.

    Both paths are read with ``smart_get_value``, so they resolve against the project
    file and against the wizard's in-progress state alike. A ``when`` of just
    ``services/<name>`` asks whether that service is SELECTED, as it does in ``requires``.
    """

    when: str
    expects: str
    message: str
    expects_true: bool = False


@dataclass(frozen=True)
class ConfigAdviceNotice:
    """One piece of advice, against one concrete field.

    ``field_path`` has its ``[*]`` resolved to the index it is about, so it is the key
    the form's ``field_warnings`` dict uses and the path an API caller can act on.
    """

    field_path: str
    message: str


def _is_blank(value: Any) -> bool:  # noqa: ANN401  # a project-file value
    """Whether *value* counts as "not filled in" for ``ConfigAdvice.expects``.

    ``False`` and ``0`` are answers, not omissions, so only None and the empty
    string/list/dict qualify.
    """
    if value is None:
        return True
    return isinstance(value, str | list | dict | tuple) and len(value) == 0


def _condition_holds(project_data: dict[str, Any], when: str) -> bool:
    """Whether a ``ConfigAdvice.when`` applies to this project.

    A bare ``services/<name>`` asks if the service is selected (as it does in ``requires``).
    Any deeper path is read as a value, so ``enabled: false`` keeps saying no.
    """
    from opi.forms.editables.service_path import smart_get_value

    if when.startswith("services/") and "/" not in when.removeprefix("services/"):
        return not unmet_service_requirements(project_data, [when])
    return bool(smart_get_value(project_data, when))


def _expectation_unmet(value: Any, advice: ConfigAdvice) -> bool:  # noqa: ANN401  # a project-file value
    """Whether *value* fails what *advice* expects of it."""
    return not value if advice.expects_true else _is_blank(value)


def collect_config_advice(project_data: dict[str, Any]) -> list[ConfigAdviceNotice]:
    """Every ``ConfigAdvice`` in the catalog whose condition holds and whose field is empty.

    The one evaluator, so the form and the API say the same thing about the same
    project -- the shape ``custom_domain_certificate_note`` established for the
    certificate case, where one sentence feeds both a field warning and the ``warnings``
    on the write action.

    A service that is not selected needs no special case: its ``expects`` path resolves
    to nothing, so it yields nothing. With ``expects_true`` that no longer holds (a
    missing toggle is the thing being warned about), so such an advice puts the selection
    in its ``when``.
    """
    from opi.forms.editables.service_path import expand_wildcard_path

    notices: list[ConfigAdviceNotice] = []
    for definition in ServiceAdapter.SERVICE_DEFINITIONS.values():
        for advice in definition.config_advice:
            if not _condition_holds(project_data, advice.when):
                continue
            notices.extend(
                ConfigAdviceNotice(field_path, advice.message)
                for field_path, value in expand_wildcard_path(project_data, advice.expects)
                if _expectation_unmet(value, advice)
            )
    return notices


def merge_config_advice(project_data: dict[str, Any], warnings: dict[str, list[str]]) -> None:
    """Merge the catalog's advice into *warnings*, keyed by field path.

    One merge, so form processor and step render say the same thing on submission and GET.
    """
    for notice in collect_config_advice(project_data):
        messages = warnings.setdefault(notice.field_path, [])
        if notice.message not in messages:
            messages.append(notice.message)


@dataclass
class VariableDefinition:
    """
    Definition of a variable provided by a service.

    This class encapsulates all information about variables that services
    provide to deployments, including descriptions, aliases, and how they
    are sourced (from secrets or generated directly as env vars).
    """

    name: str
    description: str
    source: str = "direct"  # "secret" or "direct" - how the value is provided
    aliases: list[str] = field(default_factory=list)  # Alternative names (e.g., APP_ prefixed versions)
    secret_key: str | None = None  # If source="secret", which secret class field maps to this variable
    conditional: bool = False
    """Whether the service may inject this variable on one cluster and not on another.

    Default False: a bound service injects every variable it declares, and the
    e2e-allservices probe asserts exactly that -- a missing variable is a provisioning
    bug. A variable that depends on something the CLUSTER offers rather than on the
    service being bound breaks that assertion while nothing is wrong, so it says so here
    and the probe spec leaves it out of its presence check (RC-167, the vlam doorlus:
    a cluster without a CA bundle offers no direct path and injects neither of its two
    variables). Whether such a variable exists at all is still visible everywhere else --
    the services page, the API description -- because that is a question about the
    service, not about one cluster.
    """

    def get_all_names(self) -> list[str]:
        """Get all possible names (primary name + aliases) for this variable."""
        return [self.name, *self.aliases]


@dataclass
class ServiceDefinition:
    """
    Definition of a service with all its properties and configuration.

    This class encapsulates all information about a service including
    its metadata, variables, and optional configurations.
    """

    name: str
    description: str
    icon: str
    color: str
    variables: list[VariableDefinition] = field(default_factory=list)
    selectable_per_component: bool = True
    """Whether each component switches this service on and off for itself.

    False means the project-level selection is the whole answer and the service decides
    for itself where it works.
    """
    shared_per_deployment: bool = False
    """Whether one provision of this service serves a whole deployment.

    Every component of the deployment that ticks it gets the same credentials to the same
    database, bucket or cache. Says nothing about who ticks it: postgres is both.
    """
    secret_class: str | None = None
    storage_config: dict[str, Any] | None = None
    component_flag: str | None = None
    hidden: bool = False
    kind: ServiceKind = ServiceKind.USER
    """Whether a project chooses this service (``USER``) or the platform always runs it
    (``SYSTEM``). Distinct from ``hidden``: ``hidden`` means "not in the service picker"
    (a namespace variant OPI selects itself), ``SYSTEM`` means "always on, never in the
    project file". A ``SYSTEM`` service is also kept out of the picker."""
    help_template: str | None = None
    """Optional Jinja2 template name (relative to ``templates/help/``) with a
    long-form explanation shown in a popup when the user clicks the info icon."""
    guide_template: str | None = None
    """Optional markdown file with an application-oriented guide: the scenarios a user of
    this service runs into and how to configure each one. Longer than ``help_template``
    (which stays the short what-is-this popup) and served next to it: the API returns it
    as the ``guide`` field of ``GET /api/v2/services/{name}`` and the portal renders it
    as a full help page. Same small markdown dialect, same resolution roots."""
    requires: list[str] = field(default_factory=list)
    """Service requirements using path syntax.

    Each entry is a yaml_path that must exist in the form data:
    - ``services/keycloak`` - the keycloak service must be selected
    - ``services/keycloak/config/restrict-access`` - this config
      path must be present

    Used for both UI behavior (auto-select, lock) and submit-time
    validation.
    """
    config_advice: list[ConfigAdvice] = field(default_factory=list)
    """Fields of this service that only become necessary because of a setting elsewhere.

    The conditional sibling of ``requires``: ``requires`` blocks unconditionally, this
    warns while a condition holds. See ``ConfigAdvice`` for the shape and the reasoning,
    and ``collect_config_advice`` for the single evaluator both the form and the API use.
    """
    cleanup_strategy: CleanupStrategy = CleanupStrategy.NONE
    """How server-side resources are cleaned up when the service is removed.

    - ``NONE``      - no server-side resources to clean up (e.g. storage PVCs,
                       ingress config).  This is the default.
    - ``IMMEDIATE``  - ephemeral / easily recreatable resources are deleted
                       right away (e.g. Redis ACL users, Keycloak clients).
    - ``DEFERRED``   - persistent data resources are marked for deferred
                       deletion so they can be recovered (e.g. databases,
                       MinIO buckets).
    """
    backup_label: str | None = None
    """Short label used to identify this service in backup/restore flows.

    When set, this service is considered backupable.  Multiple service types
    can share the same label (e.g. ``POSTGRESQL_DATABASE`` and
    ``NAMESPACE_POSTGRESQL_DATABASE`` both use ``"database"``).
    The label is used as the ``resource_type`` value in backup runs and
    as the form field value in the backup wizard.
    """
    actions_provider: ActionsProvider | None = None
    """Optional provider of deployment-level action buttons (see ``DeploymentAction``).

    The deployment-actions template collects these across the services a project
    uses, so a service owns its own button instead of the template hardcoding the
    condition. ``None`` means the service contributes no buttons.
    """


class _ServiceDefinitionsView(Mapping[ServiceType, ServiceDefinition]):
    """Read-only view on the definitions the service packages declare (RC-36).

    The definitions live in ``opi.services.registry``, assembled from each service's
    own package. This module cannot import that registry at module level -- the
    packages import *this* module for ``ServiceDefinition`` -- so the lookup is
    deferred to first use. A plain ``Mapping`` keeps every existing call site
    (``[...]``, ``.get``, ``.items()``, ``.values()``, iteration) working unchanged.
    """

    def _source(self) -> dict[ServiceType, ServiceDefinition]:
        from opi.services.registry import SERVICE_DEFINITIONS

        return SERVICE_DEFINITIONS

    def __getitem__(self, key: ServiceType) -> ServiceDefinition:
        return self._source()[key]

    def __iter__(self) -> Iterator[ServiceType]:
        return iter(self._source())

    def __len__(self) -> int:
        return len(self._source())


class ServiceAdapter:
    """
    Adapter for handling service operations and mappings.

    This class provides a centralized way to handle service definitions,
    mappings, and operations throughout the application.
    """

    #: Every service's metadata, keyed by service type. Each service declares its own
    #: ``ServiceDefinition`` in its own package (RC-36); this is the assembled view.
    SERVICE_DEFINITIONS: ClassVar[Mapping[ServiceType, ServiceDefinition]] = _ServiceDefinitionsView()

    @classmethod
    def resolve_service_dependencies(cls, selected: list[Any]) -> list[Any]:
        """Add missing service-level dependencies to a list of selected services.

        Entries may be bare service names (str) or single-key dicts carrying config
        (e.g. ``{"keycloak": {...}}`` or ``{"attachments": {"data": ...}}``); dict
        entries are preserved as-is. Only resolves ``services/X`` requires
        (single-level paths). Config-level requirements are not resolved here.

        Returns a new list with missing dependency names prepended, preserving order.
        """

        selected_set = {name for entry in selected if (name := service_entry_name(entry)) is not None}
        to_add: list[str] = []
        for entry in selected:
            svc_name = service_entry_name(entry)
            if svc_name is None:
                continue
            try:
                svc_type = ServiceType(svc_name)
            except ValueError:
                continue
            definition = cls.SERVICE_DEFINITIONS.get(svc_type)
            if not definition or not definition.requires:
                continue
            for req in definition.requires:
                if req.startswith("services/") and req.count("/") == 1:
                    dep_name = req.removeprefix("services/")
                    if dep_name not in selected_set:
                        selected_set.add(dep_name)
                        to_add.append(dep_name)
        return [*to_add, *selected]

    @classmethod
    def get_all_services(cls) -> list[ServiceType]:
        """Get list of all available services."""
        return list(ServiceType)

    @classmethod
    def get_service_definition(cls, service: ServiceType) -> ServiceDefinition:
        """Get the definition for a specific service."""
        return cls.SERVICE_DEFINITIONS[service]

    @classmethod
    def get_service_by_value(cls, value: str) -> ServiceType:
        """Get a service enum by its string value."""
        return ServiceType(value)

    @classmethod
    def get_storage_config(cls, service: ServiceType) -> dict[str, Any] | None:
        """Get storage configuration for a storage service."""
        definition = cls.get_service_definition(service)
        return definition.storage_config if definition is not None else None

    @classmethod
    def get_backupable_labels(cls) -> list[dict[str, str]]:
        """Get unique backup labels with display metadata from backupable services.

        Returns a list of dicts with keys: label, name, color - one per unique
        backup_label.  Order is stable (follows SERVICE_DEFINITIONS insertion order).
        """
        seen: set[str] = set()
        result: list[dict[str, str]] = []
        for definition in cls.SERVICE_DEFINITIONS.values():
            if definition.backup_label and definition.backup_label not in seen:
                seen.add(definition.backup_label)
                result.append(
                    {
                        "label": definition.backup_label,
                        "name": definition.name,
                        "color": definition.color,
                    }
                )
        return result

    @classmethod
    def get_service_types_for_backup_label(cls, backup_label: str) -> list[str]:
        """Get all service type values that share the given backup_label."""
        return [
            svc_type.value
            for svc_type, definition in cls.SERVICE_DEFINITIONS.items()
            if definition.backup_label == backup_label
        ]

    @classmethod
    def get_cleanable_service_types(cls) -> list[ServiceType]:
        """Get all service types that have server-side resources requiring cleanup."""
        return [
            svc_type
            for svc_type, definition in cls.SERVICE_DEFINITIONS.items()
            if definition.cleanup_strategy is not CleanupStrategy.NONE
        ]

    @classmethod
    def get_storage_services(cls, services: list[ServiceType]) -> list[ServiceType]:
        """Filter services to only include storage services."""
        storage_services = [ServiceType.PERSISTENT_STORAGE, ServiceType.TEMP_STORAGE]
        return [service for service in services if service in storage_services]

    @classmethod
    def create_storage_configs(cls, services: list[ServiceType]) -> list[dict[str, Any]]:
        """Create storage configurations for the given services."""
        storage_configs: list[dict[str, Any]] = []
        for service in cls.get_storage_services(services):
            storage_config = cls.get_storage_config(service)
            if storage_config:
                storage_configs.append(storage_config)
        return storage_configs

    @classmethod
    def build_component_service_entries(cls, service_names: list[str]) -> list[str | dict[str, Any]]:
        """Build a component-level services list with storage configs embedded.

        Converts a flat list of service name strings into the uniform component
        format where storage services carry their config as a reference record::

            ["publish-on-web", {"reference": "persistent-storage", "config": [...]}]
        """
        parsed = cls.parse_services_from_strings(service_names)
        storage_configs = cls.create_storage_configs(parsed)

        storage_by_svc: dict[str, list[dict[str, Any]]] = {}
        for cfg in storage_configs:
            svc_name = (
                ServiceType.PERSISTENT_STORAGE.value
                if cfg.get("type") == "persistent"
                else ServiceType.TEMP_STORAGE.value
            )
            storage_by_svc.setdefault(svc_name, []).append({k: v for k, v in cfg.items() if k != "type"})

        entries: list[str | dict[str, Any]] = []
        for svc in parsed:
            if svc.value in storage_by_svc:
                entries.append({"reference": svc.value, "config": storage_by_svc[svc.value]})
            else:
                entries.append(svc.value)
        return entries

    @classmethod
    def merge_component_service_entries(
        cls, existing: list[Any], service_names: list[str]
    ) -> list[str | dict[str, Any]]:
        """Rebuild a component's services list from names, keeping existing entries.

        Rebuilding from bare names alone (``build_component_service_entries``) silently
        drops the config an entry carries -- attachment couplings, storage mounts, a
        component-level ``tls`` -- because the PATCH body has names only. A name that is
        already present keeps its entry as it stands; only a genuinely new name gets a
        freshly built entry (storage services get their default config, as in
        add_component). Names missing from ``service_names`` fall out, along with their
        config: that is what removal means. The order follows the requested list.
        """
        kept: dict[str, Any] = {}
        for entry in existing or []:
            entry_name = service_entry_name(entry)
            if entry_name is not None and entry_name not in kept:
                kept[entry_name] = entry
        merged: list[str | dict[str, Any]] = []
        for name in service_names:
            if name in kept:
                merged.append(kept[name])
            else:
                merged.extend(cls.build_component_service_entries([name]))
        return merged

    @classmethod
    def extract_service_names_from_project_services(cls, project_services: list[str | dict]) -> list[str]:
        """
        Extract service names from project-level services list.

        Project-level services can be in two formats:
        - String: "namespace-postgresql-database"
        - Dict: {"namespace-postgresql-database": {"config": {...}}}

        Args:
            project_services: List of service strings or dicts from project.yaml

        Returns:
            List of service name strings

        Raises:
            ValueError: If service item format is invalid
        """
        service_names: list[str] = []

        for service_item in project_services:
            if not isinstance(service_item, str | dict):
                raise TypeError(f"Invalid service item type {type(service_item)}, must be str or dict: {service_item}")
            name = service_entry_name(service_item)
            if name is None:
                raise ValueError(f"Cannot determine service name from entry: {service_item}")
            service_names.append(name)

        return service_names

    @classmethod
    def parse_services_from_strings(cls, service_names: list[str]) -> list[ServiceType]:
        """
        Parse service names into ServiceType enums.

        Components reference services by name only. Service configurations
        are defined at the project level in the 'services:' section.

        Args:
            service_names: List of service name strings

        Returns:
            List of ServiceType enums

        Raises:
            ValueError: If service name is unknown
        """
        services: list[ServiceType] = []

        for service_name in service_names:
            if not isinstance(service_name, str):
                raise TypeError(f"Service name must be a string, got {type(service_name)}: {service_name}")

            try:
                service = cls.get_service_by_value(service_name)
                services.append(service)
            except ValueError:
                # Provide helpful error message for renamed service
                if service_name == "sso-rijk":
                    raise ServiceValidationError(
                        "Service 'sso-rijk' has been renamed to 'keycloak'. "
                        "Please update your project.yaml to use 'keycloak' instead."
                    ) from None
                raise ServiceValidationError(f"Unknown service: {service_name}") from None

        return services

    @classmethod
    def needs_database_access(cls, services: list[ServiceType]) -> bool:
        """Check if any service requires database access."""
        return ServiceType.POSTGRESQL_DATABASE in services

    @classmethod
    def needs_object_storage(cls, services: list[ServiceType]) -> bool:
        """Check if any service requires object storage."""
        return ServiceType.MINIO_STORAGE in services

    @classmethod
    def needs_redis(cls, services: list[ServiceType]) -> bool:
        """Check if any service requires Redis cache."""
        return ServiceType.REDIS in services or ServiceType.NAMESPACE_REDIS in services

    @classmethod
    def needs_infrastructure_namespace(cls, services: list[ServiceType]) -> bool:
        """Check if any service requires a dedicated infrastructure namespace."""
        namespace_services = {ServiceType.NAMESPACE_POSTGRESQL_DATABASE, ServiceType.NAMESPACE_REDIS}
        return any(svc in namespace_services for svc in services)

    @classmethod
    def project_uses_infrastructure_namespace(cls, project_data: dict) -> bool:
        """
        Check if a project uses any service that requires an infrastructure namespace.

        Args:
            project_data: The project configuration data

        Returns:
            True if the project uses namespace-postgresql-database or namespace-redis
        """
        namespace_services = {
            ServiceType.NAMESPACE_POSTGRESQL_DATABASE.value,
            ServiceType.NAMESPACE_REDIS.value,
        }
        project_services = project_data.get("services", [])
        # service_entry_name resolves all three entry formats. Matching on the raw dict
        # keys only saw the legacy single-key form, so a namespace service carrying
        # config (which makes it a {name, config} record) went undetected.
        return any(service_entry_name(entry) in namespace_services for entry in project_services)

    @classmethod
    def get_variables(cls, service: ServiceType) -> list[VariableDefinition]:
        """Get the list of variable definitions provided by a service."""
        definition = cls.get_service_definition(service)
        return definition.variables if definition is not None else []

    @classmethod
    def get_variables_by_source(cls, service: ServiceType, source: str) -> list[VariableDefinition]:
        """Get variables filtered by their source type ('secret' or 'direct')."""
        variables = cls.get_variables(service)
        return [var for var in variables if var.source == source]

    @classmethod
    def get_secret_variables(cls, service: ServiceType) -> list[VariableDefinition]:
        """Get variables that come from secrets."""
        return cls.get_variables_by_source(service, "secret")

    @classmethod
    def get_direct_variables(cls, service: ServiceType) -> list[VariableDefinition]:
        """Get variables that are provided directly as environment variables."""
        return cls.get_variables_by_source(service, "direct")

    @classmethod
    def get_secret_class(cls, service: ServiceType) -> str | None:
        """Get the secret class name for a service if it uses secrets."""
        definition = cls.get_service_definition(service)
        return definition.secret_class if definition is not None else None

    @classmethod
    def uses_secrets(cls, service: ServiceType) -> bool:
        """Check if a service uses secrets for any of its variables."""
        return bool(cls.get_secret_variables(service))

    @classmethod
    def uses_direct_variables(cls, service: ServiceType) -> bool:
        """Check if a service provides direct environment variables."""
        return bool(cls.get_direct_variables(service))

    @classmethod
    def add_services_to_project(
        cls,
        project_data: dict[str, Any],
        service_names: list[str],
        component_names: list[str] | None = None,
    ) -> dict[str, Any]:
        """
        Add one or more services (and their dependencies) to a project's configuration.

        Pure data-manipulation logic - no I/O or git operations.

        Args:
            project_data: The mutable project configuration dict.
            service_names: Services to add (e.g. ``["postgresql-database"]``).
            component_names: Optional component names whose ``services``
                list should also be updated. If *None* or empty the services
                are only added at the project level.

        Returns:
            Result dict with keys ``services_added``, ``services_skipped``,
            ``components_updated``, and ``warnings``.

        Raises:
            ValueError: If a service name is unknown or a component name
                does not exist in the project.
        """
        # Validate all service names
        cls.parse_services_from_strings(service_names)

        # Resolve dependencies (returns deps first, then the services themselves)
        all_service_names = cls.resolve_service_dependencies(service_names)

        # Determine which services already exist at the project level
        existing_service_names = set(cls.extract_service_names_from_project_services(project_data.get("services", [])))

        services_added: list[str] = []
        services_skipped: list[str] = []
        warnings: list[str] = []

        for svc in all_service_names:
            if svc in existing_service_names:
                services_skipped.append(svc)
                warnings.append(f"Service '{svc}' already exists on the project")
            else:
                services_added.append(svc)

        # Validate component names before mutating project data
        components_updated: list[str] = []
        if component_names:
            existing_components = {comp.get("name"): comp for comp in project_data.get("components", [])}
            invalid_components = [c for c in component_names if c not in existing_components]
            if invalid_components:
                raise ServiceValidationError(f"Components not found in project: {invalid_components}")

        # Append new services to the project-level list
        if "services" not in project_data:
            project_data["services"] = []
        project_data["services"].extend(services_added)

        # Optionally update component services
        if component_names:
            # Build new entries in v2 mixed format
            new_entries = cls.build_component_service_entries(all_service_names)

            for comp_name in component_names:
                comp = existing_components[comp_name]
                existing_comp_services: list[str | dict[str, Any]] = comp.get("services", [])
                existing_comp_svc_names = set(cls.extract_service_names_from_project_services(existing_comp_services))

                entries_to_add = [
                    entry for entry in new_entries if service_entry_name(entry) not in existing_comp_svc_names
                ]

                if entries_to_add:
                    existing_comp_services.extend(entries_to_add)
                    comp["services"] = existing_comp_services
                    components_updated.append(comp_name)

        return {
            "services_added": services_added,
            "services_skipped": services_skipped,
            "components_updated": components_updated,
            "warnings": warnings,
        }

    # The pure data-manipulation behind the unified ``/api/v2/.../services/{svc}``
    # endpoint: it upserts (or removes) one service's config block at a target
    # layer, leaving validation to the save chokepoint. It writes the same
    # ``{name, config}`` (project) / ``{reference, config}`` (component / deployment
    # / deployment-component) records the wizard writes, resolves identity with
    # ``service_entry_name`` and promotes a bare-string selection in place instead
    # of appending a duplicate (a services list is a selection set -- checklist
    # item 5). ``ConfigLayer`` is compared by its ``.value`` so this module need
    # not import ``catalog.base`` at runtime (that module imports this one).

    @classmethod
    def _resolve_target_services_list(
        cls,
        project_data: dict[str, Any],
        layer: ConfigLayer,
        *,
        component_name: str | None,
        deployment_name: str | None,
        create: bool,
    ) -> list[str | dict[str, Any]]:
        """Return the ``services`` list at ``layer`` (project / component /
        deployment / deployment-component), creating it when ``create`` is set.

        Raises ``ServiceValidationError`` when a name required by the layer is
        missing or does not resolve to an existing component/deployment.
        """
        container = cls._resolve_target_container(
            project_data, layer, component_name=component_name, deployment_name=deployment_name
        )
        services = container.get("services")
        if services is None:
            if not create:
                return []
            services = []
            container["services"] = services
        return services

    @classmethod
    def _resolve_target_container(
        cls,
        project_data: dict[str, Any],
        layer: ConfigLayer,
        *,
        component_name: str | None,
        deployment_name: str | None,
    ) -> dict[str, Any]:
        """Return the dict that owns the ``services`` list for ``layer``."""
        lv = layer.value
        project_name = project_data.get("name")
        if lv == "project":
            return project_data
        if lv == "component":
            return cls._require_named(
                project_data.get("components", []),
                component_name,
                kind="component",
                param="component_name",
                project_name=project_name,
            )
        if lv == "deployment":
            return cls._require_named(
                project_data.get("deployments", []),
                deployment_name,
                kind="deployment",
                param="deployment_name",
                project_name=project_name,
            )
        if lv == "deployment-component":
            deployment = cls._require_named(
                project_data.get("deployments", []),
                deployment_name,
                kind="deployment",
                param="deployment_name",
                project_name=project_name,
            )
            return cls._require_named(
                deployment.get("components", []),
                component_name,
                kind="deployment component",
                param="component_name",
                project_name=project_name,
            )
        raise ServiceValidationError(f"Unknown config target layer: {layer!r}")

    @classmethod
    def _require_named(
        cls,
        items: list[dict[str, Any]],
        name: str | None,
        *,
        kind: str,
        param: str,
        project_name: str | None = None,
    ) -> dict[str, Any]:
        """Find an item by name/reference or raise a clear ServiceValidationError.

        The project is named in the miss: this walk is pure data manipulation, so the
        message is all the reader gets. Without it a failed task read "Deployment
        'pr-268' not found in project", which is the same sentence for every project a
        CI pipeline touches (three of them at once, measured 3 September 2026).
        """
        if not name:
            raise ServiceValidationError(f"A '{param}' is required to target the {kind} layer")
        for item in items:
            if service_entry_name(item) == name:
                return item
        where = f" '{project_name}'" if project_name else ""
        raise ServiceValidationError(f"{kind.capitalize()} '{name}' not found in project{where}")

    @classmethod
    def require_config_target(
        cls,
        project_data: dict[str, Any],
        layer: ConfigLayer,
        *,
        component_name: str | None = None,
        deployment_name: str | None = None,
    ) -> None:
        """Raise ``ServiceValidationError`` when ``layer``'s target is not in the project.

        For a caller that wants the answer BEFORE it starts a write: the config
        endpoints ask this so a deployment that is not there is a 404 on the request
        instead of a task that fails a second later. It is the same walk the write
        itself does, so the two cannot disagree about what exists.
        """
        cls._resolve_target_container(
            project_data, layer, component_name=component_name, deployment_name=deployment_name
        )

    @classmethod
    def set_service_config(
        cls,
        project_data: dict[str, Any],
        service_name: str,
        layer: ConfigLayer,
        config: dict[str, Any] | list[Any],
        *,
        component_name: str | None = None,
        deployment_name: str | None = None,
    ) -> None:
        """Upsert one service's ``config`` block at ``layer`` (pure data-manipulation).

        Mirrors ``add_services_to_project``: no I/O and no schema validation -- the
        caller persists through ``save_and_commit_project``, which runs
        ``validate_service_configs`` and rejects a config the service's model does
        not accept. An existing entry (bare string, ``{name}``/``{reference}``
        record, or legacy single-key dict) is found via ``service_entry_name`` and
        replaced in place; a ``schema-version``/``type`` sibling is preserved. The
        record key is ``name`` at the project layer and ``reference`` elsewhere,
        matching the shape the wizard writes.

        Fields the platform writes into the same block (``keycloak.realms``) are carried
        over from the existing config instead of being replaced -- see
        ``_keep_platform_fields``.
        """
        cls.parse_services_from_strings([service_name])  # rejects an unknown service name
        if layer.value == "deployment-component":
            cls.ensure_project_selection(project_data, service_name)
            cls._set_deployment_component_config(
                project_data,
                service_name,
                layer,
                config,
                component_name=component_name,
                deployment_name=deployment_name,
            )
            return
        target_list = cls._resolve_target_services_list(
            project_data, layer, component_name=component_name, deployment_name=deployment_name, create=True
        )
        key = "name" if layer.value == "project" else "reference"

        # Configuring on a component/deployment selects the service at the project level
        # too -- but only if the service allows that (RC-84). A structural check requires
        # every component service to resolve to a project-level service
        # (project_validation), and a service that needs a project-level decision has to
        # get one instead of a blank block nobody filled in.
        if layer.value != "project":
            cls.ensure_project_selection(project_data, service_name)

        for index, entry in enumerate(target_list):
            if service_entry_name(entry) == service_name:
                config = cls._keep_platform_fields(service_name, layer, config, service_entry_config(entry))
                record: dict[str, Any] = {key: service_name, "config": config}
                schema_version = service_entry_schema_version(entry)
                if schema_version is not None:
                    record["schema-version"] = schema_version
                entry_type = service_entry_type(entry)
                if entry_type is not None:
                    record["type"] = entry_type
                target_list[index] = record
                return

        # Also on a FIRST write, where there is nothing stored to carry over: without this
        # the write that CREATES the block can forge a platform-managed field, which is the
        # very thing _keep_platform_fields exists to stop.
        target_list.append({key: service_name, "config": cls._keep_platform_fields(service_name, layer, config, None)})

    @classmethod
    def _clear_deployment_component_config(
        cls,
        project_data: dict[str, Any],
        service_name: str,
        layer: ConfigLayer,
        *,
        component_name: str | None,
        deployment_name: str | None,
    ) -> bool:
        """Clear a service's config on one component inside one deployment.

        Keeps what the platform wrote, exactly as on the other layers: a clear means "reset
        my settings", never "throw away the PVC generation". A record left with nothing but
        its reference goes, and so does the service key once no record is left.
        """
        services = cls._deployment_component_services(
            project_data, layer, component_name=component_name, deployment_name=deployment_name, create=False
        )
        if services is None or service_name not in services:
            return False
        stored = services[service_name]
        if not isinstance(stored, list):
            kept = cls._platform_fields_of(service_name, layer, (stored or {}).get("config"))
            if kept:
                services[service_name] = {"config": kept}
            else:
                services.pop(service_name)
            return True
        changed = False
        for record in list(stored):
            if isinstance(record, dict) and cls._reset_item_settings(service_name, layer, record, stored):
                changed = True
        if not stored:
            services.pop(service_name)
        return changed

    @classmethod
    def _reset_item_settings(
        cls,
        service_name: str,
        layer: ConfigLayer,
        record: dict[str, Any],
        records: list[Any],
    ) -> bool:
        """Strip the user's settings from one item record, keeping what the platform wrote.

        A record left with nothing but its reference goes from ``records``. Returns whether
        anything changed.
        """
        kept = cls._platform_fields_of(service_name, layer, record.get("config"))
        if record.get("config") == kept:
            return False
        if kept:
            record["config"] = kept
        else:
            record.pop("config", None)
        if set(record) == {"reference"}:
            records.remove(record)
        return True

    @classmethod
    def _drop_deployment_component_items(
        cls,
        project_data: dict[str, Any],
        service_name: str,
        layer: ConfigLayer,
        references: set[str],
        *,
        component_name: str | None,
        deployment_name: str | None,
    ) -> int:
        """Drop the settings of these items on the deployment-component layer.

        The per-item merge of ``_set_deployment_component_config`` cannot express a removal,
        so the patch says here which references to drop. What the platform wrote stays, like
        a clear: withdrawing an override never throws away the PVC generation.
        """
        services = cls._deployment_component_services(
            project_data, layer, component_name=component_name, deployment_name=deployment_name, create=False
        )
        stored = (services or {}).get(service_name)
        if services is None or not isinstance(stored, list):
            return 0
        dropped = 0
        for record in list(stored):
            if not isinstance(record, dict) or record.get("reference") not in references:
                continue
            if cls._reset_item_settings(service_name, layer, record, stored):
                dropped += 1
        if not stored:
            services.pop(service_name)
        return dropped

    @classmethod
    def _stored_service_config(
        cls,
        project_data: dict[str, Any],
        service_name: str,
        layer: ConfigLayer,
        *,
        component_name: str | None,
        deployment_name: str | None,
    ) -> Any:  # noqa: ANN401  # a project-file value
        """The config this service has at ``layer`` right now, or None.

        Layer-aware, because the deployment-component layer carries a MAP of services and the
        other three a list: walking that map as a list reads its keys and finds no config.
        """
        if layer.value == "deployment-component":
            services = cls._deployment_component_services(
                project_data, layer, component_name=component_name, deployment_name=deployment_name, create=False
            )
            stored = (services or {}).get(service_name)
            if isinstance(stored, list):
                return stored
            return stored.get("config") if isinstance(stored, dict) else None
        target_list = cls._resolve_target_services_list(
            project_data, layer, component_name=component_name, deployment_name=deployment_name, create=True
        )
        for entry in target_list:
            if service_entry_name(entry) == service_name:
                return service_entry_config(entry)
        return None

    @classmethod
    def _deployment_component_services(
        cls,
        project_data: dict[str, Any],
        layer: ConfigLayer,
        *,
        component_name: str | None,
        deployment_name: str | None,
        create: bool,
    ) -> dict[str, Any] | None:
        """The ``services`` MAP of one component inside one deployment.

        A map and not a list on this layer (``$defs/deployment-component`` in
        project_v2.json), so the services-list walk the other three layers share does not
        apply here: it would iterate the keys and write a config beside the service.
        """
        container = cls._resolve_target_container(
            project_data, layer, component_name=component_name, deployment_name=deployment_name
        )
        services = container.get("services")
        if create and (services is None or services == []):
            # An empty LIST occurs in older files and in hand-written data, and the shape here
            # is a map; promoting it beats writing into a list the schema refuses.
            services = {}
            container["services"] = services
        return services if isinstance(services, dict) else None

    @classmethod
    def _set_deployment_component_config(
        cls,
        project_data: dict[str, Any],
        service_name: str,
        layer: ConfigLayer,
        config: dict[str, Any] | list[Any],
        *,
        component_name: str | None,
        deployment_name: str | None,
    ) -> None:
        """Upsert a service's config on one component inside one deployment.

        Two shapes live under the service key, and the written config says which: a LIST
        means a record per item (the storage pair, a PVC generation and this deployment's own
        size per volume), anything else the single ``{config: ...}`` record.

        A list is merged PER ITEM rather than replacing the lot: the platform's own fields
        live in those same records, ``_keep_platform_fields`` does not reach into a list of
        them, and an item the write leaves out keeps what it had.
        """
        services = cls._deployment_component_services(
            project_data, layer, component_name=component_name, deployment_name=deployment_name, create=True
        )
        if services is None:
            return
        if not isinstance(config, list):
            services[service_name] = {"config": config}
            return
        records = services.setdefault(service_name, [])
        if not isinstance(records, list):
            records = []
            services[service_name] = records
        stored = {item["reference"]: item for item in records if isinstance(item, dict) and item.get("reference")}
        for item in config:
            if not isinstance(item, dict) or not item.get("reference"):
                continue
            reference = item["reference"]
            written = item.get("config")
            merged = cls._keep_platform_fields(
                service_name,
                layer,
                written if isinstance(written, dict) else {},
                (stored.get(reference) or {}).get("config"),
            )
            record = stored.get(reference)
            if record is None:
                record = {"reference": reference}
                records.append(record)
            if merged:
                record["config"] = merged
            else:
                record.pop("config", None)

    @classmethod
    def ensure_project_selection(cls, project_data: dict[str, Any], *service_names: str) -> None:
        """Select these services at project level where they are not there yet (RC-84).

        Whether that may happen without anyone asking is each service's own answer
        (``Service.implicit_project_entry``): a service with nothing to decide at project
        level enrols itself with the entry it names, a service that needs a decision --
        which domains, which realm, an administrator's approval -- refuses, and the caller
        is told to select it at project level first.

        Never duplicates and never demotes an existing project entry: an entry already
        present (bare or with config) is left untouched. Nothing is written unless every
        name is allowed, so a rejected list leaves the project file as it was.

        Raises ``ServiceValidationError`` for an unknown service name, or when a service
        may not enrol itself. That refusal names the request that lifts it -- see
        ``_refusal_message``.
        """
        cls.parse_services_from_strings(list(service_names))  # rejects an unknown service name

        # Lazy: the registry imports this module, so it cannot be imported at load time.
        from opi.services.registry import get_service

        services = project_data.setdefault("services", [])
        present = {service_entry_name(entry) for entry in services}
        new_entries: list[str | dict[str, Any]] = []
        refused: list[str] = []
        for service_name in service_names:
            if service_name in present:
                continue
            present.add(service_name)
            entry = get_service(ServiceType(service_name)).implicit_project_entry()
            if entry is None:
                refused.append(service_name)
            else:
                new_entries.append(entry)

        if refused:
            raise ServiceValidationError(cls._refusal_message(project_data, refused))

        # Being allowed to enrol itself says nothing about whether the service CAN work. The
        # auth wall has nothing to decide at project level (only an optional banner) and so
        # enrols itself, but without keycloak and publish-on-web it is a wall in front of a
        # door that is not there. The caller should hear that NOW instead of discovering it at
        # rollout.
        #
        # Only about what is being enrolled NOW. A service that was already there is an
        # existing state, and refusing that too would make a call that adds nothing to it fail
        # on something the caller did not ask for.
        added_names = {service_entry_name(entry) for entry in new_entries}
        unfulfilled = [
            name
            for name in service_names
            if name in added_names
            and unmet_service_requirements(project_data, get_service(ServiceType(name)).definition.requires or [])
        ]
        if unfulfilled:
            raise ServiceValidationError(cls._refusal_message(project_data, unfulfilled))

        services.extend(new_entries)

    @classmethod
    def _refusal_message(cls, project_data: dict[str, Any], refused: list[str]) -> str:
        """Why these services were not enrolled, and what to send instead.

        The refusal used to say only that the services "need project-level configuration
        that cannot be assumed". That is the reason, not the way out: a client that hangs
        an authorization-wall on a component learned that something was missing but not
        which request supplies it, and the service's own ``requires`` -- publish-on-web,
        keycloak, and keycloak's ``restrict-access`` -- surfaced only afterwards, one
        failed call at a time (zad-cli, bevinding 21).

        So the message carries three things per service: the endpoint that makes the
        project-level decision (built with ``config_endpoint_path``, so it cannot drift
        from the route that is actually registered), where to read what belongs in that
        body, and the requirements this project does not satisfy yet. Only the unmet ones:
        a list that repeats what is already there reads as a wall rather than a next step.

        The endpoint is named only when it EXISTS. The generic config route is generated
        for a layer that has a config model, and a service can carry a project layer
        without one -- attachments defines a catalog under ``data`` and has no
        project-level config block at all, so its route was never generated. Naming it
        anyway would swap one dead end for a worse one: a 404 on a request the message
        itself recommended. Those services get pointed at their own description instead,
        which is where the actions they DO declare are listed.
        """

        # Lazy: the registry imports this module, so not at load time.
        from opi.services.registry import get_service

        project_name = project_data.get("name") or "{project_name}"
        parts: list[str] = []
        for service_name in refused:
            service_type = ServiceType(service_name)
            definition = cls.SERVICE_DEFINITIONS.get(service_type)
            unmet = unmet_service_requirements(project_data, definition.requires if definition else [])

            # Two different reasons, and mixing them up points the reader the wrong way. May
            # the service not enrol itself, then a DECISION has to be made and the endpoint
            # that records it follows. May it enrol itself but are services it leans on
            # missing, then there is nothing to decide and something else has to exist first,
            # and naming this service's endpoint would only mislead.
            if get_service(service_type).implicit_project_entry() is None:
                sentence = (
                    f"Service '{service_name}' needs a project-level decision that cannot be assumed, so it is "
                    f"not selected automatically. {cls._project_selection_hint(service_type, project_name)}"
                )
                if unmet:
                    sentence += f" It also requires, and this project does not have yet: {', '.join(unmet)}."
            else:
                sentence = (
                    f"Service '{service_name}' cannot work in this project yet: it requires "
                    f"{', '.join(unmet)}, which this project does not have. Add those first; "
                    f"'{service_name}' itself needs no project-level decision and is selected for you."
                )
            parts.append(sentence)
        return " ".join(parts)

    @classmethod
    def _project_selection_hint(cls, service_type: ServiceType, project_name: str) -> str:
        """The one request that selects ``service_type`` at project level.

        Answered from what the service declares, with the same two conditions the v2
        router uses to decide whether to generate the route at all: the service has to
        carry the project layer AND have a model to validate a write against. Reading the
        service rather than assuming the pattern is what keeps the message from pointing
        at a 404.
        """
        from opi.services.catalog.base import ConfigLayer as Layer
        from opi.services.catalog.base import config_endpoint_path
        from opi.services.registry import get_service

        service = get_service(service_type)
        name = service_type.value
        has_route = Layer.PROJECT in service.config_layers() and service.config_model_for(Layer.PROJECT) is not None
        if has_route:
            endpoint = config_endpoint_path(Layer.PROJECT, name, project_name)
            return (
                f"Select it first with PUT {endpoint} (the body is this service's project config; "
                f"GET /api/v2/services/{name} describes it)."
            )
        return (
            f"Its project layer takes no config block, so there is no config route for it; "
            f"GET /api/v2/services/{name} lists the actions that put something there."
        )

    @classmethod
    def remove_service_config(
        cls,
        project_data: dict[str, Any],
        service_name: str,
        layer: ConfigLayer,
        *,
        component_name: str | None = None,
        deployment_name: str | None = None,
    ) -> bool:
        """Remove one service's config at ``layer`` by demoting its entry to a bare
        string, keeping the selection. Returns True if an entry was changed, False
        if the service was not present at that layer.

        Demotion (rather than deleting the entry) is the least-surprising CRUD
        semantics for a config resource: DELETE clears the config, not the fact that
        the component/project uses the service.

        Fields the platform writes are not the caller's to clear either, so a block that
        holds them keeps exactly those and loses the rest -- "reset my settings" must not
        mean "throw away the realm-admin password". See ``_keep_platform_fields``.

        The exception is a service that declares ``component_selection_follows_config``:
        there the config IS the selection, so a demoted entry would say nothing at all.
        Clearing removes the entry, and the service is deselected by the same act.
        """
        if layer.value == "deployment-component":
            return cls._clear_deployment_component_config(
                project_data, service_name, layer, component_name=component_name, deployment_name=deployment_name
            )
        target_list = cls._resolve_target_services_list(
            project_data, layer, component_name=component_name, deployment_name=deployment_name, create=False
        )
        entry_is_its_config = cls._entry_is_its_config(service_name, layer)
        for index, entry in enumerate(target_list):
            if service_entry_name(entry) == service_name:
                if isinstance(entry, str):
                    if entry_is_its_config:
                        target_list.pop(index)
                        return True
                    return False  # already bare -- no config to remove
                kept = cls._platform_fields_of(service_name, layer, service_entry_config(entry))
                if not kept and entry_is_its_config:
                    target_list.pop(index)
                    return True
                if kept:
                    cls.set_service_config(
                        project_data,
                        service_name,
                        layer,
                        kept,
                        component_name=component_name,
                        deployment_name=deployment_name,
                    )
                    return True
                target_list[index] = service_name
                return True
        return False

    @classmethod
    def _entry_is_its_config(cls, service_name: str, layer: ConfigLayer) -> bool:
        """Whether an entry of this service at *layer* is NOTHING without its config.

        Always on the deployment layer, and on the two component layers for a service whose
        config IS its selection. At project level the selection is the user's own separate
        decision.
        """
        # Lazy, both of them: the registry imports this module, and ``catalog.base`` is
        # part of that same cycle.
        from opi.services.catalog.base import ConfigLayer as _ConfigLayer
        from opi.services.registry import get_service

        # A deployment never SELECTS a service, it only configures one, and the schema
        # requires an object there (``$defs/deployment-service``), so a demoted entry would
        # be both meaningless and a project file the save refuses.
        if layer is _ConfigLayer.DEPLOYMENT:
            return True
        if layer not in (_ConfigLayer.COMPONENT, _ConfigLayer.DEPLOYMENT_COMPONENT):
            return False
        try:
            service = get_service(ServiceType(service_name))
        except ValueError:
            return False
        return service.component_selection_follows_config

    @classmethod
    def _platform_managed_keys(cls, service_name: str, layer: ConfigLayer) -> frozenset[str]:
        """The config keys the platform writes at ``layer``, empty for an unknown service."""
        # Lazy: the registry imports this module, so it cannot be imported at load time.
        from opi.services.registry import get_service

        try:
            service = get_service(ServiceType(service_name))
        except ValueError:
            return frozenset()
        return service.platform_managed_fields(layer)

    @classmethod
    def _platform_fields_of(cls, service_name: str, layer: ConfigLayer, config: Any) -> dict[str, Any]:  # noqa: ANN401  # a project-file value
        """The platform-written fields present in ``config``, or an empty dict."""
        if not isinstance(config, dict):
            return {}
        return {key: config[key] for key in cls._platform_managed_keys(service_name, layer) if key in config}

    @classmethod
    def _keep_platform_fields(
        cls,
        service_name: str,
        layer: ConfigLayer,
        config: dict[str, Any] | list[Any],
        stored: Any,  # noqa: ANN401  # a project-file value
    ) -> dict[str, Any] | list[Any]:
        """Preserve platform-written fields; drop unstored ones being written.

        Prevents forged approvals when the platform had not yet written one (RC-286).
        """
        if not isinstance(config, dict):
            return config
        managed = cls._platform_managed_keys(service_name, layer)
        if not managed:
            return config
        kept = cls._platform_fields_of(service_name, layer, stored)
        refused = sorted(key for key in managed & config.keys() if config[key] != kept.get(key))
        if refused:
            logger.warning(
                "Ignored a write to platform-managed field(s) %s of service '%s' at the %s layer; "
                "what the platform itself wrote stands",
                ", ".join(refused),
                service_name,
                layer.value,
            )
        return {key: value for key, value in config.items() if key not in managed} | kept

    @classmethod
    def enforce_platform_managed_fields(cls, project_data: dict[str, Any], stored: dict[str, Any]) -> None:
        """Apply _keep_platform_fields to all service configs in a project file.

        Guards the form path like set_service_config guards the API path. Mutates in place.
        """
        # Lazy: project_validation imports this module.
        from opi.services.project_validation import iter_service_config_blocks

        stored_blocks = {
            (block.location, block.name, block.owned_property): block.config
            for block in iter_service_config_blocks(stored)
        }
        for block in iter_service_config_blocks(project_data):
            if not isinstance(block.config, dict):
                continue
            guarded = cls._keep_platform_fields(
                block.name,
                block.layer,
                block.config,
                stored_blocks.get((block.location, block.name, block.owned_property)),
            )
            if isinstance(guarded, dict) and guarded != block.config:
                # In place: the walk yields the live config dict, not a path to write back to.
                block.config.clear()
                block.config.update(guarded)

    @classmethod
    def patch_service_config_list(
        cls,
        project_data: dict[str, Any],
        service_name: str,
        layer: ConfigLayer,
        *,
        add: list[Any],
        remove: list[str],
        list_field: str | None = None,
        component_name: str | None = None,
        deployment_name: str | None = None,
    ) -> dict[str, int]:
        """Add, update or remove items in one list of a service's config at ``layer``.

        The PATCH counterpart of ``set_service_config``: instead of replacing the whole
        block, only the named items change. ``add`` takes full entries (validated against
        the service's own item model here, so a malformed entry fails before anything is
        written); an entry whose key already exists replaces it. ``remove`` takes keys
        only, and a key that is not there is a no-op -- removing twice is fine. Remove
        runs first, so a key in both lists is replaced outright. On the
        deployment-component layer a remove drops the user's settings of that item and keeps
        what the platform wrote there (the PVC generation), like a clear does.

        Which list, and what identifies one entry, comes from the config model itself
        (``opi/services/config_lists.py``). ``list_field`` is ``None`` for a config that
        IS a list (storage mounts, attachment couplings) and names the field for a config
        that CONTAINS one (``invite.active``, ``cross-domain-access.inbound``,
        ``sleep-mode.match``). In the second case the surrounding fields are carried over
        untouched -- that is the whole point: a PUT there rewrites them, and a caller who
        does not resend them wipes them.

        A list of plain values (``sleep-mode.match``) has no key field: the value IS its
        identity, so add is a set union and remove takes values.

        Writes through ``set_service_config`` afterwards, so project-level selection and
        entry normalization stay on the one path. Returns per-action counts so the
        caller can report a no-op as a no-op.
        """
        # Lazy: the registry imports this module, so it cannot be imported at load time.
        from opi.services.registry import get_service

        try:
            service_type = ServiceType(service_name)
        except ValueError:
            raise ServiceValidationError(f"Unknown service: {service_name}") from None
        service = get_service(service_type)
        # The model a caller sends, the same one the route was registered from: a service may
        # present its stored shape through a facade (the storage size override), and then the
        # entries this validates are the facade's. Platform fields the body cannot carry are
        # merged back in by ``set_service_config``.
        model = service.config_api_body_model(layer)
        spec = find_patchable_list(model, list_field)
        if model is None or spec is None:
            named = f" list '{list_field}'" if list_field else ""
            raise ServiceValidationError(
                f"Service '{service_name}' has no patchable{named} config at the {layer.value} layer"
            )

        item_model = spec.item_model
        if item_model is None:
            # Plain values; validated below, through the model that owns the list (a
            # match pattern is checked by sleep-mode's own field validator, not here).
            validated_add: list[Any] = list(add)
        else:
            try:
                validated_add = [
                    item_model.model_validate(item).model_dump(by_alias=True, exclude_unset=True) for item in add
                ]
            except ValidationError as e:
                raise ServiceValidationError(f"Invalid '{service_name}' entry: {e.errors(include_url=False)}") from e

        current_config = cls._stored_service_config(
            project_data, service_name, layer, component_name=component_name, deployment_name=deployment_name
        )
        expected = dict if spec.name else list
        if current_config is not None and not isinstance(current_config, expected):
            raise ServiceValidationError(
                f"The config of '{service_name}' at the {layer.value} layer is not "
                f"{'an object' if spec.name else 'a list'}; only the PUT can replace it"
            )
        if spec.name:
            current: list[Any] = list((current_config or {}).get(spec.name) or [])
        else:
            current = list(current_config or [])

        item_key = spec.item_key

        def key_of(item: Any) -> Any:  # noqa: ANN401  # a project-file value
            if item_key is None:
                return item
            return item.get(item_key) if isinstance(item, dict) else None

        removed_keys = set(remove)
        kept = [item for item in current if key_of(item) not in removed_keys]
        removed = len(current) - len(kept)
        if removed_keys and layer.value == "deployment-component":
            # The write below merges per item and cannot express a removal, so the drop
            # happens here, on the records themselves.
            removed = cls._drop_deployment_component_items(
                project_data,
                service_name,
                layer,
                removed_keys,
                component_name=component_name,
                deployment_name=deployment_name,
            )

        merged: list[Any] = list(kept)
        positions = {key_of(item): index for index, item in enumerate(merged)}
        added = 0
        updated = 0
        for item in validated_add:
            item_key_value = key_of(item)
            if item_key_value in positions:
                merged[positions[item_key_value]] = item
                updated += 1
            else:
                positions[item_key_value] = len(merged)
                merged.append(item)
                added += 1

        # A list the API presents as ONE entry can hold only one. The error belongs with the
        # action that creates the second entry and not with the next reader, who would
        # otherwise meet a 409 on an ordinary read.
        #
        # Only on ADDING. Removing stays possible, because that is the way back for a file
        # that already holds more, and replacing leaves the count alone.
        if added and len(merged) > 1 and spec.name in service.api_singular_lists:
            raise ServiceValidationError(
                f"'{spec.name}' of service '{service_name}' is presented as a single entry by this API, "
                f"so it holds one. Remove the entry that is there before adding another, in this same "
                f"call with 'remove' or in a PATCH before it."
            )

        new_config: dict[str, Any] | list[Any]
        if spec.name:
            # Everything around the patched list is carried over verbatim: not re-dumped
            # through the model, so a field this call does not touch keeps exactly the
            # value (and the spelling) it had on disk. Validated as a whole, because the
            # rules that matter here live on the owning model -- the match-pattern check
            # on sleep-mode, the unique-rule-name check on cross-domain-access.
            new_config = dict(current_config or {})
            new_config[spec.name] = merged
            try:
                model.model_validate(new_config)
            except ValidationError as e:
                raise ServiceValidationError(f"Invalid '{service_name}' config: {e.errors(include_url=False)}") from e
        else:
            new_config = merged

        cls.set_service_config(
            project_data,
            service_name,
            layer,
            new_config,
            component_name=component_name,
            deployment_name=deployment_name,
        )
        return {"added": added, "updated": updated, "removed": removed}
