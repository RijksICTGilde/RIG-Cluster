"""V2 API endpoints.

A route that writes the project file does so in the request: validation, the merge, the
weighing and the save happen before it answers, so a refusal is a 4xx and not a task that
fails minutes later. What is left for the task queue is the rollout, and a route answers 202
with its task id, also when the write left the cluster nothing to do: the caller polls one
task either way. Clients poll /api/tasks/{task_id} for a task's status and result.

A long-running operation that is not a project-file write (a refresh, a clone, a restore)
still returns 202 immediately with its own task.

Read-only GET endpoints return deployment state directly (no task queue).
"""

import asyncio
import copy
import logging
from inspect import Parameter, Signature
from typing import TYPE_CHECKING, Annotated, Any, NamedTuple, cast

from fastapi import APIRouter, Body, File, HTTPException, Query, Request, Response, UploadFile
from fastapi import Path as FastAPIPath
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, create_model, field_validator, model_validator

from opi.api.params import ComponentNamePath, DeploymentNamePath, ProjectNamePath
from opi.api.router import (
    AddComponentRequest,
    AddComponentToDeploymentRequest,
    AddServiceRequest,
    CloneBucketFromExternalRequest,
    CloneDatabaseFromExternalRequest,
    IPRateLimiter,
    UpdateComponentRequest,
    UpdateImageRequest,
    UpsertDeploymentRequest,
    subdomain_check_rate_limiter,
    validate_clone_source_reachable,
    validate_upsert_deployment_request,
)
from opi.api.task_models import (
    CloneBucketResult,
    CloneDatabaseResult,
    DeleteDeploymentResult,
    RefreshDeploymentResult,
    RefreshProjectResult,
    RotateCredentialsResult,
    RotateProjectKeyResult,
    ShutdownDeploymentResult,
    TaskResponse,
)
from opi.api.v2.models import (
    APPROVALS_DESCRIPTION,
    ApprovalNoticeResponse,
    AsyncTaskAcceptedResponse,
    ClusterDomainOption,
    ClusterInfo,
    ClusterListResponse,
    CreateProjectAcceptedResponse,
    CreateProjectRequest,
    DeploymentComponentDetail,
    DeploymentDetail,
    DeploymentListResponse,
    DeploymentStatus,
    PendingRolloutResponse,
    ProjectApiKeyResponse,
    ProjectListItem,
    ProjectListResponse,
    RunningSync,
    StatusDeviation,
    StatusError,
    StatusWarning,
    SubdomainCheckResponse,
)
from opi.api.v2.project_read import (
    REDACTED as REDACTED_VALUE,
)
from opi.api.v2.project_read import (
    ComponentDetail,
    ProjectServiceUsages,
    build_component_details,
    collect_project_services,
    project_defines_anything,
)
from opi.api.validation import (
    ADD_COMPONENT_TO_DEPLOYMENT_VALIDATORS,
    ADD_COMPONENT_VALIDATORS,
    UPDATE_COMPONENT_VALIDATORS,
    UPDATE_IMAGE_VALIDATORS,
    UPSERT_DEPLOYMENT_VALIDATORS,
    validate_api_payload,
)
from opi.connectors.argo import ArgoConnector, create_argo_connector
from opi.connectors.kubectl import KubectlConnector, create_kubectl_connector
from opi.core.actor import get_actor
from opi.core.authz.actions import Action, deployment_from, marking_if_absent, weighed_action_from
from opi.core.authz.actions import action as action_marker
from opi.core.authz.engine import Role
from opi.core.cluster_config import (
    get_domain_supports_dots,
    get_ingress_postfix,
    get_selectable_clusters,
    supports_custom_domain_certificates,
)
from opi.core.config import settings
from opi.core.logging_redact import sanitize_for_log
from opi.core.request_user import get_current_user
from opi.forms.editables.engine import EditFlow
from opi.forms.editables.service_path import smart_set_value
from opi.http.auth.auth_decorators import requires_step_up
from opi.http.auth.endpoint_util import (
    default_marking,
    deployment_in_body,
    image_only_upsert,
    marking_in_body,
    validate_api_token,
)
from opi.http.auth.step_up_conditions import always_requires_step_up, deployment_environment_change
from opi.http.auth.user_token_auth import validate_platform_admin_token, validate_user_token
from opi.http.component_edit import (
    ComponentChange,
    ComponentOutcome,
    add_component_entrance,
    component_refusal,
    delete_component_entrance,
    link_component_entrance,
    update_component_entrance,
)
from opi.http.component_values_edit import ValuesWriteOutcome, check_values_storable, values_entrance
from opi.http.deployment_edit import ImageOutcome, UpsertOutcome, update_image_entrance, upsert_deployment_entrance
from opi.http.project_edit import ApiEntrance, edit_project_file
from opi.http.service_config_edit import (
    ConfigWriteOutcome,
    ServiceAddOutcome,
    add_service_entrance,
    config_entrance,
)
from opi.http.task_helpers import (
    RolloutTail,
    build_accepted_response,
    create_async_task,
    require_removable_deployment,
    rollout_of,
    task_actor,
    written_response,
)
from opi.manager.project.component_mutations import ComponentSpec
from opi.manager.project.deployment_mutations import DeploymentUpsertRequest, ImageReplacement
from opi.manager.project.errors import ProjectChangeError
from opi.manager.project.notices import approval_notices, config_advice_warnings
from opi.manager.project.update import create_project_file
from opi.manager.service.configure import ConfigOperation, ServiceConfigChange
from opi.manager.service.values import ComponentValuesChange
from opi.services.approvals import collect_deployment_approval_notices
from opi.services.argocd_operation import read_sync_operation
from opi.services.catalog.actions import (
    ActionContext,
    ActionField,
    ActionFieldKind,
    ActionResult,
    ActionVerb,
    ServiceAction,
    UploadedFile,
)
from opi.services.catalog.base import ConfigLayer, ConfigRole, ConfigWrite, config_endpoint_path, config_path
from opi.services.catalog.deployment_shutdown.state import MAX_REASON_LENGTH, ShutdownReasonError, validate_reason
from opi.services.catalog.postgresql_database.config_model import schema_description_field, schema_postfix_field
from opi.services.catalog.postgresql_database.editables import (
    SCHEMA_DESCRIPTION_EDITABLE,
    SCHEMA_POSTFIX_EDITABLE,
    SCHEMAS_EDITABLE,
)
from opi.services.catalog.postgresql_database.variables import DatabaseVariables
from opi.services.catalog.publish_on_web.domain_config import DomainSetting, get_domain_setting
from opi.services.catalog.publish_on_web.subdomain import (
    get_supported_base_domains,
    validate_base_domain,
    validate_subdomain_for_domain,
)
from opi.services.catalog.publish_on_web.urls import public_url_map_for_deployment
from opi.services.component_values import (
    VALUES_LAYERS,
    ComponentValuesError,
    ValueNameExistsError,
    ValueNameUnknownError,
    ValuesOperation,
    validate_values,
)
from opi.services.component_values import decode as decode_values
from opi.services.component_values import locate as locate_values_node
from opi.services.component_values import validate_key as validate_values_key
from opi.services.config_lists import PatchableList, patchable_lists
from opi.services.config_singular import overflowing_list, singular_config_model, to_singular, to_stored
from opi.services.credential_rotation import rotatable_services_for_deployment, services_with_pending_clone
from opi.services.deployment_diagnostics import (
    EXCLUDED_RESOURCE_CONDITION,
    EXCLUDED_RESOURCE_SEVERITY,
    ExcludedResource,
    categorize_error,
    gather_deployment_errors,
    gather_excluded_resources,
    gather_sync_deviations,
)
from opi.services.deployment_state import stays_switched_off
from opi.services.help_text import service_guide_markdown, service_help_markdown
from opi.services.persistence.subdomain_registry import create_subdomain_connector
from opi.services.postgres_scope import get_postgres_schemas, schema_is_marked
from opi.services.project import Project
from opi.services.project_authorization import (
    get_user_roles_for_project,
    is_user_authorized_for_project,
)
from opi.services.project_environment import deployment_environment, effective_environment
from opi.services.project_file_handler import (
    COMPONENT_USAGE_WEB_ADDRESS,
    ProjectFileHandler,
    component_usage_sites,
)
from opi.services.project_roles import has_role
from opi.services.project_schema import ProjectIntegrityError, ProjectSchemaError
from opi.services.project_store import ProjectExistsError, get_project_store
from opi.services.project_utils import (
    ProjectApiKeyError,
    generate_base_project_file,
)
from opi.services.registry import SERVICES, get_service
from opi.services.services import (
    ServiceAdapter,
    ServiceValidationError,
    service_entry_config,
    service_entry_name,
)
from opi.services.services_enums import CleanupStrategy, ServiceKind, ServiceType
from opi.services.step_up import StepUpAction
from opi.services.tasks.task_rollout import NON_DEFERRABLE_REASONS
from opi.utils.age import get_decoded_project_private_key
from opi.utils.client_ip import client_ip
from opi.utils.egress_guard import clone_source_refusal
from opi.utils.naming import (
    generate_argocd_application_name,
    generate_database_schema,
    generate_extra_database_schema,
    generate_schema_variable_name,
    sanitize_kubernetes_name,
)
from opi.utils.project_names import ensure_unique_project_name, validate_project_name
from opi.utils.uploads import read_capped, too_large_detail, upload_slot

logger = logging.getLogger(__name__)

