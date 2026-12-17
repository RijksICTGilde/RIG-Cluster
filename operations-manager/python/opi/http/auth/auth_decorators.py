"""Decorators a route uses to declare what it needs: SSO, platform admin, a step-up."""

import inspect
import logging
from functools import wraps
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode, urlsplit

from fastapi import HTTPException
from starlette.requests import Request  # noqa: TC002 -- FastAPI needs Request at runtime

from opi.core.audit_trail import fields_from_form
from opi.core.authz.actions import Action, action_of
from opi.core.authz.engine import Audience, Cause, Decision, RecordedDecision, Resource, record_decision, rule_for
from opi.core.request_user import get_current_user
from opi.services.step_up import StepUpAction, has_fresh_step_up, is_elevated_admin, log_step_up_refusal

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)

#: The route behind the popup where a platform admin activates elevated permissions.
ELEVATE_PATH = "/step-up/elevate"

ELEVATION_NEEDED = "Activeer eerst verhoogde rechten via het menu rechtsboven."


def requires_sso(func: Callable) -> Callable:
    """Mark a route as requiring Keycloak SSO, as metadata on the function."""

    @wraps(func)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401  # forwarded to the wrapped route
        return await func(*args, **kwargs)

    wrapper._requires_sso = True
    logger.debug(f"Marked function {func.__name__} as requiring SSO")
    return wrapper


#: Methods with no audit row on success; platform rules cover both page and action.
_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _action_of_request(request: Request) -> Action | None:
    """The action of the route this request matched, out of the scope FastAPI filled."""
    endpoint = request.scope.get("endpoint")
    return action_of(endpoint) if endpoint is not None else None


def is_platform_route(request: Request) -> bool:
    """Whether the action of this route is platform administration."""
    requested = _action_of_request(request)
    return requested is not None and rule_for(requested).audience is Audience.PLATFORM_ADMIN


def record_platform_decision(request: Request, *, allowed: bool, cause: Cause | None, step_up: bool) -> None:
    """Record the platform decision for the audit, replacing an earlier one (last outcome wins)."""
    requested = _action_of_request(request)
    if requested is None:
        # ``check_route_actions`` refuses to start without one, so this is a fault in the
        # route and not a refusal of this call.
        raise RuntimeError(f"Route {request.url.path} is bewaakt maar draagt geen action")
    earlier: list[RecordedDecision] = getattr(request.state, "authz_decisions", [])
    request.state.authz_decisions = [record for record in earlier if record.action is not requested]
    if allowed and request.method in _READ_METHODS:
        return
    record_decision(
        request,
        action=requested,
        resource=Resource(project="", path=f"platform{request.url.path}"),
        decision=Decision(allowed=allowed, cause=cause),
        step_up_fresh=step_up,
    )


def require_platform_admin(request: Request) -> dict[str, Any]:
    """Return the current user, or refuse the request if they are not a platform admin.

    Hiding a link in the menu is presentation, not access control: a page meant for
    admins has to say so itself, or the URL is the way in.
    """
    from opi.services.user_service import get_user_service

    user = get_current_user(request)
    if not user:
        # No identity, so no decision about an administrator either: an authentication
        # failure without an actor gets no audit row.
        raise HTTPException(status_code=401, detail="Niet ingelogd")
    email = str(user.get("email", "")).lower()
    users = get_user_service()
    elevated = is_elevated_admin(users, email)
    if not users.is_platform_admin(email):
        record_platform_decision(request, allowed=False, cause=Cause.INSUFFICIENT_ROLE, step_up=elevated)
        raise HTTPException(status_code=403, detail="Alleen beheerders hebben toegang")
    if not elevated:
        record_platform_decision(request, allowed=False, cause=Cause.STEP_UP_REQUIRED, step_up=elevated)
        raise _elevation_required(request)
    record_platform_decision(request, allowed=True, cause=None, step_up=elevated)
    return user


def _elevation_required(request: Request) -> HTTPException:
    """Send a platform admin without a fresh step-up to the popup that activates it."""
    if request.headers.get("HX-Request"):
        back = urlsplit(request.headers.get("HX-Current-URL", "")).path or "/"
        return HTTPException(status_code=403, detail=ELEVATION_NEEDED, headers={"HX-Redirect": elevate_url(back)})
    if request.method == "GET":
        back = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return HTTPException(status_code=303, detail=ELEVATION_NEEDED, headers={"Location": elevate_url(back)})
    return HTTPException(status_code=403, detail=ELEVATION_NEEDED)


def elevate_url(back: str) -> str:
    """The dashboard with the popup open, which returns to ``back`` after a valid code.

    The dashboard because an admin page cannot show itself without the rights it asks for.
    """
    return f"/dashboard?{urlencode({'verhoog': back})}"


