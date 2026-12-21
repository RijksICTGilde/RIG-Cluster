"""
Interprets raw Kubernetes and ArgoCD events into user-friendly messages.

Sits between raw event fetching and display: translates cryptic K8s/ArgoCD
messages, deduplicates repeated events, and classifies severity.
"""

import logging
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any

from opi.services.catalog.base import is_platform_container
from opi.services.catalog.image_registries.resolution import display_image
from opi.services.project_file_handler import image_is_confirmed_absent
from opi.utils.git_signing import get_git_signing_identity
from opi.utils.naming import generate_unique_name

logger = logging.getLogger(__name__)


class EventSeverity(Enum):
    """How actionable an event is for the user."""

    ACTIONABLE = "actionable"  # User can fix this
    INFORMATIONAL = "informational"  # Awareness only
    NOISE = "noise"  # Skip entirely


@dataclass
class InterpretedEvent:
    """A user-friendly interpreted event."""

    resource: str
    title: str
    description: str
    severity: EventSeverity
    suggestion: str = ""
    age: str = ""
    timestamp: str = ""
    count: int = 1
    #: Which container of the pod the event is about, or "" when it names none.
    container: str = ""


#: The message for a container that stops by itself and is started again. A constant, so the
#: probe cause below can replace it precisely: the kubelet reports the same thing when it
#: kills a container on a failing probe.
_CRASH_TITLE = "Applicatie crasht herhaaldelijk"
#: The crash message for the case where something is STILL running: a failed rollout next to
#: an application that works. A title of its own and not an extra sentence behind the old
#: one: the title is what stands in the list, and "crasht herhaaldelijk" is exactly the
#: sentence that misleads the reader there.
_CRASH_WITH_SERVING_TITLE = "Nieuwe versie start niet op"
_START_FAILURE_TITLE = "Container kan niet starten"
#: A readiness probe that fails. A symptom, so the title is a constant: the suppression
#: table below and the translation both have to name exactly this one.
_READINESS_TITLE = "Health-check gefaald"
_UNTRANSLATED_TITLE = "Melding van Kubernetes"

_EVENT_TRANSLATIONS: dict[str, tuple[str, str, EventSeverity]] = {
    # Image problems (ErrImagePull / ImagePullBackOff get a dynamic suggestion,
    # see _image_pull_suggestion; only the static ones remain here)
    "InvalidImageName": (
        "Ongeldige image-naam",
        "De opgegeven image-naam is ongeldig. Controleer de naam op typefouten.",
        EventSeverity.ACTIONABLE,
    ),
    # Crash / restart
    "BackOff": (
        _CRASH_TITLE,
        "De container start steeds opnieuw op en crasht. Bekijk de logs voor de oorzaak.",
        EventSeverity.ACTIONABLE,
    ),
    "CrashLoopBackOff": (
        _CRASH_TITLE,
        "De container start steeds opnieuw op en crasht. Bekijk de logs voor de oorzaak.",
        EventSeverity.ACTIONABLE,
    ),
    # OOM
    "OOMKilled": (
        "Applicatie gestopt wegens geheugengebrek",
        "De container heeft meer geheugen nodig dan toegestaan. Verhoog de geheugenlimiet.",
        EventSeverity.ACTIONABLE,
    ),
    "OOMKilling": (
        "Applicatie gestopt wegens geheugengebrek",
        "De container heeft meer geheugen nodig dan toegestaan. Verhoog de geheugenlimiet.",
        EventSeverity.ACTIONABLE,
    ),
    # Scheduling
    "FailedScheduling": (
        "Pod kan niet worden ingepland",
        "Er zijn onvoldoende resources beschikbaar op het cluster. Dit lost zich meestal vanzelf op.",
        EventSeverity.INFORMATIONAL,
    ),
    # Volume / mount
    "FailedMount": (
        "Volume kan niet worden gekoppeld",
        "Controleer of de storage-configuratie correct is.",
        EventSeverity.ACTIONABLE,
    ),
    "FailedAttachVolume": (
        "Volume kan niet worden gekoppeld",
        "Controleer of de storage-configuratie correct is.",
        EventSeverity.ACTIONABLE,
    ),
    # Health probes. Only the READINESS probe lands here: a failing liveness or startup probe
    # is a cause of its own and is caught earlier (see _LIVENESS_PROBE_RE and
    # _probe_kill_translation).
    "Unhealthy": (
        _READINESS_TITLE,
        "De applicatie reageert niet op health-checks. Controleer of de applicatie correct opstart en luistert op de juiste poort.",
        EventSeverity.ACTIONABLE,
    ),
    # Security
    "FailedCreate": (
        "Container kon niet worden aangemaakt",
        "Controleer de security-instellingen en container-configuratie.",
        EventSeverity.ACTIONABLE,
    ),
    # A replica that is not there while the others serve (see UNPLACEABLE_REPLICA_REASON).
    # Last resort: the patterns name the cause when the message carries it.
    "ReplicaFailure": (
        "Een instantie ontbreekt",
        "Een van de instanties van dit component kon niet worden gestart of ingepland. "
        "De instanties die wel draaien blijven draaien. Zie het originele bericht voor de oorzaak.",
        EventSeverity.ACTIONABLE,
    ),
    # Progress deadline
    "ProgressDeadlineExceeded": (
        "Deployment duurt te lang",
        "De deployment is niet binnen de verwachte tijd gereed. Bekijk de logs voor mogelijke oorzaken.",
        EventSeverity.ACTIONABLE,
    ),
}

# Reasons to always skip (normal lifecycle, not useful to users)
_NOISE_REASONS: set[str] = {
    "Pulling",
    "Pulled",
    "Created",
    "Started",
    "Scheduled",
    "ScalingReplicaSet",
    "SuccessfulCreate",
    "Killing",
    "NoPods",
    "SuccessfulDelete",
    "LeaderElection",
}