v2_router: APIRouter = APIRouter(
    prefix="/api/v2",
    responses={404: {"description": "Not found"}},
    default_response_class=JSONResponse,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from opi.manager.project.update import ProjectUpdateResult
    from opi.services.catalog.base import Service


def _accepted_response(task: dict, task_type: str) -> JSONResponse:
    """Build a 202 JSONResponse from a created task."""
    task_id = str(task["task_id"])
    return JSONResponse(
        content=build_accepted_response(task_id, task_type),
        status_code=202,
        headers={"Location": f"/api/tasks/{task_id}"},
    )


def _compute_deployment_urls(
    deployment: dict[str, Any],
    project_name: str,
    project_data: dict[str, Any],
) -> dict[str, str]:
    """Compute public URLs for a deployment's components.

    Delegates to publish-on-web, the service that decides whether a component is reachable
    from the internet: the same map the refresh task reports and the detail page links, so
    the three cannot say different things about the same deployment.
    """
    return public_url_map_for_deployment(project_data, deployment, project_name, ProjectFileHandler())


class _LiveStatus(NamedTuple):
    """Internal aggregate of what we know about a deployment's live state.

    Always populated; sentinel values (Pending, Unavailable, Unknown) cover
    the cases where we don't have real Argo data.
    """

    status: DeploymentStatus
    revision: str | None
    last_synced_at: str | None
    rolled_out_revision: str | None
    running_sync: RunningSync | None
    errors: list[StatusError]
    warnings: list[StatusWarning]
    deviations: list[StatusDeviation]


def _empty_live_status(status: DeploymentStatus) -> _LiveStatus:
    """A sentinel status with nothing live behind it, by keyword so a new field cannot
    silently land in the wrong slot.
    """
    return _LiveStatus(
        status=status,
        revision=None,
        last_synced_at=None,
        rolled_out_revision=None,
        running_sync=None,
        errors=[],
        warnings=[],
        deviations=[],
    )


def _collapse_argo_status(
    sync_raw: str | None, health_raw: str | None, *, fully_disabled: bool = False
) -> DeploymentStatus:
    """Collapse Argo's (sync, health) into a single overall status.

    Priority: bad health states win > OutOfSync > Progressing > Healthy.
    Unknown/novel values fall through to DeploymentStatus.Unknown.

    ``fully_disabled`` says the project file has this deployment switched off and keeping
    it off: every component disabled, or the deployment itself switched off. Zero replicas
    is what Argo then sees, and it calls that Healthy, so the flag replaces exactly that
    one verdict and ranks below every other. A deployment that is switched off AND degraded
    reports Degraded, or turning something off would be a way to make a failure disappear.
    """
    if health_raw in ("Degraded", "Suspended", "Missing"):
        return DeploymentStatus(health_raw)
    if sync_raw == "OutOfSync":
        return DeploymentStatus.OutOfSync
    if health_raw == "Progressing":
        return DeploymentStatus.Progressing
    if health_raw == "Healthy":
        return DeploymentStatus.Disabled if fully_disabled else DeploymentStatus.Healthy
    return DeploymentStatus.Unknown


def _extract_live_status(status_data: dict[str, Any] | None, *, fully_disabled: bool = False) -> _LiveStatus:
    """Build a _LiveStatus from an ArgoCD Application payload.

    Returns ``status=Pending`` when the cluster has no Application yet.
    Errors are populated by the caller after a separate gather step;
    this function does not call out.
    """
    if not status_data:
        return _empty_live_status(DeploymentStatus.Pending)

    status = status_data.get("status", {}) or {}
    sync = status.get("sync", {}) or {}
    health = status.get("health", {}) or {}
    operation = read_sync_operation(status_data)

    return _LiveStatus(
        status=_collapse_argo_status(sync.get("status"), health.get("status"), fully_disabled=fully_disabled),
        revision=sync.get("revision") or None,
        # Only ``finishedAt``, with no fall back on ``reconciledAt``: during a running sync that
        # one reports the moment of the last COMPARISON, which reads as a change that arrived
        # while nothing had been rolled out.
        last_synced_at=operation.finished_at,
        rolled_out_revision=operation.revision,
        running_sync=(
            RunningSync(
                phase=operation.phase or "",
                started_at=operation.started_at,
                revision=operation.revision,
                message=operation.message,
                blocks_next_sync=operation.blocks_next_sync,
            )
            if operation.ongoing
            else None
        ),
        errors=[],
        warnings=[],
        deviations=[],
    )


def _status_warning(excluded: ExcludedResource) -> StatusWarning:
    """One excluded resource as the API entry for it."""
    category, _ = categorize_error(EXCLUDED_RESOURCE_CONDITION, excluded.raw_message)
    return StatusWarning(
        type=EXCLUDED_RESOURCE_CONDITION,
        severity=EXCLUDED_RESOURCE_SEVERITY,
        category=category,
        group=excluded.group,
        kind=excluded.kind,
        name=excluded.name,
        message=excluded.message,
        raw_message=excluded.raw_message,
    )


_PROBLEM_STATUSES = frozenset(
    {
        DeploymentStatus.Degraded,
        DeploymentStatus.OutOfSync,
        DeploymentStatus.Suspended,
        DeploymentStatus.Missing,
    }
)


async def _fetch_one_live_status(
    *,
    project_name: str,
    project_data: dict[str, Any],
    deployment: dict[str, Any],
    argo: ArgoConnector,
    kubectl: KubectlConnector,
) -> _LiveStatus:
    """Fetch live status for a single deployment, including errors when in a problem state.

    Raises on per-deployment fetch failures; callers decide whether to catch
    (lenient list) or propagate (strict single).
    """
    deployment_name = deployment["name"]
    app_name = generate_argocd_application_name(project_name, deployment_name)
    try:
        status_data = await argo.get_application_status(app_name)
    except PermissionError:
        # Permission denied - but that's OK: the app may not exist yet / ArgoCD RBAC is
        # still propagating right after creation. Treat as "no Application yet" (Pending)
        # instead of leaking a 403 to the caller; it self-heals within a minute or two.
        logger.info("Permission denied for %s, but OK - app may not exist yet; reporting Pending", app_name)
        status_data = None

    # Whether the deployment is switched off comes from the project file, never from the
    # cluster: zero replicas there can also mean something went wrong.
    fully_disabled = stays_switched_off(project_data, deployment_name)
    live = _extract_live_status(status_data, fully_disabled=fully_disabled)
    # A resource ArgoCD leaves out of the rollout keeps the app Synced and Healthy, so this
    # is read for every status, not only a problem one.
    live = live._replace(warnings=[_status_warning(e) for e in gather_excluded_resources(status_data or {})])
    if live.status not in _PROBLEM_STATUSES:
        return live

    # Disabled components (scaled to zero) must not surface as live errors.
    disabled_components = frozenset(
        ref
        for comp in deployment.get("components", []) or []
        if comp.get("disabled") and (ref := comp.get("reference"))
    )
    raw_errors = await gather_deployment_errors(
        argo=argo,
        kubectl=kubectl,
        app_name=app_name,
        base_namespace=deployment.get("namespace", ""),
        cluster=deployment.get("cluster", ""),
        deployment_name=deployment_name,
        status_data=status_data or {},
        disabled_components=disabled_components,
    )
    typed_errors = [
        StatusError(**raw, category=cat, explanation=expl)
        for raw in raw_errors
        for cat, expl in [categorize_error(raw["resource"], raw["message"])]
    ]
    # Deviations next to errors, because an OutOfSync without errors explains itself nowhere
    # else (leftovers waiting for cleanup, for instance). Through the one deployment reader,
    # so the list and the detail say the same thing.
    typed_deviations = [
        StatusDeviation(**entry)
        for entry in gather_sync_deviations(
            status_data or {}, deployment_name=deployment_name, disabled_components=disabled_components
        )
    ]
    return live._replace(errors=typed_errors, deviations=typed_deviations)


async def _connect_status_backend() -> tuple[ArgoConnector, KubectlConnector]:
    """Connect to ArgoCD + kubectl. Raises HTTPException(503) on connection failure.

    This is the "whole backend is down" case, distinct from a single deployment's fetch
    failing, which is handled per call.
    """
    try:
        # Fail fast: a status poll that waits out an ArgoCD restart would hang the page
        # for 30 seconds and let polls pile up, while the next poll shows the answer.
        argo = create_argo_connector(connect_retry_seconds=0)
    except Exception as exc:
        logger.warning("ArgoCD connector init failed: %s", exc)
        raise HTTPException(status_code=503, detail="Deployment status backend is unreachable") from exc

    if not await argo.ensure_authenticated():
        logger.warning("ArgoCD login failed")
        raise HTTPException(status_code=503, detail="Deployment status backend is unreachable")

    return argo, create_kubectl_connector()


def _unavailable() -> _LiveStatus:
    """The "we couldn't fetch" sentinel for lenient list mode."""
    return _empty_live_status(DeploymentStatus.Unavailable)


async def _fetch_live_statuses_lenient(
    project_name: str,
    project_data: dict[str, Any],
    deployments: list[dict[str, Any]],
) -> dict[str, _LiveStatus]:
    """Fetch status for many deployments. Per-deployment failures yield Unavailable.

    The whole-backend-down case still returns 503 via _connect_status_backend.
    """
    if not deployments:
        return {}

    argo, kubectl = await _connect_status_backend()

    async def _safe_one(deployment: dict[str, Any]) -> _LiveStatus:
        try:
            return await _fetch_one_live_status(
                project_name=project_name,
                project_data=project_data,
                deployment=deployment,
                argo=argo,
                kubectl=kubectl,
            )
        except Exception as exc:  # noqa: BLE001  # the outer boundary of this request; it must still answer
            logger.warning(
                "Deployment status fetch failed for %s/%s: %s",
                project_name,
                deployment.get("name"),
                exc,
            )
            return _unavailable()

    results = await asyncio.gather(*[_safe_one(d) for d in deployments])
    return {d["name"]: result for d, result in zip(deployments, results, strict=True)}


async def _fetch_one_live_status_strict(
    project_name: str,
    project_data: dict[str, Any],
    deployment: dict[str, Any],
) -> _LiveStatus:
    """Fetch status for a single deployment. Raises 503 on any fetch failure.

    Used by the single-deployment endpoint where partial truth is misleading.
    """
    argo, kubectl = await _connect_status_backend()
    try:
        return await _fetch_one_live_status(
            project_name=project_name,
            project_data=project_data,
            deployment=deployment,
            argo=argo,
            kubectl=kubectl,
        )
    except Exception as exc:
        logger.warning(
            "Deployment status fetch failed for %s/%s: %s",
            project_name,
            deployment.get("name"),
            exc,
        )
        raise HTTPException(status_code=503, detail="Deployment status backend is unreachable") from exc


def _build_deployment_detail(
    deployment: dict[str, Any],
    project_name: str,
    project_data: dict[str, Any],
    live: _LiveStatus,
) -> DeploymentDetail:
    """Build a DeploymentDetail from a deployment dict in the project file."""
    components = [
        DeploymentComponentDetail(
            reference=c.get("reference", ""),
            image=c.get("image", ""),
        )
        for c in deployment.get("components", [])
    ]

    urls = _compute_deployment_urls(deployment, project_name, project_data)

    return DeploymentDetail(
        name=deployment.get("name", ""),
        project=project_name,
        cluster=deployment.get("cluster", ""),
        namespace=deployment.get("namespace", ""),
        subdomain=get_domain_setting(deployment, DomainSetting.SUBDOMAIN),
        environment=deployment_environment(deployment),
        effective_environment=effective_environment(deployment),
        components=components,
        urls=urls,
        status=live.status,
        sync_revision=live.revision,
        last_synced_at=live.last_synced_at,
        rolled_out_revision=live.rolled_out_revision,
        running_sync=live.running_sync,
        errors=live.errors,
        warnings=live.warnings,
        deviations=live.deviations,
        # Here and not only in the answer to the write: a request runs for days, while the
        # answer to the PUT is gone the moment the client has read it. Through the one
        # deployment reader, so list, detail and project overview say the same thing.
        approvals=[
            ApprovalNoticeResponse.model_validate(notice)
            for notice in collect_deployment_approval_notices(project_data, deployment)
        ],
    )


def _project_data_or_404(project_name: str) -> dict[str, Any]:
    """The project file this endpoint reads, or 404."""
    project = get_project_store().get(project_name)
    if not project or not project.data:
        raise HTTPException(status_code=404, detail=f"Project '{project_name}' not found")
    return project.data


async def _deployment_details(project_name: str, project_data: dict[str, Any]) -> list[DeploymentDetail]:
    """The deployments of this project on the current cluster, with their live status.

    The one deployment reader: both ``GET .../deployments`` and the whole-project view
    go through it, so the two cannot describe the same deployment differently.
    """
    current_cluster = settings.CLUSTER_MANAGER
    deployments = [
        d for d in project_data.get("deployments", []) if d.get("cluster") == current_cluster and d.get("name")
    ]
    statuses = await _fetch_live_statuses_lenient(project_name, project_data, deployments)
    return [
        _build_deployment_detail(depl, project_name, project_data, statuses.get(depl["name"], _unavailable()))
        for depl in deployments
    ]


@v2_router.get(
    "/projects/{project_name}/clusters",
    tags=["deployments"],
    response_model=ClusterListResponse,
)
@action_marker(Action.CLUSTER_READ)
@validate_api_token
async def list_clusters_v2(
    request: Request,
    project_name: str,
) -> JSONResponse:
    """The clusters this project can run on, with the domains they offer.

    The choices for ``base-domain`` on a deployment differ per cluster, which the OpenAPI
    document cannot enumerate, so it points at this endpoint.

    ``base-domains`` is not a closed set: a domain of your own goes into ``base-domain`` as
    the domain name itself, and ``custom-domain-certificates`` says what that yields on this
    cluster.

    ``default-domain`` is there because the list itself does not tell which choice takes
    effect at once: only the cluster's own domain (and an empty ``base-domain``) goes without
    an approval, and that domain can stand in ``base-domains`` as an ordinary entry.
    """
    from opi.forms.visualizers.providers import CUSTOM_DOMAIN_SENTINEL, ClusterBaseDomainOptionsProvider

    _project_data_or_404(project_name)

    # model_validate and not the constructor: the field is called "base-domains" in the
    # answer, and with a dash that is no valid parameter name.
    clusters = [
        ClusterInfo.model_validate(
            {
                "name": cluster,
                "manager": cluster == settings.CLUSTER_MANAGER,
                # The cluster's own domain, the one value that goes into use without an
                # approval (is_deployment_domain_approved).
                "default-domain": get_ingress_postfix(cluster).lstrip("."),
                # The same provider as the form uses, so the portal and the API cannot drift
                # apart. They differ on one point: the sentinel is a SWITCH in the form ("I
                # will type a domain myself") and not a value that can be stored, so it has
                # no place in an API answer. What a client does need to know (write the domain
                # name itself) stands in the description of base-domain.
                "base-domains": [
                    # model_validate for the same reason as above: the field is called
                    # "supports-dots" in the answer, and with a dash that is no valid
                    # parameter name. Without this field the rule behind domain-format (the
                    # dotted variants only on a domain that takes dots) is described and
                    # derivable from nothing.
                    ClusterDomainOption.model_validate(
                        {
                            "value": str(option["value"]),
                            "label": str(option["label"]),
                            "supports-dots": get_domain_supports_dots(cluster, str(option["value"])),
                        }
                    )
                    for option in ClusterBaseDomainOptionsProvider(cluster=cluster).get_options()
                    if option["value"] != CUSTOM_DOMAIN_SENTINEL
                ],
                # What a domain OUTSIDE that list yields here. Without it the custom option
                # reads as an equal choice, while on a cluster that issues no certificate it
                # yields a deployment without a valid one.
                "custom-domain-certificates": supports_custom_domain_certificates(cluster),
            }
        )
        for cluster in get_selectable_clusters()
    ]
    return JSONResponse(content=ClusterListResponse(project=project_name, clusters=clusters).model_dump(by_alias=True))


@v2_router.get(
    "/projects/{project_name}/subdomains/check/{subdomain}",
    tags=["deployments"],
    response_model=SubdomainCheckResponse,
    responses={
        200: {"description": "Subdomain availability check result"},
        429: {"description": "Too many checks; wait before asking again"},
    },
)
@action_marker(Action.SUBDOMAIN_READ)
@validate_api_token
async def check_subdomain_availability_v2(
    request: Request,
    project_name: ProjectNamePath,
    subdomain: str,
    base_domain: str,
) -> SubdomainCheckResponse:
    """Whether *subdomain* is still free under *base_domain*, across every project.

    **What the check does and does not cover.** It says whether this subdomain name is still
    unclaimed within ZAD. It says nothing about ownership of the base domain and nothing
    about DNS: every syntactically valid domain is accepted here, because a project may bring
    a domain of its own. A free name under a domain that is not this cluster's is therefore
    not yet a working address, which is what ``cluster_domain`` in the answer is for: true
    means this cluster serves the domain itself and the name can be used at once, false means
    the domain still has to be requested and approved as well.

    The project name stands in the path because the question belongs to a project: it is
    asked to claim the subdomain for a deployment of this project, and the reservation is
    recorded per project and deployment. It is also what ``validate_api_token`` legitimates
    the key against, so without it every answer is a 401 (see
    ``opi/http/auth/endpoint_util.py``). That shielding is no formality: without a key this
    would be a means to probe for subdomains.

    Limited to 30 requests per minute per client.

    Example:
    ```bash
    curl "http://localhost:9595/api/v2/projects/mijn-project/subdomains/check/mijnapp?base_domain=rijksapp.nl" \\
      -H "X-API-Key: your-api-key"
    ```
    """
    client_id = IPRateLimiter.get_client_identifier(request)
    if not subdomain_check_rate_limiter.is_allowed(client_id):
        raise HTTPException(status_code=429, detail="Too many requests. Please wait before checking again.")

    safe_subdomain = sanitize_for_log(subdomain)
    safe_base_domain = sanitize_for_log(base_domain)
    # The derived client IP and not the raw header: this line is read as a trail.
    ip = sanitize_for_log(client_ip(request))
    logger.info(
        "AUDIT: Subdomain check - project=%s, subdomain=%s, base_domain=%s, ip=%s",
        sanitize_for_log(project_name),
        safe_subdomain,
        safe_base_domain,
        ip,
    )

    _project_data_or_404(project_name)

    # Whether this cluster serves the base domain itself. Travels in every answer, a refusal
    # included: it is a property of the domain and not of the outcome, and on "not available"
    # above all a caller wants to know which of the two they are solving.
    cluster_domain = base_domain.lower() in get_supported_base_domains(settings.CLUSTER_MANAGER)

    is_valid, validation_error = validate_subdomain_for_domain(subdomain, base_domain, settings.CLUSTER_MANAGER)
    if not is_valid:
        return SubdomainCheckResponse(
            subdomain=subdomain.lower(),
            base_domain=base_domain.lower(),
            available=False,
            cluster_domain=cluster_domain,
            validation_error=validation_error,
        )

    # The base domain has to be one the platform knows, or this becomes a way to probe
    # arbitrary domains instead of asking about our own issuing.
    is_valid_domain, domain_error = validate_base_domain(base_domain)
    if not is_valid_domain:
        return SubdomainCheckResponse(
            subdomain=subdomain.lower(),
            base_domain=base_domain.lower(),
            available=False,
            cluster_domain=cluster_domain,
            validation_error=domain_error,
        )

    connector = create_subdomain_connector()
    is_available = await connector.check_availability(subdomain, base_domain)

    return SubdomainCheckResponse(
        subdomain=subdomain.lower(),
        base_domain=base_domain.lower(),
        available=is_available,
        cluster_domain=cluster_domain,
        validation_error=None,
    )


@v2_router.get(
    "/projects/{project_name}/deployments",
    tags=["deployments"],
    response_model=DeploymentListResponse,
)
@action_marker(Action.DEPLOYMENT_READ)
@validate_api_token
async def list_deployments_v2(
    request: Request,
    project_name: str,
) -> JSONResponse:
    """List deployments in a project with components, images, and computed URLs.

    Returns only deployments targeting the current cluster.
    """
    project_data = _project_data_or_404(project_name)
    current_cluster = settings.CLUSTER_MANAGER
    details = await _deployment_details(project_name, project_data)

    return JSONResponse(
        content=DeploymentListResponse(
            project=project_name,
            cluster=current_cluster,
            pending_rollout=await _pending_rollout_or_none(request, project_name),
            deployments=details,
        ).model_dump(),
    )


@v2_router.get(
    "/projects/{project_name}/deployments/{deployment_name}",
    tags=["deployments"],
    response_model=DeploymentDetail,
)
@action_marker(Action.DEPLOYMENT_READ)
@validate_api_token
async def get_deployment_v2(
    request: Request,
    project_name: str,
    deployment_name: str,
) -> JSONResponse:
    """Get a single deployment with components, images, and computed URLs.

    Returns the current state of a deployment as defined in the project file,
    with computed public URLs for components that have publish-on-web.
    """
    project = get_project_store().get(project_name)
    if not project or not project.data:
        raise HTTPException(status_code=404, detail=f"Project '{project_name}' not found")

    project_data: dict[str, Any] = project.data
    current_cluster = settings.CLUSTER_MANAGER

    deployment = Project(project_data).find("deployments", name=deployment_name, cluster=current_cluster)
    if not deployment:
        raise HTTPException(
            status_code=404,
            detail=f"Deployment '{deployment_name}' not found in project '{project_name}' on cluster '{current_cluster}'",
        )

    live = await _fetch_one_live_status_strict(project_name, project_data, deployment)
    detail = _build_deployment_detail(deployment, project_name, project_data, live)
    # This is the one read answer that MIXES the wanted and the actual state (urls out of the
    # project file, status out of the cluster), so without this field it names a URL for a
    # component that was never rolled out and nothing says so.
    detail.pending_rollout = await _pending_rollout_or_none(request, project_name)
    return JSONResponse(content=detail.model_dump())


# Every endpoint below that normally processes the project accepts ``rollout``. The flag only
# travels: it is stored in the task payload and read once, in the handler, at the point where
# it would process. See opi/services/tasks/task_rollout.py.

RolloutQuery = Annotated[
    bool,
    Query(
        description=(
            "Set to false to save the change to the project file WITHOUT rolling it out: no "
            "manifests are generated, no services are provisioned and nothing reaches the "
            "cluster. The project file then runs ahead of the cluster until you roll it out "
            "yourself with POST /api/v2/projects/{project_name}/:refresh. Use it to make "
            "several changes and roll them out in one go. Defaults to true."
        )
    ),
]

NoDeferQuery = Annotated[
    bool,
    Query(
        description=(
            "Accepted only as true. This operation cannot defer its rollout, so rollout=false "
            "is refused with 422 instead of being silently ignored."
        )
    ),
]


async def _pending_rollout(request: Request, project_name: str) -> PendingRolloutResponse:
    """How far the project file runs ahead of the cluster.

    Every read endpoint carries this, not just the dedicated one: an answer that
    describes the project file without saying what is still waiting reads as a
    description of what runs, and that is exactly what it is not.
    """
    task_service = getattr(request.app.state, "task_service", None)
    if task_service is None:
        raise HTTPException(status_code=503, detail="Task service not available")
    pending = await task_service.get_deferred_rollouts(project_name)
    return PendingRolloutResponse(project=project_name, **pending)


async def _pending_rollout_or_none(request: Request, project_name: str) -> PendingRolloutResponse | None:
    """The same, but it may be absent.

    On a deployment answer this is a LABEL next to a description that stands without it, so a
    task service that is down may not turn "deployment describe" into a 503: everything that
    command describes comes out of the project file and the cluster. On /pending-rollout
    itself the 503 stays, because there it IS the answer.
    """
    if getattr(request.app.state, "task_service", None) is None:
        return None
    return await _pending_rollout(request, project_name)


@v2_router.get(
    "/projects/{project_name}/pending-rollout",
    tags=["projects"],
    summary="Saved changes that have not been rolled out",
    response_model=PendingRolloutResponse,
)
@action_marker(Action.PROJECT_READ)
@validate_api_token
async def pending_rollout_v2(request: Request, project_name: ProjectNamePath) -> JSONResponse:
    """Report how far the project file runs ahead of the cluster.

    Every change saved with ``rollout=false`` is counted until the project is rolled out
    again with ``POST /api/v2/projects/{project_name}/:refresh``, which reconciles the whole
    file at once. Use it to warn before drift becomes invisible: a saved change that nobody
    rolls out is a project quietly out of step.
    """
    return JSONResponse(content=(await _pending_rollout(request, project_name)).model_dump())


# Reading a project back comes in three layers, not three alternatives: the service list and
# the component list are each useful on their own, and the whole-project view is those two
# plus the deployment reader and pending-rollout, composed here without data logic of its
# own. One source per fact, so the parts and the whole cannot disagree. All of it reads the
# project file; the collectors live in ``project_read.py``.

#: Where the answer comes from. Stated in every read response, because "what is written
#: down" and "what is running" part company the moment someone saves with rollout=false.
PROJECT_FILE_SOURCE = "project-file"

_SOURCE_DESCRIPTION = (
    "Always 'project-file': this is what the project file says, read from the project "
    "repository, not what the cluster is currently running. Check 'pending_rollout' to "
    "see whether the two have drifted apart."
)


class SourceCodeLink(BaseModel):
    """One informative link to the project's source code."""

    url: str = Field(..., description="The https link to the repository.")
    name: str | None = Field(default=None, description="Short label for the link; absent means show the url.")


class ProjectHeader(BaseModel):
    """What a project calls itself."""

    name: str = Field(..., description="Technical name of the project, as used in every path.")
    display_name: str | None = Field(default=None, description="Human-readable name shown in the portal.")
    description: str | None = Field(default=None, description="Free-text description from the project file.")
    source_code: list[SourceCodeLink] = Field(
        default_factory=list,
        description=(
            "Informative links to the project's source code. The platform does nothing with them: "
            "this is not the functional 'repositories' list a deployment builds from."
        ),
    )
    clusters: list[str] = Field(default_factory=list, description="Clusters this project targets.")


class ProjectServicesResponse(BaseModel):
    """Which platform services a project uses, and where."""

    project: str = Field(..., description="Technical name of the project.")
    source: str = Field(default=PROJECT_FILE_SOURCE, description=_SOURCE_DESCRIPTION)
    pending_rollout: PendingRolloutResponse = Field(..., description="Saved changes that are not on the cluster yet.")
    services: list[ProjectServiceUsages] = Field(
        ..., description="Every service the project uses, sorted by name, with each place it is used."
    )


class ProjectComponentsResponse(BaseModel):
    """The component definitions of a project."""

    project: str = Field(..., description="Technical name of the project.")
    source: str = Field(default=PROJECT_FILE_SOURCE, description=_SOURCE_DESCRIPTION)
    pending_rollout: PendingRolloutResponse = Field(..., description="Saved changes that are not on the cluster yet.")
    components: list[ComponentDetail] = Field(..., description="The components as defined in the project file.")


class ProjectDetailResponse(BaseModel):
    """A whole project in one answer: what it is, what it uses, and what it runs."""

    project: ProjectHeader = Field(..., description="Name, display name, description and target clusters.")
    source: str = Field(default=PROJECT_FILE_SOURCE, description=_SOURCE_DESCRIPTION)
    cluster: str = Field(..., description="The cluster this instance manages; deployments are filtered to it.")
    pending_rollout: PendingRolloutResponse = Field(..., description="Saved changes that are not on the cluster yet.")
    services: list[ProjectServiceUsages] = Field(..., description="Identical to GET /projects/{project_name}/services.")
    components: list[ComponentDetail] = Field(..., description="Identical to GET /projects/{project_name}/components.")
    deployments: list[DeploymentDetail] = Field(
        ..., description="Identical to GET /projects/{project_name}/deployments."
    )


@v2_router.get(
    "/projects/{project_name}/services",
    tags=["services"],
    summary="Which services this project uses",
    response_model=ProjectServicesResponse,
)
@action_marker(Action.SERVICE_READ)
@validate_api_token
async def list_project_services_v2(request: Request, project_name: ProjectNamePath) -> JSONResponse:
    """List every platform service the project uses, and on which layer.

    One call instead of asking each service in the catalog separately. A service selected
    without configuration is reported with ``config: null`` -- it is switched on, and that
    is the answer to "which services does this project use". Stored secrets in a config
    are replaced by ``***``, and an attachment's file content is never included -- the
    attachments catalogue comes back under ``data`` as id, filename, size and the sha256
    of the decrypted content, which is enough to check that what is stored is what was
    uploaded without a byte of it travelling.

    The answer describes the project file, not the cluster: a change saved with
    ``rollout=false`` is in here without having been deployed, and ``pending_rollout``
    says so.
    """
    project_data = _project_data_or_404(project_name)
    # Only a DEFINE-side payload needs opening, so a project without one is not made to
    # pay an `age` call for it, and a project without an AGE key at all keeps working.
    private_key = await get_decoded_project_private_key(project_data) if project_defines_anything(project_data) else ""
    return JSONResponse(
        content=ProjectServicesResponse(
            project=project_name,
            pending_rollout=await _pending_rollout(request, project_name),
            services=collect_project_services(project_data, private_key),
        ).model_dump(mode="json")
    )


@v2_router.get(
    "/projects/{project_name}/components",
    tags=["components"],
    summary="The component definitions of this project",
    response_model=ProjectComponentsResponse,
)
@action_marker(Action.COMPONENT_READ)
@validate_api_token
async def list_components_v2(request: Request, project_name: ProjectNamePath) -> JSONResponse:
    """Read the components a project defines: ports, routing, resources and bindings.

    This returns more than ``POST .../components`` accepts -- ``type``, ``ports`` and the
    service bindings are written by the portal, and leaving them out would describe a
    component that does not exist.

    Environment variables come back as **names only**. Their values are stored encrypted
    and are decrypted here to get at the names; not one of them is returned. An alias
    value is returned as stored when it is plain text (``$DATABASE_SERVER_HOST`` is the
    reason to ask) and as ``***`` when it was stored as a secret. Attachments come back as
    the coupling -- which attachment, mounted where -- never the file content.

    The answer describes the project file, not the cluster: a change saved with
    ``rollout=false`` is in here without having been deployed, and ``pending_rollout``
    says so.
    """
    project_data = _project_data_or_404(project_name)
    private_key = await get_decoded_project_private_key(project_data)
    return JSONResponse(
        content=ProjectComponentsResponse(
            project=project_name,
            pending_rollout=await _pending_rollout(request, project_name),
            components=await build_component_details(project_data, private_key),
        ).model_dump(mode="json")
    )


@v2_router.get(
    "/projects/{project_name}",
    tags=["projects"],
    summary="The whole project in one answer",
    response_model=ProjectDetailResponse,
)
@action_marker(Action.PROJECT_READ)
@validate_api_token
async def get_project_v2(request: Request, project_name: ProjectNamePath) -> JSONResponse:
    """Describe a project as a whole: services, components, deployments and pending changes.

    A composition, not a fourth view: ``services``, ``components`` and ``deployments`` are
    field for field what the three endpoints of that name return, so there is one source
    per fact. Use it to render ``zad project describe`` in one round trip; use the parts
    when only one of them is needed.

    The answer describes the project file, not the cluster: a change saved with
    ``rollout=false`` is in here without having been deployed, and ``pending_rollout``
    says so.
    """
    project_data = _project_data_or_404(project_name)
    private_key = await get_decoded_project_private_key(project_data)
    return JSONResponse(
        content=ProjectDetailResponse(
            project=ProjectHeader(
                name=project_name,
                display_name=project_data.get("display-name"),
                description=project_data.get("description"),
                source_code=[
                    SourceCodeLink(url=link["url"], name=link.get("name"))
                    for link in project_data.get("source-code") or []
                ],
                clusters=list(project_data.get("clusters") or []),
            ),
            cluster=settings.CLUSTER_MANAGER,
            pending_rollout=await _pending_rollout(request, project_name),
            services=collect_project_services(project_data, private_key),
            components=await build_component_details(project_data, private_key),
            deployments=await _deployment_details(project_name, project_data),
        ).model_dump(mode="json")
    )


def _reject_deferred_rollout(rollout: bool, task_type: str) -> None:
    """Refuse rollout=false on an operation that cannot honour it, with the reason."""
    if rollout:
        return
    raise HTTPException(
        status_code=422,
        detail=(
            f"rollout=false is not supported for this operation: {NON_DEFERRABLE_REASONS[task_type]}. "
            "Leave rollout unset (or true)."
        ),
    )


class DeploymentWrittenResponse(RolloutTail):
    """What an upsert answers: what it wrote, and the round that follows."""

    deployment: str = Field(..., description="The deployment that was created or updated")
    created: bool = Field(..., description="True when this call created the deployment")
    changed: bool = Field(..., description="Whether this write changed the project file")
    approvals: list[Any] = Field(default_factory=list, description=APPROVALS_DESCRIPTION)
    warnings: list[str] | None = Field(None, description="What the platform changed about the input")
    state_cleared: list[str] = Field(
        default_factory=list, description="What the services cleared about the content that was there"
    )


@v2_router.post(
    "/projects/{project_name}/:upsert-deployment",
    tags=["deployments"],
    status_code=202,
    responses={
        202: {"model": DeploymentWrittenResponse, "description": "Written; the rollout is queued"},
        404: {"description": "No such project"},
        422: {"description": "The body is refused, for example a clone source the project does not have"},
    },
)
@action_marker(Action.DEPLOYMENT_WRITE)
@deployment_from(deployment_in_body)
@marking_if_absent(marking_in_body)
@weighed_action_from(image_only_upsert)
@validate_api_token
@requires_step_up(deployment_environment_change, action=StepUpAction.MARKING_SET)
async def upsert_deployment_v2(
    request: Request,
    project_name: str,
    deployment_data: UpsertDeploymentRequest = Body(...),
    rollout: RolloutQuery = True,
) -> JSONResponse:
    """Create or update a deployment.

    An absent deployment is created, with its cluster, namespace and repository filled in
    from the project when there is only one of each. An existing one has the images of the
    components you name written, plus the settings in the body. A component may carry
    `env_vars` as well: those names are set on it inside this deployment, stored encrypted,
    so a new image and the configuration it needs travel in one call and one rollout.

    The write happens in this request, so a refusal is a 4xx right away. What is left is the
    rollout: 202 with its `task_id`, to poll at /api/tasks/{task_id}.
    """
    logger.info("V2 upsert deployment '%s' in project: %s", deployment_data.deploymentName, project_name)

    await validate_upsert_deployment_request(request, project_name, deployment_data)

    upsert = DeploymentUpsertRequest(
        deployment_name=deployment_data.deploymentName,
        components=list(deployment_data.components),
        clone_from=deployment_data.cloneFrom,
        force_clone=bool(deployment_data.forceClone),
        domain_format=deployment_data.domain_format,
        subdomain=deployment_data.subdomain,
        base_domain=deployment_data.base_domain,
        environment=deployment_data.environment,
        actor=task_actor(request),
    )
    outcome = UpsertOutcome()
    try:
        result = await edit_project_file(
            request,
            project_name,
            upsert_deployment_entrance(project_name, upsert, fields=UPSERT_DEPLOYMENT_VALIDATORS, outcome=outcome),
            deployment_data.model_dump(),
        )
    except ProjectChangeError as refusal:
        raise component_refusal(refusal) from refusal

    written = outcome.written
    task_id = await rollout_of(request, project_name, result, rollout=rollout)
    return written_response(
        DeploymentWrittenResponse(
            deployment=deployment_data.deploymentName,
            created=written.created,
            changed=result.changed,
            approvals=approval_notices(result.after, deployment_data.deploymentName),
            warnings=written.warnings or None,
            state_cleared=written.state_cleared,
        ),
        task_id,
    )


@v2_router.get(
    "/projects",
    tags=["projects"],
    summary="List the projects this caller may see",
    response_model=ProjectListResponse,
    responses={
        200: {"model": ProjectListResponse, "description": "The projects this caller may see"},
        401: {"description": "No valid bearer token"},
    },
)
@action_marker(Action.PROJECT_LIST)
@validate_user_token
async def list_projects_v2(request: Request, response: Response) -> ProjectListResponse:
    """List the projects this caller may see.

    A CLI that starts up knows a token and nothing else: the per-project API key
    cannot be used to ask which projects exist, because you need the project name
    before you can have its key. So this endpoint takes the same SSO access token
    as project creation: ``Authorization: Bearer <token>``.

    The caller is identified by the verified email in the token -- the same
    identity the web UI uses -- and a project is listed only when that identity
    is a member of it. A project the caller may not see is absent entirely, name
    included.

    **``api_key`` is ``null`` on schema version 2.12.** The project key became a
    token of the ``project-api`` service account, of which the project file holds
    only the hash, so there is nothing left to hand out. A file whose old key the
    migration could not decrypt keeps it in ``config.api-key``, but a key the
    platform cannot read legitimates nobody and is registered nowhere, so it is
    not handed out either. The role gate stays in front of the field for as long
    as the field exists: a ``developer`` or ``member`` always gets ``null``, the
    same gate the web UI puts in front of every project mutation, because that key
    carries no role of its own. Whatever the field carries is a secret: do not log
    this response.

    **The ``api_key`` field is deprecated** and goes away with the key itself. A caller that
    needs a credential issues a token with
    ``POST /api/v2/projects/{project_name}/leden/{naam}/tokens``, whose value is returned
    once and never again.

    **A platform administrator with a fresh step-up sees every project.** Without one
    they see their own projects, like any other user. See ``POST /api/v2/step-up``.
    """
    user = get_current_user(request) or {}
    caller_email = str(user.get("email", ""))

    store = get_project_store()
    # Pick up projects created by another cluster or edited outside ZAD, so a CLI
    # that just created a project elsewhere does not get an empty list.
    await store.reconcile()

    projects = []
    for project in sorted(store.get_all(), key=lambda p: p.name):
        if not is_user_authorized_for_project(project.name, caller_email, audit=False):
            continue
        roles = get_user_roles_for_project(project.name, caller_email)
        projects.append(
            ProjectListItem(
                name=project.name,
                description=str((project.data or {}).get("description") or ""),
                roles=roles,
                # Same gate as the detail page and as every mutating web route:
                # the API key grants full project mutation and knows no roles.
                api_key=project.api_key if has_role(roles, Role.ADMIN) else None,
            )
        )

    # The response carries secrets; keep it out of every cache in between.
    response.headers["Cache-Control"] = "no-store"
    logger.info("V2 list projects requested by %s: %d project(s) visible", caller_email, len(projects))
    return ProjectListResponse(projects=projects)


@v2_router.get(
    "/projects/{project_name}/api-key",
    tags=["projects"],
    summary="The API key of one project",
    response_model=ProjectApiKeyResponse,
    responses={
        200: {"model": ProjectApiKeyResponse, "description": "The project's API key"},
        401: {"description": "No valid bearer token"},
        403: {"description": "The caller's role in this project may not hold its key"},
        404: {"description": "No such project, or the caller may not reach it"},
        410: {"description": "Dit project heeft geen projectsleutel meer; gebruik een token"},
    },
)
@action_marker(Action.PROJECT_KEY_READ)
@validate_user_token
async def get_project_api_key_v2(
    request: Request, response: Response, project_name: ProjectNamePath
) -> ProjectApiKeyResponse:
    """The API key of one project, for a caller with admin or owner role.

    Membership and role come from the same two functions the list and the web edit
    gate use, so a platform administrator reaches every project's key here as well.
    The response is a secret and carries Cache-Control: no-store. Every key handed
    out is logged with the caller's email. See features/cli-projecten-opvragen.md
    for detailed behavior (404/403 conditions, why discovery is not possible).
    """
    user = get_current_user(request) or {}
    caller_email = str(user.get("email", ""))

    project = get_project_store().get(project_name)
    if project is None or not is_user_authorized_for_project(project_name, caller_email):
        raise HTTPException(status_code=404, detail=f"Project '{project_name}' not found")

    role = get_user_roles_for_project(project_name, caller_email)
    if not has_role(role, Role.ADMIN):
        raise HTTPException(
            status_code=403,
            detail=f"Role '{role}' may not hold the API key of project '{project_name}'",
        )

    if project.api_key is None:
        # From schema version 2.12 on a project has no key of its own: it became a token of
        # the ``project-api`` service account. There is nothing to hand over, and an empty
        # answer would keep that quiet.
        raise HTTPException(
            status_code=410,
            detail=(
                f"Project '{project_name}' heeft geen projectsleutel meer. Geef een token uit met "
                f"POST /api/v2/projects/{project_name}/leden/{{naam}}/tokens"
            ),
        )

    # The caller holds a secret after this; who asked for which key is the point
    # of the route, so it is logged. The key itself never is.
    logger.info("V2 API key of project %s handed to %s", project_name, caller_email)
    response.headers["Cache-Control"] = "no-store"
    return ProjectApiKeyResponse(api_key=project.api_key)


@v2_router.post(
    "/projects",
    tags=["projects"],
    summary="Create a project",
    status_code=202,
    responses={
        202: {"model": CreateProjectAcceptedResponse, "description": "Project accepted for creation"},
        400: {"description": "The display name yields no usable technical name"},
        401: {"description": "No valid bearer token"},
    },
)
@action_marker(Action.PROJECT_CREATE)
@validate_user_token
async def create_project_v2(
    request: Request,
    project_data: CreateProjectRequest = Body(...),
) -> JSONResponse:
    """Create a project outside the browser.

    Every other endpoint here authenticates with the project's own API key. That
    cannot work before the project exists, so this one -- and only this one --
    accepts an SSO access token instead: ``Authorization: Bearer <token>``. The
    token establishes who the caller is; the platform allowlist decides whether
    they may create anything.

    What is created is the base of a project: its identity, its cluster, its
    repository and its own keys. It declares no components and no deployments, so
    nothing is provisioned on the cluster yet. Add a deployment when there is
    something to deploy.

    **You give a display name, not a technical name.** The technical name is derived
    from it here, exactly as the portal does it, and comes back as ``project_name``.
    It is what every later path and header uses, so read it from the response rather
    than assuming it.

    The response carries the new project's API key. It is shown once, here, and
    is what every later call for this project must present as ``X-API-Key``.
    """
    user = get_current_user(request) or {}
    owner_email = str(user.get("email", ""))

    # The technical name is generated here, not supplied, and checked against the store.
    store = get_project_store()
    await store.reconcile()
    existing_names = {summary.name for summary in store.get_all()}
    try:
        project_name, display_name = ensure_unique_project_name(project_data.display_name, existing_names)
    except ValueError as exc:
        # Raised when the display name yields nothing usable (no letters or digits), which
        # is the caller's input. The same error covers running out of variants, but that
        # needs some 100 claimed names built from one display name.
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    logger.info("V2 create project '%s' (from '%s') requested by %s", project_name, display_name, owner_email)

    try:
        project_dict, api_key = await generate_base_project_file(
            project_name=project_name,
            display_name=display_name,
            description=project_data.description,
            cluster=settings.CLUSTER_MANAGER,
            owner_email=owner_email,
        )
    except ProjectApiKeyError as exc:
        logger.error("Could not build the project file for '%s': %s", project_name, exc)
        raise HTTPException(
            status_code=500,
            detail="Het projectbestand kon niet worden opgebouwd. Probeer het over een minuut opnieuw.",
        ) from exc

    # The file is written here and not in the task: a name already in use, or a file the
    # schema refuses, is then this request's answer instead of a task that fails a moment
    # later. The task that follows only reports on it, so the poll url keeps its meaning.
    try:
        await create_project_file(project_name, project_dict, actor=get_actor())
    except ProjectExistsError as exc:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Project '{project_name}' bestaat al. Kies een andere naam; een bestaand project "
                "kan niet via aanmaken worden overschreven."
            ),
        ) from exc
    except (ProjectSchemaError, ProjectIntegrityError) as exc:
        raise HTTPException(status_code=422, detail={"errors": [str(exc)]}) from exc

    task = await create_async_task(
        request=request,
        task_type="create_project",
        project_name=project_name,
        payload={
            "project_name": project_name,
            "project_file_already_saved": True,
            # There is nothing to roll out: the project declares no deployments.
            # The file is written and committed; the cluster gets involved once a
            # deployment is added.
            "rollout": False,
        },
        max_attempts=1,
    )

    task_id = str(task["task_id"])
    return JSONResponse(
        content=CreateProjectAcceptedResponse(
            task_id=task_id,
            poll_url=f"/api/tasks/{task_id}",
            project_name=project_name,
            api_key=api_key,
        ).model_dump(),
        status_code=202,
        headers={"Location": f"/api/tasks/{task_id}"},
    )


