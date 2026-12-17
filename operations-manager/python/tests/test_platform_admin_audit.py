"""Platform administration leaves an audit row: every write and every refusal (RC-594).

The two guards of platform administration decided outside the authorization engine, so no
route with an action of ``Audience.PLATFORM_ADMIN`` ever got a row, a refusal included. The
test over the ROUTE TABLE is the guard on that: a new administration route that forgets the
recording fails here, and so does one that keeps the guard but loses its action.

The order of the guard and the step-up differs between the portal and the API, so the rule
is that the LAST outcome counts. The tests below weigh both orders.
"""

from __future__ import annotations

import inspect
import logging
import re
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from opi.core.authz.actions import Action, action, action_of
from opi.core.authz.engine import (
    Audience,
    Cause,
    Decision,
    Grant,
    RecordedDecision,
    Resource,
    Role,
    rule_for,
)
from opi.http.auth.auth_decorators import record_platform_decision, require_platform_admin, requires_step_up
from opi.http.auth.user_token_auth import REQUIRES_PLATFORM_ADMIN_TOKEN, validate_platform_admin_token
from opi.server import app
from opi.services.step_up import STEP_UP_SESSION_KEY, StepUpAction
from starlette.requests import Request

ADMIN = "beheerder@rijksoverheid.nl"
ORDINARY_USER = "ontwikkelaar@rijksoverheid.nl"

#: Path parameters that would put a person in ``resource_path``. The row keeps its path for
#: a year, so a platform route may not name one.
PERSONAL_PARAMS = frozenset({"email", "e-mail", "emailadres", "user_email", "gebruiker", "naam"})


class _Route:
    """One platform route as the tests drive it."""

    def __init__(self, method: str, path: str, endpoint: Any, requested: Action) -> None:
        self.method = method
        self.path = path
        self.endpoint = endpoint
        self.requested = requested
        self.params = tuple(re.findall(r"{([^}:]+)", path))
        self.by_token = bool(getattr(endpoint, REQUIRES_PLATFORM_ADMIN_TOKEN, False))

    def __str__(self) -> str:
        return f"{self.method} {self.path}"


def _platform_routes() -> list[_Route]:
    """Every route in the real table whose action is platform administration."""
    found: list[_Route] = []
    for route in app.routes:
        endpoint = getattr(route, "endpoint", None)
        requested = action_of(endpoint) if endpoint is not None else None
        if requested is None or rule_for(requested).audience is not Audience.PLATFORM_ADMIN:
            continue
        found.extend(
            _Route(method, route.path, endpoint, requested) for method in sorted(getattr(route, "methods", None) or [])
        )
    return sorted(found, key=str)


PLATFORM_ROUTES = _platform_routes()


def _request(
    method: str,
    path: str,
    *,
    endpoint: Any = None,
    email: str | None = ORDINARY_USER,
    fresh_step_up: bool = False,
) -> Request:
    """A request on this route, as the router hands it over: the endpoint sits in the scope."""
    session: dict[str, Any] = {STEP_UP_SESSION_KEY: datetime.now(UTC).isoformat()} if fresh_step_up else {}
    return Request(
        {
            "type": "http",
            "method": method,
            "path": path,
            "headers": [],
            "query_string": b"",
            "path_params": {},
            "state": {"user": {"email": email}} if email else {},
            "session": session,
            "endpoint": endpoint,
        }
    )


def _user_service(admin: str = ADMIN) -> MagicMock:
    service = MagicMock()
    service.is_platform_admin.side_effect = lambda email: email == admin
    return service


def _decisions(request: Request) -> list[RecordedDecision]:
    return list(getattr(request.state, "authz_decisions", []))


# --- the route table --------------------------------------------------------


def test_the_route_table_has_platform_routes_to_weigh() -> None:
    """An empty list would let the test below run over nothing."""
    assert len(PLATFORM_ROUTES) > 20


