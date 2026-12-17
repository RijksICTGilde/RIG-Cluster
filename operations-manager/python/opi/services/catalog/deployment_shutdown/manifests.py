"""The pod that stands in front of a switched-off deployment: names, labels and values.

Same image as the sleep-mode waker, in its ``disabled`` mode: a fixed page with HTTP 503,
no wake call and no status poll, so it needs no token. It joins the application's Service
by carrying the same ``app`` label, exactly as the waker does, and the builders for both
pods are sleep-mode's.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from opi.services.catalog.base import SERVICE_ROLE_LABEL_KEY
from opi.services.catalog.sleep_mode import manifests as waker_manifests

if TYPE_CHECKING:
    from opi.services.project_file_handler import ProjectFileHandler

#: The ``ZAD_WAKE_MODE`` value that makes the image serve the switched-off page.
WAKE_MODE_DISABLED = "disabled"

#: Marks this pod as not being the application, like the waker's own role label.
SHUTDOWN_ROLE_LABEL: dict[str, str] = {SERVICE_ROLE_LABEL_KEY: "shutdown"}


@dataclass(frozen=True)
class ShutdownPod:
    """Where the switched-off page lands and on which port it answers.

    ``port`` is the port the component's Service targets; this pod has no Service of its
    own and joins the application's, so a pod on any other port is still selected and
    answers nothing (see ``build_waker_deployment_values``).
    """

    app_name: str
    namespace: str
    project_name: str
    deployment_name: str
    cluster: str
    port: int
    reason: str = ""


def shutdown_object_name(app_name: str) -> str:
    return f"{app_name}-shutdown"


def shutdown_config_name(app_name: str) -> str:
    return f"{app_name}-shutdown-config"


def select_shutdown_component(
    project_data: dict[str, Any],
    deployment: dict[str, Any],
    handler: ProjectFileHandler,
) -> str | None:
    """The one web component whose Service gets the switched-off page, or None.

    The same question the waker asks, so the same answer: sleep-mode's rule. There is no
    explicit choice to honour here, because switching a deployment off is not configured.
    """
    return waker_manifests.select_waker_component(project_data, deployment, None, handler)


def build_shutdown_deployment_values(pod: ShutdownPod, generated_at: str = "") -> dict[str, Any]:
    """Values for ``deployment.yaml.jinja`` for the switched-off pod.

    The waker's values, with its own name, role label and ConfigMap, without the wake
    token (this mode asks ZAD nothing) and inside the Application's health.
    """
    values = waker_manifests.build_waker_deployment_values(
        app_name=pod.app_name,
        namespace=pod.namespace,
        project_name=pod.project_name,
        deployment_name=pod.deployment_name,
        cluster=pod.cluster,
        port=pod.port,
        generated_at=generated_at,
        include_token_secret=False,
    )
    values.update(
        {
            "object_name": shutdown_object_name(pod.app_name),
            "extra_selector_labels": SHUTDOWN_ROLE_LABEL,
            "env_from_configmaps": [shutdown_config_name(pod.app_name)],
            # The waker is kept out of the Application's health because it stays behind
            # next to a running app. This pod IS the deployment while it is switched off,
            # so its health is the one the Application has to show.
            "object_annotations": {},
        }
    )
    return values


def build_shutdown_configmap_values(pod: ShutdownPod, component_reference: str) -> dict[str, Any]:
    """Values for ``configmap.yaml.jinja`` holding the switched-off pod's config.

    The reason goes in as the description, which the page shows under its one sentence.
    """
    values = waker_manifests.build_waker_configmap_values(
        app_name=pod.app_name,
        namespace=pod.namespace,
        project_name=pod.project_name,
        deployment_name=pod.deployment_name,
        component_reference=component_reference,
        title_template=None,
        description=pod.reason,
        wake_mode=WAKE_MODE_DISABLED,
        cluster=pod.cluster,
        port=pod.port,
    )
    values["name"] = shutdown_config_name(pod.app_name)
    return values
