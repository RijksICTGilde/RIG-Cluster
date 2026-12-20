"""Service base class.

One ``Service`` subclass per service, registered in ``opi.services.registry.SERVICES``;
generic code iterates that registry. A service carries its ``ServiceDefinition`` plus, when
it is configurable, a typed ``config_model``.

Keep this module dependency-light: it imports the service metadata and the ``ServiceType``
enum, never forms, managers or connectors. Forms reference services, so an import of forms
or managers here closes a cycle; context types a hook needs are imported under
``TYPE_CHECKING``.
"""

from __future__ import annotations

from abc import ABC
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, ClassVar, Literal, overload

from pydantic import ValidationError

from opi.services.catalog.events import collect_event_handlers
from opi.services.config_managed import platform_managed_keys
from opi.services.project_schema import parse_schema_version
from opi.services.services import ServiceDefinition, service_entry_name

if TYPE_CHECKING:
    from pydantic import BaseModel

    from opi.core.authz.actions import Action
    from opi.forms.editables.editable import Editable
    from opi.forms.layout import LayoutChild
    from opi.forms.visualizers.sections import FormSection
    from opi.forms.visualizers.visualizer import EditableVisualizer
    from opi.services.catalog.actions import ServiceAction
    from opi.services.catalog.approval import ApprovalSpec
    from opi.services.catalog.config_settings import ConfigSetting
    from opi.services.incoming_events.declaration import EventSource
    from opi.services.secrets import BaseSecret
    from opi.services.services_enums import ActionEvent, ManagerKey, ServiceEvent, ServiceType, UIEvent


#: The three JSON Schema annotations a config field carries into the API document. Here
#: because the catalog produces those schemas; ``opi/api/openapi_choices.py`` writes them.
CHOICES_KEY = "x-choices"
"""The values this field offers, as ``{const, title, description}``."""

CHOICES_SOURCE_KEY = "x-choices-source"
"""Where the values come from when they differ per project."""

CHOICES_PROVIDER_KEY = "x-choices-provider"
"""Declaration ON a model field: which provider yields the choices of this field.

For the service config that coupling comes out of the editables of the service, which covers
everything arriving through ``/services/{service}/config/...``. The same field also exists
outside those routes: ``base-domain`` stands both on the publish-on-web config and on the
request to create a deployment. A field names its provider in ``json_schema_extra`` and the
annotation below makes the same ``x-choices`` or ``x-choices-source`` of it as for a config
field, so a new request model gets it by declaring one line.

The declaration is internal and is removed again after annotating: the name of a Python class
is of no use to a client.
"""


class ConfigLayer(Enum):
    """The level of the project file at which a service contributes config.

    A single service can plug in at more than one layer, each with a different
    field set: the project-level ``services:`` definition, a component's
    ``services:`` reference, a deployment's services, or a per-component override
    inside a deployment. The layer is encoded in the editable ``yaml_path``
    (``services/X/…`` vs ``components[*]/services{X}/…`` vs ``deployments[*]/…``);
    this enum names it so a provider can answer "what do I contribute at layer L".
    """

    PROJECT = "project"
    COMPONENT = "component"
    DEPLOYMENT = "deployment"
    DEPLOYMENT_COMPONENT = "deployment-component"


class ConfigRole(Enum):
    """What a service's config at a layer *is*: a definition, a use, or a binding.

    * ``DEFINE`` -- put something into the project that is not used by itself. The
      attachments catalog (a file with an ``id``, a ``filename`` and its encrypted
      ``content``) is defined at project level and used nowhere until a component
      says so. A definition lives under ``data`` on the project-level service entry,
      not under ``config``.
    * ``USE`` -- "this component/deployment uses this service (this thing)". For most
      services the use is the bare service name in a ``services:`` list and there is
      nothing to define; for attachments it names *which* definition:
      ``reference: my-cert``.
    * ``BIND`` -- *how* the used thing reaches the workload: ``provide-as``, ``path``,
      ``env-name``. A binding is meaningless without a use.

    A service answers per layer (``config_roles``), so generic code can ask "does this
    service define something here" without knowing which service it is talking to. A
    DEFINE layer needs a way to put the thing in, which is not the same request as
    configuring how it is used.
    """

    DEFINE = "define"
    USE = "use"
    BIND = "bind"


#: The per-layer prefix of a service's config yaml_path. Encodes the layer shape once
#: (project ``services/X`` vs component ``components[*]/services{X}`` etc.) so no
#: service hardcodes it; ``{svc}`` is filled with the ServiceType value.
_LAYER_PATH_PREFIX: dict[ConfigLayer, str] = {
    ConfigLayer.PROJECT: "services/{svc}",
    ConfigLayer.COMPONENT: "components[*]/services{{{svc}}}",
    ConfigLayer.DEPLOYMENT: "deployments[*]/services{{{svc}}}",
    # No braces on the deployment-component layer: its ``services`` is a real map keyed by
    # service name (``$defs/deployment-component/properties/services``), not the mixed
    # string/dict LIST the project and component layers carry, so the path resolves by
    # plain traversal and needs no virtualization.
    ConfigLayer.DEPLOYMENT_COMPONENT: "deployments[*]/components[*]/services/{svc}",
}


def config_path(layer: ConfigLayer, service: ServiceType, *segments: str) -> str:
    """Build a service's config ``yaml_path`` from enums instead of a hardcoded string.

    ``config_path(ConfigLayer.PROJECT, ServiceType.AUTHORIZATION_WALL, "config", "banner")``
    -> ``"services/authorization-wall/config/banner"``. The layer determines the
    prefix (project / component / deployment), the ServiceType fills the service
    segment, and ``segments`` are the config keys.
    """
    prefix = _LAYER_PATH_PREFIX[layer].format(svc=service.value)
    return "/".join([prefix, *segments]) if segments else prefix


#: The REST counterpart of ``_LAYER_PATH_PREFIX``: the path suffix of the generated
#: config-write route, per layer. Two callers need the same string: the v2 router, which
#: registers the route, and an error message that tells a caller which request to make
#: instead. ``DEPLOYMENT_COMPONENT`` is in here but is OPT-IN per service
#: (``Service.config_api_write_layers``): most config on that layer is not a caller's to
#: write, and user-env-vars may only be written through the step-up window.
_LAYER_ENDPOINT_SUFFIX: dict[ConfigLayer, str] = {
    ConfigLayer.PROJECT: "/config/project",
    ConfigLayer.COMPONENT: "/config/component/{component_name}",
    ConfigLayer.DEPLOYMENT: "/config/deployment/{deployment_name}",
    ConfigLayer.DEPLOYMENT_COMPONENT: "/config/deployment/{deployment_name}/component/{component_name}",
}


def config_endpoint_path(layer: ConfigLayer, service_name: str, project_name: str = "{project_name}") -> str:
    """The API path that writes a service's config at ``layer``.

    ``config_endpoint_path(ConfigLayer.PROJECT, "authorization-wall", "mijn-project")``
    -> ``"/api/v2/projects/mijn-project/services/authorization-wall/config/project"``.

    Takes the service as a plain name, so a caller holding only the name out of a project
    file can name the endpoint. Raises ``KeyError`` for a layer that has no write route.
    """
    return f"/api/v2/projects/{project_name}/services/{service_name}{_LAYER_ENDPOINT_SUFFIX[layer]}"


#: A service's raw config as it appears in the project file: a dict for most
#: services, or a list for sequence configs (e.g. storage mounts).
ServiceConfigData = dict[str, Any] | list[Any]

#: One migration step: takes a config of the previous version and returns it on the version it is stamped with.
ConfigMigrationStep = Callable[[ServiceConfigData], ServiceConfigData]


@dataclass(frozen=True)
class ConfigWrite:
    """One config write, as the API received it, for ``Service.validate_config_write``.

    A context object and not five parameters: the write is one thing, and a rule about it
    needs the project it lands in as much as the body itself.
    """

    project_data: dict[str, Any]
    layer: ConfigLayer
    config: ServiceConfigData
    component_name: str | None = None
    deployment_name: str | None = None


@dataclass
class ProvisionContext:
    """Inputs a provider needs to provision one deployment's resources.

    Carries the *already-resolved* managers so a provider delegates to its manager without
    importing it. The managers keep their own self-guards (e.g.
    ``_deployment_uses_postgresql``) and are replay-safe.
    """

    project_data: dict[str, Any]
    deployment: dict[str, Any]
    force_clone: bool
    database_manager: Any
    minio_manager: Any
    seaweedfs_manager: Any
    keycloak_manager: Any
    redis_manager: Any
    mail_manager: Any
    # An earlier run started this deployment's clone and never recorded it as finished.
    clone_interrupted: bool = False
    #: Services (``ServiceType`` values) whose secret has to be replaced this round instead of
    #: reused. Empty on an ordinary round.
    rotate_credentials: frozenset[str] = frozenset()
    #: Async resolver for a manager by ``ManagerKey``, the same one ``RemovalContext``
    #: carries. The named managers above are the older shape; a service added since reaches
    #: its manager through this, so the context stops growing a field per service.
    get_manager: Any = None


@dataclass
class RemovalContext:
    """Inputs for cleaning up one service removed from one deployment.

    Carries the diff-driven removal args plus ``get_manager`` -- an async resolver
    (``ProjectManager.get_manager``) so a provider reaches its manager
    lazily by key. Every manager shares the ``handle_service_removal`` signature.
    """

    project_name: str
    deployment_name: str
    deployment_data: dict[str, Any] | None
    project_data: dict[str, Any]
    marked_for_deletion_service: Any
    get_manager: Any  # async callable: (manager_key: str) -> manager


@dataclass
class ProjectRemovalContext:
    """Inputs for cleaning up what a service owns for a whole PROJECT.

    No deployment: what this cleans up belongs to the project and not to one of its
    deployments. Same lazy ``get_manager`` as ``RemovalContext``.
    """

    project_name: str
    project_data: dict[str, Any]
    get_manager: Any  # async callable: (manager_key: ManagerKey) -> manager


