"""De koppeling van de uitrolscope aan de taak.

`tests/test_deployments_touched.py` en `tests/test_rollout_scope.py` toetsen de scopefuncties
en `scope_of` zelf. Dit bestand toetst dat de ROUTES die een component- of servicewijziging
schrijven, de uitkomst daarvan ook echt als `deployment_names` in de taakpayload zetten
(RC-418): die koppeling is zelf geen pure functie, en een los pad dat de scope niet
doorgeeft zou zonder deze toets onopgemerkt projectbreed blijven.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opi.api.v2.router import v2_router

HEADERS = {"X-API-Key": "test-key"}


def _project_data() -> dict:
    return {
        "name": "demo",
        "components": [{"name": "web"}, {"name": "ongebruikt"}],
        "deployments": [
            {"name": "productie", "cluster": "local", "components": [{"reference": "web", "image": "nginx:1.21"}]},
            {"name": "acceptatie", "cluster": "local", "components": [{"reference": "web"}]},
            {"name": "zonder-web", "cluster": "local", "components": []},
        ],
    }


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(v2_router)
    return TestClient(app)


@pytest.fixture(autouse=True)
def store():
    project = MagicMock()
    project.name = "demo"
    project.api_key = "test-key"
    project.data = _project_data()
    instance = MagicMock()
    instance.get.return_value = project
    with (
        patch("opi.http.auth.endpoint_util.get_project_store", return_value=instance),
        patch("opi.api.v2.router.get_project_store", return_value=instance),
    ):
        yield instance


@pytest.fixture
def created_task():
    with patch("opi.api.v2.router.create_async_task", new=AsyncMock(return_value={"task_id": "t-1"})) as mock:
        yield mock


@pytest.fixture
def rollout_task():
    """The rollout task of a route that writes in the request (RC-530)."""
    with patch("opi.http.task_helpers.create_async_task", new=AsyncMock(return_value={"task_id": "t-1"})) as mock:
        yield mock


@pytest.fixture
def written():
    import copy

    manager = MagicMock()
    manager.get_contents = AsyncMock(side_effect=lambda **_kw: copy.deepcopy(_project_data()))
    manager.save_and_commit_project = AsyncMock(return_value=None)
    manager.close = AsyncMock(return_value=None)
    with (
        patch("opi.http.project_edit.ProjectManager", return_value=manager),
        patch("opi.http.project_edit.require_api_action"),
    ):
        yield manager


class TestUpdateComponentScoping:
    """Since RC-530 the scope comes from the difference (`deployments_touched`), not the body."""

    def test_een_component_in_twee_deployments_geeft_beide_als_scope(self, client, written, rollout_task) -> None:
        response = client.patch("/api/v2/projects/demo/components/web", headers=HEADERS, json={"description": "nieuw"})

        assert response.status_code == 202, response.text
        payload = rollout_task.call_args.kwargs["payload"]
        assert payload["deployment_names"] == ["acceptatie", "productie"]

    def test_een_component_dat_niemand_gebruikt_rolt_niets_uit(self, client, written, rollout_task) -> None:
        """The answer stays a 202 with a task to poll; its scope is the empty round."""
        response = client.patch(
            "/api/v2/projects/demo/components/ongebruikt", headers=HEADERS, json={"description": "nieuw"}
        )

        assert response.status_code == 202, response.text
        assert rollout_task.call_args.kwargs["payload"]["deployment_names"] == []


class TestAddServiceScoping:
    """Since RC-530 the scope comes from the difference, so selecting at project level is wide."""

    def test_zonder_componentenlijst_blijft_de_taak_projectbreed(self, client, written, rollout_task) -> None:
        response = client.post("/api/v2/projects/demo/services", headers=HEADERS, json={"service": "publish-on-web"})

        assert response.status_code == 202, response.text
        payload = rollout_task.call_args.kwargs["payload"]
        assert payload["deployment_names"] is None

    def test_met_een_component_blijft_de_projectselectie_projectbreed(self, client, written, rollout_task) -> None:
        """The project-level selection changes too, and that is not narrowable to a deployment."""
        response = client.post(
            "/api/v2/projects/demo/services",
            headers=HEADERS,
            json={"service": "publish-on-web", "components": ["web"]},
        )

        assert response.status_code == 202, response.text
        payload = rollout_task.call_args.kwargs["payload"]
        assert payload["deployment_names"] is None


class TestUpdateImageScoping:
    """Replacing an image rolls out the one deployment it was replaced in (RC-607)."""

    def test_replacing_an_image_rolls_out_only_that_deployment(self, client, written, rollout_task) -> None:
        response = client.put(
            "/api/v2/projects/demo/deployments/productie/image",
            headers=HEADERS,
            json={"componentName": "web", "newImageUrl": "nginx:1.22"},
        )

        assert response.status_code == 202, response.text
        assert response.json()["task_type"] == "rollout_project"
        assert rollout_task.call_args.kwargs["payload"]["deployment_names"] == ["productie"]
