from enum import Enum


class ServiceType(Enum):
    """Enumeration of available service types."""

    # Web services
    PUBLISH_ON_WEB = "publish-on-web"
    KEYCLOAK = "keycloak"
    AUTHORIZATION_WALL = "authorization-wall"
    METRICS_SCRAPER = "metrics-scraper"
    HEALTH_CHECK = "health-check"
    # nginx + ModSecurity + the OWASP Core Rule Set as a sidecar in front of the pod
    WEB_APPLICATION_FIREWALL = "web-application-firewall"

    # Storage services
    PERSISTENT_STORAGE = "persistent-storage"
    TEMP_STORAGE = "temp-storage"

    # Database services
    POSTGRESQL_DATABASE = "postgresql-database"
    NAMESPACE_POSTGRESQL_DATABASE = "namespace-postgresql-database"

    # Object storage services
    MINIO_STORAGE = "minio-storage"
    # A trial alongside minio-storage and not in its place. Only available on a cluster
    # whose configuration names a seaweedfs_host.
    SEAWEEDFS_STORAGE = "seaweedfs-storage"

    # Outgoing mail: an SMTP account on the platform relay, which authenticates once
    # towards the upstream mail server. Named after what it does (like publish-on-web),
    # not after the protocol or the product behind it.
    SEND_EMAIL = "send-email"

    # Cache services
    REDIS = "redis"
    NAMESPACE_REDIS = "namespace-redis"

    # Platform services (always-on, not user-selectable)
    PLATFORM = "platform"

    # Where this project's images come from, and what happens under it on this cluster
    # (a pull secret, or a proxy organisation in RCR).
    IMAGE_REGISTRIES = "image-registries"

    # File attachments (uploaded files mounted into a pod or exposed as env-var)
    ATTACHMENTS = "attachments"

    # Sleep mode: scale idle preview deployments to zero after a deadline, wake on request
    SLEEP_MODE = "sleep-mode"

    # High availability: more than one instance of a component per deployment, spread
    # over nodes, so node maintenance does not interrupt the application.
    HIGH_AVAILABILITY = "high-availability"

    # Invitations: onboard users into the project's Keycloak realm via a shared link
    INVITE = "invite"

    # Resource tuning: platform-owned system service that observes running deployments
    # after a sync and raises memory for a component that OOM'd (not user-selectable).
    RESOURCE_TUNING = "resource-tuning"

    # Deployment health: platform-owned system service that judges what the observed pod
    # state of a running deployment means, weighing what other services report about it.
    DEPLOYMENT_HEALTH = "deployment-health"

    # Deployment shutdown: platform-owned system service that switches one deployment off
    # on purpose and back on, with the reason recorded (not user-selectable).
    DEPLOYMENT_SHUTDOWN = "deployment-shutdown"

    # Cross-domain network access: allow this project's pods to reach, and be reached by,
    # named deployments/components of other projects on explicit ports (NetworkPolicy).
    CROSS_DOMAIN_ACCESS = "cross-domain-access"

    # VLAM: the language-model API of SSC-ICT, reachable over the RON link and opened up
    # inside the cluster by the vlam project's internal proxy. Only exists on a cluster
    # whose configuration names a VLAM endpoint.
    VLAM = "vlam"

    # A password vault per project, in OpenBao: project members manage the secrets through
    # its own UI, and the pods of a deployment read the keys they named as files. Only
    # exists on a cluster whose configuration names an OpenBao.
    VAULT = "vault"

    # A component's own environment variables and its alias map. System services: every
    # component has them, so they are never in the picker and never in the services list.
    # They own the plain component properties of the same name (see their packages).
    USER_ENV_VARS = "user-env-vars"
    ALIASES = "aliases"


class CleanupStrategy(Enum):
    """How a service's server-side resources are cleaned up on removal.

    - ``NONE``: nothing to clean up (the default).
    - ``IMMEDIATE``: ephemeral/recreatable resources deleted right away.
    - ``DEFERRED``: persistent data marked for deferred deletion (recoverable).
    """

    NONE = "none"
    IMMEDIATE = "immediate"
    DEFERRED = "deferred"


class ManagerKey(Enum):
    """The manager a service delegates server-side cleanup to (``cleanup_manager_key``).

    A closed set resolved by ``ProjectManager.get_manager``; an enum
    turns a typo into a pyright error instead of a runtime failure mid-teardown.
    """

    DATABASE = "database"
    MINIO = "minio"
    SEAWEEDFS = "seaweedfs"
    REDIS = "redis"
    KEYCLOAK = "keycloak"
    PVC = "pvc"
    MAIL = "mail"
    VAULT = "vault"


class ServiceKind(Enum):
    """Whether a project chooses this service, or the platform always runs it.

    On the service, not in the cluster config: a system service declares everything
    about itself, and "system" is not a per-cluster property (which would allow drift
    in something that must be identical everywhere).
    """

    USER = "user"  # appears in the project file's services list
    SYSTEM = "system"  # always runs, never in the list