@dataclass
class ManifestContext:
    """Inputs a provider needs to contribute to one component's manifests.

    ``get_secret`` (``ProjectManager._get_secret_from_map``) resolves an
    already-provisioned per-deployment secret, so a provider reaches it without importing
    the manager.
    """

    deployment_name: str
    project_data: dict[str, Any]
    unique_name: str
    cluster: str
    get_secret: Any  # callable: (deployment_name: str, secret_type: str, secret_class) -> secret | None
    #: The component's resolved definition, or None when there is no component
    #: reference. Providers read their component-level config from it (e.g. the
    #: metrics-scraper scrape port/path).
    component_def: dict[str, Any] | None = None


#: Label key a service puts on a pod it owns but that is NOT the application workload.
#:
#: The application's own pods carry ``app=<component>`` and nothing else; a pod a service
#: runs alongside it carries the same ``app`` label (so it can take over the Service) plus
#: this key with a value naming its role. Anything asking "how is the application doing"
#: must therefore exclude pods that carry it.
#:
#: A selector on ``app`` alone is not enough: sleep-mode's waker answers to the sleeping
#: component's ``app`` label, so a health check that does not exclude this key reads the
#: waker's state as the component's -- and that path disables a component on an image-pull
#: failure.
SERVICE_ROLE_LABEL_KEY = "zad-role"


def application_pod_selector(app_name: str) -> str:
    """Label selector for the pods of the application itself, excluding service-owned ones.

    ``!zad-role`` means "does not carry that label at all", so a service marking its pod
    with any role is excluded without this having to know which roles exist.
    """
    return f"app={app_name},!{SERVICE_ROLE_LABEL_KEY}"


#: The name of the container that runs the application itself, as rendered by
#: ``manifests/deployment.yaml.jinja``. A pod can carry more containers (a sidecar an
#: auth-wall puts in front of it), so anything reading "how is the application doing" --
#: its readiness, its image, its logs -- has to name this container rather than take the
#: first one it finds.
APPLICATION_CONTAINER_NAME = "app"


def is_platform_container(container: str) -> bool:
    """Whether a container of an application pod belongs to the platform, not to the tenant.

    ``manifests/deployment.yaml.jinja`` renders ``app`` and after it only the sidecars of
    services, so every other container in the pod is one the project cannot fix. The one
    place that decides this: the deployment card, the event messages and the rollout task
    must not word the same pod differently.
    """
    return bool(container) and container != APPLICATION_CONTAINER_NAME


def deployment_pod_selector(deployment_name: str) -> str:
    """Label selector for the application pods of a whole deployment, across its components.

    The per-component variant above asks "how is this component doing"; this one asks
    "what is running for this deployment" and gets every component's pods in one query.
    Both live here so the two selectors cannot drift apart -- they exclude the same
    service-owned pods for the same reason.

    ``component=application`` is on every pod ``manifests/deployment.yaml.jinja`` renders;
    the ``deployment`` label carries the deployment name. Together they scope the query to
    one deployment inside a namespace that also holds the other deployments of the project.
    """
    return f"deployment={deployment_name},component=application,!{SERVICE_ROLE_LABEL_KEY}"


def all_application_pods_selector() -> str:
    """Label selector for every application pod on the cluster, across projects.

    Next to the other two so the service-owned pods keep being excluded in one spelling
    instead of drifting apart.
    """
    return f"component=application,!{SERVICE_ROLE_LABEL_KEY}"


def is_application_pod(labels: dict[str, str]) -> bool:
    """Whether a pod carrying these labels is the application's own workload.

    The in-Python mirror of the selectors above, for the paths that reach a pod without
    a label selector doing the filtering (the OOM metric sweep reads a pod by name).
    Both halves matter: sleep-mode's waker carries the component's ``app``, ``deployment``
    and ``project`` labels AND ``component=application``, so only the absence of
    ``zad-role`` tells it apart -- and a pod that is not ours at all carries neither.
    """
    return labels.get("component") == "application" and SERVICE_ROLE_LABEL_KEY not in labels


@dataclass
class SecretFileSpec:
    """A SOPS secret manifest a service needs written for a deployment.

    A service declares *what* secret it needs; the shared writer
    (``ProjectManager._write_secret_file``) does the actual write -- to_k8s aliases,
    ``create_manifest_file``, obsolete-prune bookkeeping. The provider builds
    ``secret_pairs`` from its typed secret (via ``ctx.get_secret`` /
    ``ctx.cluster`` / settings); the shared writer stays service-agnostic.
    """

    #: The Kubernetes Secret name (e.g. ``get_secret_name(deployment_name)``). The
    #: manifest file is ``<secret_name>-secret.to-sops.yaml``.
    secret_name: str
    #: Base secret data (``typed_secret.to_k8s_secret_data()``, or raw pairs for the
    #: auth-wall cookie).
    secret_pairs: dict[str, str]
    #: Alias/secret bucket for cross-component alias resolution + logs (e.g.
    #: ``"database"``); None disables alias resolution (metrics, cookie).
    secret_type: str | None = None
    #: When True, resolve this deployment's aliases of ``secret_type`` into the pairs.
    resolve_aliases: bool = False
    #: Typed secret to register in the deployment's secret map before writing
    #: (``_add_secret_to_create``); only postgres does this today. None = skip.
    register_secret: Any = None
    #: Extra labels on the Secret's metadata.
    secret_labels: dict[str, str] | None = None
    #: Whether this secret counts as application configuration.
    #:
    #: Set False for a secret only the service's own auxiliary pod reads. The platform
    #: then keeps it out of the config-hash that restarts application pods when their
    #: configuration changes; a service says what its secret IS, and never has to know
    #: that such a hash exists.
    include_in_config_hash: bool = True
    #: When True, a value already in this secret's previous ciphertext wins over the one
    #: in ``secret_pairs``, which is then only the value for the first write.
    keep_existing_values: bool = False


@dataclass
class VolumeMountSpec:
    """One extra mount a service adds to the APPLICATION container.

    The volume itself comes from the ``volumes`` section of the service's own init or
    sidecar template; this says where the application sees it.
    """

    name: str
    mount_path: str
    read_only: bool = True
    #: Which single entry of the volume to mount, instead of the whole volume. For a mount
    #: inside a directory the pod already gets from elsewhere, such as ``/run/secrets``.
    sub_path: str | None = None


@dataclass(frozen=True)
class SidecarSpec:
    """One sidecar a service puts in the pod, and the resources it runs on by default.

    ``name`` is both the template name (``sidecar-<name>.yaml.jinja``) and the container
    name, so the resource tuner can address the container it measures. ``resources`` are
    the flat keys of ``project_file_handler`` and are the default the manifest renders
    without an override, as well as the floor the tuner stays above.
    """

    name: str
    resources: dict[str, str]


@dataclass
class ManifestContribution:
    """What a provider adds to a component's manifests.

    A declarative description the generic component loop merges into the template
    context -- the provider never touches the manifest generator itself. Three merge
    semantics, matching "a service may *add to*, *override* and *chain in front of* the
    base manifest":

    * ``env_from_secrets`` / ``sidecars`` / ``init_containers`` / ``volume_mounts`` are
      **additive** (the loop extends the base lists, in ``manifest_order``).
    * ``template_vars`` is an **override** (the loop ``update``s the base template
      context, so e.g. health-check replaces ``probe_scheme`` tcp -> http).
    * ``front_port`` **chains** (see the field below).

    ``manifest_order`` decides precedence when several providers override the same key.
    Two proxies chained in front do NOT use that: each declares ``front_port``, and the
    loop chains them so the inner one keeps the port of the outer one as its upstream.
    """

    #: Secret names to append to the pod's ``envFrom`` list, in ``manifest_order``.
    env_from_secrets: list[str] = field(default_factory=list)
    #: Plain (non-secret) environment variables to add to the container, in
    #: ``manifest_order``. **Additive**, merged into the ``env_vars`` template var rather
    #: than replacing it. Not a ``template_vars`` entry: that one is an override, so a
    #: service putting ``env_vars`` there wipes the component's own variables. For a value
    #: that IS a secret use ``secret_files`` + ``env_from_secrets``.
    env_vars: dict[str, str] = field(default_factory=dict)
    #: Template-context keys to override (merged with ``dict.update``).
    template_vars: dict[str, Any] = field(default_factory=dict)
    #: Sidecar names to append to the pod's ``sidecars`` list.
    sidecars: list[str] = field(default_factory=list)
    #: Init-container names to append to the pod's ``init_containers`` list, in
    #: ``manifest_order``. Each name points at ``init-<name>.yaml.jinja``, rendered with
    #: ``section`` the way a sidecar template is, so one template carries the container and
    #: the volumes it needs.
    init_containers: list[str] = field(default_factory=list)
    #: Extra mounts for the application container, in ``manifest_order``. The volume they
    #: name is declared in the ``volumes`` section of the contributing service's template.
    volume_mounts: list[VolumeMountSpec] = field(default_factory=list)
    #: SOPS secret manifests this service needs written.
    secret_files: list[SecretFileSpec] = field(default_factory=list)
    #: The port this sidecar fronts the pod on. The loop records the ``service_port`` it
    #: found as this sidecar's upstream and moves ``service_port`` here, so several
    #: fronting sidecars chain in ``manifest_order`` instead of fighting over one key.
    front_port: int | None = None


@dataclass
class ComponentHealth:
    """Observed pod health for one component after a sync.

    Both the inline deploy path (from ``DeploymentHealthError.failures``) and the
    fire-and-forget watcher (from ``PodHealthResult``) build this, so an observation hook
    reads one shape.
    """

    oom_detected: bool = False
    #: The containers that were OOM-killed: the application container, a sidecar, or
    #: both. Empty means the application container, which is what every caller reported
    #: before the detection became per container.
    oom_containers: list[str] = field(default_factory=list)
    crash_loop: bool = False
    image_pull_error: str | None = None
    #: pod-template-hash of the pod the OOM was seen on; None when unknown. The OOM
    #: observation hook tunes once per generation, so it needs to know which one.
    oom_pod_template_hash: str | None = None


@dataclass
class DeploymentObservationContext:
    """Inputs an after-sync observation handler needs (``ActionEvent.AFTER_SYNC``).

    The hook observes the running deployment's pod health and may mutate ``project_data``
    in place, but it never commits: the generic runner does a single
    ``save_and_commit_project`` for all hook outcomes together, so two services on this
    hook cannot race to two commits.

    ``component_health`` is keyed by component reference.
    """

    project_name: str
    deployment_name: str
    project_data: dict[str, Any]  # in-memory, mutable
    cluster: str
    namespace: str
    component_health: dict[str, ComponentHealth]