@v2_router.post(
    "/projects/{project_name}/:refresh",
    tags=["projects"],
    responses={
        200: {"model": TaskResponse[RefreshProjectResult], "description": "Task completed (when polled)"},
        202: {"model": AsyncTaskAcceptedResponse, "description": "Task accepted"},
    },
)
@action_marker(Action.PROJECT_REFRESH)
@validate_api_token
async def refresh_project_v2(
    request: Request,
    project_name: str,
    force_clone: bool = Query(default=False, description="Force clone even if target resources exist"),
    rollout: NoDeferQuery = True,
) -> JSONResponse:
    """Refresh a project from git (async).

    Re-runs provisioning steps for all deployments in the project.
    Returns immediately with task ID. Poll /api/tasks/{task_id} for status.
    """
    _reject_deferred_rollout(rollout, "refresh_project")

    logger.info("V2 refresh project: %s (force_clone=%s)", project_name, force_clone)

    if not validate_project_name(project_name):
        raise HTTPException(
            status_code=400,
            detail="Invalid project name format. Must start with lowercase letter, then lowercase letters a-z, numbers 0-9, dash -, maximum 20 characters",
        )

    task = await create_async_task(
        request=request,
        task_type="refresh_project",
        project_name=project_name,
        payload={
            "project_name": project_name,
            "force_clone": force_clone,
            "reset_running_sync": True,
        },
    )
    return _accepted_response(task, "refresh_project")


@v2_router.post(
    "/projects/{project_name}/:rotate-project-key",
    tags=["projects"],
    responses={
        200: {"model": TaskResponse[RotateProjectKeyResult], "description": "Task completed (when polled)"},
        202: {"model": AsyncTaskAcceptedResponse, "description": "Task accepted"},
        401: {"description": "Unauthorized - no valid Authorization: Bearer token"},
        403: {"description": "Forbidden - the caller is not a platform admin"},
    },
)
@action_marker(Action.PLATFORM_PROJECT_KEY)
@validate_platform_admin_token
@requires_step_up(always_requires_step_up, action=StepUpAction.PROJECT_KEY_REPLACE)
async def rotate_project_key_v2(
    request: Request,
    project_name: str,
) -> JSONResponse:
    """Replace this project's AGE key pair. Async task, for a platform admin.

    Wants a fresh step-up (``POST /api/v2/step-up``) on top of the token; see
    ``features/projectsleutel-vervangen.md`` for details.
    """
    logger.info("V2 rotate project key: %s", project_name)

    if not validate_project_name(project_name):
        raise HTTPException(
            status_code=400,
            detail="Invalid project name format. Must start with lowercase letter, then lowercase letters a-z, numbers 0-9, dash -, maximum 20 characters",
        )

    task = await create_async_task(
        request=request,
        task_type="rotate_project_key",
        project_name=project_name,
        payload={"project_name": project_name},
    )
    return _accepted_response(task, "rotate_project_key")


@v2_router.delete(
    "/projects/{project_name}/{deployment_name}",
    tags=["deployments"],
    responses={
        200: {"model": TaskResponse[DeleteDeploymentResult], "description": "Task completed (when polled)"},
        202: {"model": AsyncTaskAcceptedResponse, "description": "Task accepted"},
    },
)
@action_marker(Action.DEPLOYMENT_DELETE)
@marking_if_absent(default_marking)
@validate_api_token
@requires_step_up(action=StepUpAction.DEPLOYMENT_DELETE)
async def delete_deployment_v2(
    request: Request,
    project_name: str,
    deployment_name: str,
    rollout: NoDeferQuery = True,
) -> JSONResponse:
    """Delete a deployment (async).

    Returns immediately with task ID. Poll /api/tasks/{task_id} for status.
    """
    _reject_deferred_rollout(rollout, "delete_deployment")
    require_removable_deployment(project_name, deployment_name)

    logger.info("V2 delete deployment: %s/%s", project_name, deployment_name)

    task = await create_async_task(
        request=request,
        task_type="delete_deployment",
        project_name=project_name,
        deployment_name=deployment_name,
        payload={
            "project_name": project_name,
            "deployment_name": deployment_name,
        },
    )
    return _accepted_response(task, "delete_deployment")


class ImageWrittenResponse(RolloutTail):
    """What an image replacement answers: what it wrote, and the round that follows."""

    deployment: str = Field(..., description="The deployment the component was replaced in")
    component: str = Field(..., description="The component whose image was replaced")
    image: str = Field(..., description="The image as it was stored, normalized to lowercase")
    previous_image: str | None = Field(None, description="What stood there before")
    normalized: bool = Field(False, description="Whether the platform lowercased the image you sent")
    changed: bool = Field(..., description="Whether this write changed the project file")
    storage_generations: dict[str, Any] = Field(
        default_factory=dict, description="Per storage asked to be recreated: the old and the new generation"
    )
    state_cleared: list[str] = Field(
        default_factory=list, description="What the services cleared about the content that was there"
    )


@v2_router.put(
    "/projects/{project_name}/deployments/{deployment_name}/image",
    tags=["deployments"],
    status_code=202,
    responses={
        202: {
            "model": ImageWrittenResponse,
            "description": (
                "Written; the rollout is queued. Its task result carries "
                "'processing.component_failures': a row per component that did not come up "
                "healthily, an image that does not pull above all."
            ),
        },
        404: {"description": "No such deployment, or no such component in it"},
    },
)
@action_marker(Action.DEPLOYMENT_IMAGE_REPLACE)
@validate_api_token
async def update_image_v2(
    request: Request,
    project_name: str,
    deployment_name: str,
    image_data: UpdateImageRequest = Body(...),
    rollout: RolloutQuery = True,
) -> JSONResponse:
    """Replace the image of one component in one deployment.

    Besides the image, the services clear what they recorded about the content that was
    there: a component switched off for an image that could not be pulled or for an OOM goes
    back on, and a sleeping deployment wakes up. ``services`` asks for a storage to be
    recreated, which bumps its generation.

    The write happens in this request, so a refusal is a 4xx right away. What is left is the
    rollout: 202 with its `task_id`, to poll at /api/tasks/{task_id}.
    """
    logger.info("V2 update image for '%s' in %s/%s", image_data.componentName, project_name, deployment_name)

    service_actions = None
    if image_data.services:
        service_actions = {
            service_type: service_ref.model_dump() for service_type, service_ref in image_data.services.items()
        }

    replacement = ImageReplacement(
        deployment_name=deployment_name,
        component_name=image_data.componentName,
        image=image_data.newImageUrl,
        registry=image_data.registry,
        service_actions=service_actions,
    )
    outcome = ImageOutcome()
    try:
        result = await edit_project_file(
            request,
            project_name,
            update_image_entrance(project_name, replacement, fields=UPDATE_IMAGE_VALIDATORS, outcome=outcome),
            image_data.model_dump(),
        )
    except ProjectChangeError as refusal:
        raise component_refusal(refusal) from refusal

    written = outcome.written
    task_id = await rollout_of(request, project_name, result, rollout=rollout)
    return written_response(
        ImageWrittenResponse(
            deployment=deployment_name,
            component=image_data.componentName,
            image=written.image,
            previous_image=written.old_image,
            normalized=written.normalized,
            changed=result.changed,
            storage_generations=written.storage_generations,
            state_cleared=written.state_cleared,
        ),
        task_id,
    )


@v2_router.post(
    "/projects/{project_name}/deployments/{deployment_name}/:clone-database",
    tags=["operations"],
    responses={
        200: {"model": TaskResponse[CloneDatabaseResult], "description": "Task completed (when polled)"},
        202: {"model": AsyncTaskAcceptedResponse, "description": "Task accepted"},
    },
)
@action_marker(Action.DATABASE_CLONE)
@validate_api_token
async def clone_database_v2(
    request: Request,
    project_name: str,
    deployment_name: str,
    clone_data: CloneDatabaseFromExternalRequest = Body(...),
    rollout: NoDeferQuery = True,
) -> JSONResponse:
    """Clone a database from an external source (async).

    Returns immediately with task ID. Poll /api/tasks/{task_id} for status.

    The source has to stand on a public address: when sourceHost (or, with a tunnel, the host
    of tunnel.serverUrl) resolves to a private or cluster-internal address, or does not
    resolve at all, the answer is 422.
    """
    _reject_deferred_rollout(rollout, "clone_database")

    logger.info("V2 clone database for %s/%s", project_name, deployment_name)

    refusal = await clone_source_refusal(
        clone_data.sourceHost, clone_data.tunnel.serverUrl if clone_data.tunnel else None
    )
    if refusal:
        raise HTTPException(status_code=422, detail=refusal)
    validate_clone_source_reachable(clone_data)

    task = await create_async_task(
        request=request,
        task_type="clone_database",
        project_name=project_name,
        deployment_name=deployment_name,
        payload={
            "project_name": project_name,
            "deployment_name": deployment_name,
            **await clone_data.to_task_payload(),
        },
    )
    return _accepted_response(task, "clone_database")


@v2_router.post(
    "/projects/{project_name}/deployments/{deployment_name}/:clone-bucket",
    tags=["operations"],
    responses={
        200: {"model": TaskResponse[CloneBucketResult], "description": "Task completed (when polled)"},
        202: {"model": AsyncTaskAcceptedResponse, "description": "Task accepted"},
    },
)
@action_marker(Action.BUCKET_CLONE)
@validate_api_token
async def clone_bucket_v2(
    request: Request,
    project_name: str,
    deployment_name: str,
    clone_data: CloneBucketFromExternalRequest = Body(...),
    rollout: NoDeferQuery = True,
) -> JSONResponse:
    """Clone a MinIO bucket from an external source (async).

    Returns immediately with task ID. Poll /api/tasks/{task_id} for status.

    The source has to stand on a public address: when sourceHost (or, with a tunnel, the host
    of tunnel.serverUrl) resolves to a private or cluster-internal address, or does not
    resolve at all, the answer is 422.
    """
    _reject_deferred_rollout(rollout, "clone_bucket")

    logger.info("V2 clone bucket for %s/%s", project_name, deployment_name)

    refusal = await clone_source_refusal(
        clone_data.sourceHost, clone_data.tunnel.serverUrl if clone_data.tunnel else None
    )
    if refusal:
        raise HTTPException(status_code=422, detail=refusal)
    validate_clone_source_reachable(clone_data)

    task = await create_async_task(
        request=request,
        task_type="clone_bucket",
        project_name=project_name,
        deployment_name=deployment_name,
        payload={
            "project_name": project_name,
            "deployment_name": deployment_name,
            **await clone_data.to_task_payload(),
        },
    )
    return _accepted_response(task, "clone_bucket")


@v2_router.post(
    "/projects/{project_name}/deployments/{deployment_name}/:refresh",
    tags=["deployments"],
    responses={
        200: {"model": TaskResponse[RefreshDeploymentResult], "description": "Task completed (when polled)"},
        202: {"model": AsyncTaskAcceptedResponse, "description": "Task accepted"},
    },
)
@action_marker(Action.DEPLOYMENT_REFRESH)
@validate_api_token
async def refresh_deployment_v2(
    request: Request,
    project_name: str,
    deployment_name: str,
    force_clone: bool = Query(default=False, description="Force clone even if target resources exist"),
    rollout: NoDeferQuery = True,
) -> JSONResponse:
    """Refresh a deployment from git (async).

    Re-runs provisioning steps for the specified deployment.
    Returns immediately with task ID. Poll /api/tasks/{task_id} for status.
    """
    _reject_deferred_rollout(rollout, "refresh_deployment")

    logger.info("V2 refresh deployment: %s/%s (force_clone=%s)", project_name, deployment_name, force_clone)

    if not validate_project_name(project_name):
        raise HTTPException(
            status_code=400,
            detail="Invalid project name format. Must start with lowercase letter, then lowercase letters a-z, numbers 0-9, dash -, maximum 20 characters",
        )

    task = await create_async_task(
        request=request,
        task_type="refresh_deployment",
        project_name=project_name,
        deployment_name=deployment_name,
        payload={
            "project_name": project_name,
            "deployment_name": deployment_name,
            "force_clone": force_clone,
            "reset_running_sync": True,
        },
    )
    return _accepted_response(task, "refresh_deployment")


def _require_deployment(project_name: str, deployment_name: str) -> None:
    """404 straight away when the project does not have this deployment."""
    if Project(_project_data_or_404(project_name)).find("deployments", name=deployment_name) is None:
        raise HTTPException(status_code=404, detail=f"Deployment '{deployment_name}' niet gevonden in {project_name}")


class ShutdownDeploymentRequest(BaseModel):
    """Why this deployment is being switched off."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"example": {"reason": "Kwetsbaarheid in de huidige image, wacht op een patch"}},
    )

    reason: str = Field(
        ...,
        description=(
            f"Waarom de deployment uit gaat. Verplicht, maximaal {MAX_REASON_LENGTH} tekens. "
            "Staat op de deploymentpagina en in het projectbestand."
        ),
        examples=["Kwetsbaarheid in de huidige image, wacht op een patch"],
    )


@v2_router.post(
    "/projects/{project_name}/deployments/{deployment_name}/:shut-down",
    tags=["deployments"],
    responses={
        200: {"model": TaskResponse[ShutdownDeploymentResult], "description": "Task completed (when polled)"},
        202: {"model": AsyncTaskAcceptedResponse, "description": "Task accepted"},
        400: {"description": "No reason given, or a reason that is too long"},
    },
)
@action_marker(Action.DEPLOYMENT_WRITE)
@validate_api_token
async def shut_down_deployment_v2(
    request: Request,
    project_name: str,
    deployment_name: str,
    body: ShutdownDeploymentRequest,
) -> JSONResponse:
    """Switch a deployment off on purpose (async).

    Every component goes to zero replicas and stays there: a rollout, an image update and a
    reprocess all leave the switch alone, and the deployment cannot be woken out of
    sleep-mode. Databases, storage, secrets, Keycloak and the web address are kept, so
    switching it on again gives back the same application with the same data.

    ``by`` and ``at`` are recorded by the server; only the reason comes from the caller.
    Switching off a deployment that is already off is a no-op.
    """
    _require_deployment(project_name, deployment_name)
    try:
        reason = validate_reason(body.reason)
    except ShutdownReasonError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    logger.info("V2 shut down deployment: %s/%s", project_name, deployment_name)

    task = await create_async_task(
        request=request,
        task_type="shutdown_deployment",
        project_name=project_name,
        deployment_name=deployment_name,
        payload={
            "project_name": project_name,
            "deployment_name": deployment_name,
            "direction": "shut-down",
            "reason": reason,
            "by": str(get_actor()),
        },
    )
    return _accepted_response(task, "shutdown_deployment")


@v2_router.post(
    "/projects/{project_name}/deployments/{deployment_name}/:start",
    tags=["deployments"],
    responses={
        200: {"model": TaskResponse[ShutdownDeploymentResult], "description": "Task completed (when polled)"},
        202: {"model": AsyncTaskAcceptedResponse, "description": "Task accepted"},
    },
)
@action_marker(Action.DEPLOYMENT_WRITE)
@validate_api_token
async def start_deployment_v2(request: Request, project_name: str, deployment_name: str) -> JSONResponse:
    """Switch a deployment that was shut down back on (async).

    The only way back from ``:shut-down``, and the same right. Switching on a deployment
    that is already on is a no-op.
    """
    _require_deployment(project_name, deployment_name)

    logger.info("V2 start deployment: %s/%s", project_name, deployment_name)

    task = await create_async_task(
        request=request,
        task_type="start_deployment",
        project_name=project_name,
        deployment_name=deployment_name,
        payload={"project_name": project_name, "deployment_name": deployment_name, "direction": "start"},
    )
    return _accepted_response(task, "start_deployment")


class RotateCredentialsRequest(BaseModel):
    """The services whose secret is to be replaced."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"example": {"services": ["postgresql-database", "minio-storage", "keycloak"]}},
    )

    services: list[str] = Field(
        ...,
        min_length=1,
        description="Diensten van deze deployment waarvan het geheim vervangen wordt",
        examples=[["postgresql-database"]],
    )