class HookLevel(Enum):
    """What an event iterates over.

    A bare ``Enum`` (not ``StrEnum``), like ``ServiceType`` and ``ConfigLayer``: a
    stray string can never masquerade as a level. Naming the axis costs one line and
    makes it explicit what generic code must iterate when an event fires.
    """

    PROJECT = "project"
    DEPLOYMENT = "deployment"
    COMPONENT = "component"
    #: The cluster this OPI manages: an event that fires once, for no project at all.
    CLUSTER = "cluster"


class ActionEvent(Enum):
    """Something happened; a service changes state (RC-39).

    The writing family. A service gets context and mutates it, and the family carries one
    contract the UI family does not have:

    **An action handler never commits.** It mutates ``payload.project_data`` in place and
    the caller does ONE ``save_and_commit_project()`` after the scan, for every outcome
    together. Two services that each commit give two commits and a lost update. The
    contract sits on the family rather than in a note next to one handler, because that
    is exactly the kind of thing that quietly dies when a second inhabitant arrives.

    An action handler is ``async`` (a UI handler is not): acting on the world is the side
    that may await, and the split keeps the two dispatches free of "await it if it happens
    to be awaitable".

    ``AFTER_SYNC`` is a moment in the deploy lifecycle. ``REDEPLOY`` is the writing
    counterpart of ``UIEvent.DEPLOYMENT_STATE``: a service that put a deployment in a
    state gets the moment new content is deliberately rolled out onto it, and clears the
    state that described the old content. It is named after the action, not after one
    trigger of it: an image update and a deployment upsert both replace what runs there,
    and an event called "image replaced" would have left the upsert to be bolted on as an
    exception. Without it every state needs its own ``if`` in ``project_manager``, which
    is how a component disabled for anything other than an image-pull error stayed
    switched off after its image was fixed (RC-37).

    ``PLATFORM_STARTUP`` is the one event that belongs to no project: it fires when OPI
    starts, for the cluster it manages, so a service can install the platform side of
    itself (RC-556). There is no ``project_data``, so the no-commit rule above has nothing
    to apply to; a handler still writes no project file.
    """

    AFTER_SYNC = "after-sync"
    REDEPLOY = "redeploy"
    PLATFORM_STARTUP = "platform-startup"

    @property
    def level(self) -> HookLevel:
        return _EVENT_LEVELS[self]


class UIEvent(Enum):
    """Where am I visible; a service returns something to show (RC-39).

    The reading family. A service gets context and returns contributions -- sections,
    facts -- and mutates nothing. It fails visibly: a service that returns nothing simply
    has no section, so there is no state left half-written behind the answer.

    A UI handler is synchronous. A block that needs data from a connector gets it from the
    caller through its payload (``DeploymentPageContext.backend_available``) or lazy-loads
    it over its own route, so rendering a page never fans out into cluster calls.

    ``DEPLOYMENT_STATE`` is in this family and not in ``ActionEvent`` for exactly that
    reason: it is a question ("what do you know about this deployment"), answered from the
    project file, mutating nothing -- even though its most important reader is the health
    check rather than a template.
    """

    PROJECT_SECTIONS = "project-sections"
    DEPLOYMENT_SECTIONS = "deployment-sections"
    DEPLOYMENT_STATE = "deployment-state"

    @property
    def level(self) -> HookLevel:
        return _EVENT_LEVELS[self]


#: A service event: one of the two families. Generic code that only indexes listeners
#: (the registry) is written against this union; anything that dispatches picks a family,
#: because the two have different contracts.
ServiceEvent = ActionEvent | UIEvent


#: The level each event iterates over. ``AFTER_SYNC`` fires once per deployment, after the
#: sync; ``DEPLOYMENT_STATE`` and ``DEPLOYMENT_SECTIONS`` are asked about one deployment;
#: ``REDEPLOY`` names the components the rollout put new content on, which is why it is the
#: only component-level event. ``PROJECT_SECTIONS`` is the one project-level event.
_EVENT_LEVELS: dict[ServiceEvent, HookLevel] = {
    ActionEvent.AFTER_SYNC: HookLevel.DEPLOYMENT,
    ActionEvent.REDEPLOY: HookLevel.COMPONENT,
    ActionEvent.PLATFORM_STARTUP: HookLevel.CLUSTER,
    UIEvent.PROJECT_SECTIONS: HookLevel.PROJECT,
    UIEvent.DEPLOYMENT_SECTIONS: HookLevel.DEPLOYMENT,
    UIEvent.DEPLOYMENT_STATE: HookLevel.DEPLOYMENT,
}


class CloneFromType(Enum):
    """Type of clone-from source for deployment cloning."""

    DEPLOYMENT = "deployment"
    REMOTE_SOURCE = "remote-source"
    BACKUP = "backup"


class RestoreMode(Enum):
    """Restore target mode: existing deployment or new deployment."""

    EXISTING = "existing"
    NEW = "new"
