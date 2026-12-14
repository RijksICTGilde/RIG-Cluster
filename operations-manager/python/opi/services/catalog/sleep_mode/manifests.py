"""Build the waker's manifests: which component gets a waker, and its values dicts.

The waker shares the app component's Service and Ingress -- it lands there because its
Deployment carries the same ``app: <unique_name>`` label and ``component: application``
(the Service selector), plus ``zad-role: waker`` to tell the two Deployments apart. So
there is exactly one waker per deployment, in front of one web component. This module is
pure: it decides and builds dicts; ``project_manager`` renders and writes them.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from opi.core.cluster_config import get_cluster_config
from opi.core.config import settings
from opi.services.catalog.base import SERVICE_ROLE_LABEL_KEY
from opi.services.catalog.sleep_mode.secret import WakeTokenSecret

if TYPE_CHECKING:
    from opi.services.project_file_handler import ProjectFileHandler

logger = logging.getLogger(__name__)

#: The label that distinguishes the waker Deployment from the app Deployment while both
#: match the same Service selector.
# Built from the platform key so "this pod is not the application" stays one concept:
# every application-level pod lookup excludes anything carrying it.
WAKER_ROLE_LABEL: dict[str, str] = {SERVICE_ROLE_LABEL_KEY: "waker"}
#: Annotation that keeps the waker out of the Application's health, so a waker that is still
#: there (its readiness is 503 by design once the app runs) does not hold the Application on
#: Progressing. ArgoCD honours it on a direct child of an Application since v2.14.
WAKER_OBJECT_ANNOTATIONS: dict[str, str] = {"argocd.argoproj.io/ignore-healthcheck": "true"}

#: TLS modes the waker cannot serve (it holds no certificate of its own).
_UNSUPPORTED_TLS = ("passthrough", "provided")


def waker_object_name(app_name: str) -> str:
    return f"{app_name}-waker"


def waker_config_name(app_name: str) -> str:
    return f"{app_name}-waker-config"


def waker_token_secret_name(app_name: str) -> str:
    return WakeTokenSecret.get_secret_name(app_name)


def ops_api_url(cluster: str) -> str:
    """In-cluster URL of the OPI API the waker calls (over tenant->ops egress)."""
    ops_namespace = get_cluster_config(cluster).get("namespace", "rig-system")
    return f"http://operations-manager.{ops_namespace}.svc.cluster.local:8000"


def waker_candidates(
    project_data: dict[str, Any],
    deployment: dict[str, Any],
    handler: ProjectFileHandler,
) -> list[str]:
    """The deployment's components that could carry a waker: web-published, standard TLS.

    A component behind an authorization wall IS a candidate. The wall moves the Service
    to the oauth2-proxy port and the caller hands that port straight to the waker, so the
    waker answers there -- without the proxy, because the waker pod carries no sidecars.
    While the deployment sleeps, that hostname therefore serves the waker page (title,
    description, wake button) to anyone who knows the address, and the wall only applies
    again once the application pod is back. Deliberate: a walled deployment that cannot
    be woken from its own hostname is the bigger complaint.
    """
    deployment_name = deployment.get("name", "")
    web: list[str] = []
    for comp in deployment.get("components", []) or []:
        ref = comp.get("reference")
        if not ref or not handler.extract_component_publish_on_web(project_data, ref):
            continue
        tls = handler.extract_component_publish_on_web_tls(project_data, ref, deployment_name)
        if tls in _UNSUPPORTED_TLS:
            continue
        web.append(ref)
    return web


def pick_waker(candidates: list[str], waker_component: str | None) -> str | None:
    """Which candidate gets the waker, or None.

    1. ``waker-component`` set and among the candidates -> that one.
    2. Exactly one candidate -> that one.
    3. Zero candidates, or two-or-more without ``waker-component`` -> no waker. Not
       picking is honest: the deployment still sleeps and is wakeable via the UI/API, and
       one waker per hostname would waste a pod each.

    Pure and silent, so the deployment page can ask the same question as the renderer
    without logging a warning on every render.
    """
    if waker_component is not None:
        return waker_component if waker_component in candidates else None
    return candidates[0] if len(candidates) == 1 else None


def select_waker_component(
    project_data: dict[str, Any],
    deployment: dict[str, Any],
    waker_component: str | None,
    handler: ProjectFileHandler,
) -> str | None:
    """Pick the one component that gets the waker, or None, and log why not.

    ``waker_component`` is the project's explicit choice (``config.waker-component``), or
    None to let ``pick_waker`` decide. It is a plain name rather than the sleep-mode config
    because deployment-shutdown places its own pod in front of the same Service and asks
    the same question, without a sleep-mode config to ask it with.
    """
    deployment_name = deployment.get("name", "")
    web = waker_candidates(project_data, deployment, handler)
    picked = pick_waker(web, waker_component)
    if picked is not None:
        return picked

    if waker_component is not None:
        logger.warning(
            "sleep-mode: waker-component '%s' on deployment '%s' is not web-published with standard TLS; "
            "no waker (candidates: %s)",
            waker_component,
            deployment_name,
            web,
        )
    elif not web:
        logger.info("sleep-mode: deployment '%s' has no standard-TLS web component; no waker", deployment_name)
    else:
        logger.warning(
            "sleep-mode: deployment '%s' has multiple web components %s and no waker-component set; no waker. "
            "Set waker-component to the one visitors reach first.",
            deployment_name,
            web,
        )
    return None


def build_waker_deployment_values(
    *,
    app_name: str,
    namespace: str,
    project_name: str,
    deployment_name: str,
    cluster: str,
    port: int,
    pod_replacement_mode: str = "RollingUpdate",
    generated_at: str = "",
    image_pull_secrets_map: dict[str, str] | None = None,
    include_token_secret: bool = True,
) -> dict[str, Any]:
    """Values for ``deployment.yaml.jinja`` for the waker.

    Only the fields that differ from a normal component; everything app-specific
    (storage, sidecars, app env/secrets) is explicitly emptied so the waker pod is
    minimal and never mounts the app's resources.

    ``port`` is the port the component's Service targets, and it is a parameter rather
    than a constant because the waker has no Service of its own: it joins the
    application's by carrying the same ``app`` label. A waker on any other port is still
    selected by that Service, still passes its own probes -- they go straight to the
    container port -- and answers nothing, which leaves every project whose component
    listens elsewhere with a healthy pod and a dead hostname.
    """
    image = settings.SLEEP_MODE_WAKER_IMAGE
    # A moving :latest tag must be re-pulled; a pinned tag (incl. a kind-loaded local
    # image on the sandbox) must use the present image, so IfNotPresent.
    image_pull_policy = "Always" if image.endswith(":latest") else "IfNotPresent"
    return {
        "object_name": waker_object_name(app_name),
        "object_annotations": WAKER_OBJECT_ANNOTATIONS,
        "name": app_name,  # app label + Service match
        "extra_selector_labels": WAKER_ROLE_LABEL,
        "namespace": namespace,
        "project": {"name": project_name},
        "deployment_name": deployment_name,
        "cluster": cluster,
        "pod_replacement_mode": pod_replacement_mode,
        "generated_at": generated_at,
        "imageURL": image,
        "imagePullPolicy": image_pull_policy,
        "imagePullSecretsMap": image_pull_secrets_map or {},
        "replicas": 1,
        "inbound_ports": [port],
        "application_port": port,
        "probe_scheme": "http",
        "probe_liveness_path": "/__zad/healthz",
        "probe_readiness_path": "/__zad/ready",
        "probe_readiness_failure_threshold": 1,
        "env_from_configmaps": [waker_config_name(app_name)],
        "env_from_secrets": [waker_token_secret_name(app_name)] if include_token_secret else [],
        "resources_requests_cpu": "10m",
        "resources_requests_memory": "25Mi",
        "resources_limits_cpu": "100m",
        "resources_limits_memory": "64Mi",
        # Explicitly empty: the waker mounts none of the app's resources.
        "storage_configs": [],
        "sidecars": [],
        "attachment_secret_mounts": [],
        "ca_config": None,
        "env_vars": {},
        "command": None,
        "metrics_config": None,
        "security": None,
    }


def build_waker_configmap_values(
    *,
    app_name: str,
    namespace: str,
    project_name: str,
    deployment_name: str,
    component_reference: str,
    title_template: str | None,
    description: str,
    wake_mode: str,
    cluster: str,
    port: int,
) -> dict[str, Any]:
    """Values for ``configmap.yaml.jinja`` holding the waker's presentation config.

    ``ZAD_PORT`` tells the process inside which port to listen on; the manifest declares
    that same port on the container. The image defaults to 8080 when the variable is absent,
    so an older waker image still comes up.
    """
    title = (title_template or "{deployment}").format(
        project=project_name, deployment=deployment_name, component=component_reference
    )
    data = {
        "ZAD_API_URL": ops_api_url(cluster),
        "ZAD_PROJECT": project_name,
        "ZAD_DEPLOYMENT": deployment_name,
        "ZAD_APP_TITLE": title,
        "ZAD_APP_DESCRIPTION": description,
        "ZAD_WAKE_MODE": wake_mode,
        "ZAD_POLL_INTERVAL_SEC": "3",
        "ZAD_PORT": str(port),
    }
    return {
        "name": waker_config_name(app_name),
        "namespace": namespace,
        "app_label": app_name,
        "project": {"name": project_name},
        "data": data,
    }
