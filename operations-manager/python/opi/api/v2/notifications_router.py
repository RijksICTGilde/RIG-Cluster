"""The notification API: a person's postvak and a project's notification feed.

A person's bearer token reads their own deliveries and can mark them read. A project's
``X-API-Key`` reads the project's events: a human sees their own deliveries with their read
state, a service account sees the events with ``read: null`` and never marks anything.
"""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Query, Request, Response

from opi.api.params import ProjectNamePath
from opi.api.v2.models import (
    NotificationItem,
    NotificationListResponse,
    NotificationReadRequest,
    NotificationReadResponse,
    NotificationUnreadCountResponse,
)
from opi.core.authz.actions import Action
from opi.core.authz.actions import action as action_marker
from opi.core.authz.engine import PrincipalKind
from opi.core.request_user import get_current_user
from opi.http.auth.endpoint_util import validate_api_token
from opi.http.auth.user_token_auth import validate_user_token
from opi.services.audit import LIST_DEFAULT_LIMIT, LIST_MAX_LIMIT
from opi.services.notifications import (
    DeliveryCursor,
    EventCursor,
    Notification,
    cursor_text,
    destination,
    list_notifications,
    list_project_events,
    mark_all_read,
    mark_read,
    parse_cursor,
    unread_count,
)

logger = logging.getLogger(__name__)

notifications_router = APIRouter(prefix="/api/v2", tags=["notifications"])

#: A page never asks for more than this; the ceiling is the audit's.
LimitQuery = Annotated[int, Query(ge=1, le=LIST_MAX_LIMIT)]


def _delivery_cursor(value: str | None) -> DeliveryCursor | None:
    parsed = parse_cursor(value or "")
    return None if parsed is None else DeliveryCursor(time=parsed[0], id=parsed[1])


def _event_cursor(value: str | None) -> EventCursor | None:
    parsed = parse_cursor(value or "")
    return None if parsed is None else EventCursor(time=parsed[0], id=parsed[1])


def _item(notification: Notification) -> NotificationItem:
    return NotificationItem(
        id=notification.id,
        type=notification.type,
        category=notification.category,
        severity=notification.severity,
        time=notification.time,
        project=notification.project,
        deployment=notification.deployment,
        summary=notification.summary,
        link=destination(notification),
        read=notification.read,
    )


def _page(rows: list[Notification], limit: int, *, following: bool) -> NotificationListResponse:
    """Cut a page and give both cursors for the order the rows run.

    A ``since`` follow answers oldest first and points ``next_since`` at its last row;
    every other query answers newest first. Only an empty page has no cursor.
    """
    extra = len(rows) > limit
    shown = rows[:limit]
    if not shown:
        return NotificationListResponse()
    if following:
        return NotificationListResponse(
            notifications=[_item(row) for row in shown],
            next_before=cursor_text(shown[0]),
            next_since=cursor_text(shown[-1]),
        )
    return NotificationListResponse(
        notifications=[_item(row) for row in shown],
        next_before=cursor_text(shown[-1]) if extra else None,
        next_since=cursor_text(shown[0]),
    )


def _email(request: Request) -> str:
    user = get_current_user(request) or {}
    return str(user.get("email", ""))


@notifications_router.get(
    "/notifications",
    response_model=NotificationListResponse,
    summary="The caller's own notifications",
)
@action_marker(Action.NOTIFICATION_READ)
@validate_user_token
async def list_own_notifications(
    request: Request,
    response: Response,
    since: str | None = None,
    before: str | None = None,
    limit: LimitQuery = LIST_DEFAULT_LIMIT,
    unread: bool = False,
) -> NotificationListResponse:
    """The caller's postvak, newest first.

    ``before`` pages to older rows; ``since`` follows newer ones and answers oldest first.
    ``unread=true`` narrows to what has not been read yet.
    """
    before_cursor = _delivery_cursor(before)
    since_cursor = None if before_cursor is not None else _delivery_cursor(since)
    rows = await list_notifications(
        _email(request),
        limit=limit + 1,
        before=before_cursor,
        since=since_cursor,
        unread_only=unread,
    )
    response.headers["Cache-Control"] = "no-store"
    return _page(rows, limit, following=since_cursor is not None)


