"""B6: writing the values of a production component asks for a step-up on the API too.

``save_requires_step_up`` is where the demand is weighed, off the difference the change
makes (``tests/test_step_up.py``). What this file measures is the other half: that the API
entrance turns that refusal into the 403 problem detail a route gate gives, instead of
letting it escape as a 500, and that a fresh second factor lets the write through.
"""

from __future__ import annotations

import copy
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from opi.http.auth.otp_step_up import STEP_UP_PROBLEM_TYPE

VALUES = "/api/v2/projects/demo/services/user-env-vars/values/component/web"
HEADERS = {"X-API-Key": "test-key"}


def _project(environment: str = "productie") -> dict[str, Any]:
    return {
        "name": "demo",
        "components": [{"name": "web", "type": "single"}],
        "deployments": [
            {"name": "prod", "cluster": "local", "environment": environment, "components": [{"reference": "web"}]}
        ],
    }


@pytest.fixture
def client() -> TestClient:
    from opi.server import create_app

    return TestClient(create_app())


@pytest.fixture
def project_data() -> dict[str, Any]:
    return _project()


@pytest.fixture(autouse=True)
def write_path(project_data: dict[str, Any]):
    """Everything but the step-up: the store, the git read and the save."""
    project = MagicMock()
    project.name = "demo"
    project.api_key = "test-key"
    project.data = project_data
    project.users = []
    store = MagicMock()
    store.get.return_value = project

    manager = MagicMock()
    manager.get_contents = AsyncMock(side_effect=lambda **_kw: copy.deepcopy(project_data))
    save = AsyncMock(return_value=None)
    manager.save_and_commit_project = save
    manager.close = AsyncMock(return_value=None)
    with (
        patch("opi.http.auth.endpoint_util.get_project_store", return_value=store),
        patch("opi.api.v2.router.get_project_store", return_value=store),
        patch("opi.http.project_edit.ProjectManager", return_value=manager),
        patch("opi.http.project_edit.require_api_action"),
        patch("opi.http.component_values_edit.encode", side_effect=lambda values, _data: dict(values)),
        patch("opi.http.task_helpers.create_async_task", new=AsyncMock(return_value={"task_id": "t-1"})),
    ):
        yield save


def test_a_values_write_on_production_without_a_fresh_factor_is_a_403_problem(client, write_path) -> None:
    response = client.post(VALUES, headers=HEADERS, json={"values": {"A": "1"}})

    assert response.status_code == 403, response.text
    body = response.json()
    assert body["type"] == STEP_UP_PROBLEM_TYPE
    assert body["action"] == "env-vars-manage"
    write_path.assert_not_awaited()


def test_the_same_write_outside_production_goes_through(client, write_path, project_data) -> None:
    project_data.clear()
    project_data.update(_project(environment="acceptatie"))

    response = client.post(VALUES, headers=HEADERS, json={"values": {"A": "1"}})

    assert response.status_code == 202, response.text
    write_path.assert_awaited_once()


def test_a_fresh_second_factor_lets_the_production_write_through(client, write_path) -> None:
    with patch("opi.http.project_edit.ApiAuthority.step_up_is_fresh", return_value=True):
        response = client.post(VALUES, headers=HEADERS, json={"values": {"A": "1"}})

    assert response.status_code == 202, response.text
    write_path.assert_awaited_once()