@pytest.mark.parametrize("route", PLATFORM_ROUTES, ids=str)
async def test_a_non_admin_leaves_exactly_one_refused_row(route: _Route) -> None:
    """Per route: an ordinary signed-in user is refused, and that refusal is one row."""
    request = _request(route.method, route.path, endpoint=route.endpoint)
    arguments = dict.fromkeys(route.params, "x")

    async def call() -> Any:
        """The portal takes the request positionally, the bearer decorator as a keyword."""
        if route.by_token:
            return await route.endpoint(request=request, **arguments)
        return await route.endpoint(request, **arguments)

    with (
        patch("opi.services.user_service.get_user_service", return_value=_user_service()),
        patch("opi.http.auth.user_token_auth.get_user_service", return_value=_user_service()),
        patch(
            "opi.http.auth.user_token_auth._authenticate_bearer",
            AsyncMock(return_value={"email": ORDINARY_USER}),
        ),
        pytest.raises(HTTPException) as refused,
    ):
        await call()

    assert refused.value.status_code == 403
    recorded = _decisions(request)
    assert len(recorded) == 1, f"{route} recorded {len(recorded)} decisions"
    assert recorded[0].action is route.requested
    assert not recorded[0].decision.allowed


@pytest.mark.parametrize("route", PLATFORM_ROUTES, ids=str)
def test_a_platform_route_carries_a_guard(route: _Route) -> None:
    """The action alone does not refuse anything; one of the two guards has to."""
    assert route.by_token or "require_platform_admin(" in inspect.getsource(route.endpoint), (
        f"{route} carries a platform action but calls neither guard"
    )


@pytest.mark.parametrize("route", PLATFORM_ROUTES, ids=str)
def test_a_platform_route_names_no_person_in_its_path(route: _Route) -> None:
    """``resource_path`` stays a year, so the path may hold an id but not a person."""
    assert not (set(route.params) & PERSONAL_PARAMS), f"{route} names a person in its path"


def test_every_caller_of_the_guard_carries_a_platform_action() -> None:
    """The other direction: a route behind the guard without the action gets no row."""
    without_action = []
    for route in app.routes:
        endpoint = getattr(route, "endpoint", None)
        if endpoint is None:
            continue
        try:
            source = inspect.getsource(endpoint)
        except OSError, TypeError:
            continue
        if "require_platform_admin(" not in source:
            continue
        requested = action_of(endpoint)
        if requested is None or rule_for(requested).audience is not Audience.PLATFORM_ADMIN:
            without_action.append(f"{sorted(getattr(route, 'methods', None) or [])} {route.path}")

    assert not without_action, f"these routes sit behind the guard without a platform action: {without_action}"


# --- the helper -------------------------------------------------------------


def test_the_last_outcome_counts_when_a_refusal_turns_into_a_consent() -> None:
    request = _request("POST", "/admin/users/create", endpoint=_endpoint_of("POST", "/admin/users/create"))
    record_platform_decision(request, allowed=False, cause=Cause.STEP_UP_REQUIRED, step_up=False)
    record_platform_decision(request, allowed=True, cause=None, step_up=True)

    recorded = _decisions(request)
    assert len(recorded) == 1
    assert recorded[0].decision.allowed
    assert recorded[0].step_up


def test_the_last_outcome_counts_when_a_consent_turns_into_a_refusal() -> None:
    """The API order: the guard allows, the step-up behind it refuses."""
    request = _request("POST", "/admin/users/create", endpoint=_endpoint_of("POST", "/admin/users/create"))
    record_platform_decision(request, allowed=True, cause=None, step_up=True)
    record_platform_decision(request, allowed=False, cause=Cause.STEP_UP_REQUIRED, step_up=False)

    recorded = _decisions(request)
    assert len(recorded) == 1
    assert not recorded[0].decision.allowed
    assert recorded[0].decision.cause is Cause.STEP_UP_REQUIRED


def test_an_allowed_read_gets_no_row_and_drops_an_earlier_one() -> None:
    """A platform rule has ``read=False``, so the method decides here."""
    request = _request("GET", "/admin/users", endpoint=_endpoint_of("GET", "/admin/users"))
    record_platform_decision(request, allowed=False, cause=Cause.STEP_UP_REQUIRED, step_up=False)
    record_platform_decision(request, allowed=True, cause=None, step_up=True)

    assert _decisions(request) == []