# A pod waiting on a still-provisioning volume: not a resource shortage, so this
# must win from both the FailedScheduling reason and the "0/N nodes" pattern
# (the scheduler message contains both).
_UNBOUND_PVC_RE = re.compile(r"unbound (?:immediate )?PersistentVolumeClaims?", re.IGNORECASE)
_UNBOUND_PVC_TRANSLATION = (
    "Wacht op opslagvolume",
    "Het opslagvolume wordt nog aangemaakt; de pod start zodra het klaar is. "
    "Dit lost zich meestal binnen enkele minuten vanzelf op.",
    EventSeverity.INFORMATIONAL,
)

# Pattern-based translations for ArgoCD health messages.
_MESSAGE_PATTERNS: list[tuple[re.Pattern[str], str, str, EventSeverity]] = [
    # (image-pull failures are handled dynamically before _MESSAGE_PATTERNS, see
    # _image_pull_suggestion / _IMAGE_PULL_RE)
    (_UNBOUND_PVC_RE, *_UNBOUND_PVC_TRANSLATION),
    (
        re.compile(r"runAsNonRoot", re.IGNORECASE),
        "Container draait als root",
        "Het container image draait als root, maar dat is niet toegestaan. Gebruik een image dat als non-root gebruiker draait.",
        EventSeverity.ACTIONABLE,
    ),
    (
        re.compile(r"exec format error"),
        "Verkeerd platform voor container image",
        "Het image is gebouwd voor een ander CPU-platform (bijv. ARM in plaats van AMD64). Bouw het image voor het juiste platform.",
        EventSeverity.ACTIONABLE,
    ),
    (
        re.compile(r"permission denied"),
        "Geen toegang tot bestand of directory",
        "De applicatie heeft geen rechten om bestanden te lezen of schrijven. Controleer de bestandspermissies in het image.",
        EventSeverity.ACTIONABLE,
    ),
    # After the two above: exec format error and permission denied are runc failures too, with
    # a more precise cause.
    (
        re.compile(
            r"executable file not found|runc create failed"
            r"|failed to create (?:containerd|shim) task|StartError|RunContainerError|CreateContainerError\b",
            re.IGNORECASE,
        ),
        _START_FAILURE_TITLE,
        "De container kan niet starten. Meestal klopt het startcommando niet: scheid de argumenten "
        "met spaties, niet met komma's. Zie het originele bericht voor details.",
        EventSeverity.ACTIONABLE,
    ),
    (
        re.compile(r"port \d+ is already in use|address already in use", re.IGNORECASE),
        "Poort is al in gebruik",
        "De applicatie probeert een poort te gebruiken die al bezet is. Controleer de poort-configuratie.",
        EventSeverity.ACTIONABLE,
    ),
    (
        re.compile(r"exceeded its progress deadline"),
        "Deployment duurt te lang",
        "De deployment is niet binnen de verwachte tijd gereed. Bekijk de logs voor mogelijke oorzaken.",
        EventSeverity.ACTIONABLE,
    ),
    (
        re.compile(r"back-off.*restarting failed container", re.IGNORECASE),
        _CRASH_TITLE,
        "De container start steeds opnieuw op en crasht. Bekijk de logs voor de oorzaak.",
        EventSeverity.ACTIONABLE,
    ),
    (
        # The tenant quota (Capsule GlobalCustomQuota on ODCN) is shared by every project of
        # the tenant, and OPI cannot read it (the service account gets an empty list), so
        # this is the first moment anyone can be told. Before the node patterns below: the
        # quota refusal is about room the tenant may use, not about room on a node.
        re.compile(r"exceeded quota", re.IGNORECASE),
        "Quotum van de tenant is vol",
        "Er is binnen het quotum van je tenant geen ruimte voor deze pod. Wat er draait blijft "
        "draaien. Verlaag het geheugen of de CPU van een component, zet een instantie minder aan, "
        "of vraag het platformteam om meer ruimte. Het originele bericht noemt welke grens vol zit.",
        EventSeverity.ACTIONABLE,
    ),
    (
        re.compile(r"0/\d+ nodes are available", re.IGNORECASE),
        "Geen beschikbare nodes",
        "Er zijn geen cluster-nodes beschikbaar die aan de eisen voldoen. Dit lost zich meestal vanzelf op.",
        EventSeverity.INFORMATIONAL,
    ),
    (
        re.compile(r"Insufficient (cpu|memory)", re.IGNORECASE),
        "Onvoldoende cluster-resources",
        "Er is niet genoeg CPU of geheugen beschikbaar op het cluster. Dit lost zich meestal vanzelf op.",
        EventSeverity.INFORMATIONAL,
    ),
    (
        re.compile(r"OOMKill", re.IGNORECASE),
        "Applicatie gestopt wegens geheugengebrek",
        "De container heeft meer geheugen nodig dan toegestaan. Verhoog de geheugenlimiet.",
        EventSeverity.ACTIONABLE,
    ),
]


#: A replica that failed to start or schedule while others serve: reported as
#: ``FailedCreate``/``Unschedulable``, named ``ReplicaFailure`` in the reason table.
UNPLACEABLE_REPLICA_REASON = "ReplicaFailure"

_IMAGE_PULL_REASONS = {"ErrImagePull", "ImagePullBackOff"}
_IMAGE_PULL_RE = re.compile(r"ErrImagePull|ImagePullBackOff|back-off.*pulling image|failed to pull", re.IGNORECASE)
_IMAGE_IN_MSG_RE = re.compile(r'image "([^"]+)"')


def _source_image(rewritten: str, project_data: dict[str, Any] | None = None) -> str:
    """Show the source-registry image, not the rcr.rijksapps.nl proxy rewrite.

    Without ``project_data`` only the shared cluster table is reversed.
    """
    from opi.core.config import settings

    return display_image(rewritten, settings.CLUSTER_MANAGER, project_data)


