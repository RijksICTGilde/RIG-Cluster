"""Web endpoint for deleting a project file attachment.

The catalog (id -> {filename, content}) lives under a project-level ``attachments`` service
entry; new uploads run through the wizard staging flow (router_wizard_attachments).
"""

import logging

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from opi.core.authz.actions import Action, action
from opi.http.attachment_edit import (
    AttachmentOutcome,
    remove_attachment_entrance,
    remove_attachment_refusal,
)
from opi.http.auth.auth_decorators import requires_sso
from opi.http.auth.authz import authorized_project
from opi.http.auth.request_authority import RequestAuthority
from opi.http.project_edit import portal_save_refusal, run_entrance
from opi.http.task_progress import create_task_and_render_progress
from opi.manager.project.errors import ProjectChangeError
from opi.services.project_file_handler import extract_attachment_catalog
from opi.services.project_schema import ProjectIntegrityError, ProjectSchemaError
from opi.services.project_store import ConflictError

logger = logging.getLogger(__name__)

attachments_router = APIRouter(prefix="/projects", tags=["attachments"])


@attachments_router.post("/{project_name}/attachments/{attachment_id}/delete", response_class=HTMLResponse)
@action(Action.ATTACHMENT_MANAGE)
@requires_sso
async def delete_attachment(request: Request, project_name: str, attachment_id: str) -> HTMLResponse:
    """Remove an attachment from the catalog, and roll the removal out as a task.

    The removal itself happens in this request, through the same entrance as the API
    action, so a refusal (the attachment is still coupled, someone else wrote first) is the
    status code that fits it instead of a task that fails a moment later. The secret and
    the mount are generated manifests, so the project still has to be processed for the pod
    to lose the file; that round is the task the confirmation follows.
    """
    project = authorized_project(request)

    if attachment_id not in extract_attachment_catalog(project.data or {}):
        raise HTTPException(status_code=404, detail=f"Bijlage '{attachment_id}' niet gevonden in {project_name}")

    outcome = AttachmentOutcome()
    entrance = remove_attachment_entrance(project_name, attachment_id, confirm_in_use=False, outcome=outcome)
    try:
        result = await run_entrance(project_name, entrance, {}, RequestAuthority(request, project_name))
    except ProjectChangeError as refusal:
        raise remove_attachment_refusal(refusal) from refusal
    except (ProjectSchemaError, ProjectIntegrityError, ConflictError) as refusal:
        raise portal_save_refusal(refusal) from refusal

    if not result.changed:
        # The read above said the catalog had it; a write in between took it out.
        raise HTTPException(status_code=404, detail=f"Bijlage '{attachment_id}' niet gevonden in {project_name}")

    logger.info("Bijlage '%s' verwijderd uit project '%s'", attachment_id, project_name)
    return await create_task_and_render_progress(
        request=request,
        project_name=project_name,
        task_type="rollout_project",
        payload={"project_name": project_name, "deployment_names": result.rollout_deployments},
        current_step=f"Bijlage '{attachment_id}' verwijderd; project wordt verwerkt...",
        success_message=f"Bijlage '{attachment_id}' succesvol verwijderd",
    )
