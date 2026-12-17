"""The endpoints for cleanup, reconciliation and maintenance of the platform itself.

Every route here wants the bearer token of a platform admin, and every route that CHANGES
something also wants a fresh code in a fresh step-up (``POST /api/v2/step-up``); see
``features/platformbeheer-via-de-api.md``.
"""

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from opi.core.authz.actions import Action, action
from opi.core.config import settings
from opi.http.auth.auth_decorators import requires_step_up
from opi.http.auth.step_up_conditions import always_requires_step_up
from opi.http.auth.user_token_auth import validate_platform_admin_token
from opi.http.task_helpers import get_task_service
from opi.services.marked_for_deletion_service import MarkedForDeletionService
from opi.services.project_reprocess import queue_reprocess_of_every_project
from opi.services.project_store import get_project_store
from opi.services.routing_readiness import (
    RoutingEntrypointMissingError,
    RoutingEntrypointUnknownError,
    verify_routing_entrypoint,
)
from opi.services.step_up import StepUpAction

logger = logging.getLogger(__name__)

admin_router: APIRouter = APIRouter(
    prefix="/api/v2/admin",
    tags=["admin"],
    responses={
        401: {"description": "Unauthorized - no valid Authorization: Bearer token"},
        403: {"description": "Forbidden - the caller is not a platform admin"},
        500: {"description": "Internal server error"},
    },
    default_response_class=JSONResponse,
)


def _get_marked_for_deletion_service() -> MarkedForDeletionService:
    return MarkedForDeletionService()


@admin_router.get("/marked-for-deletion")
@action(Action.PLATFORM_CLEANUP)
@validate_platform_admin_token
async def list_marked_for_deletion(
    request: Request,
    project_name: str | None = Query(None, description="Filter by project name"),
) -> JSONResponse:
    """List resources marked for deletion.

    Returns all resources currently in the marked_for_deletion table.
    Optionally filter by project_name to see marks for a specific project
    (works even if the project no longer exists).

    Example:
        curl -X GET "http://localhost:9595/api/v2/admin/marked-for-deletion?project_name=my-project" \\
          -H "Authorization: Bearer $ZAD_TOKEN"
    """
    service = _get_marked_for_deletion_service()

    if project_name:
        marks = await service.get_marks_for_project(project_name)
    else:
        marks = await service.get_all_marks()

    return JSONResponse(
        content={
            "marks": marks,
            "total": len(marks),
            "filter": {"project_name": project_name},
        },
        status_code=200,
    )


@admin_router.post("/cleanup/trigger")
@action(Action.PLATFORM_CLEANUP)
@validate_platform_admin_token
@requires_step_up(always_requires_step_up, action=StepUpAction.CLEANUP_START)
async def trigger_cleanup(
    request: Request,
    project_name: str = Query(..., description="Project name to clean up (required)"),
    dry_run: bool = Query(True, description="Preview actions without executing (default: true)"),
    grace_period_days: int | None = Query(None, description="Override grace period in days"),
) -> JSONResponse:
    """Trigger cleanup of expired marked resources for a specific project.

    Purges resources that are marked for deletion AND past the grace period.
    Uses project_name from the marked_for_deletion table, so this works even
    if the project no longer exists in the system.

    IMPORTANT: dry_run defaults to true. Set dry_run=false to actually purge resources.

    Example:
        curl -X POST "http://localhost:9595/api/v2/admin/cleanup/trigger?project_name=my-project&dry_run=false" \\
          -H "Authorization: Bearer $ZAD_TOKEN"
    """
    from opi.jobs.reconciliation import cleanup_project

    results = await cleanup_project(
        project_name=project_name,
        grace_period_days=grace_period_days,
        dry_run=dry_run,
    )

    if not results["purged"] and not results["errors"]:
        results["message"] = f"No expired marks found for project '{project_name}'"

    return JSONResponse(content=results, status_code=200)