def _image_pull_suggestion(message: str, project_data: dict[str, Any] | None = None) -> str:
    """Short suggestion for an image-pull failure, naming the source-registry image.

    Only two outcomes are distinguished, and only on wording the registry is explicit
    about (see ``image_is_confirmed_absent``): the registry saying the image is absent
    or refused is a problem with the image reference, anything else means we never got
    an answer and cannot blame the image. Deliberately no finer than that -- the exact
    status is unreliable, an auth problem can surface as more than one code -- so the
    branch stays one check of the common causes plus an anonymous ``docker pull``.
    """
    match = _IMAGE_IN_MSG_RE.search(message)
    if not image_is_confirmed_absent(message):
        subject = f"De image {_source_image(match.group(1), project_data)}" if match else "De image"
        return (
            f"{subject} kon niet worden opgehaald omdat de registry zelf geen antwoord gaf. Dat zegt niets "
            "over de image: die kan prima bestaan. Hier is niets voor je te doen, het ophalen wordt vanzelf "
            "opnieuw geprobeerd en herstelt zodra de registry weer werkt. Houdt het langer dan een paar "
            "minuten aan en je hebt geen storingsmelding gehad, meld het dan sowieso bij het platformteam."
        )
    if not match:
        return "Controleer of de image publiek toegankelijk is en of de naam en tag kloppen."
    image = _source_image(match.group(1), project_data)
    return (
        f"De image {image} kon niet worden opgehaald. Controleer of de image publiek toegankelijk is "
        f"en of de naam en tag kloppen. Test zonder credentials met: DOCKER_CONFIG=$(mktemp -d) docker pull {image} *\n"
        "* DOCKER_CONFIG=$(mktemp -d) haalt de image op zonder je config (dus publiek/anoniem) en wijzigt "
        "niets aan je eigen Docker-configuratie."
    )


#: Sidecars come from services, so the project owning the pod cannot fix one. Every
#: message about a platform container repeats this note.
_PLATFORM_CONTAINER_NOTE = (
    "Die container komt van het platform, daar hoef je zelf niets aan te doen. "
    "Houdt het langer dan een paar minuten aan, meld het dan bij het platformteam."
)


def _container_label(container: str) -> str:
    """How a message names this container: ``sidecar 'x'`` for one of the platform's."""
    if is_platform_container(container):
        return f"sidecar '{container}'"
    return f"container '{container}'"


# One pod's image-pull failure is one problem, whichever source reports it. The two
# titles differ only in whether the registry answered, so they must dedupe together:
# ArgoCD's resource tree carries the registry's own words while the matching K8s event
# is often a bare "Back-off pulling image", and showing both would tell the user the
# registry is fine and broken at once.
IMAGE_PULL_TITLE_NO_ANSWER = "Registry kon de container image niet leveren"
IMAGE_PULL_TITLE_ABSENT = "Container image kan niet worden opgehaald"
_IMAGE_PULL_TITLES = (IMAGE_PULL_TITLE_NO_ANSWER, IMAGE_PULL_TITLE_ABSENT)


def _image_pull_translation(
    message: str, project_data: dict[str, Any] | None = None, container: str = ""
) -> tuple[str, str, EventSeverity]:
    """Title, suggestion and severity for an image-pull failure.

    A registry that could not answer is INFORMATIONAL: the user cannot fix it and the
    pull retries by itself, so presenting it as something to act on sends them looking
    for a broken image that is fine. A missing or refused image stays ACTIONABLE.

    A sidecar of the platform is INFORMATIONAL for the same reason, even when the registry
    says the image is not there: that image is not the tenant's to push.
    """
    if is_platform_container(container):
        return (
            IMAGE_PULL_TITLE_NO_ANSWER if not image_is_confirmed_absent(message) else IMAGE_PULL_TITLE_ABSENT,
            f"De image van {_container_label(container)} kon niet worden opgehaald. {_PLATFORM_CONTAINER_NOTE}",
            EventSeverity.INFORMATIONAL,
        )
    if not image_is_confirmed_absent(message):
        return (
            IMAGE_PULL_TITLE_NO_ANSWER,
            _image_pull_suggestion(message, project_data),
            EventSeverity.INFORMATIONAL,
        )
    return IMAGE_PULL_TITLE_ABSENT, _image_pull_suggestion(message, project_data), EventSeverity.ACTIONABLE


# A container the kubelet kills because its probe fails. This is NOT a crash, and for the
# user the distinction is the whole difference: on "crashes" you debug your application, on
# "the probe does not get through" you adjust your health setting.
#
# lastState.terminated.reason is "Error" in BOTH cases and does not carry the distinction.
# Once the probe keeps failing long enough, the kubelet backs off on the probe kill too and
# reports the same "Back-off restarting failed container" there, which is exactly the text
# translated below as "Applicatie crasht herhaaldelijk".
#
# What DOES carry the distinction is the Unhealthy event: the kubelet writes "Liveness probe
# failed" only while it is killing a RUNNING container. A container that stops by itself
# never gets that event.
_LIVENESS_PROBE_RE = re.compile(r"\b(liveness|startup) probe failed", re.IGNORECASE)
_PROBE_KILL_TITLE = "Health-check faalt, de container wordt herstart"

# The port out of the probe error, so the message says WHERE it goes wrong. Two shapes, both
# measured: a tcp probe reports "dial tcp <ip>:<port>", an http(s) probe reports
# 'Get "http://<ip>:<port>/<path>"'.
_PROBE_TCP_PORT_RE = re.compile(r"dial tcp \S*?:(\d{1,5})\b")
_PROBE_HTTP_PORT_RE = re.compile(r"https?://[^/\s\"]*:(\d{1,5})")


def _probe_port(message: str) -> str | None:
    """The port the probe stranded on, or ``None`` when the message does not name it."""
    for pattern in (_PROBE_TCP_PORT_RE, _PROBE_HTTP_PORT_RE):
        match = pattern.search(message)
        if match:
            return match.group(1)
    return None


