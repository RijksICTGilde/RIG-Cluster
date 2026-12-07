"""The short-lived database console modal, owned by the PostgreSQL services.

A project member opens a dialog from a deployment's Acties menu, picks a tool, and OPI starts
an auth-walled console. Starting gives an immediate answer: validation and registration happen
synchronously (begin), the slow provisioning runs in the background (provision). The dialog
polls live state: the pod as soon as it exists, otherwise the runs registry
('starting'/'failed' before the pod is there). The modal and the status are for every project
member; starting and stopping ask for an operational role, because the console gives
interactive access to the database.

The modal template sits next to this module and the routes are mounted through
``Service.web_routers``, so the block and the endpoints driving it travel together instead of
the block living in the general page and the routes in the general router. This module is
imported lazily from ``web_routers`` (never at catalog import time), so the catalog itself
stays free of manager imports.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from opi.core.authz.actions import Action, action
from opi.core.config import settings
from opi.core.request_user import get_current_user
from opi.http.auth.auth_decorators import requires_sso, requires_step_up
from opi.http.auth.authz import may
from opi.http.render.lotc_switch import render
from opi.manager.db_console_manager import (
    ACCESS_ACTIONS,
    DbConsoleAccess,
    DbConsoleError,
    DbConsoleSession,
    DbConsoleTool,
    get_db_console_manager,
)
from opi.services.project_roles import members_allowed
from opi.services.project_store import get_project_store
from opi.services.runs_service import RunKind, get_runs_service
from opi.services.runs_support import pending_state, spawn
from opi.services.step_up import StepUpAction

logger = logging.getLogger(__name__)

db_console_router = APIRouter(prefix="/projects", tags=["db-console"])

_MODAL_TEMPLATE = "shared/_db-console-modal.html.j2"


def _may_open(request: Request, session: DbConsoleSession | None) -> bool:
    """Whether the auth wall of this running console would admit the current user."""
    if session is None:
        return False
    email = str((get_current_user(request) or {}).get("email", "")).lower()
    if not email:
        return False
    if email == session.opened_by.lower():
        return True
    project = get_project_store().get(session.project)
    if project is None:
        return False
    return email in members_allowed(project, ACCESS_ACTIONS[session.access], deployment=session.deployment)


async def _render(
    request: Request,
    project_name: str,
    deployment_name: str,
    *,
    error: str | None = None,
    force_state: str | None = None,
    include_pending: bool = False,
) -> HTMLResponse:
    """Render the modal body for the current console state (none|starting|running).

    include_pending lets the status poll surface 'starting'/'failed' from the
    runs registry before the pod exists; the initial modal open keeps it False so
    a previous failure does not show on a fresh open.
    """
    manager = get_db_console_manager()
    session = None
    if force_state:
        state = force_state
    else:
        session, ready = await manager.get_console_status(project_name, deployment_name)
        if session is not None:
            if ready:
                state = "running"
                # Reconcile the registry row to running once the pod is ready (best-effort).
                try:
                    await get_runs_service().mark_running(session.session_id, session.url)
                except Exception:
                    logger.exception("Failed to mark run running for session %s", session.session_id)
            else:
                state = "starting"
        elif include_pending:
            state, message = await pending_state(project_name, deployment_name, RunKind.DB_CONSOLE, "console")
            error = message or error
        else:
            state = "none"

    # The same block in two designs, as with the backup snapshots. The answer arrives on a
    # page that is either roos or NLDD, and a roos component on a redrawn page lands there
    # unstyled, because lotc_rvo is not in DESIGN_SYSTEMS.
    return render(
        request,
        template=_MODAL_TEMPLATE,
        context={
            "request": request,
            "project_name": project_name,
            "deployment_name": deployment_name,
            "session": session,
            "state": state,
            "error": error,
            "ttl_seconds": settings.DB_CONSOLE_TTL_SECONDS,
            "enabled": settings.DB_CONSOLE_ENABLED,
            # Weighed on THIS deployment: a developer in a project with production may open a
            # console on a deployment that is not production (RC-541).
            "mag_lezen": may(
                request, action=Action.DATABASE_CONSOLE, project_name=project_name, deployment=deployment_name
            ),
            "mag_schrijven": may(
                request, action=Action.DATABASE_CONSOLE_WRITE, project_name=project_name, deployment=deployment_name
            ),
            "mag_openen": _may_open(request, session),
        },
    )


@db_console_router.get("/{project_name}/db-console/{deployment_name}/modal", response_class=HTMLResponse)
@action(Action.DATABASE_SCHEMA_READ)
@requires_sso
async def db_console_modal(request: Request, project_name: str, deployment_name: str) -> HTMLResponse:
    """Modal body, loaded when the user opens the console modal."""
    return await _render(request, project_name, deployment_name)


@db_console_router.get("/{project_name}/db-console/{deployment_name}/status", response_class=HTMLResponse)
@action(Action.DATABASE_SCHEMA_READ)
@requires_sso
async def db_console_status(request: Request, project_name: str, deployment_name: str) -> HTMLResponse:
    """Polled by the modal while a console is starting up."""
    return await _render(request, project_name, deployment_name, include_pending=True)


@db_console_router.post("/{project_name}/db-console/{deployment_name}", response_class=HTMLResponse)
@action(Action.DATABASE_CONSOLE)
@requires_sso
async def db_console_start(request: Request, project_name: str, deployment_name: str) -> HTMLResponse:
    """Start a console that reads."""
    return await _start(request, project_name, deployment_name, DbConsoleAccess.READ)


@db_console_router.post("/{project_name}/db-console/{deployment_name}/write", response_class=HTMLResponse)
@action(Action.DATABASE_CONSOLE_WRITE)
@requires_sso
@requires_step_up(action=StepUpAction.DB_CONSOLE_WRITE, fields=("tool",))
async def db_console_start_write(request: Request, project_name: str, deployment_name: str) -> HTMLResponse:
    """Start a console that writes, as the deployment's own database user."""
    return await _start(request, project_name, deployment_name, DbConsoleAccess.WRITE)