@admin_router.post("/reconciliation/trigger")
@action(Action.PLATFORM_RECONCILE)
@validate_platform_admin_token
@requires_step_up(always_requires_step_up, action=StepUpAction.RECONCILIATION_START)
async def trigger_reconciliation(
    request: Request,
    dry_run: bool = Query(True, description="Preview actions without executing (default: true)"),
    grace_period_days: int | None = Query(None, description="Override grace period in days"),
) -> JSONResponse:
    """Trigger a full reconciliation run.

    Reconciliation performs three operations:
    1. Unmarks resources that reappeared in project YAMLs (git revert recovery).
    2. Purges resources that are marked AND past the grace period.
    3. Asks again for a delete that failed on a platform outage (``requeued_deletes``).

    Uses all currently loaded project YAML definitions as the source of truth.

    IMPORTANT: dry_run defaults to true. Set dry_run=false to actually purge resources.

    Example:
        curl -X POST "http://localhost:9595/api/v2/admin/reconciliation/trigger?dry_run=false" \\
          -H "Authorization: Bearer $ZAD_TOKEN"
    """
    from opi.jobs.failed_deletes import requeue_failed_deletes
    from opi.jobs.reconciliation import reconcile
    from opi.services.tasks.async_task_service import AsyncTaskService

    all_projects = get_project_store().get_all()
    project_yamls: list[dict[str, Any]] = [p.data for p in all_projects if p.data]

    requeued = await requeue_failed_deletes(AsyncTaskService(cluster=settings.CLUSTER_MANAGER), dry_run=dry_run)
    results = await reconcile(
        project_yamls=project_yamls,
        grace_period_days=grace_period_days,
        dry_run=dry_run,
    )

    return JSONResponse(
        content={
            "message": "Reconciliation completed",
            "projects_evaluated": len(project_yamls),
            "dry_run": dry_run,
            "grace_period_days": grace_period_days or settings.DELETION_GRACE_PERIOD_DAYS,
            "requeued_deletes": requeued,
            **results,
        },
        status_code=200,
    )


@admin_router.delete("/marked-for-deletion/{mark_id}")
@action(Action.PLATFORM_CLEANUP)
@validate_platform_admin_token
@requires_step_up(always_requires_step_up, action=StepUpAction.MARKING_REVOKE)
async def delete_mark(
    request: Request,
    mark_id: str,
) -> JSONResponse:
    """Remove a specific deletion mark without purging the resource.

    Use this to manually cancel the scheduled deletion of a resource.
    The resource itself is NOT deleted - only the mark is removed.

    Example:
        curl -X DELETE "http://localhost:9595/api/v2/admin/marked-for-deletion/some-uuid" \\
          -H "Authorization: Bearer $ZAD_TOKEN"
    """
    service = _get_marked_for_deletion_service()

    deleted = await service.delete_mark(mark_id)
    if not deleted:
        raise HTTPException(
            status_code=404,
            detail=f"Mark '{mark_id}' not found",
        )

    return JSONResponse(
        content={"message": f"Mark '{mark_id}' removed successfully"},
        status_code=200,
    )


@admin_router.get("/orphans/report")
@action(Action.PLATFORM_CLEANUP)
@validate_platform_admin_token
async def orphan_sweep_report(request: Request) -> JSONResponse:
    """Run the read-only service-orphan sweep and return the report.

    Inventories PostgreSQL databases, Keycloak realms/clients and MinIO
    buckets, classified against the live project files. Performs ZERO
    mutations. Deletion requires POST /orphans/confirm with an explicit
    item list, followed by the normal grace-period purge.

    Example:
        curl -X GET "http://localhost:9595/api/v2/admin/orphans/report" \\
          -H "Authorization: Bearer $ZAD_TOKEN"
    """
    from opi.jobs.service_orphan_sweep import sweep

    all_projects = get_project_store().get_all()
    project_yamls: list[dict[str, Any]] = [p.data for p in all_projects if p.data]

    report = await sweep(project_yamls, cluster=settings.CLUSTER_MANAGER)
    return JSONResponse(content=report, status_code=200)