def _probe_where(message: str, container: str) -> str:
    """Build "De health-check van container 'x' op poort 8000", as far as the message says.

    Both halves can be missing: a probe error does not always name a port, and an event on
    the pod rather than on one of its containers names no container.
    """
    subject = f"De health-check van {_container_label(container)}" if container else "De health-check"
    port = _probe_port(message)
    return f"{subject} op poort {port}" if port else subject


def _probe_kill_translation(message: str, container: str = "") -> tuple[str, str, EventSeverity]:
    """Translation for a container killed on a failing liveness or startup probe."""
    if is_platform_container(container):
        return (
            _PROBE_KILL_TITLE,
            f"{_probe_where(message, container)} krijgt geen antwoord, daarom herstart Kubernetes die "
            f"container. {_PLATFORM_CONTAINER_NOTE}",
            EventSeverity.INFORMATIONAL,
        )
    return (
        _PROBE_KILL_TITLE,
        f"{_probe_where(message, container)} krijgt geen antwoord, daarom herstart Kubernetes de container. "
        "De applicatie zelf draait wel. "
        "Controleer of de health-check op de poort en het pad staat waar je component echt "
        "luistert - niet of je applicatie crasht.",
        EventSeverity.ACTIONABLE,
    )


# A readiness probe that fails does NOT restart the container: it takes the pod out of the
# Service, so the pod stops getting traffic while it keeps running. A symptom and not a
# cause, so the title stays the one ``_SYMPTOM_TITLES`` suppresses next to a cause for the
# same container.
_READINESS_PROBE_RE = re.compile(r"\breadiness probe failed", re.IGNORECASE)


def _readiness_translation(message: str, container: str = "") -> tuple[str, str, EventSeverity]:
    """Translation for a readiness probe that fails, naming the container and the port."""
    if is_platform_container(container):
        return (
            _READINESS_TITLE,
            f"{_probe_where(message, container)} krijgt geen antwoord, dus de pod krijgt geen verkeer. "
            f"{_PLATFORM_CONTAINER_NOTE}",
            EventSeverity.INFORMATIONAL,
        )
    return (
        _READINESS_TITLE,
        f"{_probe_where(message, container)} krijgt geen antwoord, dus de pod krijgt geen verkeer. "
        "Controleer of de applicatie correct opstart en luistert op de juiste poort.",
        EventSeverity.ACTIONABLE,
    )


def condense_render_error(message: str) -> str:
    """Reduce a verbose ArgoCD generation-error message to its meaningful tail.

    Measured against the sandbox: ArgoCD echoes the whole failed ``/bin/bash -c "<script>"``
    command, so a CMP render failure produces a multi-kB message dominated by the plugin
    script source, with the real error (the plugin stderr) at the very end after
    ``exit status N:``. This extracts that tail so the user sees the actual cause instead of
    the 14 kB script dump. Falls back to the cached-generation marker (for errors without an
    exec wrapper, e.g. "app path does not exist"), then to the original message (length
    capped so a giant message never floods logs or the UI).
    """
    if not message:
        return message
    # Real plugin stderr sits after the last "exit status N:"; fall back to the whole message.
    exec_matches = list(re.finditer(r"exit status \d+:\s*", message))
    tail = message[exec_matches[-1].end() :].strip() if exec_matches else message

    # The stderr still leads with the CMP script's DEBUG noise; the real error is the last
    # explicit error line - kustomize prints "Error:", the CMP script prints "ERROR:".
    # (Measured on the sandbox for a duplicate-identity and a missing-namespace failure.)
    best = max(tail.rfind("Error:"), tail.rfind("ERROR:"))
    if best != -1:
        return tail[best:].strip()

    if exec_matches and tail:
        return tail
    # No exec wrapper: take what follows the cached-generation marker.
    marker = "Manifest generation error (cached):"
    idx = message.rfind(marker)
    if idx != -1:
        cached_tail = message[idx + len(marker) :].strip()
        if cached_tail:
            return cached_tail
    return message if len(message) <= 800 else message[:800] + " ...(truncated)"


def _interpret_by_reason(
    reason: str, message: str, project_data: dict[str, Any] | None = None, container: str = ""
) -> tuple[str, str, EventSeverity] | None:
    """Look up translation by event reason, then fall back to message patterns.

    ``container`` is the container of the pod the event is about, when the kubelet named
    one: the messages about a container say which, and a sidecar of the platform says that
    the reader has nothing to do.
    """
    if reason in _NOISE_REASONS:
        return None

    # Image-pull failures get a dynamic, solution-oriented suggestion.
    if reason in _IMAGE_PULL_REASONS or _IMAGE_PULL_RE.search(message):
        return _image_pull_translation(message, project_data, container)

    # Before the reason table: the Unhealthy event would otherwise land as the generic
    # "Health-check gefaald", which is a SYMPTOM that gets filtered out further on as soon as
    # a crash message stands next to it, exactly the message this cause has to replace. Only
    # liveness and startup: those kill the container, a failing readiness probe does not and
    # so stays a symptom.
    if _LIVENESS_PROBE_RE.search(message):
        return _probe_kill_translation(message, container)

    # Also before the reason table, which has only the generic sentence for Unhealthy: a
    # readiness probe names its container and its port like the two above, and keeps the
    # title that makes it a symptom.
    if _READINESS_PROBE_RE.search(message):
        return _readiness_translation(message, container)

    # Checked before the reason table: a FailedScheduling on an unbound PVC would
    # otherwise be mistranslated as a cluster resource shortage.
    if _UNBOUND_PVC_RE.search(message):
        return _UNBOUND_PVC_TRANSLATION

    # Before its own reason-table entry: a missing replica reports the Kubernetes reason
    # it carries (FailedCreate, Unschedulable) in its message, not its own meta-reason, so
    # the generic "zie het originele bericht" only applies when no pattern recognizes it.
    if reason == UNPLACEABLE_REPLICA_REASON:
        for pattern, title, suggestion, severity in _MESSAGE_PATTERNS:
            if pattern.search(message):
                return title, suggestion, severity

    if reason in _EVENT_TRANSLATIONS:
        return _EVENT_TRANSLATIONS[reason]

    # Fall back to message pattern matching
    for pattern, title, suggestion, severity in _MESSAGE_PATTERNS:
        if pattern.search(message):
            return title, suggestion, severity

    return None