@notifications_router.get(
    "/notifications/unread-count",
    response_model=NotificationUnreadCountResponse,
    summary="How many notifications the caller has not read",
)
@action_marker(Action.NOTIFICATION_READ)
@validate_user_token
async def own_unread_count(request: Request, response: Response) -> NotificationUnreadCountResponse:
    """The unread count, for the bell. Never carries a recipient or a summary."""
    response.headers["Cache-Control"] = "no-store"
    return NotificationUnreadCountResponse(unread=await unread_count(_email(request)))


@notifications_router.post(
    "/notifications/read",
    response_model=NotificationReadResponse,
    summary="Mark the caller's notifications read",
)
@action_marker(Action.NOTIFICATION_MARK_READ)
@validate_user_token
async def mark_own_notifications(
    request: Request, response: Response, body: NotificationReadRequest
) -> NotificationReadResponse:
    """Mark these deliveries read, or all of the caller's unread ones.

    An id of someone else changes nothing, so a wrong id is not a wider permission.
    """
    email = _email(request)
    marked = await mark_all_read(email) if body.all else await mark_read(email, body.ids)
    response.headers["Cache-Control"] = "no-store"
    logger.info("Marked %d notification(s) read", marked)
    return NotificationReadResponse(marked=marked)


@notifications_router.get(
    "/projects/{project_name}/notifications",
    response_model=NotificationListResponse,
    summary="A project's notifications",
)
@action_marker(Action.PROJECT_NOTIFICATION_READ)
@validate_api_token
async def list_project_notifications(
    request: Request,
    response: Response,
    project_name: ProjectNamePath,
    since: str | None = None,
    before: str | None = None,
    limit: LimitQuery = LIST_DEFAULT_LIMIT,
) -> NotificationListResponse:
    """A project's notification events, or the caller's own deliveries of them.

    A token of a person answers with that person's deliveries and their read state. A
    service account answers with the project's events and ``read: null``: it has no postvak.
    """
    principal = request.state.authz_principal
    if principal.kind is PrincipalKind.HUMAN:
        delivery_before = _delivery_cursor(before)
        delivery_since = None if before else _delivery_cursor(since)
        rows = await list_notifications(
            principal.name,
            project=project_name,
            limit=limit + 1,
            before=delivery_before,
            since=delivery_since,
        )
        following = delivery_since is not None
    else:
        event_before = _event_cursor(before)
        event_since = None if before else _event_cursor(since)
        rows = await list_project_events(
            project_name,
            limit=limit + 1,
            before=event_before,
            since=event_since,
        )
        following = event_since is not None
    response.headers["Cache-Control"] = "no-store"
    return _page(rows, limit, following=following)


@notifications_router.post(
    "/projects/{project_name}/notifications/read",
    response_model=NotificationReadResponse,
    summary="Mark the caller's notifications of a project read",
)
@action_marker(Action.PROJECT_NOTIFICATION_MARK_READ)
@validate_api_token
async def mark_project_notifications(
    request: Request,
    response: Response,
    project_name: ProjectNamePath,
    body: NotificationReadRequest,
) -> NotificationReadResponse:
    """Mark a person's own deliveries of this project read. A service account gets a 403."""
    email = str((getattr(request.state, "user", None) or {}).get("email", ""))
    marked = (
        await mark_all_read(email, project=project_name)
        if body.all
        else await mark_read(email, body.ids, project=project_name)
    )
    response.headers["Cache-Control"] = "no-store"
    logger.info("Marked %d notification(s) read for project %s", marked, project_name)
    return NotificationReadResponse(marked=marked)