def test_a_refused_read_does_get_a_row() -> None:
    request = _request("GET", "/admin/users", endpoint=_endpoint_of("GET", "/admin/users"))
    record_platform_decision(request, allowed=False, cause=Cause.INSUFFICIENT_ROLE, step_up=False)

    recorded = _decisions(request)
    assert len(recorded) == 1
    assert recorded[0].resource.project == ""
    assert recorded[0].resource.path == "platform/admin/users"


def test_a_route_without_an_action_is_a_fault_and_not_a_refusal() -> None:
    request = _request("POST", "/admin/users/create", endpoint=None)
    with pytest.raises(RuntimeError, match="draagt geen action"):
        record_platform_decision(request, allowed=False, cause=Cause.INSUFFICIENT_ROLE, step_up=False)


def _endpoint_of(method: str, path: str) -> Any:
    for route in PLATFORM_ROUTES:
        if route.method == method and route.path == path:
            return route.endpoint
    raise AssertionError(f"{method} {path} is not in the route table")


# --- the two orders -----------------------------------------------------------


async def test_the_portal_order_leaves_one_step_up_row() -> None:
    """The portal: the step-up falls before the guard, so it records the refusal."""
    endpoint = _endpoint_of("POST", "/admin/users/{user_id}/revoke-sessions")
    request = _request("POST", "/admin/users/{user_id}/revoke-sessions", endpoint=endpoint, email=ADMIN)

    with (
        patch("opi.services.user_service.get_user_service", return_value=_user_service()),
        pytest.raises(HTTPException) as refused,
    ):
        await endpoint(request, user_id="11111111-1111-1111-1111-111111111111")

    assert refused.value.status_code == 403
    recorded = _decisions(request)
    assert len(recorded) == 1
    assert recorded[0].action is Action.PLATFORM_USERS
    assert recorded[0].decision.cause is Cause.STEP_UP_REQUIRED


async def test_the_api_order_leaves_one_step_up_row() -> None:
    """The API: the guard allows first, the route's own step-up refuses after it."""
    from opi.api.v2.router import rotate_project_key_v2

    request = _request("POST", "/api/v2/projects/{project_name}/:rotate-project-key", endpoint=rotate_project_key_v2)
    problem = MagicMock()

    with (
        patch(
            "opi.http.auth.user_token_auth._authenticate_bearer",
            AsyncMock(return_value={"email": ADMIN}),
        ),
        patch("opi.http.auth.user_token_auth.get_user_service", return_value=_user_service()),
        patch("opi.http.auth.otp_step_up.verify_api_step_up", AsyncMock(return_value=problem)),
        patch("opi.http.auth.otp_step_up.step_up_problem_response", return_value="refused"),
    ):
        answer = await rotate_project_key_v2(request=request, project_name="demo")

    assert answer == "refused"
    recorded = _decisions(request)
    assert len(recorded) == 1
    assert recorded[0].action is Action.PLATFORM_PROJECT_KEY
    assert recorded[0].decision.cause is Cause.STEP_UP_REQUIRED


async def test_an_admin_with_a_fresh_step_up_is_one_allowed_row() -> None:
    request = _request("POST", "/admin/platform/sso-storing", endpoint=None, email=ADMIN, fresh_step_up=True)
    request.scope["endpoint"] = _endpoint_of("POST", "/admin/platform/sso-storing")

    with (
        patch("opi.services.user_service.get_user_service", return_value=_user_service()),
        patch("opi.services.step_up.step_up_fresh") as fresh,
    ):
        fresh.get.return_value = True
        user = require_platform_admin(request)

    assert user == {"email": ADMIN}
    recorded = _decisions(request)
    assert len(recorded) == 1
    assert recorded[0].decision.allowed
    assert recorded[0].step_up


# --- the row itself -----------------------------------------------------------