@v2_router.post(
    "/projects/{project_name}/deployments/{deployment_name}/:rotate-credentials",
    tags=["deployments"],
    responses={
        200: {"model": TaskResponse[RotateCredentialsResult], "description": "Task completed (when polled)"},
        202: {"model": AsyncTaskAcceptedResponse, "description": "Task accepted"},
    },
)
@action_marker(Action.SERVICE_ACTION)
@validate_api_token
async def rotate_credentials_v2(
    request: Request,
    project_name: str,
    deployment_name: str,
    rotate_data: RotateCredentialsRequest = Body(...),
    rollout: NoDeferQuery = True,
) -> JSONResponse:
    """Replace the secret of one or more services of this deployment.

    OPI makes the new value and writes the Secret. A service this deployment does not use
    answers 422, naming the services that can.
    """
    _reject_deferred_rollout(rollout, "rotate_credentials")

    logger.info("V2 rotate credentials for %s/%s: %s", project_name, deployment_name, rotate_data.services)

    if not validate_project_name(project_name):
        raise HTTPException(status_code=400, detail="Invalid project name format.")

    project_data = _project_data_or_404(project_name)
    available = rotatable_services_for_deployment(project_data, deployment_name)
    requested = list(dict.fromkeys(rotate_data.services))
    unusable = [name for name in requested if name not in available]
    if unusable:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Deployment '{deployment_name}' heeft geen te vervangen geheim voor {', '.join(unusable)}. "
                f"Mogelijk: {', '.join(available) if available else 'geen enkele dienst'}"
            ),
        )

    cloning = [name for name in requested if name in services_with_pending_clone(project_data, deployment_name)]
    if cloning:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Deployment '{deployment_name}' heeft een lopende clone-from: het geheim van "
                f"{', '.join(cloning)} wordt door de kloon bepaald en is nu niet te vervangen. "
                "Wacht tot de kloon afgerond is."
            ),
        )

    task = await create_async_task(
        request=request,
        task_type="rotate_credentials",
        project_name=project_name,
        deployment_name=deployment_name,
        payload={
            "project_name": project_name,
            "deployment_name": deployment_name,
            "rotate_credentials": requested,
            "reset_running_sync": True,
        },
    )
    return _accepted_response(task, "rotate_credentials")


class ComponentWrittenResponse(RolloutTail):
    """What a component change answers: what it wrote, and the round that follows it.

    The write happened in the request, so a refusal was already a 4xx. ``task_id`` is the
    ROLLOUT; it reports a round it did not make when nothing moved or the caller asked for
    none.
    """

    changed: bool = Field(..., description="Whether this write changed the project file")
    component: dict[str, Any] | None = Field(None, description="The component as the project file now holds it")
    deployments_updated: list[str] | None = Field(None, description="The deployments this component was added to")
    component_reference: dict[str, Any] | None = Field(None, description="The reference written into a deployment")
    uncoupled_from: list[dict[str, Any]] | None = Field(None, description="The places a removal took it out of")
    warnings: list[str] | None = Field(None, description="What the platform changed about the input")


_COMPONENT_WRITE_RESPONSES: dict[int | str, dict[str, Any]] = {
    202: {"model": ComponentWrittenResponse, "description": "Written; the rollout is queued"},
}


async def _write_component(
    request: Request,
    project_name: str,
    entrance: ApiEntrance,
    outcome: ComponentOutcome,
    *,
    values: dict[str, Any] | None = None,
    rollout: bool = True,
) -> JSONResponse:
    """Run one component change through the engine and queue the rollout it needs.

    A refusal the change itself raises (a name that already exists, a component that is
    still in use, a service that needs a project-level decision) becomes the status code that
    fits it, in this request, instead of a 202 followed by a task that fails.
    """
    try:
        result = await edit_project_file(request, project_name, entrance, values or {})
    except ProjectChangeError as refusal:
        raise component_refusal(refusal) from refusal

    task_id = await rollout_of(request, project_name, result, rollout=rollout)
    written = outcome.written
    answer = ComponentWrittenResponse(
        changed=result.changed,
        component=written.component,
        deployments_updated=written.deployments_updated or None,
        component_reference=written.component_reference,
        uncoupled_from=written.uncoupled_from or None,
        warnings=written.warnings or None,
    )
    return written_response(answer, task_id)


@v2_router.post(
    "/projects/{project_name}/components",
    tags=["components"],
    status_code=202,
    responses=_COMPONENT_WRITE_RESPONSES,
)
@action_marker(Action.COMPONENT_ADD)
@validate_api_token
async def add_component_v2(
    request: Request,
    project_name: str,
    component_data: AddComponentRequest = Body(...),
    rollout: RolloutQuery = True,
) -> JSONResponse:
    """Add a new component to a project.

    The write happens in this request, so a refusal is a 4xx right away. What is left is the
    rollout: 202 with its `task_id`, to poll at /api/tasks/{task_id}.
    """
    logger.info("V2 add component '%s' to project: %s", component_data.name, project_name)

    if not validate_project_name(project_name):
        raise HTTPException(
            status_code=400,
            detail="Invalid project name format. Must start with lowercase letter, then lowercase letters a-z, numbers 0-9, dash -, maximum 20 characters",
        )

    sanitized_name = sanitize_kubernetes_name(component_data.name)
    if sanitized_name != component_data.name.lower():
        raise HTTPException(
            status_code=400,
            detail=f"Invalid component name. Use lowercase letters, numbers, and hyphens only. Suggested: {sanitized_name}",
        )

    outcome = ComponentOutcome()
    change = ComponentChange(
        project_name=project_name,
        spec=ComponentSpec(
            name=component_data.name,
            description=component_data.description,
            component_type=component_data.type,
            image=component_data.image,
            deployment_names=component_data.deployment_names or [],
            port=component_data.port,
            ports=component_data.ports,
            path=component_data.path,
            rewrite=component_data.rewrite,
            services=component_data.services,
            cpu_limit=component_data.cpu_limit,
            memory_limit=component_data.memory_limit,
            env_vars=component_data.env_vars,
            aliases=component_data.aliases,
            root=component_data.root,
        ),
        fields=ADD_COMPONENT_VALIDATORS,
    )
    return await _write_component(
        request,
        project_name,
        add_component_entrance(change, outcome=outcome),
        outcome,
        values=component_data.model_dump(),
        rollout=rollout,
    )


@v2_router.patch(
    "/projects/{project_name}/components/{component_name}",
    tags=["components"],
    status_code=202,
    responses=_COMPONENT_WRITE_RESPONSES,
)
@action_marker(Action.COMPONENT_UPDATE)
@validate_api_token
async def update_component_v2(
    request: Request,
    project_name: str,
    component_name: str,
    component_data: UpdateComponentRequest = Body(...),
    rollout: RolloutQuery = True,
) -> JSONResponse:
    """Update fields of an existing component (partial update).

    Only the fields present in the body change; the rest stay as-is. Use `ports` to expose
    multiple inbound ports (each becomes a Service port).

    The write happens in this request, so a refusal is a 4xx right away. What is left is the
    rollout: 202 with its `task_id`, to poll at /api/tasks/{task_id}.
    """
    logger.info("V2 update component '%s' in project: %s", component_name, project_name)

    if not validate_project_name(project_name):
        raise HTTPException(
            status_code=400,
            detail="Invalid project name format. Must start with lowercase letter, then lowercase letters a-z, numbers 0-9, dash -, maximum 20 characters",
        )

    outcome = ComponentOutcome()
    change = ComponentChange(
        project_name=project_name,
        component_name=component_name,
        spec=ComponentSpec(
            name=component_name,
            description=component_data.description,
            image=component_data.image,
            port=component_data.port,
            ports=component_data.ports,
            path=component_data.path,
            rewrite=component_data.rewrite,
            services=component_data.services,
            add_services=component_data.add_services,
            remove_services=component_data.remove_services,
            cpu_limit=component_data.cpu_limit,
            memory_limit=component_data.memory_limit,
        ),
        fields=UPDATE_COMPONENT_VALIDATORS,
    )
    return await _write_component(
        request,
        project_name,
        update_component_entrance(change, outcome=outcome),
        outcome,
        values=component_data.model_dump(),
        rollout=rollout,
    )


ConfirmInUseQuery = Annotated[
    bool,
    Query(
        description=(
            "Delete the component even though deployments or other components still reference "
            "it, and remove those references in the same change. Off by default: a component "
            "that is in use is refused with 409 and the list of places using it, so this is set "
            "by a caller who has seen that list. A component a deployment's web address is built "
            "around (root component, or exposed on the bare domain) is refused even with this "
            "set -- change the web address there first."
        )
    ),
]


@v2_router.delete(
    "/projects/{project_name}/components/{component_name}",
    tags=["components"],
    status_code=202,
    responses={
        **_COMPONENT_WRITE_RESPONSES,
        404: {"description": "No such project, or no such component in it"},
        409: {"description": "The component is still in use; the body names every place"},
    },
)
@action_marker(Action.COMPONENT_DELETE)
@validate_api_token
@requires_step_up(action=StepUpAction.COMPONENT_DELETE)
async def delete_component_v2(
    request: Request,
    project_name: str,
    component_name: str,
    confirm_in_use: ConfirmInUseQuery = False,
    rollout: NoDeferQuery = True,
) -> JSONResponse:
    """Remove a component from a project (async).

    The counterpart the API never had: components could be added and patched but not
    removed, so the only way back was the portal. Two answers, and which one you get is
    decided by the project rather than by the request:

    * nothing references it -- it goes, and that needs no confirmation;
    * something does -- 409 with ``used_by``, naming every deployment that deploys it and
      every component that declares it as a dependency, so the caller learns what the
      deletion would break instead of only that it was refused. That is a state conflict,
      not a malformed request, which is why it is a 409 and not a 422.

    With ``confirm_in_use`` the caller states they have seen that list, and those references
    are removed together with the definition in a single save -- half a deletion would leave
    a deployment pointing at a component that no longer exists.

    The write happens in this request, so a refusal is a 4xx right away. What is left is the
    rollout: 202 with its `task_id`, to poll at /api/tasks/{task_id}.
    """
    _reject_deferred_rollout(rollout, "delete_component")

    logger.info("V2 delete component '%s' from project: %s", component_name, project_name)

    if not validate_project_name(project_name):
        raise HTTPException(
            status_code=400,
            detail="Invalid project name format. Must start with lowercase letter, then lowercase letters a-z, numbers 0-9, dash -, maximum 20 characters",
        )

    # Answered here rather than by a task that fails later: a component that is not there,
    # and a component that cannot go yet, are both facts the caller can act on right now. The
    # guard in ProjectManager.delete_component is what actually decides; this reads the same
    # walk against the same project file, so a task that gets past this and is refused there
    # still fails loudly.
    project_data = _project_data_or_404(project_name)
    if not any(
        isinstance(c, dict) and c.get("name") == component_name for c in project_data.get("components", []) or []
    ):
        raise HTTPException(
            status_code=404, detail=f"Component '{component_name}' not found in project '{project_name}'"
        )

    sites = component_usage_sites(project_data).get(component_name, [])
    web_addresses = [site for site in sites if site.kind == COMPONENT_USAGE_WEB_ADDRESS]
    if sites and (not confirm_in_use or web_addresses):
        raise HTTPException(
            status_code=409,
            detail={
                "detail": (
                    f"Component '{component_name}' bepaalt het webadres van: "
                    f"{', '.join(site.label for site in web_addresses)} en kan niet worden verwijderd"
                    if web_addresses
                    else (
                        f"Component '{component_name}' is in gebruik door: "
                        f"{', '.join(site.label for site in sites)}. Set confirm_in_use=true to remove those "
                        "references along with it."
                    )
                ),
                "used_by": [site.as_dict() for site in sites],
            },
        )

    outcome = ComponentOutcome()
    change = ComponentChange(project_name=project_name, component_name=component_name, confirm_in_use=confirm_in_use)
    return await _write_component(request, project_name, delete_component_entrance(change, outcome=outcome), outcome)


@v2_router.post(
    "/projects/{project_name}/deployments/{deployment_name}/components",
    tags=["components"],
    status_code=202,
    responses=_COMPONENT_WRITE_RESPONSES,
)
@action_marker(Action.COMPONENT_LINK)
@validate_api_token
async def add_component_to_deployment_v2(
    request: Request,
    project_name: str,
    deployment_name: str,
    component_data: AddComponentToDeploymentRequest = Body(...),
    rollout: RolloutQuery = True,
) -> JSONResponse:
    """Add an existing component to a deployment.

    The write happens in this request, so a refusal is a 4xx right away. What is left is the
    rollout: 202 with its `task_id`, to poll at /api/tasks/{task_id}.
    """
    logger.info(
        "V2 add component '%s' to deployment '%s' in project: %s",
        component_data.component_name,
        deployment_name,
        project_name,
    )

    if not validate_project_name(project_name):
        raise HTTPException(
            status_code=400,
            detail="Invalid project name format. Must start with lowercase letter, then lowercase letters a-z, numbers 0-9, dash -, maximum 20 characters",
        )

    sanitized_name = sanitize_kubernetes_name(component_data.component_name)
    if sanitized_name != component_data.component_name.lower():
        raise HTTPException(
            status_code=400,
            detail=f"Invalid component name. Use lowercase letters, numbers, and hyphens only. Suggested: {sanitized_name}",
        )

    outcome = ComponentOutcome()
    change = ComponentChange(
        project_name=project_name,
        component_name=component_data.component_name,
        deployment_name=deployment_name,
        image=component_data.image,
        fields=ADD_COMPONENT_TO_DEPLOYMENT_VALIDATORS,
    )
    return await _write_component(
        request,
        project_name,
        link_component_entrance(change, outcome=outcome),
        outcome,
        values=component_data.model_dump(),
        rollout=rollout,
    )


class ServiceSelectedResponse(RolloutTail):
    """What selecting a service answers: what it added and bound, and the round that follows."""

    service: str = Field(..., description="The service that was asked for")
    changed: bool = Field(..., description="Whether this write changed the project file")
    services_added: list[str] = Field(default_factory=list, description="Selected at project level by this call")
    services_skipped: list[str] = Field(default_factory=list, description="Already selected at project level")
    components_updated: list[str] = Field(default_factory=list, description="Components the service was bound to")
    warnings: list[str] | None = Field(None, description="What the platform changed about the input")


@v2_router.post(
    "/projects/{project_name}/services",
    tags=["services"],
    status_code=202,
    responses={
        202: {"model": ServiceSelectedResponse, "description": "Written; the rollout is queued"},
    },
)
@action_marker(Action.SERVICE_ADD)
@validate_api_token
async def add_service_v2(
    request: Request,
    project_name: str,
    service_data: AddServiceRequest = Body(...),
    rollout: RolloutQuery = True,
) -> JSONResponse:
    """Add a service to a project by name (async).

    Adds a bare selection (no config) at the project level, and appends the service to
    the services list of every component named in ``components`` -- entries already
    there keep their config. A service that is already selected at project level is
    reported in ``services_skipped`` and its components are bound all the same, so
    configure-then-bind works in either order. Per-service config is set separately via
    ``PUT /api/v2/projects/{project}/services/{service}/config/<target>``.

    The write happens in this request, so a refusal is a 4xx right away. What is left is the
    rollout: 202 with its `task_id`, to poll at /api/tasks/{task_id}.
    """
    logger.info("V2 add service '%s' to project: %s", service_data.service, project_name)

    if not validate_project_name(project_name):
        raise HTTPException(
            status_code=400,
            detail="Invalid project name format. Must start with lowercase letter, then lowercase letters a-z, numbers 0-9, dash -, maximum 20 characters",
        )

    outcome = ServiceAddOutcome()
    entrance = add_service_entrance(project_name, service_data.service, service_data.components, outcome=outcome)
    try:
        result = await edit_project_file(request, project_name, entrance, {})
    except ProjectChangeError as refusal:
        raise HTTPException(status_code=422, detail=str(refusal)) from refusal

    task_id = await rollout_of(request, project_name, result, rollout=rollout)
    answer = ServiceSelectedResponse(
        service=service_data.service,
        changed=result.changed,
        services_added=outcome.result.get("services_added") or [],
        services_skipped=outcome.result.get("services_skipped") or [],
        components_updated=outcome.result.get("components_updated") or [],
        warnings=outcome.result.get("warnings") or None,
    )
    return written_response(answer, task_id)


# The unified service-config endpoint
#
# One registry-driven surface to configure any service: descriptor GETs (self-describing
# fields + enums per target), a project-scoped read, and async upsert (PUT) / clear (DELETE).
# The set of valid targets per service is derived from ``config_api_fields(layer)``, the
# service's own declaration of which layers it accepts config on, so the API surface stays in
# lock-step with the models and never hardcodes a service name.


def _service_or_404(service_name: str) -> Service:
    """Resolve a service by name or raise 404."""
    try:
        service_type = ServiceType(service_name)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=f"Unknown service '{service_name}'") from e
    return get_service(service_type)


def _has_config_route(service: Service, layer: ConfigLayer) -> bool:
    """Whether a config-write route is generated for this (service, layer).

    The three standard layers always, ``DEPLOYMENT_COMPONENT`` only for a service that asks
    for it. One derivation, so what ``service describe`` advertises and what the router
    registers cannot come apart.
    """
    return layer in _CONFIG_WRITE_LAYERS or layer in service.config_api_write_layers


def _accepts_config_at(service: Service, layer: ConfigLayer) -> bool:
    """Whether a service accepts a config block at ``layer``.

    Two questions, both answered by the service itself: does it carry config at this layer
    (``config_layers()``: editables, API fields, layout nodes, a modelled payload), and is
    there a model to validate a write against (``config_model_for(layer)``). Never a
    hardcoded name list, and never a re-derivation of those hooks here, because
    ``_supported_targets`` feeds on this and would otherwise name a target that has no route.
    ``tests/test_service_config_api.py`` pins that the two stay one.

    A service that owns a plain project-file property (user-env-vars, aliases) has no config
    block in any ``services:`` list, so this endpoint, which reads and writes exactly that
    block, has nothing to address there.
    """
    if service.owned_property is not None:
        return False
    return layer in service.config_layers() and service.config_model_for(layer) is not None


def _values_targets(service: Service) -> list[ConfigLayer]:
    """The layers where this service's owned key/value map has endpoints.

    The single derivation both the catalog and the route generator use, so what a client
    is told exists and what actually exists cannot come apart.
    """
    if not service.owned_values_map or service.owned_property is None:
        return []
    return [layer for layer in service.config_layers() if layer in VALUES_LAYERS]


def _supported_targets(service: Service) -> list[str]:
    """The config targets a service accepts, measured from its own declarations."""
    return [layer.value for layer in ConfigLayer if _accepts_config_at(service, layer)]


def _resolve_supported_layer(service: Service, service_name: str, target: str) -> ConfigLayer:
    """Parse a target into a ConfigLayer the service actually supports, or 422."""
    try:
        layer = ConfigLayer(target)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=f"Unknown target '{target}'") from e
    if not _accepts_config_at(service, layer):
        raise HTTPException(
            status_code=422,
            detail=f"Service '{service_name}' accepts no config at target '{target}'. "
            f"Supported targets: {_supported_targets(service)}",
        )
    return layer


class ServiceCatalogEntry(BaseModel):
    """One platform service, as a client discovering the catalog sees it."""

    name: str = Field(..., description="Service identifier, as used in the config endpoint paths")
    description: str = Field(
        "",
        description="What the service does, in Dutch, from the central service definition",
    )
    configurable: bool = Field(..., description="Whether the service accepts user config at any target")
    targets: list[ConfigLayer] = Field(
        default_factory=list,
        description=(
            "Config targets this service accepts. Each maps to a PUT/DELETE endpoint under "
            "/api/v2/projects/{project_name}/services/{name}/config/{target}, where the request "
            "body carries the service's own typed config schema. Empty for a behaviour-only service."
        ),
    )
    config_schema_version: str | None = Field(
        None,
        description="Version of the service's config schema; null when the service has no config model",
    )
    value_targets: list[ConfigLayer] = Field(
        default_factory=list,
        description=(
            "Targets where this service owns a key/value map that can be managed entry by entry "
            "under /api/v2/projects/{project_name}/services/{name}/values/... Empty for every "
            "service that keeps its config in a `services:` list. Discoverable rather than "
            "guessable: `aliases` owns values on the component only, because the project schema "
            "has no place for them inside a deployment, and a client should be able to see that "
            "instead of finding out from a 404."
        ),
    )
    kind: ServiceKind = Field(
        ...,
        description=(
            "`user` when a project chooses this service and it appears in the project file's "
            "`services:` list, `system` when the platform always runs it and it is never in the "
            "file. A client can only select a `user` service."
        ),
    )
    selectable_per_component: bool = Field(
        ...,
        description=(
            "Whether an individual component switches this service on and off for itself. False "
            "means the project-level selection is the whole answer and the service decides for "
            "itself where it works. This is about selection, not about where the config lives: "
            "that is `targets`, and the two genuinely differ (keycloak is ticked per component "
            "while its config is one realm for the whole project)."
        ),
    )
    shared_per_deployment: bool = Field(
        ...,
        description=(
            "Whether one provision of this service serves a whole deployment, so every component "
            "of it that takes the service gets the same database, bucket or cache. Independent of "
            "`selectable_per_component`: postgres is both."
        ),
    )
    hidden: bool = Field(
        ...,
        description=(
            "Whether the service is kept out of the service picker. A hidden service is a variant "
            "the platform selects itself, so a client should not offer it as a choice either."
        ),
    )
    requires: list[str] = Field(
        default_factory=list,
        description=(
            "What must be present in the project before this service can be used, as yaml paths "
            "(`services/keycloak`, `services/keycloak/config/restrict-access`). Empty when the "
            "service depends on nothing."
        ),
    )


class ServiceCatalogResponse(BaseModel):
    """The full service catalog."""

    services: list[ServiceCatalogEntry] = Field(..., description="Every platform service, sorted by name")


