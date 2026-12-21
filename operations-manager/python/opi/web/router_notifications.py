"""The web postvak: the bell in the header and the ``/meldingen`` page.

A person reads their own deliveries here; the API has the same postvak for integrations.
Opening a notification marks it read and sends the reader to what the event is about.
"""

from __future__ import annotations

import logging
import uuid
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.responses import Response

from opi.core.authz.actions import Action, action
from opi.core.request_user import get_current_user
from opi.http.auth.auth_decorators import requires_sso
from opi.http.render.lotc_switch import build_lotc_admin, render, render_fragment
from opi.http.render.menu import get_menu_items
from opi.services.audit import LIST_DEFAULT_LIMIT
from opi.services.notifications import (
    DeliveryCursor,
    cursor_text,
    destination,
    list_notifications,
    mark_all_read,
    mark_read,
    parse_cursor,
    unread_count,
)

logger = logging.getLogger(__name__)

notifications_web_router = APIRouter(tags=["notifications-web"])

_PATH = "/meldingen"


def _email(request: Request) -> str:
    user = get_current_user(request) or {}
    return str(user.get("email", ""))


def _cursor(value: str | None) -> DeliveryCursor | None:
    parsed = parse_cursor(value or "")
    return None if parsed is None else DeliveryCursor(time=parsed[0], id=parsed[1])


def _safe_destination(value: str | None) -> str:
    """Only a path on this site, so a form field cannot send the reader elsewhere. A
    backslash or a double slash can make a browser read the value as another host.
    """
    if value and value.startswith("/") and "\\" not in value and "//" not in value:
        return value
    return _PATH


@notifications_web_router.get(_PATH, response_class=HTMLResponse)
@action(Action.NOTIFICATION_READ)
@requires_sso
async def notifications_page(request: Request, before: str | None = None) -> Response:
    """The reader's postvak, newest first, with a link to older rows."""
    user = get_current_user(request)
    email = _email(request)
    rows = await list_notifications(
        email,
        limit=LIST_DEFAULT_LIMIT + 1,
        before=_cursor(before),
    )
    has_older = len(rows) > LIST_DEFAULT_LIMIT
    shown = rows[:LIST_DEFAULT_LIMIT]
    older_url = None
    if has_older and shown:
        older_url = f"{_PATH}?before={quote(cursor_text(shown[-1]), safe='')}"

    context = {
        "request": request,
        "menu_items": get_menu_items(user),
        "rows": [
            {
                "id": row.id,
                "time": row.time,
                "summary": row.summary,
                "project": row.project,
                "read": row.read,
                "destination": destination(row),
            }
            for row in shown
        ],
        "unread": await unread_count(email),
        "older_url": older_url,
        **build_lotc_admin(user=user, current_path=_PATH),
    }
    response = render(request, template="meldingen/index.html.j2", context=context)
    response.headers["Cache-Control"] = "no-store"
    return response


@notifications_web_router.get(f"{_PATH}/teller", response_class=HTMLResponse)
@action(Action.NOTIFICATION_READ)
@requires_sso
async def notifications_count(request: Request) -> HTMLResponse:
    """The bell's fragment: the count, loaded on page load and refreshed every minute."""
    unread = await unread_count(_email(request))
    content = render_fragment(
        request,
        template="bg/_meldingen-teller.html.j2",
        context={"request": request, "unread": unread},
    )
    return HTMLResponse(content=content, headers={"Cache-Control": "no-store"})


@notifications_web_router.post(f"{_PATH}/{{notification_id}}/gelezen", response_model=None)
@action(Action.NOTIFICATION_MARK_READ)
@requires_sso
async def notification_read(request: Request, notification_id: uuid.UUID) -> RedirectResponse:
    """Mark one delivery read and go to what it is about.

    An id of someone else changes nothing, so a wrong id is not a wider permission.
    """
    form = await request.form()
    marked = await mark_read(_email(request), [notification_id])
    logger.info("Marked %d notification(s) read", marked)
    return RedirectResponse(url=_safe_destination(str(form.get("next") or "")), status_code=303)


@notifications_web_router.post(f"{_PATH}/alles-gelezen", response_model=None)
@action(Action.NOTIFICATION_MARK_READ)
@requires_sso
async def notifications_read_all(request: Request) -> RedirectResponse:
    """Mark every unread delivery of the reader read, then show the empty list."""
    marked = await mark_all_read(_email(request))
    logger.info("Marked %d notification(s) read", marked)
    return RedirectResponse(url=_PATH, status_code=303)