@dataclass
class ObservationOutcome:
    """What an observation hook reports back.

    The runner aggregates these across services: it commits once if any hook changed
    ``project_data``, queues a refresh if any asked, and surfaces failures/notices.
    """

    #: The hook mutated ``ctx.project_data`` and it should be committed.
    project_data_changed: bool = False
    #: A refresh task should be queued for this deployment.
    requeue_refresh: bool = False
    #: Blocking messages surfaced as sync failures.
    failures: list[str] = field(default_factory=list)
    #: Non-blocking messages for the task progress.
    notices: list[str] = field(default_factory=list)
    #: Pod generation the OOM tune answered, per component unique name. Recorded by the
    #: runner after the commit: an increase that was never written answers nothing.
    oom_tune_generations: dict[str, str | None] = field(default_factory=dict)


@dataclass
class DeploymentStateContext:
    """Inputs a service needs to answer "what do you know about this deployment"
    (``UIEvent.DEPLOYMENT_STATE``).

    Answer from the PROJECT FILE, not from the cluster: the project file is where a service
    records what it did (sleep-mode's ``deployments[].sleep``). The hook is synchronous and
    gets no connector, so a page render can ask it as cheaply as the health check does.
    """

    project_name: str
    project_data: dict[str, Any]
    #: The deployment being asked about.
    deployment: dict[str, Any]

    @property
    def deployment_name(self) -> str:
        return self.deployment.get("name", "")


@dataclass
class DeploymentStateFact:
    """One thing a service knows about a deployment.

    A **fact**, never a health verdict. A service says "this deployment is asleep and
    therefore has no application pods"; whether that makes the deployment healthy is the
    health check's judgement, made from the fact. So there is no ``healthy`` field here,
    and ``tests/test_deployment_state.py`` holds the shape to it: a service with a stale
    state would otherwise hide a real outage.

    ``expects_no_application_pods`` is the one operational consequence a service may
    state: the application's own pods are meant to be absent. It never excuses a problem
    observed on a pod that IS there.

    ``badge`` is the one word that belongs on the deployment card, text only -- no colour,
    no icon. Together with ``expects_no_application_pods`` it decides where that word
    lands:

    * badge + ``expects_no_application_pods`` -- nothing of the application is supposed
      to run, so the green "Healthy" that zero pods produce is the untruth this word
      takes the place of.
    * badge without it -- part of the deployment is still serving traffic, so the health
      verdict is still the thing to report and the word stands next to it.

    Only the green Healthy is ever replaced: Degraded, Progressing and Unknown are
    something really observed, and a state that hid them would make switching a
    component off a way to make a failure disappear.
    """

    #: ``ServiceType.value`` of the service that knows this.
    service: str
    #: One line, in the user's language, describing the situation.
    summary: str
    #: True when this service has deliberately scaled the application to zero pods.
    expects_no_application_pods: bool = False
    #: One or two words for the deployment card, or None to stay off the card.
    badge: str | None = None
    #: True when this fact only restates what a per-component listing already shows, so
    #: a display that shows that listing may leave this fact out.
    superseded_by_component_details: bool = False
    #: Extra data for a service's own rendering of the fact (never read by generic code
    #: for a decision).
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def service_name(self) -> str:
        """The reporting service's display name, for a template that shows the fact.

        Resolved here, so a template needs no registry lookup of its own. Falls back to the
        raw ``ServiceType`` value for a service that is not in the registry: a display name
        is not worth failing a page over.
        """
        from opi.services.services import ServiceAdapter
        from opi.services.services_enums import ServiceType

        try:
            definition = ServiceAdapter.SERVICE_DEFINITIONS.get(ServiceType(self.service))
        except ValueError:
            return self.service
        return definition.name if definition is not None else self.service


@dataclass
class PodShapeContext:
    """Inputs a service needs to answer what shape one component's pods take.

    Answer from the PROJECT FILE: the hook is synchronous, gets no connector, and runs
    both while the manifests are built and while a save is judged, so it has to be as
    cheap in the second place as in the first.
    """

    project_data: dict[str, Any]
    #: The deployment being rolled out.
    deployment: dict[str, Any]
    #: The component's entry in that deployment (``deployments[*]/components[*]``).
    deployment_component: dict[str, Any]
    #: The component DEFINITION the entry refers to, or ``{}`` for a dangling reference.
    component: dict[str, Any] = field(default_factory=dict)

    @property
    def deployment_name(self) -> str:
        return self.deployment.get("name", "")

    @property
    def component_reference(self) -> str:
        return self.deployment_component.get("reference", "")

    @property
    def cluster(self) -> str:
        return self.deployment.get("cluster", "")


@dataclass(frozen=True)
class PodShapeAnswer:
    """What one service asks of a component's pods: a minimum count, or a single pod.

    Exactly one of the two: ``at_least`` says this service needs at least that many pods
    running, ``single_pod`` says the option this service manages does not tolerate a second
    one and carries the reason a user reads.

    The two together on one component are a conflict, refused at save time
    (``pod_shape_conflicts``). A project file that already holds one renders with the
    single pod, because two pods on an RWO volume wedge on multi-attach anyway.

    ``preferably`` is a minimum that YIELDS to a single pod instead of conflicting with it:
    a blanket wish for every component of a deployment, where a component that cannot have
    a second pod is an answer and not a mistake. It renders with the single pod, silently
    and without refusing the save.
    """

    #: ``ServiceType.value`` of the service that asks this.
    service: str
    #: The minimum number of pods, or None when this answer is a ``single_pod``.
    minimum: int | None = None
    #: Why a second pod does not work, or None when this answer is an ``at_least``.
    single_pod_reason: str | None = None
    #: True when this minimum steps aside for a ``single_pod`` instead of conflicting with it.
    yields_to_single_pod: bool = False

    def __post_init__(self) -> None:
        if (self.minimum is None) == (self.single_pod_reason is None):
            raise ValueError(
                f"Dienst '{self.service}' moet precies een van beide antwoorden geven: "
                f"een minimumaantal pods of een reden waarom er maar een pod kan zijn"
            )
        if self.minimum is not None and self.minimum < 1:
            raise ValueError(f"Dienst '{self.service}' vraagt {self.minimum} pods; dat is er minder dan een")

    @classmethod
    def at_least(cls, service: ServiceType, minimum: int) -> PodShapeAnswer:
        """This service needs at least ``minimum`` pods of the component."""
        return cls(service=service.value, minimum=minimum)

    @classmethod
    def preferably(cls, service: ServiceType, minimum: int) -> PodShapeAnswer:
        """This service would like ``minimum`` pods, unless another service allows only one."""
        return cls(service=service.value, minimum=minimum, yields_to_single_pod=True)

    @classmethod
    def single_pod(cls, service: ServiceType, reason: str) -> PodShapeAnswer:
        """This service's option does not tolerate a second pod, for ``reason``."""
        return cls(service=service.value, single_pod_reason=reason)

    @property
    def service_name(self) -> str:
        """The asking service's display name, for the refusal that names both sides."""
        from opi.services.services import ServiceAdapter
        from opi.services.services_enums import ServiceType

        try:
            definition = ServiceAdapter.SERVICE_DEFINITIONS.get(ServiceType(self.service))
        except ValueError:
            return self.service
        return definition.name if definition is not None else self.service


@dataclass
class RedeployContext:
    """Inputs a service needs when new content is rolled out onto a deployment
    (``ActionEvent.REDEPLOY``).

    The writing counterpart of ``DeploymentStateContext``: that hook asks a service what
    state it put a deployment in, this one tells it that the state describes content that
    is no longer there. It is about the ACTION, not about the image: an image update and a
    deployment upsert are the same event as far as recorded state is concerned.

    ``project_data`` is the in-memory dict the caller is about to commit, and a hook
    mutates it in place: the caller does ONE commit for the rollout and every state
    cleanup together, so two services cannot race to two commits.
    """

    project_name: str
    project_data: dict[str, Any]  # in-memory, mutable
    #: The deployment being rolled out, as it appears in ``project_data``.
    deployment: dict[str, Any]
    #: ``reference`` of every component this rollout put new content on. Empty means the
    #: action touched no component in particular; a service whose state is per-component
    #: then has nothing to clear, while a per-deployment state (sleep) still does.
    component_names: list[str] = field(default_factory=list)

    @property
    def deployment_name(self) -> str:
        return self.deployment.get("name", "")

    @property
    def cluster(self) -> str:
        return self.deployment.get("cluster", "")


@dataclass
class PlatformStartupContext:
    """Inputs a service needs to install its platform side when OPI starts
    (``ActionEvent.PLATFORM_STARTUP``).

    The one event without a project: it fires once per boot for the cluster this OPI
    manages, and only for a service that ``available_on_cluster`` says the cluster can
    deliver. A handler is idempotent, because every restart fires it again.
    """

    #: The cluster this OPI manages (``settings.CLUSTER_MANAGER``).
    cluster: str


@dataclass
class DetailPageSection:
    """A read-only section a service renders on the project-details page.

    The service owns both the template and its data; the detail page loops over what the
    project's selected services return instead of hardcoding a per-service
    ``{% include %}``. The read-only counterpart of ``config_form_section``.

    ``template`` is any path the app Jinja environment can resolve. Service-owned
    templates live next to the service under ``opi/services/catalog/<svc>/`` and are
    addressed as ``<svc>/<file>`` -- the catalog directory is on the template search
    path (see ``opi/core/templates.py``).
    """

    #: Template path resolvable by the app Jinja env (e.g. ``keycloak/section-detail.html.j2``).
    template: str
    #: Data the template reads, exposed to the include as ``section.context``.
    context: dict[str, Any] = field(default_factory=dict)
    #: The help of the service that contributed it; ``collect_detail_page_sections`` fills it.
    help_template: str | None = None


