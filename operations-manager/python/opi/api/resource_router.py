"""Tuning the resources of a project, and disabling the deployments that are broken."""

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from opi.api.params import ProjectNamePath
from opi.connectors.kubectl import KubectlConnectionError, KubectlConnector, KubectlExecutionError
from opi.connectors.prometheus import get_metrics_connector
from opi.core.authz.actions import Action, action
from opi.core.cluster_config import get_prefixed_namespace
from opi.core.config import settings
from opi.http.auth.endpoint_util import validate_api_token
from opi.manager.project_manager import ProjectManager
from opi.services.catalog.base import application_pod_selector
from opi.services.metrics_queries import pod_restarts
from opi.services.project_file_handler import IMAGE_PULL_REASONS, ProjectFileHandler
from opi.services.project_store import get_project_store
from opi.services.resource_tuning_service import (
    trigger_reprocessing,
    tune_deployment_resources,
)
from opi.utils.naming import generate_unique_name

logger = logging.getLogger(__name__)

resource_router: APIRouter = APIRouter(
    prefix="/api/resources",
    tags=["resources"],
    responses={
        404: {"description": "Not found"},
        500: {"description": "Internal server error"},
    },
    default_response_class=JSONResponse,
)


def _get_project_data(project_name: str) -> tuple[dict[str, Any], str]:
    """The data and the filename of a project; raises 404 when there is neither."""
    project = get_project_store().get(project_name)

    if not project:
        raise HTTPException(status_code=404, detail=f"Project '{project_name}' not found")

    if not project.data:
        raise HTTPException(status_code=404, detail=f"Project '{project_name}' has no data loaded")

    return project.data, project.filename


@resource_router.post("/{project_name}/tune")
@action(Action.RESOURCES_ADJUST)
@validate_api_token
async def tune_resources(
    request: Request,
    project_name: ProjectNamePath,
    deployment: str | None = Query(None, description="Specific deployment to tune (optional)"),
) -> JSONResponse:
    """Analyze actual resource usage via Prometheus and apply memory adjustments.

    Queries Prometheus for max memory usage over the configured window, detects OOM kills,
    and updates the project YAML with recommended resource limits.
    """
    try:
        result = await tune_deployment_resources(project_name, deployment)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except RuntimeError as e:
        # The measurement comes from Prometheus and its error carries the address of that
        # service, which belongs in the log and not in the answer.
        logger.exception("Afstemmen van de resources van '%s' mislukt", project_name)
        raise HTTPException(
            status_code=503,
            detail="De metingen zijn nu niet beschikbaar, dus de resources konden niet worden afgestemd. Probeer het over een minuut opnieuw.",
        ) from e

    return JSONResponse(
        content={
            "project": project_name,
            "changes": result.changes,
            "unchanged": result.unchanged,
            "deployment_refresh_triggered": result.deployment_refresh_triggered,
        },
        status_code=200,
    )


@resource_router.post("/{project_name}/sanitize")
@action(Action.RESOURCES_CLEANUP)
@validate_api_token
async def sanitize_deployment(
    request: Request,
    project_name: ProjectNamePath,
    deployment: str | None = Query(None, description="Specific deployment to sanitize (optional)"),
) -> JSONResponse:
    """Disable broken components (crash loops, restart storms) in the project YAML.

    OOM kills and image pull failures are not disabled: OOM is what the tuner repairs,
    image pulls are skipped elsewhere. Both are detected and handled by _run_sanitize.
    """
    # Existence check via the cache; load fresh (migrated) data from git for the
    # mutation so a stale cache cannot overwrite concurrent changes on commit.
    _, filename = _get_project_data(project_name)
    project_manager = ProjectManager(project_file_relative_path=f"projects/{filename}")
    try:
        return await _run_sanitize(project_manager, project_name, deployment, filename)
    finally:
        await project_manager.close()


async def _still_starting(kubectl: KubectlConnector, namespace: str, unique_name: str) -> str | None:
    """Zero ready pods mean starting (not broken) if an image is arriving or init waits.

    Disabling then removes the pod that would recover. Init in CrashLoopBackOff is broken.
    """
    try:
        events = await kubectl.get_namespace_events(namespace, limit=50, max_age_hours=1)
    except (OSError, ValueError, KeyError, TypeError, KubectlConnectionError, KubectlExecutionError) as e:
        logger.warning(f"Failed to check image pull events for {unique_name}: {e}")
    else:
        for event in events:
            if event.get("reason") in IMAGE_PULL_REASONS and event.get("object", "").startswith(unique_name):
                return f"cannot pull its image, so kubelet keeps retrying: {event.get('message', '')}"

    for pod in await kubectl.get_pod_init_states(namespace, application_pod_selector(unique_name)):
        if pod["initializing"]:
            return f"an init container of {pod['name']} is still running"
    return None


