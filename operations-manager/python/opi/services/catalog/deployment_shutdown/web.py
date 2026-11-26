"""The UI routes behind the off/on toggle: the reason dialog and the two transitions.

Mounted through ``Service.web_routers``, so the buttons and the routes they target travel
with the service. Everything here is session-authenticated and behind
``Action.DEPLOYMENT_WRITE`` on the deployment in the URL, which is the same right the
actions block itself asks for.

Both transitions commit to git and reprocess, so they answer with the shared progress
fragment rather than holding the POST open; the modal swaps that fragment in.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from opi.core.actor import get_actor
from opi.core.authz.actions import Action, action
from opi.http.auth.auth_decorators import requires_sso
from opi.http.render.lotc_switch import render
from opi.http.task_progress import create_task_and_render_progress
from opi.services.catalog.deployment_shutdown.state import (
    MAX_REASON_LENGTH,
    ShutdownReasonError,
    is_shut_down,
    read,
    validate_reason,
)
from opi.services.project import Project
from opi.services.project_store import get_project_store
from opi.services.tasks import progress_steps

logger = logging.getLogger(__name__)

shutdown_web_router = APIRouter(prefix="/projects", tags=["deployment-shutdown"])

_MODAL_TEMPLATE = "deployment_shutdown/_shutdown-modal.html.j2"


def _deployment_or_404(project_name: str, deployment_name: str) -> dict:
    """The project's data, with a 404 for an unknown project or deployment."""
    project = get_project_store().get(project_name)
    if not project:
        raise HTTPException(status_code=404, detail="Project niet gevonden")
    project_data = project.data or {}
    if Project(project_data).find("deployments", name=deployment_name) is None:
        raise HTTPException(status_code=404, detail=f"Deployment '{deployment_name}' niet gevonden in {project_name}")
    return project_data


def _render_modal(
    request: Request,
    project_name: str,
    deployment_name: str,
    *,
    reason: str = "",
    error: str | None = None,
) -> HTMLResponse:
    return render(
        request,
        template=_MODAL_TEMPLATE,
        context={
            "request": request,
            "project_name": project_name,
            "deployment_name": deployment_name,
            "reason": reason,
            "error": error,
            "max_reason_length": MAX_REASON_LENGTH,
        },
    )


@shutdown_web_router.get("/{project_name}/deployments/{deployment_name}/shutdown/modal", response_class=HTMLResponse)
@action(Action.DEPLOYMENT_WRITE)
@requires_sso
async def shutdown_modal(request: Request, project_name: str, deployment_name: str) -> HTMLResponse:
    """The dialog that asks for the reason, loaded when the user opens it."""
    project_data = _deployment_or_404(project_name, deployment_name)
    if is_shut_down(project_data, deployment_name):
        shutdown = read(project_data, deployment_name)
        return _render_modal(
            request,
            project_name,
            deployment_name,
            error=f"Deze deployment staat al uit. Reden: {(shutdown.reason if shutdown else '')}",
        )
    return _render_modal(request, project_name, deployment_name)


@shutdown_web_router.post("/{project_name}/deployments/{deployment_name}/shutdown", response_class=HTMLResponse)
@action(Action.DEPLOYMENT_WRITE)
@requires_sso
async def shutdown_deployment_web(request: Request, project_name: str, deployment_name: str) -> HTMLResponse:
    """Switch the deployment off, with the reason from the dialog.

    A missing or over-long reason re-renders the dialog with the message on the field, the
    normal form-validation pattern here; the task only starts on a reason that holds.
    """
    _deployment_or_404(project_name, deployment_name)
    # The server's own view of who is acting, never a value out of the request body.
    by = str(get_actor())

    form = await request.form()
    raw_reason = str(form.get("reason", ""))
    try:
        reason = validate_reason(raw_reason)
    except ShutdownReasonError as exc:
        return _render_modal(request, project_name, deployment_name, reason=raw_reason, error=str(exc))

    logger.info("Web shutdown for '%s/%s' by %s", project_name, deployment_name, by)
    return await create_task_and_render_progress(
        request=request,
        project_name=project_name,
        deployment_name=deployment_name,
        task_type="shutdown_deployment",
        payload={
            "project_name": project_name,
            "deployment_name": deployment_name,
            "direction": "shut-down",
            "reason": reason,
            "by": by,
        },
        current_step=progress_steps.SHUTDOWN_HEADING,
        success_message=progress_steps.SHUTDOWN_DONE,
    )


@shutdown_web_router.post("/{project_name}/deployments/{deployment_name}/start", response_class=HTMLResponse)
@action(Action.DEPLOYMENT_WRITE)
@requires_sso
async def start_deployment_web(request: Request, project_name: str, deployment_name: str) -> HTMLResponse:
    """Switch the deployment back on. The other half of the toggle, same right."""
    _deployment_or_404(project_name, deployment_name)

    logger.info("Web start for '%s/%s' by %s", project_name, deployment_name, get_actor())
    return await create_task_and_render_progress(
        request=request,
        project_name=project_name,
        deployment_name=deployment_name,
        task_type="start_deployment",
        payload={"project_name": project_name, "deployment_name": deployment_name, "direction": "start"},
        current_step=progress_steps.START_HEADING,
        success_message=progress_steps.START_DONE,
    )