def _catalog_entry(service_type: ServiceType, service: Service) -> ServiceCatalogEntry:
    """One catalog row, entirely out of what the service and its definition declare."""
    targets = _supported_targets(service)
    definition = ServiceAdapter.SERVICE_DEFINITIONS[service_type]
    return ServiceCatalogEntry(
        name=service_type.value,
        description=definition.description,
        config_schema_version=service.config_schema_version,
        targets=[ConfigLayer(t) for t in targets],
        value_targets=_values_targets(service),
        configurable=bool(targets),
        kind=definition.kind,
        selectable_per_component=definition.selectable_per_component,
        shared_per_deployment=definition.shared_per_deployment,
        hidden=definition.hidden,
        requires=list(definition.requires),
    )


@v2_router.get("/services", tags=["services"], response_model=ServiceCatalogResponse)
async def list_configurable_services_v2() -> ServiceCatalogResponse:
    """List platform services and the config targets each accepts (registry-driven).

    Project-independent metadata: no project and no API key. ``targets`` is empty
    for services that carry no user config (they are still listed so a client sees
    the full catalog).

    Typed rather than a raw JSONResponse: this is the endpoint a tool asks "which services
    exist and what can I configure", and an untyped response left ``schema: {}`` in the
    OpenAPI document, so a generated client learned nothing here while the per-service
    config endpoints did carry their schema.

    Carries `kind`, the two selection flags, `hidden` and `requires` as well, so this list
    alone is enough to *choose* a service -- which one a project may pick, which one the platform
    runs regardless, and what a service needs before it can be used. Applying it then
    only needs `GET /api/v2/services/{service_name}`.
    """
    services = [_catalog_entry(service_type, service) for service_type, service in SERVICES.items()]
    services.sort(key=lambda item: item.name)
    return ServiceCatalogResponse(services=services)


# Describing one service. The catalog says which services exist; this says what one of them
# *is*, so a client that has never seen the portal can apply it. Every field is a projection
# of something the service already declares: definition, config model, variables, layers.
# Nothing here is prose written for the API alone, because a second documentation system
# drifts from the behaviour. When something cannot be derived, the declaration is missing
# that fact and it belongs there.


class ServiceVariableInfo(BaseModel):
    """One environment variable a service hands to the components that use it."""

    name: str = Field(..., description="The variable name as it reaches the container")
    description: str = Field("", description="What the value is, in Dutch, from the service's own declaration")
    source: str = Field(
        ...,
        description=(
            "`secret` when the value comes out of a generated Kubernetes secret, `direct` when the "
            "platform sets it on the pod itself. Both arrive as a plain environment variable."
        ),
    )
    aliases: list[str] = Field(
        default_factory=list,
        description="Extra names the same value is also exposed under; empty when there are none",
    )
    secret_key: str | None = Field(
        None,
        description="The field of the secret this variable is filled from; null when `source` is `direct`",
    )


class ServiceLayerInfo(BaseModel):
    """One layer of the project file where this service takes config."""

    target: ConfigLayer = Field(..., description="The layer, as used in the config endpoint paths")
    yaml_path: str = Field(
        ...,
        description=(
            "Where the config block lands in the project file, as a path with `[*]` for a list "
            "and `{service}` for the entry naming this service."
        ),
    )
    roles: list[ConfigRole] = Field(
        default_factory=list,
        description=(
            "What the config at this layer is: `define` (put something in the project that is not "
            "used by itself), `use` (this component/deployment uses it) or `bind` (how it reaches "
            "the workload)."
        ),
    )
    config_endpoint: str | None = Field(
        None,
        description=(
            "The endpoint that writes this layer's config, method and path. The request body IS "
            "the service's config schema, so the schema itself is read from that operation in the "
            "OpenAPI document rather than copied here. That schema also carries the values a field "
            "accepts: a fixed set as `enum` and/or `x-choices` (`const` + `title` per value), and a "
            "set that depends on the project as `x-choices-source`, naming the endpoint that serves "
            "the list. Null for a layer that carries config but has no write route."
        ),
    )
    has_form: bool = Field(
        ...,
        description="Whether the portal offers a form for this layer; false does not mean the API refuses it",
    )
    form_exempt_reason: str | None = Field(
        None,
        description=(
            "Why this layer deliberately has no form while still accepting config -- which is "
            "exactly the case an API client wants to know about. Null when there is a form, or "
            "when no such decision was recorded."
        ),
    )


class ServiceDescription(BaseModel):
    """Everything a client needs to apply one service, from the service's own declarations."""

    name: str = Field(..., description="Service identifier, as used in the endpoint paths")
    description: str = Field("", description="What the service does, in one Dutch sentence")
    kind: ServiceKind = Field(..., description="`user` when a project chooses it, `system` when the platform runs it")
    selectable_per_component: bool = Field(
        ..., description="Whether a component ticks this service or the project's own choice settles it"
    )
    shared_per_deployment: bool = Field(
        ..., description="Whether one provision of this service serves a whole deployment"
    )
    hidden: bool = Field(..., description="Whether the service is kept out of the service picker")
    explanation: str = Field(
        "",
        description=(
            "The full explanation of the service, in Dutch, as markdown: what it is, when you "
            "would use it, what it sets up and what to watch out for. This is the same text the "
            "portal shows in its help popup -- one source, two renderings -- so it can never say "
            "something the portal does not."
        ),
    )
    guide: str | None = Field(
        None,
        description=(
            "An application-oriented guide, in Dutch, as markdown: the scenarios a user of this "
            "service runs into and which fields configure each one. Longer than `explanation` "
            "(which stays the short what-is-this text) and, like it, the same file the portal "
            "renders as a help page. Null for a service that has none."
        ),
    )
    configurable: bool = Field(..., description="Whether the service accepts user config at any layer")
    layers: list[ServiceLayerInfo] = Field(
        default_factory=list,
        description="Every layer this service takes config on, and how to write it there",
    )
    config_schema_version: str | None = Field(
        None, description="Version of the service's config schema; null when it takes no config"
    )
    value_targets: list[ConfigLayer] = Field(
        default_factory=list,
        description="Layers where this service owns a key/value map managed entry by entry under `/values/...`",
    )
    variables: list[ServiceVariableInfo] = Field(
        default_factory=list,
        description=(
            "The environment variables this service hands to a component that uses it. Always "
            "present; an empty list means the service exposes none. Note that this covers only "
            "what the *platform* provides: values a project sets itself travel through the "
            "`user-env-vars` and `aliases` services, so a client reading variables of the other "
            "services sees half of what ends up in a container."
        ),
    )
    requires: list[str] = Field(
        default_factory=list,
        description="What must be present in the project before this service can be used, as yaml paths",
    )
    cleanup_strategy: CleanupStrategy = Field(
        ...,
        description=(
            "What happens to the server-side resources when the service is removed: `none` (there "
            "are none), `immediate` (deleted right away) or `deferred` (marked for deferred "
            "deletion, so the data is still recoverable)."
        ),
    )
    backup_label: str | None = Field(
        None,
        description=(
            "The resource type this service is backed up and restored as; null when it is not "
            "backupable. Several services can share one label."
        ),
    )


def _layer_info(service: Service, service_type: ServiceType, layer: ConfigLayer) -> ServiceLayerInfo:
    """One layer of a service, out of what the service declares about that layer."""
    endpoint = None
    if _accepts_config_at(service, layer) and _has_config_route(service, layer):
        endpoint = f"PUT {config_endpoint_path(layer, service_type.value)}"
    exempt_reason = service.form_exempt_layers.get(layer)
    return ServiceLayerInfo(
        target=layer,
        yaml_path=config_path(layer, service_type),
        roles=list(service.config_roles(layer)),
        config_endpoint=endpoint,
        has_form=service.config_form_section(layer) is not None,
        form_exempt_reason=exempt_reason,
    )


@v2_router.get(
    "/services/{service_name}",
    tags=["services"],
    response_model=ServiceDescription,
    summary="Describe one platform service",
)
async def describe_service_v2(service_name: str) -> ServiceDescription:
    """Everything about one service: what it is, where you apply it, how you configure it,
    which environment variables it hands your component, what it needs, and what happens to
    its data when it goes.

    Descriptions are in Dutch, like the rest of the platform's user-facing text.

    Public and project-independent, exactly like the catalog it details. It returns no
    project data and no secrets -- only the names of the variables a service exposes and
    which layers it takes config on -- and putting a key on the detail while the list next
    to it is open would protect nothing. Whoever wants this closed has to close the list
    too; the two belong together.

    An unknown name is a 404 that names the services that do exist, because a client
    guessing an identifier needs the list more than it needs the refusal.
    """
    try:
        service_type = ServiceType(service_name)
    except ValueError:
        raise HTTPException(
            status_code=404,
            detail=f"Unknown service '{service_name}'. Known services: {sorted(s.value for s in SERVICES)}",
        ) from None
    service = get_service(service_type)
    definition = ServiceAdapter.SERVICE_DEFINITIONS[service_type]

    layers = sorted(
        set(service.config_layers())
        | set(service.form_exempt_layers)
        | {ConfigLayer(t) for t in _supported_targets(service)},
        key=list(ConfigLayer).index,
    )
    return ServiceDescription(
        name=service_type.value,
        description=definition.description,
        kind=definition.kind,
        selectable_per_component=definition.selectable_per_component,
        shared_per_deployment=definition.shared_per_deployment,
        hidden=definition.hidden,
        explanation=service_help_markdown(service_type),
        guide=service_guide_markdown(service_type) or None,
        configurable=bool(_supported_targets(service)),
        layers=[_layer_info(service, service_type, layer) for layer in layers],
        config_schema_version=service.config_schema_version,
        value_targets=_values_targets(service),
        variables=[
            ServiceVariableInfo(
                name=variable.name,
                description=variable.description,
                source=variable.source,
                aliases=list(variable.aliases),
                secret_key=variable.secret_key,
            )
            for variable in definition.variables
        ],
        requires=list(definition.requires),
        cleanup_strategy=definition.cleanup_strategy,
        backup_label=definition.backup_label,
    )


def _collect_service_config(project_data: dict[str, Any], service_name: str, target_filter: str | None) -> list[dict]:
    """Gather a service's config across every layer it is set on in the project.

    Fields OPI owns are left out. They are not the caller's to set (a write carrying one
    is a 422), and handing them out would hand a caller the very value it is refused for
    sending back -- read-modify-write is the normal way to use this endpoint. It also
    keeps the AGE-encrypted realm-admin password out of an API response, which it had no
    business being in.
    """

    service = _service_or_404(service_name)

    def visible(config: Any, layer: ConfigLayer) -> Any:  # noqa: ANN401  # a stored config block
        owned = service.platform_managed_fields(layer)
        if not owned or not isinstance(config, dict):
            return config
        return {key: value for key, value in config.items() if key not in owned}

    def find(services: list, target: str, **ids: str | None) -> list[dict]:
        for entry in services or []:
            if service_entry_name(entry) == service_name:
                config = service_entry_config(entry)
                # A bare selection (no config) is not a configuration, such as the implicit
                # project-level selection added when config is set on a component or a
                # deployment. Only entries that carry config are reported.
                if config is None:
                    return []
                return [{"target": target, **ids, "config": visible(config, ConfigLayer(target))}]
        return []

    found: list[dict] = []
    if target_filter in (None, ConfigLayer.PROJECT.value):
        found += find(project_data.get("services", []), ConfigLayer.PROJECT.value)
    if target_filter in (None, ConfigLayer.COMPONENT.value):
        for component in project_data.get("components", []):
            found += find(component.get("services", []), ConfigLayer.COMPONENT.value, component=component.get("name"))
    for deployment in project_data.get("deployments", []):
        if target_filter in (None, ConfigLayer.DEPLOYMENT.value):
            found += find(
                deployment.get("services", []), ConfigLayer.DEPLOYMENT.value, deployment=deployment.get("name")
            )
        if target_filter in (None, ConfigLayer.DEPLOYMENT_COMPONENT.value):
            for component in deployment.get("components", []):
                found += find(
                    component.get("services", []),
                    ConfigLayer.DEPLOYMENT_COMPONENT.value,
                    deployment=deployment.get("name"),
                    component=service_entry_name(component),
                )
    return found


@v2_router.get("/projects/{project_name}/services/{service_name}/config", tags=["services"])
@action_marker(Action.SERVICE_READ)
@validate_api_token
async def get_service_config_v2(
    request: Request,
    project_name: ProjectNamePath,
    service_name: str,
) -> JSONResponse:
    """Read a service's current config across every target it is set on.

    Each entry carries ``target`` (the layer) and ``config`` (what is set there).

    **The shape of ``config`` depends on the layer, and the service decides it.** The
    attachments service is the clearest case: on the project layer it is an object (the
    catalogue of files), on a component layer it is a LIST (the couplings to that
    component). A client that assumes one shape crashes on the first project that has
    both, which is every project that ever used an attachment. Read ``target`` first, or
    check the type before you index into it.

    **Fields the platform owns are left out.** `keycloak.realms` (the realm, its admin
    credentials and the OTP seed) and `publish-on-web.domains` (the approval verdicts)
    are written by ZAD, and the API can neither change nor clear them -- a write that
    carries one is a 422. Returning them would hand you the one thing you are refused for
    sending back, and read-modify-write is how this endpoint is normally used. What is
    not here is not missing: it is not yours to set.

    **A list a service presents as one entry is returned as that entry** (today only
    `invite.active`, see `Service.api_singular_lists`). If the file holds more than one,
    this is a 409 rather than the first entry with the rest quietly missing.

    **The invite key comes back**, and that is a decision rather than an oversight: the
    code IS the invitation, so whoever cannot read it back cannot send it on -- only
    replace it, which invalidates a link that may already be on its way. The reasoning in
    full is in the module docstring of `opi.services.catalog.invite`. It does not
    generalise: `user-env-vars` values stay unreadable, for reasons of their own.
    """
    service = _service_or_404(service_name)
    project = get_project_store().get(project_name)
    if not project or not project.data:
        raise HTTPException(status_code=404, detail=f"Project '{project_name}' not found")
    configurations = _collect_service_config(project.data, service_name, None)
    singular = service.api_singular_lists
    if singular:
        for found in configurations:
            _refuse_singular_overflow(service_name, found["target"], found.get("config"), singular)
        configurations = [{**found, "config": to_singular(found.get("config"), singular)} for found in configurations]
    return JSONResponse({"service": service_name, "configurations": configurations})


class ServiceConfigWrittenResponse(RolloutTail):
    """What a config write answers: what it wrote, and the round that follows it.

    The write itself happened in the request, so a refusal was already a 4xx. ``task_id`` is
    the ROLLOUT; it reports a round it did not make when nothing moved or the caller asked
    for none.
    """

    service: str = Field(..., description="The service whose config was written")
    target: str = Field(..., description="The layer it was written at")
    changed: bool = Field(..., description="Whether this write changed the project file")
    removed: bool | None = Field(None, description="On a clear: whether there was config to remove")
    added: int | None = Field(None, description="On a patch: how many list entries were added")
    updated: int | None = Field(None, description="On a patch: how many list entries were replaced")
    removed_items: int | None = Field(
        None, alias="removed_count", description="On a patch: how many list entries were removed"
    )
    generated: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Values the platform filled in because you left them empty, per yaml path. Empty when "
            "you supplied everything yourself, which is the normal case. Today there is one: an "
            "invite key ('services/invite/config/active[0]/key'), the code in the invitation link. "
            "This is the only place you are shown a generated code at the moment it comes into "
            "being; after that it is read back with an ordinary read of the invite config."
        ),
        examples=[{"services/invite/config/active[0]/key": "example-key-Xk3pQ7rL2m"}],
    )
    approvals: list[Any] = Field(default_factory=list, description=APPROVALS_DESCRIPTION)
    warnings: list[str] | None = Field(None, description="What this project now expects but does not have")

    model_config = ConfigDict(populate_by_name=True)


#: OpenAPI responses shared by every config write route.
_CONFIG_WRITE_RESPONSES: dict[int | str, dict[str, Any]] = {
    202: {"model": ServiceConfigWrittenResponse, "description": "Written; the rollout is queued"},
}


async def _write_service_config(
    request: Request,
    project_name: ProjectNamePath,
    service_name: str,
    target: str,
    operation: str,
    *,
    config: dict[str, Any] | list[Any] | None = None,
    add: list[Any] | None = None,
    remove: list[str] | None = None,
    list_field: str | None = None,
    component: str | None = None,
    deployment: str | None = None,
    rollout: bool = True,
) -> JSONResponse:
    """Write one service's config through the engine, and queue the rollout it needs.

    Shared by the per-target upsert (PUT), patch (PATCH) and clear (DELETE) routes so the
    target lives in the path while the guards stay in one place. An unknown service is 404
    and a target the service does not support is 422, both before the write.

    A deployment or component the target names but the project does not have is a 404 here
    too: the caller asked about a thing that does not exist, and this request can say so. It
    stayed a 202 followed by a failed task until a CI teardown patched cross-domain-access
    on a ``pr-`` deployment that was already gone, three projects at a time (3 September
    2026). The merge runs on a fresh read, so the same absence is caught again there.
    """
    logger.info("V2 %s service config '%s' at %s in project: %s", operation, service_name, target, project_name)
    if not validate_project_name(project_name):
        raise HTTPException(status_code=400, detail="Invalid project name format.")
    service = _service_or_404(service_name)
    layer = _resolve_supported_layer(service, service_name, target)
    project_data = _project_data_or_404(project_name)
    try:
        ServiceAdapter.require_config_target(project_data, layer, component_name=component, deployment_name=deployment)
    except ServiceValidationError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    # Service validation for rules the model can't judge (e.g., override names valid volume).
    written = config if config is not None else (add or None)
    if written is not None:
        refusals = service.validate_config_write(
            ConfigWrite(
                project_data=project_data,
                layer=layer,
                config=written,
                component_name=component,
                deployment_name=deployment,
            )
        )
        if refusals:
            raise HTTPException(status_code=422, detail="; ".join(refusals))

    change = ServiceConfigChange(
        project_name=project_name,
        service_name=service_name,
        target=target,
        operation=ConfigOperation(operation),
        config=config,
        add=add or [],
        remove=remove or [],
        list_field=list_field,
        component_name=component,
        deployment_name=deployment,
        rollout=rollout,
    )
    outcome = ConfigWriteOutcome()
    entrance = config_entrance(
        change,
        commit_message=(
            f"{operation.capitalize()} service '{service_name}' config at {target} target in project '{project_name}'"
        ),
        outcome=outcome,
    )
    try:
        result = await edit_project_file(request, project_name, entrance, {})
    except ServiceValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    task_id = await rollout_of(request, project_name, result, rollout=rollout)
    answer = ServiceConfigWrittenResponse(
        service=service_name,
        target=target,
        changed=result.changed,
        removed=outcome.removed,
        added=outcome.counts.get("added"),
        updated=outcome.counts.get("updated"),
        removed_count=outcome.counts.get("removed"),
        generated=outcome.generated,
        approvals=approval_notices(result.after, deployment),
        warnings=config_advice_warnings(result.after) or None,
    )
    return written_response(answer, task_id, by_alias=True)


# The typed per-service config routes, generated from the registry.
# Each configurable (service, target) gets its OWN explicit route whose request
# body IS that service's config model, so the OpenAPI spec documents the fields
# and enum values per service (a client can be generated from it) instead of a
# generic config dict resolved only at request time. The path is a predictable
# pattern: /projects/{project}/services/<service>/config/<target>[/<name>].
# deployment-component is OPT-IN (``Service.config_api_write_layers``): most of what lives
# there is state the platform writes (a PVC generation, a verdict) or may only be written
# through the step-up window (user-env-vars). The storage pair opts in for the size override.


def _config_write_route(layer: ConfigLayer) -> tuple[str, tuple[str, ...]]:
    """The path suffix and the extra path-param names for a target layer.

    The suffix comes from ``config_endpoint_path`` in the catalog, so the route this
    registers and the route an error message points a caller at are the same string. The
    deployment-component layer names two things, hence a tuple.
    """
    name_params: dict[ConfigLayer, tuple[str, ...]] = {
        ConfigLayer.PROJECT: (),
        ConfigLayer.COMPONENT: ("component_name",),
        ConfigLayer.DEPLOYMENT: ("deployment_name",),
        ConfigLayer.DEPLOYMENT_COMPONENT: ("deployment_name", "component_name"),
    }
    if layer not in name_params:
        raise ValueError(f"No config write route for layer {layer!r}")
    return config_endpoint_path(layer, "{svc}").split("{svc}", 1)[1], name_params[layer]


def _config_write_signature(name_params: tuple[str, ...], body_model: type | None) -> Signature:
    """Build the endpoint signature FastAPI introspects: request, project_name, the
    component/deployment names the layer addresses, and (for upsert) the typed config body.
    """
    # The shared annotations rather than a bare ``str``: every generated endpoint documents
    # its parameters, and they all come from this one signature.
    params = [
        Parameter("request", Parameter.POSITIONAL_OR_KEYWORD, annotation=Request),
        Parameter("project_name", Parameter.POSITIONAL_OR_KEYWORD, annotation=ProjectNamePath),
    ]
    for name_param in name_params:
        annotation = DeploymentNamePath if name_param == "deployment_name" else ComponentNamePath
        params.append(Parameter(name_param, Parameter.POSITIONAL_OR_KEYWORD, annotation=annotation))
    if body_model is not None:
        params.append(Parameter("body", Parameter.POSITIONAL_OR_KEYWORD, annotation=body_model, default=Body(...)))
    # Writing a service config is a project-file change like any other, so these routes
    # take the same rollout flag as the hand-written ones.
    params.append(Parameter("rollout", Parameter.POSITIONAL_OR_KEYWORD, annotation=RolloutQuery, default=True))
    return Signature(params, return_annotation=JSONResponse)


def _refuse_platform_managed(service_name: str, config: Any, managed: frozenset[str]) -> None:  # noqa: ANN401  # a stored config block
    """422 when a write carries a field OPI owns. The API can never change these.

    Refusing rather than dropping the field silently: a caller that sent it believes it
    set it, and a write that reports success while ignoring part of the body lies about
    what it did. It cannot punish a read-modify-write either -- ``get_service_config``
    leaves these fields out of its answer, so a caller never has one to send back.

    ``exclude_unset`` on the body means a key is here only when the caller really sent
    it, so an unset optional field never trips this.

    A config that is not an OBJECT has no named fields to own, so there is nothing here
    to refuse. That is not a rare shape: the config of ``persistent-storage``,
    ``temp-storage`` and ``attachments`` IS a list (a ``RootModel[list[...]]``), and its
    body dumps to a ``list``. Without this guard the ``managed & config.keys()`` below
    raised ``AttributeError`` on every such PUT -- a 500 on a documented endpoint, for a
    check that had nothing to say about a list in the first place. The read side of the
    same rule has carried the guard from the start (``_collect_service_config.visible``),
    as do the mutator (``ServiceAdapter._platform_fields_of``) and the singular facade;
    this is the write side catching up.
    """
    if not isinstance(config, dict):
        return
    offending = sorted(managed & config.keys())
    if not offending:
        return
    fields = ", ".join(f"'{name}'" for name in offending)
    raise HTTPException(
        status_code=422,
        detail=(
            f"{fields} of service '{service_name}' is written and owned by the platform and cannot be set or "
            "cleared through the API. Leave it out of the body: it is kept as it stands, and it is also left "
            "out of the read response for that reason."
        ),
    )