#: Marking on a route that signed up for a step-up, with the
#: :class:`~opi.services.step_up.StepUpAction` as its value. ``tests/test_step_up_routes.py``
#: reads it, and ``custom_openapi`` documents the 403 out of it: without a marking a route
#: that loses the decorator would quietly stand open again.
REQUIRES_STEP_UP = "zad_requires_step_up"


def requires_step_up(
    condition: Callable[..., Any] | None = None, *, action: StepUpAction, fields: tuple[str, ...] = ()
) -> Callable:
    """Let an action declare for itself that it asks for a fresh step-up (RC-332).

    Without ``condition`` the answer comes out of the authorization system: the route
    carries an action, and the grant that opens it says whether a fresh second factor
    belongs with it (``Cause.STEP_UP_REQUIRED``). A ``condition`` of its own is for what a
    scope cannot see, such as a CHANGE that lowers a marking. ``action`` carries the texts
    for the dialog, the log and the client.

    Two routes, because there are two kinds of caller: the portal has a session and gets a
    dialog, the API reads the window the caller opened with ``POST /api/v2/step-up``.

    ``fields`` names the form fields the repeat in the portal has to send along: the dialog
    takes the place of the form, so without those fields an action with a body (a role, a
    token name, a number of days) would lose them. Listed per route and not the whole form,
    so a field the route did not name can never come back in the page.
    """

    def decorator(func: Callable) -> Callable:
        @wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401  # forwarded to the wrapped route
            # The request comes as a keyword from FastAPI and positionally from a test that
            # calls the route directly.
            request: Request = kwargs.get("request") or args[0]
            arguments = {key: value for key, value in kwargs.items() if key != "request"}

            if condition is None:
                needed = _register_requires_step_up(request)
            else:
                needed = condition(request, **arguments)
                if inspect.isawaitable(needed):
                    needed = await needed
            if not needed:
                return await func(*args, **kwargs)

            project_name = str(arguments.get("project_name", ""))
            target = str(
                arguments.get("deployment_name")
                or arguments.get("component_name")
                or arguments.get("mark_id")
                or arguments.get("naam")
                or arguments.get("user_id")
                or project_name
            )

            if request.url.path.startswith("/api/"):
                from opi.http.auth.otp_step_up import step_up_problem_response, verify_api_step_up

                problem = await verify_api_step_up(request, project_name=project_name, action=action, target=target)
                if problem is not None:
                    _record_platform_step_up_refusal(request)
                    return step_up_problem_response(problem)
                return await func(*args, **kwargs)

            if not has_fresh_step_up(request):
                _record_platform_step_up_refusal(request)
                text = log_step_up_refusal(action.phrase, project_name=project_name, target=target)
                return await _step_up_refusal(
                    request,
                    action.phrase,
                    text,
                    fields=await fields_from_form(request, fields),
                    method=request.method,
                )

            logger.info(
                "Verse step-up gebruikt om %s: doel '%s', project '%s'",
                action.phrase,
                target,
                project_name,
            )
            return await func(*args, **kwargs)

        setattr(wrapper, REQUIRES_STEP_UP, action)
        return wrapper

    return decorator


def _record_platform_step_up_refusal(request: Request) -> None:
    """Record a refused step-up on a platform route (not on project routes - gate handles that)."""
    if is_platform_route(request):
        record_platform_decision(request, allowed=False, cause=Cause.STEP_UP_REQUIRED, step_up=False)


async def _step_up_refusal(
    request: Request, action_phrase: str, text: str, *, fields: dict[str, str] | None = None, method: str = "POST"
) -> Any:  # noqa: ANN401  # forwarded to the wrapped route
    """The dialog for an htmx request, the same text as a 403 for everything else.

    The dialog comes out of the web layer; importing that at module level would make a
    cycle, because the web layer leans on this file itself. ``method`` is the one of this
    request, so the repeat after a valid code uses the same method.
    """
    from opi.http.auth.step_up_dialog import render_step_up_dialog, step_up_dialog_response

    if request.headers.get("HX-Request"):
        html = await render_step_up_dialog(
            request, follow_url=request.url.path, action_text=action_phrase, follow_fields=fields, method=method
        )
        return step_up_dialog_response(html)
    raise HTTPException(status_code=403, detail=text)


def _register_requires_step_up(request: Request) -> bool:
    """Whether the decision of THIS request asks for a fresh second factor.

    The gate has already called ``decide()`` and put the outcome on the request
    (``record_decision``): ``enforce_route_action`` in the portal, ``enforce`` on the API.
    Deciding again would be a second read of the project file, and therefore a second
    answer to the same question.

    When the decision is missing, the gate did not run - asking for a second factor is
    safe. A platform route's decision carries no grant (audit-only), so always ask.
    """
    if is_platform_route(request):
        return True
    decision = getattr(request.state, "authz_decision", None)
    return decision.requires_step_up if decision is not None else True