def _extract_base_name(name: str) -> str:
    """Extract base deployment name, stripping pod/replicaset hash suffixes."""
    # Strip pod hash suffixes (e.g., "myapp-54887cbf98-m65r2" -> "myapp")
    result = re.sub(r"-[a-f0-9]{8,10}-[a-z0-9]{5}$", "", name)
    # Also strip replicaset hashes
    result = re.sub(r"-[a-f0-9]{8,10}$", "", result)
    return result


# Titles that are symptoms — suppressed when a root cause exists for the same component.
_SYMPTOM_TITLES: set[str] = {
    "Deployment duurt te lang",
    _READINESS_TITLE,
}

# Titles considered root causes that suppress symptoms.
_ROOT_CAUSE_TITLES: set[str] = {
    _CRASH_TITLE,
    _PROBE_KILL_TITLE,
    _START_FAILURE_TITLE,
    "Container image kan niet worden opgehaald",
    "Ongeldige image-naam",
    "Applicatie gestopt wegens geheugengebrek",
    "Container draait als root",
    "Verkeerd platform voor container image",
    "Geen toegang tot bestand of directory",
    "Volume kan niet worden gekoppeld",
    "Container kon niet worden aangemaakt",
}


def _resource_base_name(resource: str) -> str:
    """Extract base component name from a resource string, stripping Kind/ prefix and hashes."""
    name = resource.split("/", 1)[-1] if "/" in resource else resource
    return _extract_base_name(name)


def _containers_by_component(errors: list[dict[str, str]], titles: set[str]) -> dict[str, set[str]]:
    """``{component: {container, ...}}`` for the entries carrying one of these titles.

    A container of ``""`` means the entry named none, which covers the whole component.
    """
    found: dict[str, set[str]] = {}
    for error in errors:
        if error.get("message", "") not in titles:
            continue
        component = _resource_base_name(error.get("resource", ""))
        found.setdefault(component, set()).add(error.get("container", ""))
    return found


def _covers(found: dict[str, set[str]], component: str, container: str) -> bool:
    """Whether ``found`` holds an entry for this component that speaks for this container."""
    containers = found.get(component)
    if containers is None:
        return False
    return not container or "" in containers or container in containers


def _suppress_symptoms(
    errors: list[dict[str, str]], serving_components: set[str] | None = None
) -> list[dict[str, str]]:
    """Remove symptom errors when a root cause exists for the same component.

    On top of the symptom rule there is one between two CAUSES: with a probe kill for the same
    component, the crash message is untrue and goes. Both come from the same kubelet backoff,
    but only the probe kill knows WHY the container went down. The other way round, for a
    component that really crashes, there is no probe kill and the crash message stays.

    And there is a third case, which removes no message but ADJUSTS one. Is another pod of the
    same component still handling traffic (``serving_components``, the unique names), then
    "the application crashes repeatedly" is not untrue but misleading: the previous version
    serves users fine and only the NEW pod does not come up. That is a failed rollout and not
    an outage, and that difference decides whether anyone gets up at night. The same kind of
    correction as the probe kill above: a more precise observation displaces a less precise
    one, in the same place and not in a second mechanism beside it.

    A start failure displaces the crash message the same way as a probe kill: the container
    never ran, so the backoff is not a crash.

    All of it is per CONTAINER as well as per component: a failing probe on the application
    says nothing about a sidecar in the same pod, so it must not take that sidecar's message
    away. A cause that names no container (ArgoCD says it about the whole pod) still covers
    every container of the component, and so does a symptom that names none.
    """
    root_causes = _containers_by_component(errors, _ROOT_CAUSE_TITLES)
    crash_displacing = _containers_by_component(errors, {_PROBE_KILL_TITLE, _START_FAILURE_TITLE})

    if not root_causes:
        return errors

    result: list[dict[str, str]] = []
    for error in errors:
        title = error.get("message", "")
        component = _resource_base_name(error.get("resource", ""))
        container = error.get("container", "")
        if title in _SYMPTOM_TITLES and _covers(root_causes, component, container):
            continue
        if title == _CRASH_TITLE and _covers(crash_displacing, component, container):
            continue
        result.append(error)
    return _restate_crash_with_serving_pod(result, serving_components)


def _restate_crash_with_serving_pod(
    errors: list[dict[str, str]], serving_components: set[str] | None
) -> list[dict[str, str]]:
    """Reword the crash message for a component whose previous version keeps serving.

    Applied AFTER the suppression above so it cannot disturb it: that pass reads titles to
    decide what is a root cause, and a crash entry only stops being ``_CRASH_TITLE`` once
    every one of those decisions has been made.
    """
    if not serving_components:
        return errors
    for error in errors:
        if error.get("message") != _CRASH_TITLE:
            continue
        if _resource_base_name(error.get("resource", "")) not in serving_components:
            continue
        error["message"] = _CRASH_WITH_SERVING_TITLE
        error["suggestion"] = (
            "De vorige versie draait door, dus je applicatie blijft bereikbaar. Alleen de nieuwe pod "
            "komt niet omhoog; de oorzaak staat in de logs van die pod. Kies hem in het logpaneel, en "
            "zet 'vorige poging' aan als hij tussen twee pogingen in niets laat zien."
        )
    return errors