def _refuse_singular_overflow(service_name: str, target: str, stored: Any, singular: frozenset[str]) -> None:  # noqa: ANN401  # a stored config block
    """409 when the file holds more entries than the singular surface can honestly show.

    The service says its list is one thing to the outside world (``api_singular_lists``),
    which is true for as long as there is one entry. It is a facade, not a fact, so the
    moment the file disagrees this layer stops pretending: showing the first entry would
    hide the rest and writing one would replace them, and for an invite that loss cannot
    be undone -- the project file is the only place that invitation exists, and an
    overwritten link stops working for whoever already had it.

    The way out is the PATCH on the list itself, which addresses entries one at a time and
    has no singular surface to trip over. Naming it here matters: a refusal that does not
    say what does work is just a wall.
    """
    overflow = overflowing_list(stored, singular)
    if overflow is None:
        return
    list_name, count = overflow
    raise HTTPException(
        status_code=409,
        detail=(
            f"'{list_name}' of service '{service_name}' holds {count} entries at target '{target}', but this API "
            f"presents it as a single entry. Showing one would hide the others and writing one would replace them. "
            f"Use PATCH /api/v2/projects/{{project_name}}/services/{service_name}/config/{target}/{list_name} with "
            f"{{'add': [...]}} / {{'remove': [...]}} to change entries one at a time, or drop '{list_name}' from "
            f"the service's 'api_singular_lists' to get the list surface back."
        ),
    )


def _stored_config_at(
    project_name: str, service_name: str, target: str, component: str | None, deployment: str | None
) -> Any:  # noqa: ANN401  # a stored config block
    """This service's config as it stands in the project file, or None.

    Only read for the singular facade's honesty check, so only a service that declares one
    pays for it. A project that does not exist yet has nothing to lose, hence None.
    """
    project = get_project_store().get(project_name)
    if not project or not project.data:
        return None
    for found in _collect_service_config(project.data, service_name, target):
        if component is not None and found.get("component") != component:
            continue
        if deployment is not None and found.get("deployment") != deployment:
            continue
        return found.get("config")
    return None


def _make_upsert_endpoint(
    service_name: str,
    target: str,
    name_params: tuple[str, ...],
    config_model: type,
    managed: frozenset[str],
    singular: frozenset[str],
) -> Callable[..., Awaitable[JSONResponse]]:
    """Build a typed PUT endpoint whose body is the service's config model."""

    async def endpoint(**kwargs: Any) -> JSONResponse:  # noqa: ANN401  # the route arguments FastAPI injects
        # exclude_unset: only write what the caller actually sent, so unset optional
        # fields leave no key rather than freezing a model default.
        config = kwargs["body"].model_dump(by_alias=True, exclude_unset=True)
        _refuse_platform_managed(service_name, config, managed)
        if singular:
            # Refuse BEFORE looking at the body, and regardless of whether the caller even
            # mentioned the list: a PUT replaces the whole block, so a body without the
            # list wipes it just as thoroughly as one with a single entry in it.
            _refuse_singular_overflow(
                service_name,
                target,
                _stored_config_at(
                    kwargs["project_name"],
                    service_name,
                    target,
                    kwargs.get("component_name"),
                    kwargs.get("deployment_name"),
                ),
                singular,
            )
            config = to_stored(config, singular)
        return await _write_service_config(
            kwargs["request"],
            kwargs["project_name"],
            service_name,
            target,
            "upsert",
            config=config,
            component=kwargs.get("component_name"),
            deployment=kwargs.get("deployment_name"),
            rollout=kwargs.get("rollout", True),
        )

    endpoint.__signature__ = _config_write_signature(name_params, config_model)
    endpoint.__name__ = f"configure_{service_name.replace('-', '_')}_{target.replace('-', '_')}"
    return endpoint


def _make_clear_endpoint(
    service_name: str, target: str, name_params: tuple[str, ...]
) -> Callable[..., Awaitable[JSONResponse]]:
    """Build a DELETE endpoint that clears this service's config at a target."""

    async def endpoint(**kwargs: Any) -> JSONResponse:  # noqa: ANN401  # the route arguments FastAPI injects
        return await _write_service_config(
            kwargs["request"],
            kwargs["project_name"],
            service_name,
            target,
            "clear",
            component=kwargs.get("component_name"),
            deployment=kwargs.get("deployment_name"),
            rollout=kwargs.get("rollout", True),
        )

    endpoint.__signature__ = _config_write_signature(name_params, None)
    endpoint.__name__ = f"clear_{service_name.replace('-', '_')}_{target.replace('-', '_')}"
    return endpoint


class _ListConfigPatch(BaseModel):
    """Shared base for the generated PATCH bodies: at least one operation, so an empty
    ``{}`` is a 422 instead of a silent no-op across the task machinery.
    """

    add: list[Any] | None = None
    remove: list[str] | None = None

    @model_validator(mode="after")
    def _at_least_one_operation(self) -> _ListConfigPatch:
        if not self.add and not self.remove:
            raise ValueError("Provide 'add' or 'remove' with at least one item")
        return self


def _patch_model_name(config_model: type, spec: PatchableList) -> str:
    """``StorageConfigPatch`` for a root list, ``InviteConfigActivePatch`` for a named one
    -- so the two lists of one model (cross-domain-access) cannot collide in the spec.
    """
    if spec.name is None:
        return f"{config_model.__name__}Patch"
    part = "".join(word.capitalize() for word in spec.name.replace("_", "-").split("-"))
    return f"{config_model.__name__}{part}Patch"


def _make_patch_body_model(config_model: type, spec: PatchableList) -> type[BaseModel]:
    """The typed PATCH body for one patchable list: whole entries to `add` (upserted by
    key), plain keys to `remove`. A list of plain values takes the values on both sides,
    because there the value IS the key.
    """
    item_type = spec.item_type
    if spec.item_key is None:
        add_description = (
            "Values to add, in the same shape as one item of the PUT body. A value that is already "
            "there stays as it is: the value is its own identity, so this list is a set."
        )
        remove_description = "Values to remove. A value that is not there is a no-op, so removing twice is fine."
    else:
        add_description = (
            f"Entries to add or replace, in the same shape as one item of the PUT body. "
            f"An entry whose '{spec.item_key}' already exists is replaced; the others stay as-is."
        )
        remove_description = (
            f"Keys ('{spec.item_key}') of entries to remove. A key that is not there is a no-op, "
            "so removing twice is fine."
        )
    return create_model(
        _patch_model_name(config_model, spec),
        __base__=_ListConfigPatch,
        # From pydantic 2.14 on, create_model types its field definitions as TypeForm.
        add=cast("Any", (list[item_type] | None, Field(default=None, description=add_description))),
        remove=cast("Any", (list[str] | None, Field(default=None, description=remove_description))),
    )


def _config_patch_description(
    service_name: str, layer: ConfigLayer, spec: PatchableList, singular: frozenset[str] = frozenset()
) -> str:
    place = _CONFIG_WRITE_PLACE[layer]
    what = f"the `{spec.name}` list of the `{service_name}` config" if spec.name else f"the `{service_name}` config"
    if spec.item_key is None:
        rules = (
            "`add` and `remove` both take plain values: an entry here has no key field, so the value is its "
            "own identity. Adding one that is already there changes nothing, removing one that is not there "
            "changes nothing.\n\n"
            f"Everything else in the `{service_name}` config is left exactly as it stands -- only this list "
            "is touched."
        )
    else:
        rules = (
            f"`add` takes full entries: one whose `{spec.item_key}` is new is appended, one whose "
            f"`{spec.item_key}` exists replaces it. `remove` takes `{spec.item_key}` values only; unknown "
            "keys are a no-op. Remove runs first, so a key in both lists is replaced outright."
        )
        if spec.name:
            rules += (
                f"\n\nEverything else in the `{service_name}` config is left exactly as it stands -- only this "
                "list is touched."
            )
    if spec.name in singular:
        rules += (
            f"\n\nThis route is also the way past the single-entry surface: the PUT presents `{spec.name}` as one "
            "entry because there is only ever one, and refuses a file that holds more. Here the list is a list, "
            "so this is where a second entry is added and where entries are removed one at a time."
        )
    return (
        f"Add, update or remove individual entries in {what} in {place} "
        "-- without resending the entries you are not touching (the PUT replaces the whole block).\n\n"
        f"{rules}\n\n"
        "The write happens in this request, so a refusal is a 4xx right away. A change that reaches "
        "the file is rolled out: the project is processed again, manifests are regenerated and ArgoCD "
        "applies them. This is not a save-only endpoint.\n\n"
        "The body reports how many entries were `added`, `updated` and `removed_count`. There is a "
        "rollout: 202 with its `task_id`, to poll at `/api/tasks/{task_id}`."
    )


def _make_patch_endpoint(
    service_name: str, target: str, name_params: tuple[str, ...], body_model: type, list_field: str | None
) -> Callable[..., Awaitable[JSONResponse]]:
    """Build a typed PATCH endpoint whose body is the service's add/remove patch model."""

    async def endpoint(**kwargs: Any) -> JSONResponse:  # noqa: ANN401  # the route arguments FastAPI injects
        body = kwargs["body"]
        return await _write_service_config(
            kwargs["request"],
            kwargs["project_name"],
            service_name,
            target,
            "patch",
            add=[
                item.model_dump(by_alias=True, exclude_unset=True) if isinstance(item, BaseModel) else item
                for item in body.add or []
            ],
            remove=body.remove or [],
            list_field=list_field,
            component=kwargs.get("component_name"),
            deployment=kwargs.get("deployment_name"),
            rollout=kwargs.get("rollout", True),
        )

    endpoint.__signature__ = _config_write_signature(name_params, body_model)
    suffix = f"_{list_field.replace('-', '_')}" if list_field else ""
    endpoint.__name__ = f"patch_{service_name.replace('-', '_')}_{target.replace('-', '_')}{suffix}"
    return endpoint


#: Where a config block lands in the project file, per layer, in the caller's terms.
_CONFIG_WRITE_PLACE = {
    ConfigLayer.PROJECT: "the project's own `services` list",
    ConfigLayer.COMPONENT: "the `services` list of component `{component_name}`",
    ConfigLayer.DEPLOYMENT: "the `services` list of deployment `{deployment_name}`",
    ConfigLayer.DEPLOYMENT_COMPONENT: (
        "the `services` map of component `{component_name}` inside deployment `{deployment_name}`"
    ),
}


def _config_write_description(
    service_name: str, layer: ConfigLayer, *, clearing: bool, singular: frozenset[str] = frozenset()
) -> str:
    """What a config write does, beyond what its summary already says.

    A summary says which service and which layer. What a caller cannot guess is where the
    value ends up, whether writing it starts a rollout, and what happens when there is
    nothing there -- so that is what this says, and nothing that only repeats the name.
    """
    place = _CONFIG_WRITE_PLACE[layer]
    lines = [
        f"{'Remove' if clearing else 'Write'} the `{service_name}` config block "
        f"{'from' if clearing else 'in'} {place}, in the project's YAML file in `zad-projects`.",
        "",
    ]
    for list_name in sorted(singular):
        if clearing:
            lines += [
                f"`{list_name}` is a list in the project file and every entry of it goes, not only the one "
                "this surface shows you. Clearing says what it does; it does not pretend there is one.",
                "",
            ]
        else:
            lines += [
                f"`{list_name}` is a list in the project file but ONE entry here: there is only ever one of "
                "them today, and a list of one makes every client carry a bracket it never fills. Send the "
                f"entry itself. A file that already holds more than one `{list_name}` is refused with a 409 "
                "instead of being replaced -- patch that list entry by entry instead.",
                "",
            ]
    if clearing:
        lines += [
            f"The service stays selected; only its config goes, so `{service_name}` falls back to its "
            "defaults. Clearing config that is not there changes nothing: no commit, no rollout, and "
            "still a success.",
        ]
    elif layer is not ConfigLayer.PROJECT:
        lines += [
            f"Configuring `{service_name}` here also selects it at project level when it is not "
            "selected yet, so this one call is enough.",
        ]
    lines += [
        "",
        "The write happens in this request, so a refusal is a 4xx right away. A change that reaches the "
        "file is rolled out: the project is processed again, manifests are regenerated and ArgoCD applies "
        "them. This is not a save-only endpoint.",
        "",
        "What is left is the rollout: 202 with its `task_id`, to poll at `/api/tasks/{task_id}`.",
    ]
    return "\n".join(lines)


def _register_service_config_routes(router: APIRouter) -> None:
    """Generate the typed per-service config routes from the registry.

    Adding a service to the registry adds its config endpoints here automatically;
    nothing in this module hardcodes a service name.
    """
    for service_type, service in SERVICES.items():
        service_name = service_type.value
        for layer in ConfigLayer:
            if not _accepts_config_at(service, layer) or not _has_config_route(service, layer):
                continue
            # Not None by construction: _accepts_config_at already requires the model, and
            # the route body IS that model. Narrowed rather than re-tested, so the two
            # cannot come apart into "supported target with no route".
            model = service.config_api_body_model(layer)
            if model is None:  # pragma: no cover - guarded by _accepts_config_at
                continue
            suffix, name_params = _config_write_route(layer)
            path = f"/projects/{{project_name}}/services/{service_name}{suffix}"
            target = layer.value
            managed = service.platform_managed_fields(layer)
            # A service may declare that a list of its config is one thing to the outside
            # world; then the body is the facade model and not the stored shape. Generic:
            # the declaration lives on the service, this reads it like any other hook.
            singular = service.api_singular_lists
            body_model = singular_config_model(model, singular) if singular else model
            router.add_api_route(
                path,
                action_marker(Action.SERVICE_CONFIGURE)(
                    validate_api_token(
                        _make_upsert_endpoint(service_name, target, name_params, body_model, managed, singular)
                    )
                ),
                methods=["PUT"],
                tags=[service_name],
                status_code=202,
                responses=_CONFIG_WRITE_RESPONSES,
                summary=f"Upsert {service_name} config ({target})",
                description=_config_write_description(service_name, layer, clearing=False, singular=singular),
            )
            router.add_api_route(
                path,
                action_marker(Action.SERVICE_CONFIGURE)(
                    validate_api_token(_make_clear_endpoint(service_name, target, name_params))
                ),
                methods=["DELETE"],
                tags=[service_name],
                status_code=202,
                responses=_CONFIG_WRITE_RESPONSES,
                summary=f"Clear {service_name} config ({target})",
                description=_config_write_description(service_name, layer, clearing=True, singular=singular),
            )
            # One PATCH per patchable list. A config that IS a list keeps its address
            # (storage, attachments); a config that CONTAINS lists gets one route per
            # list, because the two lists of cross-domain-access hold different entries
            # and a single body could not be typed for both. A list the platform owns
            # gets none: add/remove is a change like any other, and the API changes
            # nothing OPI wrote.
            for spec in patchable_lists(model):
                if spec.name in managed:
                    continue
                patch_body = _make_patch_body_model(model, spec)
                what = f"{service_name} {spec.name}" if spec.name else f"{service_name} config"
                router.add_api_route(
                    path + spec.path_suffix,
                    action_marker(Action.SERVICE_CONFIGURE)(
                        validate_api_token(
                            _make_patch_endpoint(service_name, target, name_params, patch_body, spec.name)
                        )
                    ),
                    methods=["PATCH"],
                    tags=[service_name],
                    status_code=202,
                    responses=_CONFIG_WRITE_RESPONSES,
                    summary=f"Patch {what} ({target})",
                    description=_config_patch_description(service_name, layer, spec, singular),
                )


#: The layers every configurable service gets a write route for. A service adds
#: ``DEPLOYMENT_COMPONENT`` to its own ``config_api_write_layers`` when it wants one there.
_CONFIG_WRITE_LAYERS = (ConfigLayer.PROJECT, ConfigLayer.COMPONENT, ConfigLayer.DEPLOYMENT)

_register_service_config_routes(v2_router)


# The extra database schemas are a sub-resource of their own.
# The extra schemas of `postgresql-database` are the one part of a service
# config where "read it, change one entry, write the whole block back" is unsafe.
# A schema leaving the list must NOT take its data with it: removing it marks it, the schema
# and its contents stay, and only the variable stops being offered. Marking is a field a user
# ticks in the form and not a consequence of dropping a line, so a client that rewrites the
# config with one schema fewer would lose that protection without ever being told it existed.
#
# So the schemas get their own routes: one entry is addressed at a time, adding or
# removing never touches the rest of the config, and removing marks by default.
# Everything else about a database is still configured through the generic config route:
# this is not a second way to configure the service.

_SCHEMAS_SERVICE = ServiceType.POSTGRESQL_DATABASE.value
_SCHEMAS_PATH = f"/projects/{{project_name}}/services/{_SCHEMAS_SERVICE}/schemas"


class DatabaseSchemaDeployment(BaseModel):
    """The name one schema has in one deployment's database."""

    deployment: str = Field(..., description="Name of the deployment")
    schema_name: str | None = Field(
        None,
        description=(
            "The full schema name in that deployment's database: `{project}_{deployment}` for the "
            "default schema, `{project}_{deployment}_{postfix}` for an extra one. Computed with the "
            "platform's own naming functions rather than by pasting the parts together, because the "
            "two behave differently at PostgreSQL's 63-character limit: the default is silently "
            "truncated, an extra schema fails. Null when the name for an extra schema would not fit, "
            "which is refused when it is added but can be reached by adding a deployment with a long "
            "name afterwards."
        ),
    )


class DatabaseSchemaInfo(BaseModel):
    """One schema of the project's database, with the facts a caller cannot work out itself."""

    postfix: str = Field(
        ...,
        description="The short name as it stands in the project file; empty for the default schema",
    )
    is_default: bool = Field(
        ...,
        description=(
            "Whether this is the schema every database gets. It is not in the project file at all -- "
            "it follows from the project and deployment name -- so it cannot be removed and does not "
            "have to be added. It is the schema most callers mean when they say 'the schema'."
        ),
    )
    description: str = Field("", description="What this schema is for, from the project file")
    marked_for_deletion: bool = Field(
        ...,
        description=(
            "Whether the schema is on its way out: it and its data are still there, the platform "
            "no longer manages it and its variable is no longer offered to components. Always false "
            "for the default schema."
        ),
    )
    variable_name: str = Field(
        ...,
        description=(
            "The environment variable that carries this schema's name: `DATABASE_SCHEMA` for the "
            "default, `DATABASE_SCHEMA_{POSTFIX}` for an extra one."
        ),
    )
    aliases: list[str] = Field(
        default_factory=list,
        description="Extra names the same value is exposed under, e.g. the `APP_` prefixed one",
    )
    deployments: list[DatabaseSchemaDeployment] = Field(
        default_factory=list,
        description=(
            "The full schema name per deployment. Schemas are project-wide, so the same postfix "
            "applies to every deployment while the actual name differs per deployment."
        ),
    )


class DatabaseSchemaListResponse(BaseModel):
    """Every schema of a project's database: the default one first, then the extra ones."""

    project: str = Field(..., description="The project these schemas belong to")
    schemas: list[DatabaseSchemaInfo] = Field(
        default_factory=list,
        description=(
            "The default schema first, then the extra ones in the order they stand in the project "
            "file, including the ones marked for deletion."
        ),
    )


class AddDatabaseSchemaRequest(BaseModel):
    """The schema to add: a postfix and what it is for."""

    model_config = ConfigDict(
        extra="forbid",
        populate_by_name=True,
        json_schema_extra={"example": {"postfix": "rapportage", "description": "Waar de rapportagetool bij mag"}},
    )

    postfix: str = schema_postfix_field()
    description: str = schema_description_field()


class DatabaseSchemaWrittenResponse(RolloutTail):
    """What a schema write answers: what it wrote, and the round that follows it.

    The write itself happened in the request, so this is not an "accepted": the schema is
    there (or marked), and ``task_id`` is the ROLLOUT.
    """

    changed: bool = Field(..., description="Whether this write changed the project file")
    schema_info: DatabaseSchemaInfo | None = Field(
        None,
        alias="schema",
        description=(
            "The schema as it now exists: its full name per deployment and the variable it is "
            "offered under. Both follow from the postfix and the project. Absent on a removal."
        ),
    )

    model_config = ConfigDict(populate_by_name=True)


_SCHEMAS_RESPONSES: dict[int | str, dict[str, Any]] = {
    202: {"model": DatabaseSchemaWrittenResponse, "description": "Written; the rollout is queued"},
    404: {"description": "No such project, or the project does not use postgresql-database"},
    409: {"description": "The postfix is already in use and active"},
}

#: What the default schema is, for the one row in the list that has no project-file entry
#: to take a description from. A label for a derived row, not documentation of behaviour.
_DEFAULT_SCHEMA_DESCRIPTION = (
    "Het standaardschema van dit project. Elke database krijgt er een; hij is niet te verwijderen."
)


def _deployment_names(project_data: dict[str, Any]) -> list[str]:
    return [name for deployment in (project_data.get("deployments") or []) if (name := deployment.get("name"))]


def _schema_row(
    project_name: str,
    deployment_names: list[str],
    *,
    postfix: str,
    description: str,
    marked: bool,
) -> DatabaseSchemaInfo:
    """One row of the schema list, with every derived name computed rather than spelled out.

    ``postfix`` empty means the default schema. Both names go through
    ``opi/utils/naming.py``: the two kinds differ at the 63-character limit (the default is
    truncated, an extra schema raises), so a caller that pastes project and deployment
    together gets a schema name that does not exist for exactly the long names where it
    matters. That difference is the reason this list exists.
    """
    deployments = []
    for deployment_name in deployment_names:
        if postfix:
            try:
                schema_name = generate_extra_database_schema(project_name, deployment_name, postfix)
            except ValueError:
                schema_name = None
        else:
            schema_name = generate_database_schema(project_name, deployment_name)
        deployments.append(DatabaseSchemaDeployment(deployment=deployment_name, schema_name=schema_name))

    if postfix:
        variable_name = generate_schema_variable_name(postfix)
        aliases = [f"APP_{variable_name}"]
    else:
        # The default schema's variable is declared by the service, like every other one.
        variable_name = DatabaseVariables.SCHEMA.value.name
        aliases = list(DatabaseVariables.SCHEMA.value.aliases)

    return DatabaseSchemaInfo(
        postfix=postfix,
        is_default=not postfix,
        description=description,
        marked_for_deletion=marked,
        variable_name=variable_name,
        aliases=aliases,
        deployments=deployments,
    )


