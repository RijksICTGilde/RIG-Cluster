"""Upload of a container image: a tarball over HTTP, pushed on to the configured registry."""

import logging

from fastapi import APIRouter, HTTPException, Query, UploadFile
from fastapi.responses import JSONResponse
from starlette.requests import Request

from opi.api.params import ProjectNamePath
from opi.api.validation import UPDATE_IMAGE_VALIDATORS
from opi.connectors.skopeo import SkopeoConnectionError, SkopeoConnector, SkopeoExecutionError, SkopeoValidationError
from opi.core.authz.actions import Action, action
from opi.core.config import settings
from opi.http.auth.endpoint_util import validate_api_token
from opi.http.deployment_edit import ImageOutcome, update_image_entrance
from opi.http.project_edit import edit_project_file
from opi.http.task_helpers import rollout_of
from opi.manager.project.deployment_mutations import ImageReplacement
from opi.manager.project.errors import ProjectChangeError
from opi.utils.uploads import spill_capped, upload_slot

logger = logging.getLogger(__name__)

image_router = APIRouter(prefix="/api/v1/projects", tags=["images"])


async def _point_at_the_new_image(
    request: Request, project_name: str, deployment: str, component: str, image_ref: str
) -> dict[str, object]:
    """Write the pushed image on that component, and queue the round that applies it.

    The write goes through the same entrance as ``PUT .../image``, so a push and a plain
    image replacement are judged and weighed by one rule.
    """
    replacement = ImageReplacement(deployment_name=deployment, component_name=component, image=image_ref)
    try:
        result = await edit_project_file(
            request,
            project_name,
            update_image_entrance(project_name, replacement, fields=UPDATE_IMAGE_VALIDATORS, outcome=ImageOutcome()),
            {"newImageUrl": image_ref},
        )
    except ProjectChangeError as refusal:
        # The image IS in the registry; the project file is not written. Saying both is the
        # only way the caller can tell those two apart. Two raises and not one status that
        # is computed: the sweep on exception text in an answer reads the status off the
        # call, and only a constant below 500 may carry a refusal's own message.
        if refusal.error_type.endswith("not_found"):
            raise HTTPException(
                status_code=404, detail=f"Het image staat in het register ({image_ref}), maar {refusal}"
            ) from refusal
        raise HTTPException(
            status_code=422, detail=f"Het image staat in het register ({image_ref}), maar {refusal}"
        ) from refusal

    task_id = await rollout_of(request, project_name, result)
    return {
        "deployment_updated": True,
        "deployment": deployment,
        "component": component,
        "task_id": task_id,
        "poll_url": f"/api/tasks/{task_id}",
    }


@image_router.post("/{project_name}/images/push")
@action(Action.IMAGE_PUSH, audit_fields=("image_name", "tag"))
@validate_api_token
async def push_image(
    project_name: ProjectNamePath,
    request: Request,
    file: UploadFile,
    image_name: str = Query(..., description="Name of the container image"),
    tag: str = Query(..., description="Image tag"),
    deployment: str | None = Query(None, description="Deployment to update with the pushed image"),
    component: str | None = Query(None, description="Component within the deployment to update"),
) -> JSONResponse:
    """Upload a Docker image tarball and push it to the configured container registry.

    The tarball is the one `docker save` writes.

    The image lands on a tag that carries the project as its owner
    (`{project_name}_{image_name}-{tag}`), so two projects pushing the same
    `image_name` and `tag` get two different images and neither can overwrite the
    other's. Use the returned `image` reference, not a hand-built one.

    Provide both `deployment` and `component` to update the deployment's image reference
    and trigger a redeployment after a successful push.
    """
    if (deployment is None) != (component is None):
        raise HTTPException(
            status_code=400,
            detail="Both deployment and component must be provided together",
        )

    max_bytes = settings.IMAGE_UPLOAD_MAX_SIZE_MB * 1024 * 1024

    connector = SkopeoConnector()

    # Validate early before accepting the upload. The project name is part of the
    # target, so it is validated here too: the destination tag is owner-pinned.
    try:
        connector.validate_push_target(project_name, image_name, tag)
    except SkopeoValidationError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    # Without a registry this path does not exist on this instance, which is not a server error.
    if not settings.REGISTRY_URL:
        raise HTTPException(status_code=404, detail="Not Found")

    # BodyLimitMiddleware already took the slot before the parser, so this call is a no-op.
    async with upload_slot(request.scope):
        staged = await spill_capped(file, max_bytes, spill_after=0)
    if staged is None:
        raise HTTPException(
            status_code=413,
            detail=f"File exceeds maximum size of {settings.IMAGE_UPLOAD_MAX_SIZE_MB} MB",
        )

    try:
        # spill_after=0 writes every chunk to disk, so bytes received means a path.
        if staged.size == 0 or staged.path is None:
            raise HTTPException(status_code=400, detail="Uploaded file is empty")

        logger.info(
            f"Received image tarball for {project_name}/{image_name}:{tag} ({staged.size / (1024 * 1024):.1f} MB)"
        )

        image_ref = await connector.push_image(staged.path, project_name, image_name, tag)

        response_data: dict[str, object] = {
            "status": "success",
            "message": f"Successfully pushed to {image_ref}",
            "image": image_ref,
        }

        if deployment and component:
            response_data.update(await _point_at_the_new_image(request, project_name, deployment, component, image_ref))

        return JSONResponse(response_data)

    except HTTPException:
        raise
    except SkopeoConnectionError as e:
        logger.error(f"Skopeo not available: {e}")
        raise HTTPException(status_code=503, detail="Image push service is unavailable") from e
    except SkopeoValidationError as e:
        logger.error(f"Validation error: {e}")
        raise HTTPException(status_code=400, detail=str(e)) from e
    except SkopeoExecutionError as e:
        logger.error(f"Push failed for {project_name}/{image_name}:{tag}: {e}")
        raise HTTPException(
            status_code=502,
            detail="Het image kon niet naar het register worden gepusht. Probeer het over een minuut opnieuw.",
        ) from e
    finally:
        tarball = staged.path
        staged.cleanup()
        if tarball:
            logger.debug(f"Cleaned up tarball: {tarball}")
