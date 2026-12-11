"""Turning one audit line of OpenBao into the restarts it asks for.

A key is read by a pod when it starts, so a key that is stored afterwards only reaches the
pods when they restart. OpenBao writes every request to an audit device, one JSON line per
request, and this handler reads the lines of its socket device: a write on a project's
secret becomes a restart of the components that read that secret.

Only the path, the namespace and the operation of a line are used. A value is hmac'd by
OpenBao, and nothing out of a line reaches a log or an error.
"""

from __future__ import annotations

import json
from functools import partial
from typing import TYPE_CHECKING, Any

from opi.connectors.openbao import KV_MOUNT, NAMESPACE_PARENT
from opi.core.config import settings
from opi.services.catalog.vault.endpoint import OPENBAO_POD_LABELS
from opi.services.catalog.vault.policies import OPERATIONS_MANAGER_ROLE
from opi.services.incoming_events.declaration import EventSource, EventTranslationError, RestartRequest
from opi.services.project_environment import Omgeving, effective_environment
from opi.utils.naming import SHARED_VAULT_SECRET_NAME
from opi.utils.project_names import validate_project_name

if TYPE_CHECKING:
    from opi.services.catalog.base import Service

#: The port the socket audit device of OpenBao writes to. Also in the Service and the
#: Deployment of OPI and in the audit device in OpenBao's ConfigMap, which have to agree
#: with this number.
EVENT_SOCKET_PORT = 8002

#: Which operations change a secret. A read leaves the pods as they are, and so does a
#: list: ``delete`` is here because removing a key changes what a pod gets.
_WRITE_OPERATIONS = frozenset({"create", "update", "delete"})

#: The two kv paths a change arrives on: a stored value on the data path, a removed secret
#: on the metadata path.
_SECRET_PATHS = frozenset({"data", "metadata"})

#: What the audit row says in the project's own language, for the trail of the restart.
CAUSE = "sleutel gewijzigd in de vault"


def vault_event_source(service: Service) -> EventSource:
    """The source OpenBao reports a change on: its socket audit device.

    Only the socket way in: an audit device writes lines over a socket and has no token to
    offer, so the guard is the NetworkPolicy on OPI that admits only the OpenBao pods
    (``features/inkomende-events.md``).
    """
    return EventSource(
        name=service.service_type.value,
        translate=partial(translate_audit_line, service),
        socket_port=EVENT_SOCKET_PORT,
        socket_sender=OPENBAO_POD_LABELS,
    )


def translate_audit_line(service: Service, message: str) -> list[RestartRequest]:
    """The restarts one audit line asks for, and nothing for a line that asks none.

    Raises ``EventTranslationError`` for a line that is not JSON or not an object, which
    the generic layer counts and logs without its content.
    """
    try:
        entry = json.loads(message)
    except json.JSONDecodeError as broken:
        raise EventTranslationError("not a JSON line") from broken
    if not isinstance(entry, dict):
        raise EventTranslationError("not an audit entry")

    if entry.get("type") != "response" or entry.get("error"):
        # The request half of the pair says what was asked, the response half says it
        # happened; a failed response changed nothing.
        return []

    request = entry.get("request")
    if not isinstance(request, dict) or request.get("operation") not in _WRITE_OPERATIONS:
        return []
    if _is_own_write(entry):
        return []

    parsed = _project_and_secret(request)
    if parsed is None:
        return []
    project_name, secret = parsed
    return _restarts(service, project_name, secret)


def _is_own_write(entry: dict[str, Any]) -> bool:
    """Whether OPI itself wrote this: it lays down the empty secrets, and that is no change.

    Recognized by the JWT role OPI logs in under, which OpenBao puts in the metadata of
    the token it issued.
    """
    auth = entry.get("auth")
    metadata = auth.get("metadata") if isinstance(auth, dict) else None
    return isinstance(metadata, dict) and metadata.get("role") == OPERATIONS_MANAGER_ROLE


def _project_and_secret(request: dict[str, Any]) -> tuple[str, str] | None:
    """The project and the secret of a kv path, or None when the path is not one of ours.

    The path is relative to the namespace of the request, so the two are put back together
    before they are read: ``zad/<project>/kv/data/<secret>``. A deeper path is not one of
    ours, because a secret of ZAD is a name without a slash in it.
    """
    namespace = request.get("namespace")
    namespace_path = namespace.get("path", "") if isinstance(namespace, dict) else ""
    full_path = f"{namespace_path}/{request.get('path', '')}".strip("/")
    segments = [segment for segment in full_path.split("/") if segment]
    if len(segments) != 5:
        return None
    parent, project_name, mount, kind, secret = segments
    if (parent, mount) != (NAMESPACE_PARENT, KV_MOUNT) or kind not in _SECRET_PATHS:
        return None
    # The name comes off the network, so it meets the rule for a project name before it is
    # used to look anything up.
    if not validate_project_name(project_name):
        return None
    return project_name, secret


def _restarts(service: Service, project_name: str, secret: str) -> list[RestartRequest]:
    """Which deployments the change in that secret reaches.

    The shared secret is read by every deployment of the project, the secret named after a
    deployment only by that one. A project this instance does not have, a project without
    the vault and a secret that is neither leave the pods alone.

    A deployment marked ``productie`` is left out: writing in the vault is a developer's
    right on any deployment, restarting a production deployment is ops plus a step-up
    (``deployment.restart`` in ``opi/core/authz/rules.py``), so an automatic restart there
    would hand the lower role the higher action. Production uses the button.
    """
    # Local import: the project store reaches the registry, and the registry is what
    # builds this service.
    from opi.services.project_store import get_project_store

    project = get_project_store().get(project_name)
    if project is None or not project.data:
        return []

    requests: list[RestartRequest] = []
    for deployment in project.data.get("deployments") or []:
        if not isinstance(deployment, dict) or deployment.get("cluster") != settings.CLUSTER_MANAGER:
            continue
        if effective_environment(deployment) is Omgeving.PRODUCTIE:
            continue
        name = str(deployment.get("name") or "")
        if secret not in (SHARED_VAULT_SECRET_NAME, name):
            continue
        components = service.components_of_deployment_using_service(project.data, deployment)
        if components:
            requests.append(
                RestartRequest(project=project_name, deployment=name, cause=CAUSE, components=tuple(components))
            )
    return requests