@v2_router.get(
    _SCHEMAS_PATH,
    tags=[_SCHEMAS_SERVICE],
    response_model=DatabaseSchemaListResponse,
    responses={404: {"description": "No such project, or the project does not use postgresql-database"}},
    summary="List the database schemas of a project",
)
@action_marker(Action.DATABASE_SCHEMA_READ)
@validate_api_token
async def list_database_schemas_v2(request: Request, project_name: ProjectNamePath) -> DatabaseSchemaListResponse:
    """The project's database schemas, with the names that follow from them.

    **The default schema comes first.** Every database gets one, and it is the schema most
    people mean when they say "the schema" -- but it is nowhere in the project file: it is
    derived from the project and deployment name and offered as `DATABASE_SCHEMA`. A list
    that returned only the `schemas:` block would leave out the very thing a caller is
    most likely looking for. It carries an empty postfix, `is_default: true`, and it cannot
    be removed.

    Not the same answer as reading the service config either way: this gives the full
    schema name per deployment and the environment variable each schema produces, computed
    with the platform's own naming functions. That is what a caller cannot do for itself,
    and it is not a formula worth retelling: the default is silently truncated at 63
    characters while an extra schema fails there, so a hand-built name is wrong exactly
    when the names are long.

    Schemas marked for deletion are listed as well, with `marked_for_deletion: true`. They
    still exist with their data; leaving them out would read as "gone".

    A project that does not use `postgresql-database` has no schemas at all, not even the
    default one, and gets a 404. An empty list would be the wrong answer here: it reads as
    "this database has no extra schemas", while there is no database. It is also the answer
    the write routes give for the same project, so the sub-resource says one thing.
    """
    project = get_project_store().get(project_name)
    if not project or not project.data:
        raise HTTPException(status_code=404, detail=f"Project '{project_name}' not found")

    if not Project(project.data).uses_service(_SCHEMAS_SERVICE):
        raise HTTPException(
            status_code=404,
            detail=f"Project '{project_name}' gebruikt de dienst '{_SCHEMAS_SERVICE}' niet",
        )

    deployment_names = _deployment_names(project.data)
    schemas = [
        _schema_row(
            project_name,
            deployment_names,
            postfix="",
            description=_DEFAULT_SCHEMA_DESCRIPTION,
            marked=False,
        )
    ]
    schemas += [
        _schema_row(
            project_name,
            deployment_names,
            postfix=entry["postfix"],
            description=entry.get("description", ""),
            marked=bool(entry.get("marked_for_deletion")),
        )
        for entry in get_postgres_schemas(project.data, include_marked=True)
    ]
    return DatabaseSchemaListResponse(project=project_name, schemas=schemas)


#: What this entrance may write: the schema list of the project config, the same editable
#: the wizard form renders for that list.
_SCHEMAS_ENTRANCE_FLOW = EditFlow(editables=[SCHEMAS_EDITABLE])


def _schema_entries(stored: dict[str, Any]) -> list[dict[str, Any]]:
    """The extra schemas as the project file holds them now."""
    config = Project(stored).service_config(_SCHEMAS_SERVICE)
    entries = config.get("schemas") if isinstance(config, dict) else None
    return copy.deepcopy(entries) if isinstance(entries, list) else []


