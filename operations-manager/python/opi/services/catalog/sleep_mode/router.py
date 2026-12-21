"""The sleep-mode API router: waking a deployment, and asking whether it is back.

Two ways in, because there are two callers with genuinely different rights:

* ``X-Wake-Token`` -- the per-deployment token the waker pod carries. It is verified
  inside ``flow`` against the deployment's own stored token, so a token leaking from a
  public waker pod may wake exactly one deployment and nothing else. Verification cannot
  happen in a header-only check because it needs the project loaded.
* ``X-API-Key`` -- the project's own API key, checked here against the project in the URL.
  A project owner may wake their own deployment with it. A key belonging to ANOTHER project
  is refused, exactly as everywhere else in the API.

Both headers are declared as parameters so they appear in the OpenAPI document; a
generated client can see what it may send instead of discovering a 401.

Both answers are declared as response models, for the same reason: without one the document
holds no schema, so a client cannot see which values either endpoint returns. See
``api_models`` for why there are two state fields.
"""

from __future__ import annotations

import logging
from collections.abc import Callable  # noqa: TC003 -- appears in a runtime signature
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Header, HTTPException
from fastapi.responses import JSONResponse
from starlette.requests import Request

from opi.core.authz.actions import Action, action
from opi.http.auth.endpoint_util import enforce
from opi.services.catalog.sleep_mode import flow
from opi.services.catalog.sleep_mode.api_models import SleepStatusResponse, WakeResponse
from opi.services.catalog.sleep_mode.flow import (
    DeploymentNotFoundError,
    DeploymentShutDownError,
    InvalidWakeTokenError,
    WakeTimeoutError,
)
from opi.services.catalog.sleep_mode.state import STATE_WAKING
from opi.services.project_store import ConflictError, get_project_store

logger = logging.getLogger(__name__)

sleep_mode_router = APIRouter(prefix="/api/sleep-mode", tags=["sleep-mode"])

WakeTokenHeader = Annotated[
    str | None,
    Header(
        alias="X-Wake-Token",
        description="The deployment's own wake token, as carried by its waker page. Wakes only this deployment.",
    ),
]
ApiKeyHeader = Annotated[
    str | None,
    Header(
        alias="X-API-Key",
        description="The project's API key. Accepted here as well, so a project owner can wake his own deployment.",
    ),
]


async def _presented_token(
    request: Request,
    endpoint: Callable[..., Any],
    project_name: str,
    wake_token: str | None,
    api_key: str | None,
) -> str | None:
    """Authenticate the caller and return what ``flow`` must still verify.

    A wake token is returned as-is: only the project file can say whether it belongs to
    this deployment. An ``X-API-Key`` passes the same enforcement point as the rest of the
    API, so the old project key and a token do not drift apart here; that route needs nothing
    further, hence None.
    """
    if wake_token:
        return wake_token
    if api_key:
        project = get_project_store().get(project_name)
        if project is None:
            raise HTTPException(status_code=401, detail="Invalid API key")
        await enforce(request, api_key, endpoint, project)
        return None
    raise HTTPException(status_code=401, detail="X-Wake-Token or X-API-Key header required")


async def finish_wake_after_response(project_name: str, deployment_name: str) -> None:
    """Finish the wake once the waker pod has its answer, so the answer is not delayed.

    Nobody is waiting on the outcome here (the waker polls ``/status`` and has its own
    time-outs), so a wake that does not come back is logged and left to the sweeper.
    """
    try:
        await flow.finish_wake(project_name, deployment_name)
    except (WakeTimeoutError, DeploymentNotFoundError, ConflictError) as exc:
        logger.info("sleep-mode: could not finish the wake of %s/%s: %s", project_name, deployment_name, exc)


@sleep_mode_router.post(
    "/{project_name}/{deployment_name}/wake",
    response_model=WakeResponse,
    status_code=202,
    responses={
        200: {"model": WakeResponse, "description": "Nothing to do: the deployment was not sleeping."},
        202: {
            "model": WakeResponse,
            "description": (
                "A wake started; the deployment is now waking. Also answered to a waker whose "
                "deployment is already awake while its app is down: its render never landed, so a "
                "re-render was queued and both states say awake."
            ),
        },
        409: {"description": "The deployment was switched off on purpose and cannot be woken."},
    },
)
@action(Action.SLEEP_WAKE)
async def wake(
    request: Request,
    project_name: str,
    deployment_name: str,
    background_tasks: BackgroundTasks,
    x_wake_token: WakeTokenHeader = None,
    x_api_key: ApiKeyHeader = None,
) -> JSONResponse:
    """Start waking a deployment. 202 when a transition starts, 200 for a no-op.

    Authenticate with the deployment's ``X-Wake-Token`` or with the project's ``X-API-Key``.

    ``state`` and ``sleep_state`` carry the same value here. The second exists so one word
    means one thing across both endpoints: on ``/status`` the field called ``state`` is the
    waker's poll contract and NOT a sleep state.

    202 with both states on ``awake`` is the third answer: the caller is a waker standing in
    front of a deployment the project file calls awake while its app is down, so the render
    of its wake never landed and a re-render has been queued.
    """
    token = await _presented_token(request, wake, project_name, x_wake_token, x_api_key)
    try:
        result = await flow.wake(project_name, deployment_name, presented_token=token)
    except InvalidWakeTokenError as exc:
        raise HTTPException(status_code=401, detail="Invalid wake token") from exc
    except DeploymentShutDownError as exc:
        # 409 and not 403: the caller may well be allowed to wake deployments, this one is
        # simply in a state that has no wake.
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except DeploymentNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if result.changed and result.state == STATE_WAKING:
        background_tasks.add_task(finish_wake_after_response, project_name, deployment_name)
    accepted = result.changed or result.rerender_queued
    return JSONResponse({"state": result.state, "sleep_state": result.state}, status_code=202 if accepted else 200)


@sleep_mode_router.get("/{project_name}/{deployment_name}/status", response_model=SleepStatusResponse)
@action(Action.SLEEP_READ)
async def status(
    request: Request,
    project_name: str,
    deployment_name: str,
    x_wake_token: WakeTokenHeader = None,
    x_api_key: ApiKeyHeader = None,
) -> JSONResponse:
    """Report whether the app behind the waker is back yet, and the real sleep state.

    Authenticate with the deployment's ``X-Wake-Token`` or with the project's ``X-API-Key``.

    ``state`` is the waker's poll contract (``starting | ready``) and nothing else; it is
    frozen because a waker image older than this code reads it. ``sleep_state`` is the
    deployment's real state, including ``disabled`` when sleep-mode is not configured for
    it.
    """
    token = await _presented_token(request, status, project_name, x_wake_token, x_api_key)
    try:
        result = await flow.status(project_name, deployment_name, presented_token=token)
    except InvalidWakeTokenError as exc:
        raise HTTPException(status_code=401, detail="Invalid wake token") from exc
    except DeploymentNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return JSONResponse(result)