async def _run_sanitize(
    project_manager: ProjectManager,
    project_name: ProjectNamePath,
    deployment: str | None,
    filename: str,
) -> JSONResponse:
    """Run the sanitize pass over a project's deployments and persist disabled components.

    The ProjectManager (and its temp git clone cleanup) is owned by the caller,
    which closes it once this returns.
    """
    project_data = await project_manager.get_contents()
    file_handler = ProjectFileHandler()

    connector = await get_metrics_connector()
    if not connector.is_connected:
        connector = None
        logger.warning("Metrics backend unavailable, sanitize will use kubectl only")

    kubectl = KubectlConnector()

    disabled_components: list[dict[str, str]] = []
    healthy_components: list[str] = []

    restart_threshold = settings.SANITIZE_RESTART_THRESHOLD

    deployments = project_data.get("deployments", [])
    for dep in deployments:
        dep_name = dep.get("name", "")
        if deployment and dep_name != deployment:
            continue

        base_namespace = dep.get("namespace")
        cluster = dep.get("cluster")
        if not base_namespace or not cluster:
            logger.warning(f"Deployment '{dep_name}' missing namespace or cluster, skipping")
            continue

        namespace = get_prefixed_namespace(cluster, base_namespace)

        components = dep.get("components", [])
        for comp in components:
            component_ref = comp.get("reference", "")
            if not component_ref:
                continue

            is_disabled, _ = file_handler.extract_deployment_component_disabled(project_data, dep_name, component_ref)
            if is_disabled:
                continue

            unique_name = generate_unique_name(dep_name, component_ref)

            reasons: list[str] = []

            try:
                dep_statuses = await kubectl.get_deployment_status(namespace, unique_name)
                if dep_statuses:
                    status = dep_statuses[0]
                    ready = (
                        int(status.get("ready", "0").split("/")[0])
                        if "/" in status.get("ready", "0")
                        else int(status.get("ready", "0"))
                    )
                    desired = int(status.get("replicas", "1"))
                    if desired > 0 and ready == 0:
                        reasons.append(f"0/{desired} pods ready")
            except (OSError, ValueError, KeyError, TypeError, KubectlConnectionError, KubectlExecutionError) as e:
                logger.warning(f"Failed to get deployment status for {unique_name}: {e}")

            restart_count = 0
            if connector:
                try:
                    for pod_data in await pod_restarts(connector, namespace):
                        pod_name = pod_data.get("metric", {}).get("pod", "")
                        if pod_name.startswith(unique_name):
                            count = int(float(pod_data.get("value", [0, 0])[1]))
                            restart_count = max(restart_count, count)
                except Exception as e:  # noqa: BLE001  # a failed metrics query leaves the figure empty
                    logger.warning(f"Failed to query restarts for {unique_name}: {e}")

            if restart_count > restart_threshold:
                reasons.append(f"{restart_count} restarts (threshold: {restart_threshold})")

            # No OOM check here on purpose: see the endpoint docstring. OOM belongs to
            # the resource tuner, which raises the memory; disabling the component takes
            # away the pods that produce the very metric the tuner reads.

            starting = await _still_starting(kubectl, namespace, unique_name)
            if starting:
                logger.info(f"{unique_name} is starting, not broken, so the sanitize skips it: {starting}")
                continue

            if reasons:
                reason_str = "; ".join(reasons)
                file_handler.set_deployment_component_disabled(project_data, dep_name, component_ref, True, reason_str)
                disabled_components.append(
                    {
                        "component": component_ref,
                        "deployment": dep_name,
                        "reason": reason_str,
                    }
                )
            else:
                healthy_components.append(component_ref)

    if disabled_components:
        component_names = [c["component"] for c in disabled_components]
        commit_msg = f"sanitize: disable broken components {', '.join(component_names)} in {project_name}"

        await project_manager.save_and_commit_project(project_data, commit_msg)
        await trigger_reprocessing(project_name, filename, deployment)

    return JSONResponse(
        content={
            "project": project_name,
            "disabled": disabled_components,
            "healthy": healthy_components,
        },
        status_code=200,
    )
