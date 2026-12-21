"""The endpoint that fills this service's deployment block with the refused mail.

The block on the page may not read the database, so it lazy-loads this fragment, the same
shape as the backups and the registry status.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from opi.core.authz.actions import Action, action
from opi.core.request_user import get_current_user
from opi.http.auth.auth_decorators import requires_sso
from opi.http.render.lotc_switch import render
from opi.services.catalog.send_email.delivery_failures import RETENTION, recent_failures
from opi.services.project_authorization import is_user_authorized_for_project
from opi.services.project_store import get_project_store

logger = logging.getLogger(__name__)

SECTION_TEMPLATE = "send_email/section-deployment.html.j2"
FAILURES_TEMPLATE = "send_email/failures-fragment.html.j2"

#: How many refusals the list shows; the count above it covers the whole term.
SHOWN_FAILURES = 20

send_email_router = APIRouter()


@send_email_router.get(
    "/projects/details/{project_name}/deployments/{deployment_name}/mail-failures", response_class=HTMLResponse
)
@action(Action.DEPLOYMENT_READ)
@requires_sso
async def mail_failures_fragment(request: Request, project_name: str, deployment_name: str) -> HTMLResponse:
    """The refused mail of one deployment: the count over the term and the last ones."""
    user = get_current_user(request) or {}
    if not is_user_authorized_for_project(project_name, user.get("email", "").lower()):
        raise HTTPException(status_code=403, detail="Niet bevoegd")

    if not get_project_store().exists(project_name):
        raise HTTPException(status_code=404, detail="Project niet gevonden")

    total, failures = await recent_failures(project_name, deployment_name, SHOWN_FAILURES)
    response = render(
        request,
        template=FAILURES_TEMPLATE,
        context={
            "total": total,
            "failures": failures,
            "shown": SHOWN_FAILURES,
            "retention_days": RETENTION.days,
        },
    )
    # Recipient addresses, so no intermediary keeps a copy.
    response.headers["Cache-Control"] = "no-store"
    return response