@dataclass
class ProjectPageContext:
    """Inputs a service needs to render its project-level detail-page block
    (``UIEvent.PROJECT_SECTIONS``).

    ``project_data`` is the DECRYPTED project dict, so a service can surface the
    credentials it manages; ``can`` answers whether this caller may perform an action, so
    a block that shows a secret reads the same rule as the route behind it instead of
    naming a role of its own. A block that may show nothing simply omits itself.
    """

    project_data: dict[str, Any]
    can: Callable[[Action], bool]


@dataclass
class DeploymentPageContext:
    """Inputs a service needs to render its per-deployment detail-page block.

    ``UIEvent.PROJECT_SECTIONS`` covers the project level; this hook runs per deployment
    (backups, metrics, the deployment action buttons) and returns the same list of
    ``DetailPageSection``.

    ``project_data`` is the DECRYPTED project dict and ``deployment`` the deployment
    being rendered. ``backend_available`` carries the optional back-ends the view
    already probed for the page (``prometheus``, ``backups``): a service must not call
    a connector itself, so the one place that knows passes the answer in.
    """

    project_data: dict[str, Any]
    deployment: dict[str, Any]
    user_roles: list[str]
    #: The cluster this OPI instance manages (``settings.CLUSTER_MANAGER``).
    current_cluster: str
    #: Probed availability of optional platform back-ends, keyed by name.
    backend_available: dict[str, bool] = field(default_factory=dict)


@dataclass
class DeploymentManifestContext:
    """Inputs a service needs to contribute deployment-wide manifests.

    Unlike ``ManifestContext`` (which runs once per component), this runs once per
    deployment, after the component loop. A service that needs a resource scoped to the
    whole deployment -- a NetworkPolicy that references the deployment's peers, say --
    contributes here. ``project_data`` is the full project dict so the service can read its
    own project- and deployment-level config; ``deployment`` is the current deployment dict;
    ``namespace`` is already cluster-prefixed.
    """

    project_name: str
    project_data: dict[str, Any]
    deployment: dict[str, Any]
    cluster: str
    namespace: str


@dataclass
class DeploymentManifestSpec:
    """One deployment-wide manifest a service asks the generic emitter to write.

    The service returns a declarative spec; ``project_manager`` renders ``template_path``
    with ``values`` and writes ``<filename>.yaml``. ``filename`` MUST start with
    ``f"{deployment_name}-{service_type.value}-"`` -- the obsolete-manifest prune
    (``_prune_obsolete_service_manifests``) keys on that prefix to remove a service's files
    when it is switched off or stops contributing.
    """

    #: Basename without ``.yaml``. Must start with ``f"{deployment}-{service_type.value}-"``.
    filename: str
    #: Template path resolvable relative to the ``manifests/`` directory.
    template_path: str
    values: dict[str, Any]


@dataclass
class ProjectManifestContext:
    """Inputs a service needs to contribute PROJECT-wide manifests.

    These land in ``<cluster>/<project>/_project/``, which has its own kustomization and
    ArgoCD application and holds what is scoped to the namespace rather than to one
    deployment. Unlike ``DeploymentManifestContext`` this runs once per project.
    """

    project_name: str
    project_data: dict[str, Any]
    cluster: str
    namespace: str


@dataclass
class ProjectManifestSpec:
    """One project-wide manifest a service asks the generic emitter to write.

    Same shape as ``DeploymentManifestSpec``, one level up.
    """

    #: Basename without ``.yaml``. Must start with ``f"{service_type.value}-"``.
    filename: str
    #: Template path resolvable relative to the ``manifests/`` directory.
    template_path: str
    values: dict[str, Any]
    #: Whether the rendered file must be SOPS-encrypted before it is committed.
    encrypt: bool = False