async def test_a_platform_decision_writes_project_null_and_a_summary_without_a_person() -> None:
    """``project`` empty becomes NULL, so the summary starts with ``platform:``."""
    from opi.core.actor import user_actor
    from opi.middleware.audit import _write_rows
    from opi.services.audit import _summary, subject_of

    written = AsyncMock()
    recorded = RecordedDecision(
        action=Action.PLATFORM_USERS,
        resource=Resource(project="", path="platform/admin/users/create"),
        decision=Decision(allowed=True, grant=None),
        step_up=True,
    )
    with patch("opi.middleware.audit.record_action", written):
        from opi.core.audit_trail import Trail

        await _write_rows(
            [recorded],
            actor=user_actor(ADMIN),
            status_code=200,
            origin="10.0.0.7",
            audit_trail=Trail(commit_shas=[], task_id=None, fields={}),
        )

    assert written.await_args is not None
    row = written.await_args.kwargs
    assert row["project"] is None
    assert row["deployment"] is None

    subject = subject_of(row["project"], row["deployment"])
    assert subject is None
    summary = _summary(subject, row["action"], row["allowed"], row["cause"], row["grant"])
    assert summary.startswith("platform:")
    assert "@" not in summary


def test_a_project_decision_keeps_its_project() -> None:
    """The empty-to-NULL rule may not touch an ordinary row."""
    recorded = RecordedDecision(
        action=Action.DEPLOYMENT_DELETE,
        resource=Resource(project="demo", path="project/demo", deployment="live"),
        decision=Decision(allowed=True, grant=Grant(Role.OPS)),
        step_up=True,
    )
    assert (recorded.resource.project or None) == "demo"


# --- the log line -------------------------------------------------------------


async def test_the_api_refusal_logs_no_address(caplog: pytest.LogCaptureFixture) -> None:
    """The audit row carries the actor; the log line does not."""

    @validate_platform_admin_token
    async def route(request: Request) -> str:
        return "uitgevoerd"

    request = _request("POST", "/api/v2/admin/cleanup/trigger", endpoint=None)
    request.scope["endpoint"] = _endpoint_of("POST", "/api/v2/admin/cleanup/trigger")

    with (
        patch(
            "opi.http.auth.user_token_auth._authenticate_bearer",
            AsyncMock(return_value={"email": ORDINARY_USER}),
        ),
        patch("opi.http.auth.user_token_auth.get_user_service", return_value=_user_service()),
        caplog.at_level(logging.WARNING, logger="opi.http.auth.user_token_auth"),
        pytest.raises(HTTPException),
    ):
        await route(request=request)

    assert caplog.records, "the refusal must give a warning"
    assert ORDINARY_USER not in caplog.text
    assert "@" not in caplog.text


async def test_a_platform_route_without_its_own_condition_still_asks_for_a_step_up() -> None:
    """The recorded platform decision carries no grant, so it may not answer this question.

    On the API the guard runs before ``@requires_step_up``, so without this the allowed row
    of the guard would read as "no second factor needed".
    """

    @action(Action.PLATFORM_CLEANUP)
    @validate_platform_admin_token
    @requires_step_up(action=StepUpAction.CLEANUP_START)
    async def route(request: Request) -> str:
        return "uitgevoerd"

    request = _request("POST", "/api/v2/admin/cleanup/trigger", endpoint=route, email=ADMIN)
    verify = AsyncMock(return_value=MagicMock())

    with (
        patch(
            "opi.http.auth.user_token_auth._authenticate_bearer",
            AsyncMock(return_value={"email": ADMIN}),
        ),
        patch("opi.http.auth.user_token_auth.get_user_service", return_value=_user_service()),
        patch("opi.http.auth.otp_step_up.verify_api_step_up", verify),
        patch("opi.http.auth.otp_step_up.step_up_problem_response", return_value="refused"),
    ):
        answer = await route(request=request)

    assert verify.await_count == 1, "the step-up was skipped"
    assert answer == "refused"
    recorded = _decisions(request)
    assert len(recorded) == 1
    assert recorded[0].decision.cause is Cause.STEP_UP_REQUIRED
