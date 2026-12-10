"""The restart route (RC-571): the step-up gate, the 404 and 502, and what the dialog shows.

Same shape as the other action routes measured in ``test_delete_routes_step_up.py``: the
step-up decision is made by ``enforce_route_action`` and read off the request by
``requires_step_up``, so the gate can only be measured through that chain, not by calling
the handler alone.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from opi.http.auth.authz import enforce_route_action
from opi.services.deployment_restart import (
    ComponentRestart,
    DeploymentOnOtherClusterError,
    RestartOutcome,
    RestartResult,
)
from opi.services.members import MemberKind
from opi.services.project_service import ProjectSummary, ProjectUser
from opi.services.step_up import STEP_UP_SESSION_KEY
from opi.web.router import restart_deployment_web

OWNER = "owner@example.org"

PRODUCTION_PROJECT = {
    "name": "demo",
    "deployments": [
        {"name": "prod", "cluster": "local", "environment": "productie", "components": [{"reference": "web"}]}
    ],
    "components": [{"name": "web"}],
}

NON_PRODUCTION_PROJECT = {
    "name": "demo",
    "deployments": [
        {"name": "acc", "cluster": "local", "environment": "acceptatie", "components": [{"reference": "web"}]}
    ],
    "components": [{"name": "web"}],
}


def _project(data: dict[str, Any]) -> ProjectSummary:
    return ProjectSummary(
        name="demo",
        filename="demo.yaml",
        data=data,
        users=[ProjectUser(email=OWNER, roles=["admin", "ops"], type=MemberKind.PERSON)],
    )


def _request(path_params: dict[str, str], *, fresh_step_up: bool) -> SimpleNamespace:
    session = {STEP_UP_SESSION_KEY: datetime.now(UTC).isoformat()} if fresh_step_up else {}
    return SimpleNamespace(
        state=SimpleNamespace(user={"email": OWNER}),
        session=session,
        headers={},
        method="POST",
        url=SimpleNamespace(path="/projects/demo/restart-deployment/prod"),
        scope={"route": SimpleNamespace(endpoint=restart_deployment_web)},
        path_params=path_params,
    )


async def _run(
    path_params: dict[str, str],
    data: dict[str, Any],
    *,
    fresh_step_up: bool,
    restart_result: RestartResult | None = None,
    restart_error: Exception | None = None,
):
    """Let the route gate and then the handler itself decide on this call."""
    store = MagicMock()
    store.get.return_value = _project(data)
    users = MagicMock()
    users.is_platform_admin.return_value = False
    request = _request(path_params, fresh_step_up=fresh_step_up)
    restart_mock = AsyncMock(
        return_value=restart_result or RestartResult("prod", [ComponentRestart("web", RestartOutcome.RESTARTED)]),
        side_effect=restart_error,
    )
    with (
        patch("opi.http.auth.authz.get_project_store", return_value=store),
        patch("opi.http.auth.authz.get_user_service", return_value=users),
        patch("opi.web.router.get_project_store", return_value=store),
        patch("opi.web.router.restart_deployment", new=restart_mock),
    ):
        await enforce_route_action(request)
        response = await restart_deployment_web(request=request, **path_params)
    return response, restart_mock


# ---------------------------------------------------------------------------
# The step-up gate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_restart_on_production_without_step_up_refuses_and_restarts_nothing() -> None:
    with pytest.raises(HTTPException) as excinfo:
        await _run({"project_name": "demo", "deployment_name": "prod"}, PRODUCTION_PROJECT, fresh_step_up=False)
    assert excinfo.value.status_code == 403


@pytest.mark.asyncio
async def test_restart_on_production_with_a_fresh_step_up_succeeds() -> None:
    response, restart_mock = await _run(
        {"project_name": "demo", "deployment_name": "prod"}, PRODUCTION_PROJECT, fresh_step_up=True
    )
    assert response.status_code == 200
    restart_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_non_production_deployment_restarts_without_a_step_up() -> None:
    response, restart_mock = await _run(
        {"project_name": "demo", "deployment_name": "acc"}, NON_PRODUCTION_PROJECT, fresh_step_up=False
    )
    assert response.status_code == 200
    restart_mock.assert_awaited_once()


# ---------------------------------------------------------------------------
# The result in the dialog
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_unknown_deployment_is_a_404() -> None:
    with pytest.raises(HTTPException) as excinfo:
        await _run(
            {"project_name": "demo", "deployment_name": "no-such-deployment"},
            NON_PRODUCTION_PROJECT,
            fresh_step_up=False,
        )
    assert excinfo.value.status_code == 404


@pytest.mark.asyncio
async def test_nothing_restarted_is_a_502_not_a_green_result() -> None:
    """A 200 with a green dialog would report a restart that did not happen."""
    with pytest.raises(HTTPException) as excinfo:
        await _run(
            {"project_name": "demo", "deployment_name": "acc"},
            NON_PRODUCTION_PROJECT,
            fresh_step_up=False,
            restart_result=RestartResult("acc", [ComponentRestart("web", RestartOutcome.FAILED)]),
        )
    assert excinfo.value.status_code == 502


@pytest.mark.asyncio
async def test_a_sleeping_component_shows_up_as_sleeping_not_failed() -> None:
    response, _ = await _run(
        {"project_name": "demo", "deployment_name": "acc"},
        NON_PRODUCTION_PROJECT,
        fresh_step_up=False,
        restart_result=RestartResult("acc", [ComponentRestart("web", RestartOutcome.SLEEPING)]),
    )
    body = response.body.decode()
    assert "Slaapt" in body
    assert "web" in body


@pytest.mark.asyncio
async def test_a_mixed_result_shows_restarted_and_missing_separately() -> None:
    response, _ = await _run(
        {"project_name": "demo", "deployment_name": "acc"},
        NON_PRODUCTION_PROJECT,
        fresh_step_up=False,
        restart_result=RestartResult(
            "acc",
            [ComponentRestart("web", RestartOutcome.RESTARTED), ComponentRestart("worker", RestartOutcome.MISSING)],
        ),
    )
    body = response.body.decode()
    assert "Herstart" in body
    assert "worker" in body
    assert "Nog niet uitgerold" in body


@pytest.mark.asyncio
async def test_a_deployment_of_another_cluster_is_a_400() -> None:
    """Only the instance of that cluster can replace its pods, so this one refuses."""
    with pytest.raises(HTTPException) as excinfo:
        await _run(
            {"project_name": "demo", "deployment_name": "acc"},
            NON_PRODUCTION_PROJECT,
            fresh_step_up=False,
            restart_error=DeploymentOnOtherClusterError("runs on another cluster"),
        )
    assert excinfo.value.status_code == 400
    assert "ander cluster" in excinfo.value.detail