def _dedupe_cross_source(errors: list[dict[str, str]]) -> list[dict[str, str]]:
    """Deduplicate errors with the same translated message for the same component.

    The same issue often appears from both ArgoCD resource tree (Pod/x) and K8s events (x),
    and only the kubelet event names a container. So the container follows the rule
    ``_covers`` already has: an entry naming none speaks for every container of the
    component, and two entries naming DIFFERENT containers are two problems. Of a pair that
    meets, the one naming the container survives, with its own suggestion and severity.

    Image-pull failures collapse the two pull titles onto one key as well, because the two
    sources word the same failure differently.
    """
    positions: dict[str, list[int]] = {}
    result: list[dict[str, str]] = []
    for error in errors:
        base = _resource_base_name(error.get("resource", ""))
        title = error.get("message", "")
        key = f"{base}:image-pull" if title in _IMAGE_PULL_TITLES else f"{base}:{title}"
        group = positions.setdefault(key, [])
        position = _position_speaking_for(result, group, error.get("container", ""))
        if position is None:
            group.append(len(result))
            result.append(error)
            continue
        result[position] = _preferred_report(result[position], error)
    return result


def _position_speaking_for(result: list[dict[str, str]], group: list[int], container: str) -> int | None:
    """Position in ``group`` whose entry speaks for this container, if there is one."""
    for position in group:
        kept = result[position].get("container", "")
        if not kept or not container or kept == container:
            return position
    return None


def _preferred_report(kept: dict[str, str], incoming: dict[str, str]) -> dict[str, str]:
    """Which of two reports of one problem the reader gets to see.

    Naming the container beats not naming it. Between two that name the same container
    (or neither), the one quoting the registry's answer wins: the other only means that
    source never saw what the registry said.
    """
    kept_container = kept.get("container", "")
    incoming_container = incoming.get("container", "")
    if kept_container and not incoming_container:
        return kept
    if incoming_container and not kept_container:
        return incoming
    if kept.get("message") == IMAGE_PULL_TITLE_NO_ANSWER and incoming.get("message") == IMAGE_PULL_TITLE_ABSENT:
        return incoming
    return kept


def _dedupe_key(event: dict[str, str]) -> str:
    """Key for deduplication: same reason, same object base name, same container.

    The container is part of it because two containers of one pod are two problems: a
    startup probe on the application and a readiness probe on a sidecar are both an
    ``Unhealthy`` on the same pod, and collapsing them hides one of the two.
    """
    reason = event.get("reason", "")
    obj = event.get("object", event.get("resource", ""))
    return f"{reason}:{_extract_base_name(obj)}:{event.get('container', '')}"


def interpret_events(
    raw_events: list[dict[str, str]], project_data: dict[str, Any] | None = None
) -> list[InterpretedEvent]:
    """
    Interpret raw K8s events into user-friendly messages.

    Filters noise, translates known patterns, and deduplicates.
    """
    seen: dict[str, InterpretedEvent] = {}

    for event in raw_events:
        reason = event.get("reason", "")
        message = event.get("message", "")
        obj = event.get("object", "unknown")
        container = event.get("container", "")

        translation = _interpret_by_reason(reason, message, project_data, container)
        if translation is None:
            if reason in _NOISE_REASONS or not message:
                continue
            title = f"{_UNTRANSLATED_TITLE}: {reason}" if reason else _UNTRANSLATED_TITLE
            translation = (title, "", EventSeverity.INFORMATIONAL)

        title, suggestion, severity = translation
        if severity == EventSeverity.NOISE:
            continue

        key = _dedupe_key(event)
        if key in seen:
            seen[key].count += 1
            continue

        interpreted = InterpretedEvent(
            resource=obj,
            title=title,
            description=message,
            severity=severity,
            suggestion=suggestion,
            timestamp=event.get("time", ""),
            container=container,
        )
        seen[key] = interpreted

    return list(seen.values())


def _friendly_resource_name(resource: str, deployment_name: str) -> str:
    """Convert a K8s resource name to a user-friendly component name.

    Strips Kind/ prefix, deployment name prefix, and pod/replicaset hashes.
    E.g., "Pod/productie-typesense-5c75cf5664-wkrkf" with deployment "productie"
    becomes "typesense".
    """
    # Strip Kind/ prefix
    name = resource.split("/", 1)[-1] if "/" in resource else resource
    # Strip deployment name prefix
    if deployment_name and name.startswith(f"{deployment_name}-"):
        name = name[len(deployment_name) + 1 :]
    # Strip pod hash suffixes (replicaset-hash-podhash)
    name = re.sub(r"-[a-f0-9]{8,10}-[a-z0-9]{5}$", "", name)
    # Strip replicaset hash
    name = re.sub(r"-[a-f0-9]{8,10}$", "", name)
    return name


def _is_orphaned_resource(resource: str, deployment_name: str, valid_unique_names: set[str]) -> bool:
    """True if a component-scoped resource has no matching current component.

    Component resources are named ``{deployment_name}-{component}`` (pods and
    replicasets carry that prefix plus a hash). Resources that are not scoped to
    a component (app-level conditions, SyncOperation, shared resources) never
    start with the deployment prefix and are never treated as orphaned.

    The trailing-dash match keeps ``magazijn`` from matching ``magazijna``.
    """
    name = resource.split("/", 1)[-1] if "/" in resource else resource
    if not name.startswith(f"{deployment_name}-"):
        return False
    return not any(name == unique or name.startswith(f"{unique}-") for unique in valid_unique_names)