def _schema_add(stored: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
    """The schema list with this postfix in it, or a refusal.

    A postfix that is there and active is a conflict; one that is there and marked comes
    back, with the data that marking rather than dropping kept.
    """
    entries = _schema_entries(stored)
    postfix = str(values["postfix"])
    description = str(values.get("description") or "")
    index = next((i for i, entry in enumerate(entries) if entry.get("postfix") == postfix), None)
    if index is None:
        entries.append({"postfix": postfix, "description": description})
    elif not schema_is_marked(entries[index]):
        raise HTTPException(status_code=409, detail=f"Schema '{postfix}' bestaat al in dit project")
    else:
        entry = dict(entries[index])
        entry.pop("marked-for-deletion", None)
        entry.pop("marked_for_deletion", None)
        if description:
            entry["description"] = description
        entries[index] = entry
    return _schemas_submission(entries)


def _schema_remove(stored: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
    """The schema list with this postfix marked, or gone with ``forget``, or a refusal.

    Marking an already-marked schema writes nothing: the submission then carries the list
    unchanged, so the save commits nothing and no round starts.
    """
    entries = _schema_entries(stored)
    postfix = str(values["postfix"])
    index = next((i for i, entry in enumerate(entries) if entry.get("postfix") == postfix), None)
    if index is None:
        raise HTTPException(status_code=404, detail=f"Schema '{postfix}' bestaat niet in dit project")
    if values.get("forget"):
        entries.pop(index)
    elif not schema_is_marked(entries[index]):
        entries[index] = {**entries[index], "marked-for-deletion": True}
    return _schemas_submission(entries)


def _schemas_submission(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """The schema list as a submission on its own ``yaml_path``."""
    submission: dict[str, Any] = {}
    smart_set_value(submission, SCHEMAS_EDITABLE.yaml_path, entries)
    return submission


async def _write_schemas(
    request: Request,
    project_name: str,
    operation: str,
    values: dict[str, Any],
) -> ProjectUpdateResult:
    """Write the schema list through the engine, and weigh the change like any other.

    Whether the postfix is free and whether the project uses the database at all are decided
    HERE, on the state the merge lands on, and refused in the request instead of by a task
    that fails a moment later. The full name's 63-character limit and a collision with a
    variable the service already exposes stay with the save, the same chokepoint the wizard
    hits.
    """
    if not validate_project_name(project_name):
        raise HTTPException(status_code=400, detail="Invalid project name format.")
    project_data = _project_data_or_404(project_name)
    if not Project(project_data).uses_service(_SCHEMAS_SERVICE):
        raise HTTPException(
            status_code=404, detail=f"Project '{project_name}' gebruikt de dienst '{_SCHEMAS_SERVICE}' niet"
        )

    entrance = ApiEntrance(
        fields={"postfix": SCHEMA_POSTFIX_EDITABLE, "description": SCHEMA_DESCRIPTION_EDITABLE},
        flow=_SCHEMAS_ENTRANCE_FLOW,
        commit_message=f"{operation.capitalize()} database schema '{values['postfix']}' in project '{project_name}'",
        submission=_schema_add if operation == "add" else _schema_remove,
    )
    return await edit_project_file(request, project_name, entrance, values)


def _schema_written(result: ProjectUpdateResult, task_id: str, written: DatabaseSchemaInfo | None) -> JSONResponse:
    """The answer of a schema write: 202 with the rollout task.

    The write itself happened in this request, so a refusal was already a 4xx. What is left
    for the task is the rollout, which reports a skipped round when the write changed nothing
    (a schema that was already marked) or when the caller asked for no rollout.
    """
    answer = DatabaseSchemaWrittenResponse(
        changed=result.changed,
        schema=written,
    )
    return written_response(answer, task_id, by_alias=True)


@v2_router.post(
    _SCHEMAS_PATH,
    tags=[_SCHEMAS_SERVICE],
    status_code=202,
    responses={
        **_SCHEMAS_RESPONSES,
    },
    summary="Add an extra database schema",
    description=(
        "Add one extra schema to the project's database, without resending the rest of the "
        "service config. A real action, not a detour through the config route.\n"
        "\n"
        "The 202 carries the schema as it exists: **its full name in every deployment's "
        "database and the environment variable it is offered under**. Both follow from the "
        "postfix and the project, so they are known the moment the request is accepted -- and "
        "they are exactly what a caller should not reconstruct itself. No second call, and no "
        "need to know the naming rules.\n"
        "\n"
        "A postfix that is not a safe identifier, or that is longer than the maximum in the field "
        "description below, is refused synchronously with 422: that is a rule of the request body "
        "itself.\n"
        "\n"
        "**Every other refusal is a status code too.** The postfix is checked against the "
        "project, and the full name and its variable are checked at save time, by the same "
        "chokepoint the wizard hits, so those rules have one home -- and that save happens in "
        "this request:\n"
        "\n"
        "* `409` -- the postfix is already in use and active.\n"
        "* `404` -- the project does not use `postgresql-database` at all.\n"
        "* `422` -- the full name would exceed PostgreSQL's 63-character limit for some "
        "deployment, or its variable would collide with one the database service already "
        "exposes.\n"
        "\n"
        "So a 202 means the schema IS added; what the task still does is the rollout.\n"
        "\n"
        "A postfix that is there but marked for deletion is not a conflict -- it comes back, with "
        "its data, which is exactly what marking rather than dropping is for.\n"
        "\n"
        "The 202 carries the task id of the ROLLOUT. Poll `/api/tasks/{task_id}` to follow that "
        "round."
    ),
)
@action_marker(Action.DATABASE_SCHEMA_MANAGE)
@validate_api_token
async def add_database_schema_v2(
    request: Request,
    project_name: ProjectNamePath,
    body: AddDatabaseSchemaRequest,
    rollout: RolloutQuery = True,
) -> JSONResponse:
    """Add one extra database schema, and answer with the names it carries."""
    result = await _write_schemas(
        request, project_name, "add", {"postfix": body.postfix, "description": body.description}
    )
    task_id = await rollout_of(request, project_name, result, rollout=rollout)
    added = _schema_row(
        project_name,
        _deployment_names(result.after),
        postfix=body.postfix,
        description=body.description,
        marked=False,
    )
    return _schema_written(result, task_id, added)


@v2_router.delete(
    f"{_SCHEMAS_PATH}/{{postfix}}",
    tags=[_SCHEMAS_SERVICE],
    status_code=202,
    responses=_SCHEMAS_RESPONSES,
    summary="Remove an extra database schema",
    description=(
        "Mark one extra schema as no longer wanted. **The schema and its data stay in "
        "PostgreSQL.** The platform stops managing it and stops offering its "
        "`DATABASE_SCHEMA_{POSTFIX}` variable to components; the entry stays in the project "
        "file, recording that the schema exists, and adding the same postfix again brings it "
        "back with its data.\n"
        "\n"
        "That is the safe default, and it is the default here rather than a rule the caller has "
        "to know: rewriting the service config with one schema fewer would drop the entry "
        "instead, and nothing in the request would have said so.\n"
        "\n"
        "With `forget=true` the entry is taken out of the project file entirely. The data is "
        "still not deleted -- nothing in this API drops a schema from the database -- but the "
        "project no longer records that the schema is there, so it can no longer be brought back "
        "through the API and nothing documents what is still sitting in the database. Set it "
        "when that is what you mean.\n"
        "\n"
        "Removing a schema that is already marked changes nothing: no commit, no rollout, and "
        "still a success -- a 200 with `changed: false` instead of a 202, because there is no "
        "round to follow.\n"
        "\n"
        "The default schema of the database has no postfix and is not in the project file, so it "
        "cannot be addressed here and cannot be removed.\n"
        "\n"
        "The schema is marked in this request; the 202 carries the task id of the ROLLOUT. Poll "
        "`/api/tasks/{task_id}` to follow that round."
    ),
)
@action_marker(Action.DATABASE_SCHEMA_MANAGE)
@validate_api_token
async def remove_database_schema_v2(
    request: Request,
    project_name: ProjectNamePath,
    postfix: Annotated[str, FastAPIPath(description="The postfix of the schema to remove.")],
    forget: Annotated[
        bool,
        Query(
            description=(
                "Take the entry out of the project file instead of marking it. The schema and its "
                "data stay in PostgreSQL either way, but a forgotten schema is no longer recorded "
                "anywhere and cannot be restored through the API. Off by default."
            )
        ),
    ] = False,
    rollout: RolloutQuery = True,
) -> JSONResponse:
    """Mark one extra database schema as no longer wanted, or forget it entirely."""
    result = await _write_schemas(request, project_name, "remove", {"postfix": postfix, "forget": forget})
    task_id = await rollout_of(request, project_name, result, rollout=rollout)
    return _schema_written(result, task_id, None)


# The actions a service declares for itself.
# Beyond "configure this service here", a service may declare actions of its own
# (opi/services/catalog/actions.py): what it can do that the wizard has no field
# for. Attachments is the first: uploading a file is not a config block, and
# without it an API client could reference an attachment it had no way to create.
# Route, multipart signature, per-field documentation and the OpenAPI example are
# all derived from the declaration; nothing here names a service.


def _param_name(field_name: str) -> str:
    """A declared field name as a Python parameter name (``provide-as`` -> ``provide_as``)."""
    return field_name.replace("-", "_")


def _action_routes(action: ServiceAction) -> list[tuple[str, tuple[ActionVerb, ...]]]:
    """Group an action's verbs into the routes that serve them.

    CREATE is a POST on the collection. UPDATE and UPSERT are both a PUT on one item and
    therefore one route: they differ in what they promise about an id, not in what they
    address, and that difference is the ``upsert`` flag the caller sets. Which is the
    point -- replacing has to be asked for, and asking for it is one query parameter, not
    a second endpoint that happens to overwrite.
    """
    routes: list[tuple[str, tuple[ActionVerb, ...]]] = []
    if ActionVerb.CREATE in action.verbs:
        routes.append(("POST", (ActionVerb.CREATE,)))
    put_verbs = tuple(v for v in (ActionVerb.UPDATE, ActionVerb.UPSERT) if v in action.verbs)
    if put_verbs:
        routes.append(("PUT", put_verbs))
    if ActionVerb.DELETE in action.verbs:
        # Same path as the PUT: one item, addressed the same way, a different verb.
        routes.append(("DELETE", (ActionVerb.DELETE,)))
    return routes


def _action_path(service_name: str, action: ServiceAction, verbs: tuple[ActionVerb, ...]) -> str:
    """The route for one group of verbs.

    The id is in the path exactly when the request addresses something that is supposed
    to be there already, which is what separates "add this" from "change that one".
    """
    base = f"/projects/{{project_name}}/services/{service_name}"
    if action.layer is ConfigLayer.COMPONENT:
        base += "/component/{component_name}"
    path = f"{base}/{action.action_id}"
    return f"{path}/{{{action.id_param}}}" if verbs[0].targets_existing else path


def _addressed_by_path(action: ServiceAction, action_field: ActionField) -> bool:
    """Whether a route that addresses one item carries this field in its path.

    The id, and anything that says what the id says -- a reference to the very item the
    path already names is not a second thing to send.
    """
    return action_field.name == action.id_param or action_field.addressed_by_path


def _body_model_name(action: ServiceAction, verbs: tuple[ActionVerb, ...]) -> str:
    """The name this route's request body carries in the spec.

    Loose multipart fields make FastAPI invent one, and what it invents is the route's
    unique id: a hundred characters of ``Body_create_attachments_component_api_v2_...``
    that differ from the next one only in layer and verb. Four of those between
    ``AttachmentUse`` and ``AttachmentsConfig`` read as duplicates because they look like
    duplicates. The parts that actually distinguish them are the action, the layer and the
    verb, so the name is those three and nothing else.
    """

    def camel(text: str) -> str:
        return "".join(part.capitalize() for part in text.replace("_", "-").split("-"))

    return f"{camel(action.action_id)}{camel(action.layer.value)}{camel(verbs[0].value)}Request"


def _action_body_model(action: ServiceAction, verbs: tuple[ActionVerb, ...]) -> type[BaseModel]:
    """The multipart body of one route, as a named model.

    One field per declared field, carrying its own description and example, so the
    generated schema says the same things it said as loose form fields -- under a name a
    reader can place.
    """
    addressed = verbs[0].targets_existing
    fields: dict[str, Any] = {}
    for action_field in action.fields:
        if addressed and _addressed_by_path(action, action_field):
            continue  # addressed by the path, not sent again as a field
        # Mandatory only when every verb on this route insists on it; the verb actually
        # used decides the rest, at validation time.
        required = all(action_field.is_required_for(verb) for verb in verbs)
        if action_field.kind is ActionFieldKind.FILE:
            annotation: Any = UploadFile if required else UploadFile | None
        else:
            annotation = str if required else str | None
        fields[_param_name(action_field.name)] = (
            annotation,
            Field(
                ... if required else None,
                description=action_field.description,
                alias=action_field.name,
                examples=[action_field.example] if action_field.example else None,
            ),
        )
    return create_model(
        _body_model_name(action, verbs),
        __config__=ConfigDict(
            populate_by_name=True,
            arbitrary_types_allowed=True,
            json_schema_extra=_disjunction_schema(action, fields),
        ),
        **fields,
    )


def _disjunction_schema(action: ServiceAction, fields: dict[str, Any]) -> dict[str, Any]:
    """The declared either/or rules as ``oneOf``, for the fields this route actually has.

    A rule whose alternatives are not both in this body is left out rather than written as
    a one-sided ``oneOf``: on a route that addresses one item, the reference is the path,
    so there is no choice left to document.
    """
    present = {name.replace("_", "-") for name in fields} | set(fields)
    alternatives = [
        {"oneOf": [{"required": [name]} for name in disjunction.one_of], "description": disjunction.describes}
        for disjunction in action.disjunctions
        if set(disjunction.one_of) <= present
    ]
    if not alternatives:
        return {}
    if len(alternatives) == 1:
        return alternatives[0]
    return {"allOf": alternatives}


def _action_signature(action: ServiceAction, verbs: tuple[ActionVerb, ...]) -> Signature:
    """The signature FastAPI introspects: path params, the upsert flag when the route
    serves both PUT verbs, and the declared fields as one named multipart body -- each
    field carrying its own description, so the OpenAPI document says what every field
    means.
    """
    addressed = verbs[0].targets_existing
    params = [
        Parameter("request", Parameter.POSITIONAL_OR_KEYWORD, annotation=Request),
        Parameter("project_name", Parameter.POSITIONAL_OR_KEYWORD, annotation=ProjectNamePath),
    ]
    if action.layer is ConfigLayer.COMPONENT:
        params.append(Parameter("component_name", Parameter.POSITIONAL_OR_KEYWORD, annotation=ComponentNamePath))
    if addressed:
        params.append(
            Parameter(
                action.id_param,
                Parameter.POSITIONAL_OR_KEYWORD,
                annotation=str,
                default=FastAPIPath(..., description=f"The {action.action_id} entry this request addresses"),
            )
        )
    if ActionVerb.UPSERT in verbs and len(verbs) > 1:
        params.append(
            Parameter(
                "upsert",
                Parameter.POSITIONAL_OR_KEYWORD,
                annotation=bool,
                default=Query(
                    False,
                    description=(
                        "Write regardless of whether the id exists, replacing what is there without "
                        "asking. Off by default: an update refuses an id that is not there, and only "
                        "an explicit upsert replaces."
                    ),
                ),
            )
        )
    # The flags this action declared for these verbs, each off by default (ActionFlag).
    params += [
        Parameter(
            _param_name(flag.name),
            Parameter.POSITIONAL_OR_KEYWORD,
            annotation=bool,
            default=Query(False, alias=flag.name, description=flag.description),
        )
        for flag in action.flags_for(verbs)
    ]
    # An action that rolls out takes the same ``rollout`` flag as every other mutating
    # endpoint, with the same meaning: save now, process later.
    if action.rollout_task_type:
        params.append(Parameter("rollout", Parameter.POSITIONAL_OR_KEYWORD, annotation=RolloutQuery, default=True))
    if verbs[0].takes_fields:
        params.append(
            Parameter(
                "body",
                Parameter.POSITIONAL_OR_KEYWORD,
                annotation=_action_body_model(action, verbs),
                # File, not Form: the body carries an upload, so the route has to keep
                # promising multipart/form-data. Form would quietly move it to urlencoded.
                default=File(...),
            )
        )
    return Signature(params, return_annotation=JSONResponse)


def _action_description(action: ServiceAction, verbs: tuple[ActionVerb, ...]) -> str:
    """The OpenAPI description: what the action does, what each verb on this route
    promises about an id that already exists, which field combinations hold, and a call
    that works.
    """
    lines = [action.description, "", "Verbs on this route:"]
    lines += [
        f"- `{verb.value}`: id bestaat al -> {verb.on_existing}; id bestaat nog niet -> {verb.on_absent}"
        for verb in verbs
    ]
    if action.combinations:
        lines += ["", "Field combinations:"]
        lines += [f"- when `{c.when}`: `{'`, `'.join(c.requires)}` required" for c in action.combinations]
    if action.disjunctions and not verbs[0].targets_existing:
        lines += ["", "Exactly one of:"]
        lines += [f"- `{'` or `'.join(d.one_of)}` -- {d.describes}" for d in action.disjunctions]
    if action.rollout_task_type:
        lines += [
            "",
            "This route answers 202 with a task id: the change is written and validated in the "
            "request, and the processing that puts it on the cluster runs as a task you can "
            "follow at the Location header. A refusal (409, 422) is still the immediate answer. "
            "Pass `rollout=false` to save without processing.",
        ]
    flags = action.flags_for(verbs)
    if flags:
        lines += ["", "Flags:"]
        lines += [f"- `{flag.name}` (default false): {flag.description}" for flag in flags]
    lines += ["", "Example:", "```", action.example_for(verbs), "```"]
    return "\n".join(lines)


async def _enqueue_action_rollout(
    action: ServiceAction, verb: ActionVerb, kwargs: dict[str, Any], result: ActionResult
) -> JSONResponse:
    """Turn a written change into a followable rollout: 202 with a task id.

    The write already happened -- it is validated and committed in the request, because
    the content arrives as an upload and a file does not belong in a task payload. What
    is enqueued is the processing that puts it on the cluster, so the caller gets the
    same task id, the same ``rollout=false`` deferral and the same progress view that
    every other mutating endpoint gives, instead of a 200 that says "saved" and leaves
    the running pod on the old content.

    The handler's own body travels along, so nothing the synchronous answer said is lost.
    """
    task_type = action.rollout_task_type or ""  # never empty: only called for an action that declares one
    rollout = bool(kwargs.get("rollout", True))
    task = await create_async_task(
        request=kwargs["request"],
        task_type=task_type,
        project_name=kwargs["project_name"],
        payload={
            "project_name": kwargs["project_name"],
            "action": action.action_id,
            "verb": verb.value,
            "item_id": kwargs.get(action.id_param),
            "component": kwargs.get("component_name"),
            "rollout": rollout,
        },
    )
    task_id = str(task["task_id"])
    return JSONResponse(
        content={**build_accepted_response(task_id, task_type), **result.body},
        status_code=202,
        headers={"Location": f"/api/tasks/{task_id}"},
    )


def _make_action_endpoint(
    action: ServiceAction, verbs: tuple[ActionVerb, ...]
) -> Callable[..., Awaitable[JSONResponse]]:
    """Build the endpoint for one route: resolve the verb, validate against the service's
    own editables, then hand the values to the service's handler.
    """

    async def endpoint(**kwargs: Any) -> JSONResponse:  # noqa: ANN401  # the route arguments FastAPI injects
        verb = ActionVerb.UPSERT if (len(verbs) > 1 and kwargs.get("upsert")) else verbs[0]
        values: dict[str, Any] = {}
        uploads: dict[str, UploadedFile] = {}
        # A verb that takes no fields has no body at all (ActionVerb.takes_fields), so
        # there is nothing to read out of one and nothing to validate.
        if verb.takes_fields:
            body = kwargs["body"]
            for action_field in action.fields:
                if verb.targets_existing and _addressed_by_path(action, action_field):
                    continue
                raw = getattr(body, _param_name(action_field.name), None)
                if action_field.kind is ActionFieldKind.FILE:
                    if raw is not None:
                        # Capped by the field's own ceiling, so a file that is too large
                        # breaks off instead of reaching memory in full first, and inside the
                        # slot that bounds the concurrent uploads.
                        async with upload_slot():
                            content = await read_capped(raw, action_field.max_bytes)
                        if content is None:
                            raise HTTPException(status_code=413, detail=too_large_detail(action_field.max_bytes))
                        uploads[action_field.name] = UploadedFile(
                            filename=raw.filename or action_field.name, content=content
                        )
                    continue
                if raw is not None:
                    values[action_field.name] = raw
        # The same rules the wizard runs: the profile is the service's own shared
        # editables, and only "may this be left out" is decided by the endpoint.
        await validate_api_payload(values, action.editables_for(verb))
        values.update(uploads)

        result = await action.handler(
            ActionContext(
                project_name=kwargs["project_name"],
                verb=verb,
                values=values,
                item_id=kwargs.get(action.id_param),
                component_name=kwargs.get("component_name"),
                flags={flag.name: bool(kwargs.get(_param_name(flag.name))) for flag in action.flags_for(verbs)},
                request=kwargs["request"],
            )
        )
        if action.rollout_task_type and 200 <= result.status_code < 300:
            return await _enqueue_action_rollout(action, verb, kwargs, result)
        return JSONResponse(result.body, status_code=result.status_code)

    endpoint.__signature__ = _action_signature(action, verbs)
    endpoint.__name__ = f"{verbs[0].value}_{action.action_id}_{action.layer.value}".replace("-", "_")
    return endpoint


def _register_service_action_routes(router: APIRouter) -> None:
    """Generate the declared action routes for every service in the registry."""
    for service_type, service in SERVICES.items():
        for action in service.api_actions():
            for method, verbs in _action_routes(action):
                router.add_api_route(
                    _action_path(service_type.value, action, verbs),
                    action_marker(Action.SERVICE_READ if method == "GET" else Action.SERVICE_ACTION)(
                        validate_api_token(_make_action_endpoint(action, verbs))
                    ),
                    methods=[method],
                    tags=[service_type.value],
                    summary=f"{action.summary} ({'/'.join(v.value for v in verbs)})",
                    description=_action_description(action, verbs),
                    # An action that rolls out answers 202 on success; the refusals it
                    # can still give synchronously keep their own status codes.
                    status_code=202 if action.rollout_task_type else None,
                )


_register_service_action_routes(v2_router)


# The routes for the key/value pairs a service owns.
# ``user-env-vars`` and ``aliases`` own a plain property on a component (``user-env-vars:``,
# ``aliases:``) instead of a block in a ``services:`` list, so the generic config routes
# above, which read and write exactly that block, have nothing to address and
# ``_accepts_config_at`` skips them on purpose. These routes are the owned-property shape.
#
# The unit addressed is one entry, not the whole map: the stored form is encrypted (one
# block for the set, or one ciphertext per value), so "send me the whole thing back with
# your change in it" would mean handing every secret to the caller first. Adding,
# patching and deleting by name never has to read a value out to the client.
#
# The layers come from the service (``config_layers()``), so ``aliases`` gets component
# endpoints only. That is not an omission but the shape of the project file: the
# ``deployment-component`` object in ``opi/schemas/project_v2.json`` has
# ``additionalProperties: false`` and no ``aliases`` property, and putting one there is a
# schema version bump plus a legacy patch, deliberately not done (the alias mechanism is on
# its way out; see features/component-values-api.md).


class ServiceValuesPayload(BaseModel):
    """One or more name/value pairs to add or patch."""

    values: dict[str, str] = Field(
        ...,
        description=(
            "The values to write, keyed by name. Bulk is the only form: a map of one entry is "
            "the single case. A name must be a valid environment-variable name and a value may "
            "not contain a newline or a null byte, because these travel to the workload as "
            "KEY=value lines."
        ),
        examples=[{"DATABASE_TIMEOUT": "30", "FEATURE_X": "on"}],
    )

    @field_validator("values")
    @classmethod
    def _valid(cls, values: dict[str, str]) -> dict[str, str]:
        if not values:
            raise ValueError("Geef minstens een naam/waarde-paar op.")
        validate_values(values)
        return values


class ServiceValueKeysPayload(BaseModel):
    """The names to remove."""

    keys: list[str] = Field(
        ...,
        description="The names to remove. Every name must exist; an unknown one fails the whole request.",
        examples=[["DATABASE_TIMEOUT", "FEATURE_X"]],
    )

    @field_validator("keys")
    @classmethod
    def _valid(cls, keys: list[str]) -> list[str]:
        if not keys:
            raise ValueError("Geef minstens een naam op.")
        for key in keys:
            validate_values_key(key)
        return keys


def _values_route(layer: ConfigLayer) -> tuple[str, tuple[str, ...]]:
    """The path suffix and the path-param names for a values layer."""
    if layer is ConfigLayer.COMPONENT:
        return "/values/component/{component_name}", ("component_name",)
    if layer is ConfigLayer.DEPLOYMENT_COMPONENT:
        return "/values/deployment/{deployment_name}/component/{component_name}", (
            "deployment_name",
            "component_name",
        )
    raise ValueError(f"No values route for layer {layer!r}")


def _values_signature(
    name_params: tuple[str, ...], body_model: type | None, *, keyed: bool, rollout: bool = True
) -> Signature:
    """The signature FastAPI introspects for a values route.

    ``rollout=False`` for the read route: it changes nothing, so a rollout switch on it
    would be a promise the endpoint cannot keep.
    """
    params = [
        Parameter("request", Parameter.POSITIONAL_OR_KEYWORD, annotation=Request),
        Parameter("project_name", Parameter.POSITIONAL_OR_KEYWORD, annotation=ProjectNamePath),
    ]
    for name_param in name_params:
        annotation = DeploymentNamePath if name_param == "deployment_name" else ComponentNamePath
        params.append(Parameter(name_param, Parameter.POSITIONAL_OR_KEYWORD, annotation=annotation))
    if keyed:
        params.append(
            Parameter(
                "value_key",
                Parameter.POSITIONAL_OR_KEYWORD,
                annotation=str,
                default=FastAPIPath(..., description="The name to remove."),
            )
        )
    if body_model is not None:
        params.append(Parameter("body", Parameter.POSITIONAL_OR_KEYWORD, annotation=body_model, default=Body(...)))
    if rollout:
        params.append(Parameter("rollout", Parameter.POSITIONAL_OR_KEYWORD, annotation=RolloutQuery, default=True))
    return Signature(params, return_annotation=JSONResponse)


class ServiceValuesWrittenResponse(RolloutTail):
    """What a values write answers: whether the set moved, and the round that follows it."""

    service: str = Field(..., description="The service whose values were written")
    target: str = Field(..., description="The layer they were written on")
    component: str = Field(..., description="The component carrying them")
    deployment: str | None = Field(None, description="The deployment, on a deployment-component layer")
    operation: str = Field(..., description="The operation that was applied")
    changed: bool = Field(..., description="Whether the stored set really changed")


async def _write_component_values(
    request: Request,
    project_name: str,
    service_name: str,
    layer: ConfigLayer,
    operation: ValuesOperation,
    *,
    component_name: str,
    deployment_name: str | None = None,
    values: dict[str, str] | None = None,
    keys: list[str] | None = None,
    rollout: bool = True,
) -> JSONResponse:
    """Check what can be checked now, then write through the engine.

    A component that is not there is a 404 here rather than a task that fails later: the
    caller asked about a thing that does not exist, and that is an answer this request can
    give. The merge runs on a fresh read, so the same absence is caught again there.

    Writing the values of a component that stands on production asks for a fresh second
    factor, weighed off the difference in ``save_requires_step_up`` and answered as the same
    403 problem detail a route gate gives (plan RC-530, B6).
    """
    logger.info("V2 %s '%s' values at %s in project: %s", operation.value, service_name, layer.value, project_name)
    if not validate_project_name(project_name):
        raise HTTPException(status_code=400, detail="Invalid project name format.")
    project = get_project_store().get(project_name)
    if not project or not project.data:
        raise HTTPException(status_code=404, detail=f"Project '{project_name}' not found")
    if locate_values_node(project.data, layer, component_name, deployment_name) is None:
        where = f"component '{component_name}'" + (f" in deployment '{deployment_name}'" if deployment_name else "")
        raise HTTPException(status_code=404, detail=f"No {where} in project '{project_name}'")

    change = ComponentValuesChange(
        project_name=project_name,
        service_name=service_name,
        layer=layer,
        operation=operation,
        component_name=component_name,
        deployment_name=deployment_name,
        values=values,
        keys=keys,
        rollout=rollout,
    )
    outcome = ValuesWriteOutcome()
    try:
        result = await edit_project_file(request, project_name, values_entrance(change, outcome=outcome), {})
    except ValueNameExistsError as error:
        # A name that is already there is a conflict with the current set, not a malformed
        # request, so the caller can see from the code that PATCH is the way in.
        raise HTTPException(status_code=409, detail={"detail": str(error), "existing": error.names}) from error
    except ValueNameUnknownError as error:
        raise HTTPException(status_code=404, detail={"detail": str(error), "unknown": error.names}) from error
    except ComponentValuesError as error:
        # Never the exception of a failed write itself: that one can carry a decrypted value.
        raise HTTPException(status_code=422, detail=str(error)) from error

    task_id = await rollout_of(request, project_name, result, rollout=rollout, changed=outcome.changed)
    answer = ServiceValuesWrittenResponse(
        service=service_name,
        target=layer.value,
        component=component_name,
        deployment=deployment_name,
        operation=operation.value,
        changed=outcome.changed,
    )
    return written_response(answer, task_id)


def _make_values_endpoint(
    service_name: str,
    layer: ConfigLayer,
    operation: ValuesOperation,
    *,
    keyed: bool = False,
) -> Callable[..., Awaitable[JSONResponse]]:
    """Build one values endpoint: the operation is fixed, the payload shape follows it."""

    async def endpoint(**kwargs: Any) -> JSONResponse:  # noqa: ANN401  # the route arguments FastAPI injects
        body = kwargs.get("body")
        keys: list[str] | None = None
        if operation in (ValuesOperation.ADD, ValuesOperation.PATCH):
            try:
                check_values_storable(service_name, body.values)
            except ComponentValuesError as error:
                raise HTTPException(status_code=422, detail=str(error)) from error
        if operation is ValuesOperation.DELETE:
            keys = [kwargs["value_key"]] if keyed else list(body.keys)
            if keyed:
                # A name in the PATH gets no pydantic validation, so it is checked here
                # and turned into the same 422 a name in a body would produce, instead of
                # the 500 an escaping ComponentValuesError would be.
                try:
                    validate_values_key(keys[0])
                except ComponentValuesError as error:
                    raise HTTPException(status_code=422, detail=str(error)) from error
        return await _write_component_values(
            kwargs["request"],
            kwargs["project_name"],
            service_name,
            layer,
            operation,
            component_name=kwargs["component_name"],
            deployment_name=kwargs.get("deployment_name"),
            values=body.values if operation in (ValuesOperation.ADD, ValuesOperation.PATCH) else None,
            keys=keys,
            rollout=kwargs.get("rollout", True),
        )

    name_params = _values_route(layer)[1]
    body_model: type | None = None
    if operation in (ValuesOperation.ADD, ValuesOperation.PATCH):
        body_model = ServiceValuesPayload
    elif operation is ValuesOperation.DELETE and not keyed:
        body_model = ServiceValueKeysPayload
    endpoint.__signature__ = _values_signature(name_params, body_model, keyed=keyed)
    suffix = "one" if keyed else "many"
    endpoint.__name__ = (
        f"{operation.value}_{'' if operation is not ValuesOperation.DELETE else suffix + '_'}"
        f"{service_name}_values_{layer.value}"
    ).replace("-", "_")
    return endpoint


class ServiceValuesRead(BaseModel):
    """The values stored at one layer, as far as they may be shown."""

    service: str = Field(..., description="Service identifier, as used in the values endpoints.")
    target: ConfigLayer = Field(..., description="The layer these values sit on.")
    component: str = Field(..., description="The component carrying them.")
    deployment: str | None = Field(default=None, description="The deployment, for a deployment-component layer.")
    values: dict[str, str] = Field(
        ...,
        description=(
            "Name -> value, in the same shape a POST to this path writes. **The values of "
            "`user-env-vars` are never returned, because they can hold secrets; every one of "
            "them comes back as '***'. You can set and change them, you cannot read them back, "
            "and there is no flag or option that lifts that.** The names are what makes the map "
            "readable, and they are what this endpoint is for. `aliases` is the exception and "
            "the reason is in the values: an alias is a reference to a platform variable "
            "(`$DATABASE_SERVER_HOST`), so the value IS the coupling and is no secret at all -- "
            "masking it would hide exactly what the reader asked about."
        ),
        examples=[{"POSTGRES_HOST": "$DATABASE_SERVER_HOST"}],
    )


def _make_values_read_endpoint(
    service_name: str, service: Service, layer: ConfigLayer, owned_property: str
) -> Callable[..., Awaitable[JSONResponse]]:
    """Build the GET that reads back what the writes on this path put there.

    Synchronous: it reads the project file, so there is nothing to enqueue. Which values may
    be shown is the owning service's call (``owned_value_is_secret``), asked per value on the
    decrypted map, because everything in the file is encrypted and the stored form cannot
    tell a secret from a reference.

    **The request never gets a say in that, and that is the point.** An env-var value can
    hold a secret, so it is masked, full stop -- no query parameter, no body flag, no
    per-value marking. A read path is exactly as easy to reach for an automated client
    that has been talked into asking for one as it is for the person who owns the
    project, and being unable to check a value you just wrote is the price of that. If
    you are here to add an exception, read ``Service.owned_value_is_secret`` first: the
    trade was made there, deliberately, and this endpoint is only the place it shows.
    """

    async def endpoint(**kwargs: Any) -> JSONResponse:  # noqa: ANN401  # the route arguments FastAPI injects
        project_name: str = kwargs["project_name"]
        component_name: str = kwargs["component_name"]
        deployment_name: str | None = kwargs.get("deployment_name")
        if not validate_project_name(project_name):
            raise HTTPException(status_code=400, detail="Invalid project name format.")
        project = get_project_store().get(project_name)
        if not project or not project.data:
            raise HTTPException(status_code=404, detail=f"Project '{project_name}' not found")
        node = locate_values_node(project.data, layer, component_name, deployment_name)
        if node is None:
            where = f"component '{component_name}'" + (f" in deployment '{deployment_name}'" if deployment_name else "")
            raise HTTPException(status_code=404, detail=f"No {where} in project '{project_name}'")
        try:
            stored = decode_values(node.get(owned_property), project.data)
        except ComponentValuesError as error:
            # Stored values that will not decrypt or parse. Not "none set": saying so is
            # the difference between an empty map and one nobody can read.
            raise HTTPException(status_code=422, detail=str(error)) from error
        return JSONResponse(
            ServiceValuesRead(
                service=service_name,
                target=layer,
                component=component_name,
                deployment=deployment_name,
                values={
                    key: (REDACTED_VALUE if service.owned_value_is_secret(key, value) else value)
                    for key, value in sorted(stored.items())
                },
            ).model_dump(mode="json")
        )

    endpoint.__signature__ = _values_signature(_values_route(layer)[1], None, keyed=False, rollout=False)
    endpoint.__name__ = f"get_{service_name}_values_{layer.value}".replace("-", "_")
    return endpoint


def _values_read_description(service_name: str, layer: ConfigLayer) -> str:
    """What a values read gives back, and what it deliberately does not."""
    secrets = (
        "**The values of `user-env-vars` are never returned, because they can hold secrets. You "
        "can set and change them through this path; you cannot read them back.** Every one of "
        "them comes back as `***`, there is no flag, option or per-value exception that lifts "
        "that, and asking again does not change the answer. The names always come back, and "
        "they are what makes this endpoint useful: which variables a component has, and whether "
        "the one you just wrote is there.\n\n"
        "`aliases` does return its values, and the difference is in what those values are: an "
        "alias is a reference to a platform variable (`$DATABASE_SERVER_HOST`), so the value IS "
        "the coupling and holds no secret -- masking it would hide the one thing a reader is "
        "checking. An alias value that is not a reference is masked all the same. The owning "
        "service decides, per value; the answer is never negotiable from the request."
    )
    return "\n".join(
        [
            f"Read the `{service_name}` values on {_VALUES_PLACE[layer]}, as they stand in the "
            "project's YAML file in `zad-projects`.",
            "",
            secrets,
            "",
            "Synchronous: this reads the project file, so the answer is the answer -- no task, "
            "no polling. It describes the FILE, which after a write with `rollout=false` is not "
            "yet what runs on the cluster.",
            "",
            "A component (or deployment) that does not exist is a 404. Values that are stored "
            "but cannot be decrypted are a 422, because that is not the same as having none.",
        ]
    )


#: Where the values land, per layer, in the caller's terms.
_VALUES_PLACE = {
    ConfigLayer.COMPONENT: "component `{component_name}`",
    ConfigLayer.DEPLOYMENT_COMPONENT: "component `{component_name}` inside deployment `{deployment_name}`",
}

#: What each operation promises about a name that is or is not already there.
_VALUES_RULE = {
    ValuesOperation.ADD: (
        "A name that is already there fails the whole request with a 409, naming it in "
        "`existing`; use PATCH to change one."
    ),
    ValuesOperation.PATCH: (
        "A name that is not there fails the whole request with a 404, naming it in `unknown`; use POST to add one."
    ),
    ValuesOperation.DELETE: ("A name that is not there fails the whole request with a 404, naming it in `unknown`."),
    ValuesOperation.CLEAR: "Removes every value at this layer. Nothing stored is still a success.",
}


def _values_description(service_name: str, layer: ConfigLayer, operation: ValuesOperation) -> str:
    """What a values write does, beyond what its summary already says."""
    stored = "The whole set is stored as ONE AGE-encrypted block of `KEY=value` lines"
    fidelity = [
        "A value that would not read back byte for byte is refused with a 422 rather than "
        "stored: decryption strips leading and trailing whitespace, and reading the `KEY=value` "
        "line back also removes a single pair of surrounding quotes. Send the value as the "
        "workload should receive it, without those edge characters.",
        "",
    ]
    return "\n".join(
        [
            f"Change the `{service_name}` values on {_VALUES_PLACE[layer]}, in the project's YAML "
            "file in `zad-projects`.",
            "",
            _VALUES_RULE[operation],
            "",
            f"{stored}, so every change is a decrypt -> change -> re-encrypt of what is stored. "
            "This response never carries a value back; what a later GET may show is decided per "
            "value (see that endpoint).",
            "",
            *fidelity,
            "A request that leaves the stored values exactly as they were commits nothing and rolls "
            "nothing out (`changed: false` in the body). Otherwise the change is rolled out: the "
            "project is processed again, manifests are regenerated and ArgoCD applies them.",
            "",
            "The write happens in this request, so a refusal is a 4xx right away. What is left is "
            "the rollout: 202 with its `task_id`, to poll at `/api/tasks/{task_id}`.",
        ]
    )


#: OpenAPI responses shared by every values route.
_VALUES_RESPONSES: dict[int | str, dict[str, Any]] = {
    202: {"model": ServiceValuesWrittenResponse, "description": "Written; the rollout is queued"},
}

_VALUES_EXISTS_RESPONSE: dict[int | str, dict[str, Any]] = {
    409: {
        "description": "A name is already there; `detail.existing` names them",
        "content": {
            "application/json": {"example": {"detail": {"detail": "Bestaat al: TOKEN.", "existing": ["TOKEN"]}}}
        },
    }
}
_VALUES_UNKNOWN_RESPONSE: dict[int | str, dict[str, Any]] = {
    404: {
        "description": "A name is not there; `detail.unknown` names them",
        "content": {
            "application/json": {
                "example": {"detail": {"detail": "Onbekende naam/namen: TOKEN.", "unknown": ["TOKEN"]}}
            }
        },
    }
}

#: What a refusal on a name looks like, per operation: only ADD can meet one that is
#: already there, and only PATCH and DELETE one that is not.
_VALUES_NAME_RESPONSES: dict[ValuesOperation, dict[int | str, dict[str, Any]]] = {
    ValuesOperation.ADD: _VALUES_EXISTS_RESPONSE,
    ValuesOperation.PATCH: _VALUES_UNKNOWN_RESPONSE,
    ValuesOperation.DELETE: _VALUES_UNKNOWN_RESPONSE,
}


def _register_service_values_routes(router: APIRouter) -> None:
    """Generate the owned key/value routes for every service that owns a values map.

    Registry-driven like the config routes: a service that starts owning a values map
    gets its endpoints by declaring ``owned_values_map``, and only for the layers it
    already declares -- so a layer the project schema has no place for cannot get a route.
    """
    for service_type, service in SERVICES.items():
        owned_property = service.owned_property
        if not service.owned_values_map or owned_property is None:
            continue
        service_name = service_type.value
        for layer in _values_targets(service):
            suffix, _ = _values_route(layer)
            path = f"/projects/{{project_name}}/services/{service_name}{suffix}"
            routes = [
                (path, "POST", ValuesOperation.ADD, False, f"Add {service_name} values ({layer.value})"),
                (path, "PATCH", ValuesOperation.PATCH, False, f"Change {service_name} values ({layer.value})"),
                (path, "DELETE", ValuesOperation.CLEAR, False, f"Clear all {service_name} values ({layer.value})"),
                (
                    f"{path}/{{value_key}}",
                    "DELETE",
                    ValuesOperation.DELETE,
                    True,
                    f"Remove one {service_name} value ({layer.value})",
                ),
                (
                    f"{path}/:delete",
                    "POST",
                    ValuesOperation.DELETE,
                    False,
                    f"Remove {service_name} values ({layer.value})",
                ),
            ]
            for route_path, method, operation, keyed, summary in routes:
                router.add_api_route(
                    route_path,
                    action_marker(Action.SERVICE_WRITE_VALUES)(
                        validate_api_token(_make_values_endpoint(service_name, layer, operation, keyed=keyed))
                    ),
                    methods=[method],
                    tags=[service_name],
                    status_code=202,
                    responses=_VALUES_RESPONSES | _VALUES_NAME_RESPONSES.get(operation, {}),
                    summary=summary,
                    description=_values_description(service_name, layer, operation),
                )

            # The read side of the same path. Without it the values written here could not
            # be checked at all: the generic config reader has
            # nothing to report for a service that owns a plain property, so a client
            # could see THAT a component had variables and never which.
            router.add_api_route(
                path,
                action_marker(Action.SERVICE_READ)(
                    validate_api_token(_make_values_read_endpoint(service_name, service, layer, owned_property))
                ),
                methods=["GET"],
                tags=[service_name],
                response_model=ServiceValuesRead,
                summary=f"Read {service_name} values ({layer.value})",
                description=_values_read_description(service_name, layer),
            )


_register_service_values_routes(v2_router)
