"""Send whoever deleted a project to the project list instead of to a refusal (RC-592)."""

import logging
from collections.abc import Callable
from typing import Any

from sqlalchemy.exc import SQLAlchemyError
from starlette.requests import Request  # noqa: TC002 -- FastAPI reads the dependency at runtime

from opi.core.request_user import get_current_user
from opi.services.project_store import get_project_store
from opi.services.step_up import is_elevated_admin
from opi.services.tasks.async_task_service import TaskType
from opi.services.user_service import get_user_service

logger = logging.getLogger(__name__)

#: Marking on a route that answers with a WHOLE page, the only kind a redirect fits. An
#: attribute and not a register, the same shape as ``ACTION_ATTR``.
WHOLE_PAGE_ATTR = "zad_whole_page"


def whole_page[F: Callable[..., Any]](func: F) -> F:
    """Mark a route that answers with a whole project page.

    Belongs ABOVE the authentication decorator, so the marking lands on the object FastAPI
    registers as the endpoint. The function itself is not wrapped.
    """
    setattr(func, WHOLE_PAGE_ATTR, True)
    return func


class ProjectDeletedRedirect(Exception):  # noqa: N818  # not an error: it carries a redirect
    """Raised for a project page whose project a finished delete took away."""


async def _was_deleted_by(request: Request, project_name: str, user_email: str) -> bool:
    """Whether a finished ``delete_project`` explains this project's absence, for THIS user.

    Only for whoever started the delete and for a platform admin: for anyone else the answer
    would say that a project existed under this name. The lookup leans on ``task_type``,
    ``project_name`` and ``status`` alone, so a task whose details the retention sweep has
    purged still answers; once the row itself is gone it is an ordinary 403 or 404 again.
    """
    task_service = getattr(request.app.state, "task_service", None)
    if task_service is None:
        return False
    try:
        task = await task_service.get_last_completed_task(TaskType.DELETE_PROJECT, project_name)
    except SQLAlchemyError:
        logger.exception("Could not determine the delete task of project %s", project_name)
        return False
    if task is None:
        return False
    return (task.get("created_by") or "").lower() == user_email or is_elevated_admin(get_user_service(), user_email)


def _renders_a_whole_page(request: Request) -> bool:
    """Whether this route answers with a whole page, as :func:`whole_page` marks it."""
    return bool(getattr(getattr(request.scope.get("route"), "endpoint", None), WHOLE_PAGE_ATTR, False))


async def redirect_a_deleted_project(request: Request) -> None:
    """Router dependency: raise the redirect for a page of a project that was deleted.

    A dependency and not a check inside the page, because ``enforce_route_action`` answers
    404 for an absent project before any handler runs. Only for a GET: a reload or a second
    tab is what lands here, and a write to a project that is gone stays a refusal.

    Only for a route that renders a whole page. A fragment of a project that is gone keeps
    its 404: htmx follows a 302 and would swap the project list into the card it polls, and
    ``kaart.json`` would get HTML instead of JSON.
    """
    if request.method != "GET" or not _renders_a_whole_page(request):
        return
    project_name = request.path_params.get("project_name")
    if not project_name or get_project_store().get(str(project_name)) is not None:
        return
    user_email = (get_current_user(request) or {}).get("email", "").lower()
    if user_email and await _was_deleted_by(request, str(project_name), user_email):
        raise ProjectDeletedRedirect