async def _start(request: Request, project_name: str, deployment_name: str, access: DbConsoleAccess) -> HTMLResponse:
    """Start a console: validate + register synchronously, provision in the background.

    The deployment sits in the PATH, so the portal gate and the step-up weigh the action
    against the deployment the console lands on, without a check of their own here.
    """
    user_email = str((get_current_user(request) or {}).get("email", "")).lower()

    form = await request.form()

    if not settings.DB_CONSOLE_ENABLED:
        return await _render(request, project_name, deployment_name, error="Databaseconsole is uitgeschakeld.")

    try:
        tool = DbConsoleTool(str(form.get("tool", DbConsoleTool.PGWEB)))
    except ValueError:
        return await _render(request, project_name, deployment_name, error="Ongeldige tool.")

    manager = get_db_console_manager()
    try:
        session = await manager.begin(project_name, deployment_name, tool, access, opened_by=user_email)
    except DbConsoleError as exc:
        return await _render(request, project_name, deployment_name, error=str(exc))
    except Exception:
        logger.exception("Unexpected error starting database console for %s/%s", project_name, deployment_name)
        return await _render(
            request, project_name, deployment_name, error="Onverwachte fout bij het starten van de console."
        )

    # Provision in the background so the click returns immediately; the modal
    # then polls /status, which shows 'starting' from the registry until the pod
    # is up (or 'failed' if provisioning errors).
    spawn(manager.provision(project_name, deployment_name, session.session_id, tool, access, user_email))
    return await _render(request, project_name, deployment_name, force_state="starting")


@db_console_router.post("/{project_name}/db-console/{deployment_name}/{session_id}/stop", response_class=HTMLResponse)
@action(Action.DATABASE_CONSOLE)
@requires_sso
async def db_console_stop(request: Request, project_name: str, deployment_name: str, session_id: str) -> HTMLResponse:
    """Stop a console immediately; returns the modal body (back to the start form).

    The deployment sits in the PATH for the same reason as on the start routes: the gate
    weighs on this deployment, so whoever may start a console may also stop it.
    """
    user_email = str((get_current_user(request) or {}).get("email", "")).lower()

    manager = get_db_console_manager()
    try:
        await manager.teardown_session(project_name, deployment_name, session_id, ended_by=user_email)
    except Exception:
        logger.exception("Failed to stop database console %s for %s", session_id, project_name)
        return await _render(request, project_name, deployment_name, error="Kon de console niet stoppen.")

    return await _render(request, project_name, deployment_name, force_state="none")