class Service(ABC):
    """One subclass per ``ServiceType``; the single declarative home for a service.

    A subclass sets ``service_type`` AND its own ``definition``: the metadata of a service
    lives in that service's own package, next to its config model, its editables and its
    templates. ``ServiceAdapter.SERVICE_DEFINITIONS`` is derived from what the services
    declare here (see ``opi.services.registry``), not the other way around.
    ``__init_subclass__`` enforces the pairing.

    Config shape + versioning
    -------------------------
    A configurable service owns its config as a self-contained, independently versioned
    unit:

    * ``config_model`` -- a Pydantic model that is both the value guardrail and the
      source of the service's JSON-schema fragment. The service's config in the
      project file is validated against it; the global ``project_v2.json`` validates
      only the envelope and stays stable as service configs evolve.
    * ``config_schema_version`` -- the service's *current* ("hub"/storage) schema
      version as a ``major.minor`` string. Each service versions independently, and
      every comparison of one runs through ``SchemaVersion``, so 1.10 is newer than 1.9.
    * ``config_migration_steps`` -- the ordered forward steps, each stamped with the
      version it brings the config to.
    * ``migrate_config`` -- forward-only conversion (spoke -> hub). ZAD never serves
      old versions to clients; it only ever reads a possibly-old file and writes the
      current version, so no down-conversion is needed. Convert-then-validate: an
      older config is migrated forward, then validated against ``config_model``.

    A service that takes no config (``namespace-redis``, ``platform``) leaves both
    ``config_model`` and ``config_schema_version`` as ``None`` and inherits the no-op
    defaults. Every service that does carry config declares both.
    """

    #: The service this provider handles. Set by each concrete subclass.
    service_type: ClassVar[ServiceType]
    #: This service's metadata (name, icon, binding, variables, ...). Declared by the
    #: concrete subclass in its own package, so nothing about a service lives outside
    #: its directory. ``__init_subclass__`` rejects a subclass that forgets it.
    definition: ClassVar[ServiceDefinition]

    #: The service succeeding this one, or None. See ``replaced_on_cluster``. Not to be
    #: confused with ``superseded_by_component_details``, which is a fact on the deployment
    #: card and says nothing about the catalog.
    replaced_by: ClassVar[ServiceType | None] = None

    #: Pydantic model for this service's config, or None if it takes no config.
    config_model: ClassVar[type[BaseModel] | None] = None
    #: Current config schema version (major.minor), or None for a service that takes no
    #: config. The pairing with config_model is enforced by
    #: tests/test_service_config_schema.py.
    config_schema_version: ClassVar[str | None] = None
    #: Migration steps in ascending order, each stamped with the version it leads to. The last
    #: one lands on ``config_schema_version``. ``__init_subclass__`` enforces that, stamps
    #: compared as ``SchemaVersion``.
    config_migration_steps: ClassVar[tuple[tuple[str, ConfigMigrationStep], ...]] = ()

    #: Wizard/edit config-section id for this service, or None if the service has no config
    #: UI. The FormSection object itself lives in the forms layer (wizard_sections); this is
    #: only the declarative link, so this module stays free of forms imports. The forms layer
    #: derives SERVICE_CONFIG_SECTIONS / EDIT_SECTIONS by iterating the registry.
    config_section_id: ClassVar[str | None] = None
    #: Modal-edit flow id for this service's config, or None. SERVICE_CONFIG_MODAL_FLOWS
    #: is derived from this.
    modal_flow_id: ClassVar[str | None] = None

    #: Display order of this service's ``config_component_layout()`` nodes within the
    #: per-component form; lower shows first.
    config_component_order: ClassVar[int] = 100

    #: Whether the CONFIG of this service at the component layer is at the same time its
    #: SELECTION, so there is no separate on/off for it on a component. What follows from
    #: it, and when to declare it: ``docs/development/services.md``.
    component_selection_follows_config: ClassVar[bool] = False

    #: Layers where this service carries config but deliberately offers no form, mapped
    #: to the reason. Clone state OPI writes itself is the obvious case; so is a layer that
    #: is API-only on purpose. Writing the reason down is what keeps a missing form section
    #: distinguishable from a forgotten one.
    #: ``tests/test_service_config_layers.py`` holds every service to this.
    form_exempt_layers: ClassVar[dict[ConfigLayer, str]] = {}

    #: Layers beyond the three standard ones whose generated config-write route this service
    #: asks for. Only ``DEPLOYMENT_COMPONENT`` can be added: a route there writes one
    #: component's override inside one deployment, and for most services with config on that
    #: layer that is the platform's own state rather than a caller's setting. Opt-in and not
    #: automatic, so adding config on that layer never publishes an endpoint by accident.
    config_api_write_layers: ClassVar[frozenset[ConfigLayer]] = frozenset()

    #: For a SYSTEM service that owns a plain project-file property instead of a block
    #: in a ``services:`` list (``user-env-vars``, ``aliases``), the property key it
    #: owns. Generic validation walks the layers this service declares editables for and
    #: validates that key against ``config_model``; None means "config lives in the
    #: services list", which is the normal case.
    owned_property: ClassVar[str | None] = None

    #: Whether that owned property is a key/value map the API can manage entry by entry.
    #: Set together with ``owned_property``; False means "not a values map", and then no
    #: ``/values/...`` endpoints are generated. The layers those endpoints cover are the ones
    #: the service already declares (``config_layers()``), so the API can never address a
    #: layer the project schema has no place for -- which is why ``aliases`` gets
    #: component-level endpoints only. ``opi/services/component_values.py`` implements it.
    owned_values_map: ClassVar[bool] = False

    #: A TEMPORARY FACADE: the config keys this IS a list of in the project file, but which
    #: the API shows as ONE object -- the PUT body takes the entry itself, the GET returns the
    #: entry itself. Today there is always exactly one (``invite.active``: the form pins it to
    #: min == max == 1).
    #:
    #: The schema, the storage, ``config_model`` and the committed schema fragment are and
    #: stay a list. Take the name out here and the list surface is back, without a migration
    #: and without anything changing on disk.
    #:
    #: The facade may only exist while it is true: when the file holds more entries, the read
    #: and write route refuse with a 409 instead of showing the first and overwriting the rest.
    #: With an invite that loss is unrecoverable, because the project file is the only place
    #: that invitation lives and an overwritten link is invalid at once for whoever already had
    #: it. The PATCH on the list stays and is the way out. All of that sits in one place,
    #: ``opi/services/config_singular.py``.
    api_singular_lists: ClassVar[frozenset[str]] = frozenset()

    #: Order in the generic provisioning loop; lower runs first. Only meaningful for
    #: providers that override ``provision``. The four provisioning providers run
    #: db -> minio -> keycloak -> redis.
    provision_order: ClassVar[int] = 100

    #: Manager key for server-side cleanup on removal, or None if the service has no
    #: server-side resources to clean up. Resolved via RemovalContext.get_manager.
    cleanup_manager_key: ClassVar[ManagerKey | None] = None

    #: Manager key for the cleanup of resources that belong to the PROJECT and not to one
    #: deployment, or None when the service has none. Its manager carries
    #: ``delete_resources_for_project``; resolved via ProjectRemovalContext.get_manager.
    project_cleanup_manager_key: ClassVar[ManagerKey | None] = None

    #: Per-deployment secret whose name is added to the pod's ``envFrom`` when a
    #: component uses this service, or None. The base
    #: ``contribute_manifest_context`` derives the name via
    #: ``manifest_secret_class.get_secret_name(deployment_name)``.
    manifest_secret_class: ClassVar[type[BaseSecret] | None] = None
    #: Order of this provider's contribution in the generic manifest loop; lower runs
    #: first. The envFrom append order is db 10, minio 20, keycloak 30, redis 40,
    #: metrics 50.
    manifest_order: ClassVar[int] = 100
    #: The port this service's sidecar fronts the pod on, or None when it does not front
    #: the pod. Read by ``component_fronting_services`` so a caller holding only the project
    #: file knows which port a component is reached on.
    front_port: ClassVar[int | None] = None
    #: The sidecars this service adds to a component's pod, with the resources they run
    #: on by default. The single declaration: ``contribute_manifest_context`` names them
    #: through ``sidecar_names``, the manifest renders their resources, and the resource
    #: tuner measures and tunes each one as a container of its own.
    sidecars: ClassVar[tuple[SidecarSpec, ...]] = ()
    #: Service types that activate this provider's manifest contribution. Empty means
    #: "just my own service_type"; the shared postgres/redis providers override this to
    #: also fire for their namespace variant (mirroring the provisioning grouping), so
    #: exactly one provider contributes per manager.
    manifest_activated_by: ClassVar[tuple[ServiceType, ...]] = ()

    #: This service's event handlers, event -> ``(method name, order)`` in ``@on(...,
    #: order=)`` order. Derived from the decorated methods of the class (mixins included)
    #: by ``__init_subclass__``.
    event_handlers: ClassVar[dict[ServiceEvent, list[tuple[str, int]]]] = {}

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        cls.event_handlers = collect_event_handlers(cls)
        cls._check_config_migration_steps()
        # A concrete provider must declare which service it is AND what that service
        # is (its definition), both in its own package. Abstract intermediate
        # subclasses (no service_type) are allowed and simply skipped.
        service_type = cls.__dict__.get("service_type")
        if service_type is None:
            return
        definition = cls.__dict__.get("definition")
        if definition is None:
            raise TypeError(
                f"{cls.__name__} declares service_type {service_type.value!r} but no 'definition'. "
                f"Every service carries its own ServiceDefinition in its own package."
            )
        if not isinstance(definition, ServiceDefinition):
            raise TypeError(f"{cls.__name__}.definition must be a ServiceDefinition, got {type(definition).__name__}")

    @classmethod
    def _check_config_migration_steps(cls) -> None:
        """Check that migration steps end on the current version, in ascending order.

        A text sort puts 1.10 before 1.9, so the stamps are compared as ``SchemaVersion``; an
        unreadable stamp fails here, at load time, instead of on the first project file that
        carries it.
        """
        versions = [parse_schema_version(version) for version, _ in cls.config_migration_steps]
        if versions != sorted(set(versions)):
            raise TypeError(
                f"{cls.__name__}.config_migration_steps must be in ascending version order "
                f"without repeats, got {[str(version) for version in versions]}"
            )
        if not versions:
            return
        current = None if cls.config_schema_version is None else parse_schema_version(cls.config_schema_version)
        if versions[-1] != current:
            raise TypeError(
                f"{cls.__name__}: the last config migration step lands on {versions[-1]}, "
                f"but config_schema_version is {cls.config_schema_version!r}"
            )

    @property
    def sidecar_names(self) -> list[str]:
        """This service's sidecar names, as ``ManifestContribution.sidecars`` carries them."""
        return [spec.name for spec in self.sidecars]

    def config_model_for(self, layer: ConfigLayer) -> type[BaseModel] | None:
        """The model that validates this service's config *at ``layer``*.

        Almost always ``config_model``: one shape, wherever it appears. The exception is a
        service that carries genuinely different content per layer, and there is one today.
        persistent-storage and temp-storage hold mount specs on the component, but per-mount
        clone state on the deployment-component, so a single model cannot describe both.

        Returning None means "not validated at this layer", which is what a service without
        a model gets.
        """
        return self.config_model

    def config_api_body_model(self, layer: ConfigLayer) -> type[BaseModel] | None:
        """The request body of the generated config-write route at ``layer``.

        ``config_model_for`` by default: what you write is what is stored. A service whose
        stored shape at a layer is not what a caller writes returns its own model, and the
        storage pair does: on the deployment-component layer each record also carries the
        state the platform keeps for that volume, and a caller sets only the size.
        """
        return self.config_model_for(layer)

    def validate_config_write(self, write: ConfigWrite) -> list[str]:
        """This service's rules on one config WRITE, as messages (none by default).

        For a rule the config model cannot judge because it needs the project: a storage
        override names a volume, and whether that volume exists is a fact about the
        component. Messages turn into a 422 before anything is enqueued, so the caller is
        told instead of the write landing as a setting that does nothing.
        """
        return []

    def data_model_for(self, layer: ConfigLayer) -> type[BaseModel] | None:
        """The model that validates this service's DEFINE-side payload at ``layer``.

        A definition does not live under ``config`` but under ``data`` on the service
        entry, because it is not configuration of a use -- it is the thing being used.
        Only a service with a ``ConfigRole.DEFINE`` layer has one; everything else
        returns None and is skipped by the validation walk.
        """
        return None

    def summarize_data(self, data: Any, private_key: str) -> Any:  # noqa: ANN401  # the DEFINE payload of a service
        """What a read may show of this service's DEFINE-side payload at that layer.

        A definition is the thing being used, so it is the one place in a project file
        where the payload IS the secret -- for attachments, the file. The read endpoints
        drop ``data`` wholesale, and the service, and only the service, says what of its
        definition may still be described. Default None, nothing. A service that answers
        must never return content; it returns facts *about* the content.

        *private_key* is the project's decoded AGE private key, because a definition is
        stored encrypted and there is nothing to describe without opening it.
        """
        return None

    def config_roles(self, layer: ConfigLayer) -> tuple[ConfigRole, ...]:
        """What this service's config at ``layer`` is: define, use and/or bind.

        The default is ``(USE,)`` for every layer the service carries config on and
        ``()`` for the rest: config on a component says "this component uses this
        service, thus". That is the honest reading for nearly the whole catalog, where
        there is nothing to define and the binding is implied by the service itself.

        A service whose layers mean more than that says so -- attachments defines a
        catalog at project level and both uses and binds at component level.
        ``tests/test_service_config_roles.py`` holds every service to naming a role for
        each layer it carries config on.
        """
        return (ConfigRole.USE,) if layer in self.config_layers() else ()

    def migrate_config(self, config: ServiceConfigData, from_version: str) -> ServiceConfigData:
        """Bring an older config forward to ``config_schema_version`` (the hub).

        Forward only (spoke -> hub): runs every step from ``config_migration_steps`` the stored
        version has not had yet, in order. A service still on its first version declares no
        steps, and this is then the identity. Keep every step simple and lossless.

        ``config`` is a dict for most services, or a list for services whose config is a
        sequence (storage mounts, for instance).
        """
        stored = parse_schema_version(from_version)
        for step_version, step in self.config_migration_steps:
            if stored < parse_schema_version(step_version):
                config = step(config)
        return config

    def validate_config(
        self,
        raw_config: ServiceConfigData | None = None,
        from_version: str | None = None,
        context: dict[str, Any] | None = None,
    ) -> BaseModel:
        """Migrate (if needed) then validate this service's config; fail closed.

        ``from_version`` is the version stamped on the project-file entry; ``None``
        means the entry predates versioning and is treated as this service's current
        version (the config already matches the current model). Raises
        ``pydantic.ValidationError`` on bad values, or ``TypeError`` if the service
        takes no config.

        ``raw_config`` may be a dict (most services) or a list (sequence configs
        such as storage mounts). ``None`` defaults to an empty dict, which suits
        dict-config services; list-config services are always passed their list.

        ``context`` is handed to Pydantic as validation context, for the one thing a
        model cannot see for itself: whether it is looking at a value someone is
        submitting now or at one that has been in the project file for a year. The
        storage services use it for their size ceiling (see
        ``catalog/shared/storage.STORED_CONTEXT_KEY``); every other model ignores it.
        """
        if self.config_model is None:
            raise TypeError(f"Service '{self.service_type.value}' takes no config")
        if self.config_schema_version is None:
            msg = f"Service '{self.service_type.value}' has a config_model but no config_schema_version"
            raise TypeError(msg)
        config: ServiceConfigData = {} if raw_config is None else raw_config
        migrated = self.migrate_config(config, from_version or self.config_schema_version)
        return self.config_model.model_validate(migrated, context=context)

    # Config field ownership: a service owns the fields it needs and exposes them per layer
    # and per consumer. ``config_editables`` is the DATA (yaml_path + validator + default)
    # for a service's config at a layer; ``config_form_section`` is the wizard/embed UI view;
    # ``config_api_fields`` the field names the API/YAML accepts (derived from the model via
    # ``config_model_field_names`` for modelled services). The config-validation chokepoint
    # (``manager/project_validation.py``) reads the last two to report a service's accepted
    # config fields when its config fails validation; the defaults are empty, so a service
    # with no config keeps working. A service imports the forms building blocks inside the
    # method, so this module and registry.py stay free of forms imports at load time.

    def config_editables(self, layer: ConfigLayer) -> list[Editable]:
        """The DATA editables this service contributes at ``layer`` (default none)."""
        return []

    def config_settings(self) -> tuple[ConfigSetting, ...]:
        """The config fields a project may set, each with the room this service allows.

        A bound on a user-settable field is a platform decision, so it belongs to the
        service and not to whoever writes the project file. The merge (``resolve_setting``),
        the project-file validation and the wizard field all read this one declaration.

        Nothing declared means nothing extra is checked and nothing extra is settable. See
        ``opi/services/catalog/config_settings.py`` for the three kinds of bound.
        """
        return ()

    def config_setting(self, path: str) -> ConfigSetting:
        """The declaration for one field, or a refusal.

        What a service does not declare is not settable -- there is no "it happens to be
        in the model, so you can set it".

        Raises:
            SettingError: if this service does not open ``path`` up at all.
        """
        # Imported here and not at module scope: config_settings imports ConfigLayer and
        # config_path from this module, so the runtime dependency only goes one way.
        from opi.services.catalog.config_settings import SettingError

        for setting in self.config_settings():
            if setting.path == path:
                return setting
        raise SettingError(f"Dienst '{self.service_type.value}' heeft geen instelbaar veld '{path}'.")

    def config_form_section(self, layer: ConfigLayer) -> FormSection | None:
        """The wizard/edit config section this service contributes at ``layer``, or None.

        The forms layer sources its per-service sections from here. A PROJECT-level section
        is a standalone wizard step and the service builds it itself (keycloak,
        sleep-mode, ...).

        The other three layers are different: those fields are *embedded* in the form the
        user is already in (the component form, the deployment-edit form) rather than shown
        as their own step. This default builds that section from what the service already
        declares for the layer (its visualizers + its layout nodes). A service with no
        fields at the layer still returns None, so a deployment-level service with its own
        modal (``deployment_form_section``) keeps answering for itself.

        Answering the hook at the layer where the config actually lives is what
        ``tests/test_service_config_layers.py`` locks: a service that carries config
        somewhere either has a section there or names the layer in ``form_exempt_layers``
        with the reason it has no form.
        """
        from opi.forms.visualizers.sections import FormSection

        if layer is ConfigLayer.COMPONENT:
            visualizers, layout = self.config_component_visualizers(), self.config_component_layout()
            title = f"{self.definition.name} (per component)"
        elif layer is ConfigLayer.DEPLOYMENT_COMPONENT:
            visualizers, layout = (
                self.config_deployment_component_visualizers(),
                self.config_deployment_component_layout(),
            )
            title = f"{self.definition.name} (per deployment-component)"
        elif layer is ConfigLayer.DEPLOYMENT:
            visualizers, layout = self.config_deployment_visualizers(), self.config_deployment_layout()
            title = f"{self.definition.name} (per deployment)"
        else:
            return None

        if not visualizers:
            return None
        return FormSection(
            section_id=f"{self.service_type.value}-{layer.value}-config",
            title=title,
            editables=visualizers,
            layout=layout,
            post_save_action="process_project",
        )

    def api_actions(self) -> list[ServiceAction]:
        """Extra API actions this service declares beyond the generic config endpoints.

        An action is where a service says "I can do something the form has no field for" --
        uploading an attachment, say: a file is not a config block and arrives as multipart.
        The declaration (``opi/services/catalog/actions.py``) carries the fields, their
        meaning, their verbs and an example; route and documentation are derived from it.
        """
        return []

    def validate_owned_value(self, key: str, value: str) -> None:  # noqa: B027 - opt-in hook, no default rule
        """The rule this service puts on one of its own values, beyond the shared ones.

        Called on every write through the ``/values/...`` endpoints and again on the
        write path itself, before anything is stored. Raise ``ComponentValuesError`` to
        refuse the value; the API turns that into a 422 naming the key.

        Default: no rule. ``user-env-vars`` deliberately has none -- a dollar sign in a
        password is not a typo -- while ``aliases`` requires its value to reference a
        platform variable that exists.
        """

    def owned_value_is_secret(self, key: str, value: str) -> bool:
        """Whether a stored value must be masked when it is read back.

        Default: yes. A stored value is a secret until the service that owns it says
        otherwise. Called with the DECRYPTED value, the only form in which the question can
        be answered.

        ``aliases`` is the one service that says otherwise: its values are references to a
        platform variable (``$DATABASE_SERVER_HOST``), the reference IS the coupling, and
        masking it hides the only thing a reader was asking about. The values of
        ``user-env-vars`` are never handed back, and there is no flag, no opt-in and no
        per-value exception: those values CAN hold secrets, and a read path is exactly as
        easy for an automated client that has been talked into asking as for the person who
        owns the project. Do not "make the two consistent" by opening up the env-var side.
        """
        return True

    def config_layers(self) -> list[ConfigLayer]:
        """The layers at which this service carries config, measured from its own hooks.

        A layer counts when the service declares editables for it, accepts API fields
        for it, hooks layout nodes into that layer's form, opens a config setting up on
        it, or carries a DEFINE-side payload there. Derived rather than declared, so it
        cannot drift from the implementation.
        """
        layers = []
        for layer in ConfigLayer:
            if self.data_model_for(layer) is not None:
                layers.append(layer)
                continue
            has_layout = (
                bool(self.config_component_layout())
                if layer is ConfigLayer.COMPONENT
                else bool(self.config_deployment_component_layout())
                if layer is ConfigLayer.DEPLOYMENT_COMPONENT
                else bool(self.config_deployment_layout())
                if layer is ConfigLayer.DEPLOYMENT
                else False
            )
            has_setting = any(setting.allows(layer) for setting in self.config_settings())
            if self.config_editables(layer) or self.config_api_fields(layer) or has_layout or has_setting:
                layers.append(layer)
        return layers

    # Implicit project selection. The base answer is the safe one -- no, select the service
    # at project level first -- so a new service is never implicitly enrolled because nobody
    # thought about it. A service that may enrol itself says so, and says what its
    # project-level entry then contains.

    #: Whether hanging this service on a component/deployment may also add it to the
    #: project's ``services`` list, without anyone selecting it there. False (the safe
    #: answer) for every service that does not say otherwise; a service whose approvals
    #: say the implicit config needs a request is never implicit, whatever it sets here.
    #: Only asked of a service that HAS a project layer -- without one there is no
    #: decision to protect.
    allows_implicit_project_selection: ClassVar[bool] = False

    def implicit_project_config(self) -> ServiceConfigData | None:
        """The project-level config this service starts with when enrolled implicitly.

        None (the default) means "a bare selection": the service's name in the project's
        ``services`` list and no config block, which is right for a service whose config
        model is all defaults or that carries no project-level config at all. A service
        that needs content in the project file to be meaningful returns it here.

        Only meaningful for a service that carries a project layer; whatever it returns
        must validate against the service's project-layer model, which
        ``implicit_project_entry`` checks.
        """
        return None

    def implicit_project_entry(self) -> str | dict[str, Any] | None:
        """This service's project-file entry when it is enrolled implicitly, or None.

        None means "not allowed": the caller has to select the service at project level
        first, and says so in its error. Otherwise the entry is the bare service name,
        or a ``{name, config}`` record when the service supplies a default config.

        Three rules are enforced here rather than left to each service:

        * a service without a project layer in ``config_layers()`` is always a bare
          selection: there is no project-level decision to make and no endpoint to make it
          with, so refusing would send the caller to a layer that does not exist. This
          outranks the two rules below, which both protect a project-level decision;
        * a service may never enrol itself into a state that needs approving. Not the
          mere presence of an ``ApprovalSpec``: the spec is asked whether the config the
          service would enrol with needs a request (``requires_approval``). A
          ``service_use_approval`` always says yes, so such a service stays non-implicit;
          a ``config_value_approval`` says yes only for the value its predicate names, so
          a service whose default config is the narrow one still enrols itself;
        * a service that says yes must produce an entry that validates. If its default
          project config does not pass its own project-layer model, that is a programming
          error in the service and it fails loudly here instead of writing a project file
          that the save chokepoint will reject.
        """
        config = self.implicit_project_config()
        has_project_layer = ConfigLayer.PROJECT in self.config_layers()
        model = self.config_model_for(ConfigLayer.PROJECT) if has_project_layer else None

        if config is not None and model is None:
            raise TypeError(
                f"{type(self).__name__} supplies an implicit project config but carries no config at the "
                f"project layer, so the config has nowhere to go."
            )

        if not has_project_layer:
            # Nothing to decide at project level, and no endpoint to decide it with:
            # refusing would name a layer the caller cannot reach.
            return self.service_type.value

        if not self.allows_implicit_project_selection:
            return None
        if self.enabling_needs_approval():
            return None

        if model is not None:
            try:
                model.model_validate({} if config is None else config)
            except ValidationError as exc:
                raise TypeError(
                    f"{type(self).__name__} allows implicit project selection but its default project config does "
                    f"not validate against {model.__name__}; a service can only enrol itself with a config that "
                    f"keeps the project file valid."
                ) from exc

        if config is None:
            return self.service_type.value
        return {"name": self.service_type.value, "config": config}

    def web_routers(self) -> list[Any]:
        """The ``APIRouter``s for this service's blocks (fragments, modals).

        Return the SAME router object from every owner; the collector mounts it once.
        """
        return []

    def event_sources(self) -> list[EventSource]:
        """The event sources this service brings, so another system can report a change.

        A source names the way in, who may use it and the handler that translates a raw
        message into restarts; ``features/inkomende-events.md`` has the two ways in and
        their guard. A source only exists on a cluster where the service does, because
        ``available_on_cluster`` filters this list.
        """
        return []

    async def retention(self) -> dict[str, int]:
        """Drop what this service keeps past its own retention term (default nothing).

        The nightly audit retention run calls this after its own two passes, so a term of
        its own needs no scheduler of its own. The keys name what was dropped, the values
        say how many rows; the caller logs nothing else.
        """
        return {}

    def config_component_layout(self) -> list[LayoutChild]:
        """Layout node(s) this service HOOKS INTO the per-component form (default none).

        Component-level services (storage, metrics-scraper, ...) don't get a standalone
        wizard step -- their fields live inside the component definition. This is the
        hook point: the component form assembly collects each service's nodes and
        inserts them, in registry order.
        """
        return []

    def config_component_visualizers(self) -> list[EditableVisualizer]:
        """The visualizers this service contributes to the per-component form (default none).

        The visualizer counterpart of ``config_editables(ConfigLayer.COMPONENT)``: the
        component-form aggregation (``COMPONENTS_SEQUENCE``) collects each service's
        visualizers in ``config_component_order``."""
        return []

    def component_form_notices(self) -> list[EditableVisualizer]:
        """Information blocks this service hands to the component form.

        A service may have something to SAY at a layer where it has nothing to CONFIGURE. The
        authorization wall is the case this hook exists for: it is switched on per component
        (that is where the oauth2-proxy joins the pod) while its only setting is project wide,
        so in the component form there is something to explain and nothing to fill in.

        Do not hang such a block on ``config_component_visualizers`` plus
        ``config_component_layout`` instead: the layout hook counts towards
        ``config_layers()``, so the service would claim a config layer it does not have and
        the API would gain a config route for something that cannot be set. This hook does
        not touch ``config_layers()``.

        Every block is a readonly visualizer on a path of its own; readonly means processing
        skips it, so none of it reaches the project file. The component form puts them below
        the service picker, each as a card of its own, in ``config_component_order``.
        """
        return []

    def config_deployment_component_layout(self) -> list[LayoutChild]:
        """Layout node(s) this service hooks into the per-deployment component form.

        The deployment-component counterpart of ``config_component_layout()``: fields a
        deployment overrides on one of its components (``user-env-vars`` today), in
        ``config_component_order``.
        """
        return []

    def config_deployment_component_visualizers(self) -> list[EditableVisualizer]:
        """The visualizers this service contributes to the per-deployment component form."""
        return []

    def config_deployment_layout(self) -> list[LayoutChild]:
        """Layout node(s) this service hooks into the deployment-edit form itself.

        The deployment counterpart of ``config_component_layout()``: a field of the
        deployment as a whole, next to its environment and above its components. A service
        whose deployment config is a block of its own keeps its own modal
        (``deployment_form_section``) instead; this hook is for a service with one or two
        fields that belong in the form the user is already in.
        """
        return []

    def config_deployment_visualizers(self) -> list[EditableVisualizer]:
        """The visualizers this service contributes to the deployment-edit form."""
        return []

    def config_api_fields(self, layer: ConfigLayer) -> list[str]:
        """The config field names the API accepts at ``layer`` (default none).

        Services with a ``config_model`` derive these from the model (see
        ``config_model_field_names``) rather than re-declaring them."""
        return []

    def config_model_field_names(self, layer: ConfigLayer | None = None) -> list[str]:
        """The field names of this service's config model at ``layer`` (alias-aware), or [].

        The single source for "which config keys does this service have", also behind
        ``config_api_fields``. ``layer`` is for a service whose layers carry different
        shapes (send-email, whose deployment layer overrides three of the project's
        fields); without it the answer is about ``config_model``."""
        model = self.config_model if layer is None else self.config_model_for(layer)
        if model is None:
            return []
        return [field.alias or name for name, field in model.model_fields.items()]

    def platform_managed_fields(self, layer: ConfigLayer) -> frozenset[str]:
        """The config keys at ``layer`` that OPI writes and the API may never touch.

        The rule is absolute and generic: **the API can never clear and never change
        config data OPI sets itself.** For keycloak that is the realm, its credentials
        and the OTP seed; a service that declares nothing gets an empty set. The boundary
        is the API, not the code -- OPI's own writers
        (``keycloak_manager``, the approval flow) go a different way and keep writing
        these fields, otherwise no rollout could create a realm.

        Derived from the model rather than declared twice: a field marks itself with
        ``json_schema_extra={PLATFORM_MANAGED: True}``, so the marking cannot drift from
        the field it protects and reaches the schema fragment and ``/openapi.json``. A
        service whose answer differs per layer (the same model serving two layers, one
        of which is user territory) overrides this.
        """
        return platform_managed_keys(self.config_model_for(layer))

    def generate_missing_values(self, project_data: dict[str, Any]) -> dict[str, str]:
        """Fill in the values this service generates when the writer left them empty.

        The one case today: an invite key left blank becomes a generated 128-bit key. Both
        the wizard (through the form's ``post_merge``) and the API write path go through
        this, so a caller who leaves the key empty still gets a usable invitation.

        Mutates ``project_data`` in place and returns ``{yaml path: generated value}``.
        The return value is not bookkeeping: it is the ONLY place a caller learns a value
        the platform invented for it, so the write route can hand it back. Default ``{}``
        -- a service that generates nothing declares nothing.

        Idempotent by contract, like every other pass over a project file: a value that is
        already there is left alone and reported by nobody.
        """
        return {}

    # Approval ownership.
    # A service declares, as data, which of the values it manages need approval before
    # they take effect, and supplies the rule that reads the stored approval state back.
    # Generic code (a catalog-driven approval interface, enforcers) consumes these
    # uniformly instead of hard-coding one subsystem per approvable thing. See
    # ``opi/services/catalog/approval.py``.

    def config_approvals(self, layer: ConfigLayer) -> list[ApprovalSpec]:
        """The approval declarations this service contributes at ``layer`` (default none)."""
        return []

    def approval_specs(self) -> list[ApprovalSpec]:
        """All of this service's ApprovalSpecs across every layer (deduped by key).

        The catalog-wide entry point for generic approval code (listing, recording):
        it does not need to know which layer a spec lives at."""
        seen: dict[str, ApprovalSpec] = {}
        for layer in ConfigLayer:
            for spec in self.config_approvals(layer):
                seen.setdefault(spec.key, spec)
        return list(seen.values())

    def enabling_needs_approval(self) -> bool:
        """Whether SWITCHING ON this service is itself a request.

        Not the presence of a spec: an approval about a CONFIG VALUE only applies at that
        value, and switching the service on then asks nothing. The same question as in
        ``implicit_project_entry``, for the card and the explanation in the form.
        """
        config = self.implicit_project_config() or {}
        return any(spec.requires_approval(config) for spec in self.approval_specs())

    def get_approval(self, key: str) -> ApprovalSpec | None:
        """This service's ApprovalSpec with ``key`` (searched across layers), or None."""
        for spec in self.approval_specs():
            if spec.key == key:
                return spec
        return None

    def ensure_approval_requests(self, project_data: dict[str, Any]) -> None:
        """REQUEST: turn what this project asks for into pending requests (default none).

        The fifth verb of the approval capability, next to declare / check / list /
        record / notice: the specs say whether a value IS approved, this says what
        happens when it is not even asked for yet. Idempotent and state-shaped rather
        than event-shaped -- it reads the project as it now stands and adds the entries
        that are missing -- so every writer can call it after its write without knowing
        which fields it touched, and calling it twice creates one request.
        """
        return None

    async def provision(self, ctx: ProvisionContext) -> None:
        """Provision this service's deployment-level resources.

        Default no-op -- for services with no deployment-level provisioning (storage,
        publish-on-web, ...). The four provisioning services override this to delegate to
        their manager's ``create_resources_for_deployment`` (self-guarded and replay-safe).
        """
        return

    def applies_to(self, project_data: dict[str, Any], deployment_name: str) -> bool:
        """Whether this service applies to this project/deployment.

        A ``SYSTEM`` service always runs; a ``USER`` service runs only when the project
        selected it (project-level or referenced by a component). Generic code filters
        the hook scan through this, so no caller names a specific service.
        """
        from opi.services.services import service_entry_name
        from opi.services.services_enums import ServiceKind

        if self.definition.kind is ServiceKind.SYSTEM:
            return True
        selected = {service_entry_name(entry) for entry in project_data.get("services", []) or []}
        for component in project_data.get("components", []) or []:
            for entry in component.get("services", []) or []:
                selected.add(service_entry_name(entry))
        return self.service_type.value in selected

    def deployment_runtime_keys(self) -> tuple[str, ...]:
        """The ``deployments[]`` keys under which this service records runtime state.

        Runtime state is what the service itself wrote about one deployment -- not user
        config. It describes the deployment that is there, so it must never travel to
        another one. Generic code that copies a deployment (the clone behind a PR preview)
        drops these keys instead of naming a service.

        A service that records nothing returns the default empty tuple.
        """
        return ()

    # Events are the one way a service hooks in.
    # A service declares what it listens to with ``@on(event)`` on the method that does
    # the work (see ``opi.services.catalog.events``); these two dispatches -- one per
    # family -- are how generic code asks it. There is deliberately no third: an event
    # belongs to a family, and the family is the contract.

    def listens_to(self, event: ServiceEvent) -> bool:
        """Whether this service handles ``event`` at all."""
        return bool(self.event_handlers.get(event))

    @overload
    def handle_ui(
        self, event: Literal[UIEvent.PROJECT_SECTIONS], payload: ProjectPageContext
    ) -> list[DetailPageSection]: ...

    @overload
    def handle_ui(
        self, event: Literal[UIEvent.DEPLOYMENT_SECTIONS], payload: DeploymentPageContext
    ) -> list[DetailPageSection]: ...

    @overload
    def handle_ui(
        self, event: Literal[UIEvent.DEPLOYMENT_STATE], payload: DeploymentStateContext
    ) -> list[DeploymentStateFact]: ...

    def handle_ui(self, event: UIEvent, payload: Any) -> list[Any]:
        """What this service contributes at a UI event: sections, facts, nothing.

        The overloads above are the typed contract: an event is paired with exactly one
        payload type, so a ``DeploymentPageContext`` where a ``DeploymentStateContext``
        belongs is ``No overloads for "handle_ui" match the provided arguments``. This repo
        has ``reportCallIssue`` and ``reportArgumentType`` OFF, so such a mismatch is not
        reported today.

        Every handler this service declares for the event contributes, in ``order``, and
        the results are concatenated: a service that is backupable AND brings its own
        block returns both, without the two having to know about each other. A service
        that does not listen returns ``[]``.
        """
        contributions: list[Any] = []
        for name, _order in self.event_handlers.get(event, ()):
            contributions.extend(getattr(self, name)(payload))
        return contributions

    @overload
    async def handle_action(
        self, event: Literal[ActionEvent.AFTER_SYNC], payload: DeploymentObservationContext
    ) -> list[ObservationOutcome]: ...

    @overload
    async def handle_action(self, event: Literal[ActionEvent.REDEPLOY], payload: RedeployContext) -> list[str]: ...

    @overload
    async def handle_action(
        self, event: Literal[ActionEvent.PLATFORM_STARTUP], payload: PlatformStartupContext
    ) -> list[str]: ...

    async def handle_action(self, event: ActionEvent, payload: Any) -> list[Any]:
        """What this service does when something happens -- and what it reports back.

        Same typed pairing as ``handle_ui``, and the same concatenation of every handler's
        contributions. The family contract applies to all of them: a handler mutates
        ``payload.project_data`` in place and NEVER commits, because the caller commits
        once for the whole scan (see ``ActionEvent``).

        Action handlers are ``async``; this awaits each in turn rather than gathering them,
        because they mutate one shared ``project_data`` and interleaving writers is how a
        lost update happens inside a single scan.
        """
        contributions: list[Any] = []
        for name, _order in self.event_handlers.get(event, ()):
            contributions.extend(await getattr(self, name)(payload))
        return contributions

    async def handle_service_removal(self, ctx: RemovalContext) -> dict[str, Any]:
        """Clean up this service's server-side resources when it is removed from a
        deployment.

        Generic by default: a service with a ``cleanup_manager_key`` resolves that manager
        via the context and delegates to its ``handle_service_removal`` (all managers share
        the signature). A service with no server-side resources
        (``cleanup_manager_key is None``) returns an empty result.
        """
        if self.cleanup_manager_key is None:
            return {}
        manager = await ctx.get_manager(self.cleanup_manager_key)
        return await manager.handle_service_removal(
            project_name=ctx.project_name,
            deployment_name=ctx.deployment_name,
            deployment_data=ctx.deployment_data,
            project_data=ctx.project_data,
            marked_for_deletion_service=ctx.marked_for_deletion_service,
        )

    async def handle_project_removal(self, ctx: ProjectRemovalContext) -> dict[str, Any]:
        """Clean up what this service owns for the project, when the PROJECT is deleted.

        Generic: a service with a ``project_cleanup_manager_key`` resolves that manager and
        delegates to its ``delete_resources_for_project``. A service without one returns an
        empty result, because its resources hang off a deployment and
        ``handle_service_removal`` has already removed those.
        """
        if self.project_cleanup_manager_key is None:
            return {}
        manager = await ctx.get_manager(self.project_cleanup_manager_key)
        return await manager.delete_resources_for_project(ctx.project_data)

    def available_on_cluster(self, cluster: str) -> bool:
        """Whether this service can be used on ``cluster``. Default: yes, everywhere.

        A service that depends on something only some clusters have (vlam needs the RON
        link, and the proxy that hangs off it) overrides this and answers from the
        cluster configuration, never from a hardcoded cluster name. Two consumers read
        it, and both are needed: the wizard's service picker leaves an unavailable
        service out of the cards, and ``validate_service_availability`` refuses a
        project that selected it anyway -- a filtered card list is not validation, since
        the API and a hand-written project file never see a card.
        """
        return True

    def replaced_on_cluster(self, cluster: str) -> bool:
        """Whether this service is replaced by ``replaced_by`` on ``cluster``.

        Only where the successor really exists: while it is missing on a cluster there is
        nothing to move to and nothing changes there. The same two readers as
        ``available_on_cluster``, with a softer outcome: the picker leaves the card out for
        whoever does not have the service yet, and the validation only refuses a deployment
        that gains it.
        """
        if self.replaced_by is None:
            return False
        from opi.services.registry import get_service

        return get_service(self.replaced_by).available_on_cluster(cluster)

    def replacement_name(self) -> str | None:
        """The successor's display name, for a message that names it."""
        if self.replaced_by is None:
            return None
        from opi.services.registry import get_service

        return get_service(self.replaced_by).definition.name

    def manifest_activation_types(self) -> tuple[ServiceType, ...]:
        """Service types whose presence in a component activates this provider's manifest
        contribution. Defaults to just this provider's own service_type; shared providers
        (postgres, redis) override ``manifest_activated_by`` to also fire for their
        namespace variant.
        """
        return self.manifest_activated_by or (self.service_type,)

    @classmethod
    def contributes_to_manifests(cls) -> bool:
        """Whether this provider contributes anything to a component's manifests: either a
        per-deployment envFrom secret or an overridden ``contribute_manifest_context``.
        ``registry.manifest_services()`` uses this to build the contributor set.
        """
        return (
            cls.manifest_secret_class is not None
            or cls.contribute_manifest_context is not Service.contribute_manifest_context
        )

    def contribute_manifest_context(self, ctx: ManifestContext) -> ManifestContribution:
        """This service's contribution to a component's manifests.

        A service with a ``manifest_secret_class`` contributes that secret's name to the
        pod's ``envFrom``; a service with no manifest contribution inherits the empty
        default. A service that adds a sidecar or overrides a template var overrides this
        hook.
        """
        contribution = ManifestContribution()
        if self.manifest_secret_class is not None:
            contribution.env_from_secrets.append(self.manifest_secret_class.get_secret_name(ctx.deployment_name))
        contribution.secret_files = self.build_secret_files(ctx)
        return contribution

    def build_secret_files(self, ctx: ManifestContext) -> list[SecretFileSpec]:
        """SOPS secret manifests this service needs for the deployment.

        Default none. The credential services (postgres, minio, redis, metrics) override
        this to build their typed secret from ``ctx.get_secret`` / ``ctx.cluster`` /
        settings and return a spec; the shared writer
        (``ProjectManager._write_secret_file``) does the actual write. A service that cannot
        build its secret (no provisioned credentials) returns ``[]`` and logs.
        """
        return []

    def pod_shape(self, ctx: PodShapeContext) -> list[PodShapeAnswer]:
        """What this service asks of one component's pods (default: nothing).

        One hook with one return type for the whole shape of a component -- how many pods
        and how they are replaced -- instead of a hook per field: a second pod and a
        rolling replacement are the same question asked twice, and two hooks would let a
        service answer them inconsistently.

        Called for EVERY service, not only for the ones the project selected, for the same
        reason as ``validate_project``: a rule about what may NOT get a second pod would
        otherwise be dodged by leaving the service out. A service with nothing to ask
        returns ``[]``.

        The derivations live in ``opi/services/pod_shape.py``, so the replica count and the
        strategy are computed in one place for both the manifest build and the save check.
        """
        return []

    def validate_project(self, project_data: dict[str, Any]) -> list[str]:
        """This service's rules on a WHOLE project, as messages (default none).

        For a rule ``validate_config`` cannot judge from one block (the other deployments,
        the other projects on the cluster, the cluster config). ``validate_project_structure``
        refuses the write on any message, so this runs on every save, reprocess and replay.

        Called for EVERY project, not only for projects that declare this service: a rule
        about what a project may point AT would otherwise be dodged by leaving the service
        out. Return [] when the service has nothing to say.
        """
        return []

    def validate_project_change(
        self, previous: dict[str, Any], project_data: dict[str, Any], *, approval_decision: bool = False
    ) -> list[str]:
        """This service's rules on what the save CHANGES, as messages (none by default).

        The sister of ``validate_project`` for a rule that can only judge with the version
        being replaced in hand: a stricter bound on a NEW value, because a value that has been
        in the project file for a year has to keep validating, otherwise the owner can no
        longer save. ``ConfigSetting``'s ``grow_only`` covers that for a scalar with a numeric
        bound (see ``validate_service_setting_changes``); this is for a rule that does not fit
        in a declaration.

        ``previous`` is the recorded version, and ``{}`` on a create: a file replacing nothing
        has nothing stored, so every value in it is new.

        ``approval_decision`` marks the save as an approver's verdict. A rule that bounds what
        a PROJECT may change has to yield to it where the verdict itself is the change,
        otherwise the approver can no longer withdraw a decision.
        """
        return []

    def contribute_project_manifests(self, ctx: ProjectManifestContext) -> list[ProjectManifestSpec]:
        """Project-wide manifests this service contributes (default none).

        The sibling of ``contribute_deployment_manifests`` one level up: resources that
        belong to the whole project in its namespace rather than to one deployment.
        """
        return []

    def contribute_deployment_manifests(self, ctx: DeploymentManifestContext) -> list[DeploymentManifestSpec]:
        """Deployment-wide manifests this service contributes (default none).

        Runs once per deployment (after the per-component loop), for resources that belong
        to the whole deployment rather than a single component: cross-domain-access returns
        one NetworkPolicy spec per own component that has rules. A service with nothing to
        add inherits the empty default; the generic emitter and the service-manifest prune
        both skip it.
        """
        return []

    def components_using_service(self, ctx: DeploymentManifestContext) -> list[str]:
        """The names of this deployment's components that ticked this service, sorted."""
        return self.components_of_deployment_using_service(ctx.project_data, ctx.deployment)

    def components_of_deployment_using_service(
        self, project_data: dict[str, Any], deployment: dict[str, Any]
    ) -> list[str]:
        """The names of that deployment's components that ticked this service, sorted.

        Read from the project's component definitions (that is where a component's
        ``services`` list lives), restricted to the components this deployment actually
        rolls out.
        """
        local: set[str] = {
            component.get("reference")
            for component in deployment.get("components", []) or []
            if isinstance(component, dict) and component.get("reference")
        }
        using: set[str] = set()
        for component in project_data.get("components", []) or []:
            name = component.get("name")
            if name not in local:
                continue
            names = [service_entry_name(entry) for entry in component.get("services", []) or []]
            if self.service_type.value in names:
                using.add(name)
        return sorted(using)

    def helm_release_of_deployment_uses_service(self, project_data: dict[str, Any], deployment: dict[str, Any]) -> bool:
        """Whether a helm-chart or helmfile that deployment rolls out ticked this service."""
        for key in ("helm-charts", "helmfile"):
            local = {ref.get("reference") for ref in deployment.get(key, []) or [] if isinstance(ref, dict)}
            for definition in project_data.get(key, []) or []:
                if not isinstance(definition, dict) or definition.get("name") not in local:
                    continue
                names = [service_entry_name(entry) for entry in definition.get("services", []) or []]
                if self.service_type.value in names:
                    return True
        return False


def offers_component_checkbox(service: Service) -> bool:
    """Whether a component ticks this service on and off in the per-component picker.

    The one place where the two declarations that take the checkbox away meet; they stay
    separate because their consequences elsewhere differ (``docs/development/services.md``).
    """
    return service.definition.selectable_per_component and not service.component_selection_follows_config