def interpret_argocd_errors(
    errors: list[dict[str, str]],
    deployment_name: str = "",
    component_names: list[str] | None = None,
    serving_components: set[str] | None = None,
    project_data: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """
    Interpret a mixed list of ArgoCD errors and K8s events.

    K8s events (resource starts with "Event/") are translated and deduplicated.
    ArgoCD errors are passed through but enriched with pattern matching.
    Resource names are simplified to component names when deployment_name is provided.

    ``project_data`` is only used by the image-pull messages, to name an image in the
    project's own private registry instead of its RCR address.

    ``serving_components`` names the component REFERENCES for which a pod is currently
    serving traffic (see ``summarize_component_pods``). Only the crash message uses it, and
    only to say what is really the case: the previous version is still serving and the new
    one is what fails.

    When ``component_names`` is a non-empty list, entries whose resource belongs
    to a component no longer present in the deployment are flagged with
    ``orphaned=True`` (a leftover whose cluster cleanup has not finished). The UI
    renders these de-emphasised instead of as live deployment errors.

    Returns a list of error dicts compatible with the template.
    """
    k8s_events: list[dict[str, str]] = []
    other_errors: list[dict[str, str]] = []

    for error in errors:
        resource = error.get("resource", "")
        if resource.startswith("Event/"):
            # Convert back to raw event format for interpretation
            message = error.get("message", "")
            reason = ""
            msg_body = message
            # Parse "[Reason] message" format
            reason_match = re.match(r"^\[(\w+)]\s*(.*)$", message)
            if reason_match:
                reason = reason_match.group(1)
                msg_body = reason_match.group(2)

            k8s_events.append(
                {
                    "reason": reason,
                    "message": msg_body,
                    "object": resource.removeprefix("Event/"),
                    "container": error.get("container", ""),
                    "time": error.get("timestamp", ""),
                }
            )
        else:
            other_errors.append(_enrich_argocd_error(error, project_data))

    # Interpret and convert K8s events back to error dict format
    interpreted = interpret_events(k8s_events, project_data)
    result: list[dict[str, str]] = []

    for event in interpreted:
        entry: dict[str, str] = {
            "resource": event.resource,
            "message": event.title,
            "suggestion": event.suggestion,
            "severity": event.severity.value,
        }
        if event.description and event.description != event.title:
            entry["original_message"] = event.description
        if event.container:
            entry["container"] = event.container
        if event.count > 1:
            entry["count"] = str(event.count)
        if event.timestamp:
            entry["timestamp"] = event.timestamp
        if event.age:
            entry["age"] = event.age
        result.append(entry)

    # Other errors first, then interpreted events — then suppress symptoms and dedupe
    serving_unique_names = (
        {generate_unique_name(deployment_name, ref) for ref in serving_components if ref}
        if deployment_name and serving_components
        else None
    )
    combined = _suppress_symptoms(other_errors + result, serving_unique_names)
    deduped = _dedupe_cross_source(combined)

    # Flag leftovers from components no longer in the deployment (must run on the
    # full resource name, before it is simplified to a bare component name).
    if deployment_name and component_names:
        valid_unique_names = {f"{deployment_name}-{ref}" for ref in component_names if ref}
        for error in deduped:
            if _is_orphaned_resource(error["resource"], deployment_name, valid_unique_names):
                error["orphaned"] = "true"

    # Simplify resource names to component names
    if deployment_name:
        for error in deduped:
            error["resource"] = _friendly_resource_name(error["resource"], deployment_name)

    return deduped


# A ComparisonError means only "ArgoCD could not determine the desired state", and that
# happens in two very different phases: FETCHING the repository, or RENDERING the manifests.
# This table splits the repository phases off; what does not match it is a real render error
# and keeps the generic explanation.
_COMPARISON_ERROR_PATTERNS: list[tuple[re.Pattern[str], str, str, EventSeverity]] = [
    (
        # Deliberately matching on git context and not on a bare "failed to fetch": that also
        # appears in a Helm chart that cannot fetch its dependency, which IS a render error.
        re.compile(
            r"git fetch|unable to checkout git repo|failed to initialize repository resources",
            re.IGNORECASE,
        ),
        "Repository niet bereikbaar",
        "ArgoCD kon de Git-repository niet ophalen; aan je manifesten ligt het dus niet. "
        "Dit gebeurt vooral vlak na een herstart van de repository-server, die dan alle "
        "repositories opnieuw moet binnenhalen. Meestal lost het zichzelf op bij de volgende "
        "sync. Blijft het staan, meld het dan bij het platformteam.",
        EventSeverity.INFORMATIONAL,
    ),
    (
        # No ".*" between "path" and "does not exist": in a long render error that can match
        # across half a message.
        re.compile(r"app path does not exist|path \S* ?does not exist", re.IGNORECASE),
        "Pad bestaat niet in de repository",
        "De ArgoCD-applicatie wijst naar een map die niet (meer) in de repository staat. "
        "Meld dit bij het platformteam: waarschijnlijk is de deployment verwijderd terwijl "
        "de applicatie is blijven staan.",
        EventSeverity.ACTIONABLE,
    ),
    (
        re.compile(r"authentication required|could not read Username|invalid credentials", re.IGNORECASE),
        "Geen toegang tot de repository",
        "ArgoCD mag de Git-repository niet lezen. Controleer of het toegangstoken van het project nog geldig is.",
        EventSeverity.ACTIONABLE,
    ),
    (
        re.compile(r"unknown revision|couldn't find remote ref|revision .* not found", re.IGNORECASE),
        "Revisie niet gevonden",
        "De branch of commit waar de deployment naar wijst bestaat niet in de repository. "
        "Controleer de branchnaam in je projectbestand.",
        EventSeverity.ACTIONABLE,
    ),
]

# A commit ArgoCD refuses to sync because its signature is missing. Matching only on the
# "GIT/GPG" prefix, the shape measured on the sandbox: a bare "signature verification failed"
# also appears in a Helm chart that cannot verify its provenance, which is a different error
# with a different route.
_UNSIGNED_COMMIT_RE = re.compile(r"GIT/GPG", re.IGNORECASE)

_UNSIGNED_COMMIT_LABEL = "Commit niet ondertekend"

_UNSIGNED_COMMIT_SUGGESTION = (
    "De commit is niet ondertekend met de sleutel van het platform. Laat het project opnieuw verwerken "
    "(volgende OPI-commit is ondertekend) of haal de commit van de branch. `key_id=` zonder waarde "
    "betekent: helemaal niet ondertekend."
)


def _unsigned_commit_translation() -> tuple[str, str, EventSeverity]:
    """Label, explanation and severity for a sync that fails on the commit signature.

    Names the key ArgoCD expects: the same key ID that stands in signatureKeys on the
    AppProject, so it is visible whether the commit was signed with the wrong key.
    """
    signing = get_git_signing_identity()
    expected = f" ArgoCD accepteert hier alleen een handtekening van sleutel {signing.key_id}." if signing else ""
    return _UNSIGNED_COMMIT_LABEL, _UNSIGNED_COMMIT_SUGGESTION + expected, EventSeverity.ACTIONABLE


_COMPARISON_ERROR_DEFAULT = (
    "Configuratiefout (kustomize CMP)",
    "De manifesten konden niet worden gegenereerd of vergeleken. Vaak staan er twee "
    "resources met dezelfde naam in de deployment, of is een manifest ongeldig.",
    EventSeverity.ACTIONABLE,
)


def _comparison_error_translation(message: str) -> tuple[str, str, EventSeverity]:
    """Pick label, explanation and severity for a ComparisonError from the raw text."""
    if _UNSIGNED_COMMIT_RE.search(message):
        return _unsigned_commit_translation()

    for pattern, label, suggestion, severity in _COMPARISON_ERROR_PATTERNS:
        if pattern.search(message):
            return label, suggestion, severity
    return _COMPARISON_ERROR_DEFAULT


def _enrich_argocd_error(error: dict[str, str], project_data: dict[str, Any] | None = None) -> dict[str, str]:
    """Enrich an ArgoCD error with pattern-matched translation if possible."""
    message = error.get("message", "")
    # A ComparisonError is ArgoCD saying it could not generate or compare the manifests -
    # the render/CMP failure this whole feature is about. Give it a readable heading with the
    # raw kustomize/CMP message underneath, so it does not read as a cryptic condition name.
    if error.get("resource") == "ComparisonError":
        enriched = dict(error)
        label, suggestion, severity = _comparison_error_translation(message)
        # No "/" in the label: interpret_argocd_errors later strips a Kind/ prefix on "/".
        enriched["resource"] = label
        # ArgoCD dumps the whole failed CMP command (kBs of script source) into the message;
        # show only the meaningful tail, keep the raw under "Origineel bericht".
        condensed = condense_render_error(message)
        enriched["message"] = condensed
        if condensed != message:
            enriched["original_message"] = message
        enriched["suggestion"] = suggestion
        enriched["severity"] = severity.value
        return enriched
    if _IMAGE_PULL_RE.search(message):
        title, suggestion, severity = _image_pull_translation(message, project_data)
        enriched = dict(error)
        enriched["message"] = title
        enriched["suggestion"] = suggestion
        enriched["severity"] = severity.value
        enriched["original_message"] = message
        return enriched
    for pattern, title, suggestion, severity in _MESSAGE_PATTERNS:
        if pattern.search(message):
            enriched = dict(error)
            enriched["message"] = title
            enriched["suggestion"] = suggestion
            enriched["severity"] = severity.value
            enriched["original_message"] = message
            return enriched
    return error


# Grouping component failures for the progress page. Grouping goes by the TRANSLATED title
# and not by the raw message: two components that both cannot fetch their image are one thing
# to the reader, even though the registry text differs per image. The suggestion is
# practically identical per title (the same advice, another example image), so one of those
# is kept.


def group_component_failures(failures: list[dict] | None) -> list[dict]:
    """Summarise a flat list of component failures into one group per kind of problem.

    Every group carries the translated title, the severity, the components involved (per
    deployment) and ONE suggestion. The order of arrival is kept, so the list does not shift
    from run to run.

    Returns:
        A list of groups with ``title``, ``severity``, ``failure_type``, ``suggestion``,
        ``suggestion_is_example`` (true when the members had different suggestions),
        ``component_count``, ``deployments`` (a list of ``{"name", "components"}``) and
        ``members`` (the original failures, for the per-component log links).
    """
    if not failures:
        return []

    groups: dict[tuple[str, str], dict] = {}
    for failure in failures:
        title = failure.get("title") or failure.get("message") or "Onbekend probleem"
        failure_type = failure.get("failure_type") or ""
        key = (title, failure_type)
        group = groups.get(key)
        if group is None:
            group = {
                "title": title,
                "failure_type": failure_type,
                # A group is as severe as its severest member: one component the user has to
                # act on makes the whole group actionable.
                "severity": failure.get("severity") or EventSeverity.ACTIONABLE.value,
                "suggestion": failure.get("suggestion") or "",
                # The suggestions within a group differ when they name an image: every
                # component has its own. ONE is shown, but then it has to say that it is an
                # example.
                "suggestions_seen": set(),
                "deployments": {},
                "members": [],
            }
            groups[key] = group
        elif failure.get("severity") == EventSeverity.ACTIONABLE.value:
            group["severity"] = EventSeverity.ACTIONABLE.value

        if failure.get("suggestion"):
            group["suggestions_seen"].add(failure["suggestion"])

        deployment = failure.get("deployment") or ""
        component = failure.get("component") or ""
        components = group["deployments"].setdefault(deployment, [])
        if component and component not in components:
            components.append(component)
        group["members"].append(failure)

    result = []
    for group in groups.values():
        deployments = [{"name": name, "components": comps} for name, comps in group["deployments"].items()]
        result.append(
            {
                "title": group["title"],
                "failure_type": group["failure_type"],
                "severity": group["severity"],
                "suggestion": group["suggestion"],
                "suggestion_is_example": len(group["suggestions_seen"]) > 1,
                "deployments": deployments,
                "component_count": sum(len(d["components"]) for d in deployments),
                "members": group["members"],
            }
        )
    return result