def _index_sweep_report(report: dict[str, Any]) -> dict[tuple, dict[str, Any]]:
    """The entries of a fresh sweep report by ``(type, name[, realm])``, as confirm looks them up."""
    candidates: dict[tuple, dict[str, Any]] = {}
    for entry in report["databases"]:
        candidates[("postgresql_database", entry["name"])] = entry
        candidates[("postgresql_user", entry["name"])] = entry
    for entry in report["postgresql_roles"]:
        candidates[("postgresql_user", entry["name"])] = entry
    for entry in report["minio_buckets"]:
        candidates[("minio_bucket", entry["name"])] = entry
    for entry in report["keycloak_clients"]:
        candidates[("keycloak_client", entry["client_id"], entry["realm"])] = entry
    for entry in report["keycloak_realms"]:
        candidates[("keycloak_realm", entry["name"])] = entry
    for entry in report["argocd_applications"]:
        candidates[("argocd_application", entry["name"])] = entry
    return candidates


def _confirm_mark_fields(itype: str, item: dict[str, Any], entry: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """The project name and the metadata one confirmed orphan is marked with.

    The realm purge derives the admin and platform-client names from project and cluster, and
    the Application purge needs the project whose argo folder holds the file, so for those
    two the project name the sweep read travels with the mark. ``readonly_of`` travels along
    because the purge orders a read-only role after its owner.
    """
    metadata: dict[str, Any] = {"confirmed_via": "orphans/confirm", "sweep_reason": entry["reason"]}
    if entry.get("readonly_of"):
        # The purge orders a read-only role after its owner.
        metadata["readonly_of"] = entry["readonly_of"]
    if itype == "keycloak_client":
        metadata["realm"] = item.get("realm", "")
    if itype == "argocd_application":
        metadata["path"] = entry["path"]
    if entry.get("readonly_of"):
        metadata["readonly_of"] = entry["readonly_of"]
    if itype in ("keycloak_realm", "argocd_application"):
        return entry.get("project", ""), metadata
    return item.get("project_name", ""), metadata


@admin_router.post("/orphans/confirm")
@action(Action.PLATFORM_CLEANUP)
@validate_platform_admin_token
@requires_step_up(always_requires_step_up, action=StepUpAction.ORPHANS_CONFIRM)
async def confirm_orphans(request: Request) -> JSONResponse:
    """Mark confirmed orphan candidates for grace-period deletion.

    Body: {"items": [{"type": "...", "name": "...", "realm": "..."}]}
    with type one of postgresql_database, postgresql_user, minio_bucket,
    keycloak_client (keycloak_client requires "realm"), keycloak_realm or
    argocd_application.

    Safety: the sweep is re-run server-side and each submitted item must
    still be classified ``orphan_candidate`` in the fresh report. Items
    that are expected, system, in_use_anomaly or unknown are rejected.
    Accepted items are marked in marked_for_deletion; actual deletion
    happens via the normal reconciliation purge after the grace period.

    Example:
        curl -X POST "http://localhost:9595/api/v2/admin/orphans/confirm" \\
          -H "Authorization: Bearer $ZAD_TOKEN" \\
          -H "Content-Type: application/json" \\
          -d '{"items": [{"type": "postgresql_database", "name": "regel_k4c_pr104"}]}'
    """
    from opi.jobs.service_orphan_sweep import CONFIRMABLE, sweep

    body = await request.json()
    items = body.get("items")
    if not isinstance(items, list) or not items:
        raise HTTPException(status_code=400, detail="Body must contain a non-empty 'items' list")

    all_projects = get_project_store().get_all()
    project_yamls: list[dict[str, Any]] = [p.data for p in all_projects if p.data]
    cluster = settings.CLUSTER_MANAGER

    report = await sweep(project_yamls, cluster=cluster)

    candidates = _index_sweep_report(report)

    service = _get_marked_for_deletion_service()
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    for item in items:
        itype = item.get("type", "")
        name = item.get("name", "")
        realm = item.get("realm", "")
        key = ("keycloak_client", name, realm) if itype == "keycloak_client" else (itype, name)

        entry = candidates.get(key)
        if entry is None:
            rejected.append({**item, "reason": "not present in the current sweep report"})
            continue
        if entry["classification"] != CONFIRMABLE:
            rejected.append(
                {**item, "reason": f"classified '{entry['classification']}' - only orphan_candidate is confirmable"}
            )
            continue

        project_name, metadata = _confirm_mark_fields(itype, item, entry)
        await service.mark_resource(
            resource_type=itype,
            resource_name=name,
            project_name=project_name,
            deployment_name=item.get("deployment_name", ""),
            cluster=cluster,
            metadata=metadata,
        )
        accepted.append(item)

    return JSONResponse(
        content={
            "message": f"{len(accepted)} item(s) marked for deletion, {len(rejected)} rejected",
            "grace_period_days": settings.DELETION_GRACE_PERIOD_DAYS,
            "accepted": accepted,
            "rejected": rejected,
        },
        status_code=200,
    )


@admin_router.post("/projects/:reconcile")
@action(Action.PLATFORM_RECONCILE)
@validate_platform_admin_token
@requires_step_up(always_requires_step_up, action=StepUpAction.PROJECTS_RELOAD)
async def reconcile_projects(request: Request) -> JSONResponse:
    """Pull the projects repo into the store now, instead of waiting for the poll.

    The store re-reads ``zad-projects`` on a timer, so a file committed to that repo by
    something other than ZAD (an import, a hand edit, another cluster) is invisible
    until the next tick. Anything asking for it before then gets "project not found".
    This endpoint does that read on demand.

    It is the same operation the poll performs, so it is safe to call at any time and a
    no-op when nothing changed (one ``ls-remote``, no object transfer).

    Example:
        curl -X POST "http://localhost:9595/api/v2/admin/projects/:reconcile" \\
          -H "Authorization: Bearer $ZAD_TOKEN"
    """
    store = get_project_store()

    head_before = store.cache_head()
    await store.reconcile()
    head_after = store.cache_head()

    logger.info(f"Admin reconcile of the projects repo: {head_before} -> {head_after}")
    return JSONResponse(
        content={
            "message": "Projects repository reconciled",
            "head_before": head_before,
            "head_after": head_after,
            "changed": head_before != head_after,
        },
        status_code=200,
    )


@admin_router.post("/projects/:reprocess-all")
@action(Action.PLATFORM_RECONCILE)
@validate_platform_admin_token
@requires_step_up(always_requires_step_up, action=StepUpAction.PROJECTS_REPROCESS_ALL)
async def reprocess_all_projects(request: Request) -> JSONResponse:
    """Queue a reprocess for every project of this cluster, one at a time.

    What a switch of the routing API needs: every deployment is rendered again, so the
    publication of the new API is written and the files of the old one disappear from git,
    after which ArgoCD prunes their resources.

    Refuses before queueing anything when the entrypoint the cluster renders for is not
    there (409), and when that cannot be determined (503). Otherwise one call could point
    every project at an ingress that does not exist.

    Example:
        curl -X POST "http://localhost:9595/api/v2/admin/projects/:reprocess-all" \\
          -H "Authorization: Bearer $ZAD_TOKEN"
    """
    try:
        entrypoint = await verify_routing_entrypoint(settings.CLUSTER_MANAGER)
    except RoutingEntrypointMissingError as missing:
        raise HTTPException(status_code=409, detail=str(missing)) from missing
    except RoutingEntrypointUnknownError as unknown:
        # A 5xx carries no exception text: it comes from the infrastructure, and the caller
        # has no business knowing that layer. The reason is in the log.
        logger.warning(f"Could not determine the entrypoint of '{settings.CLUSTER_MANAGER}': {unknown}")
        raise HTTPException(
            status_code=503,
            detail="De ingang van dit cluster kon niet worden vastgesteld. Probeer het over een minuut opnieuw.",
        ) from unknown

    task_ids = await queue_reprocess_of_every_project(get_task_service(request), settings.CLUSTER_MANAGER)
    logger.info(f"Admin reprocess-all used entrypoint: {entrypoint}")
    return JSONResponse(
        content={
            "message": f"{len(task_ids)} project(s) scheduled for reprocessing",
            "entrypoint": entrypoint,
            "scheduled": len(task_ids),
            "tasks": task_ids,
        },
        status_code=202,
    )
