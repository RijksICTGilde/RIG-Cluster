"""
Tests for V2 API flow verification.

Verifies that each V2 endpoint calls create_async_task with the correct
arguments (task_type, project_name, deployment_name, payload) and that
the federation routing path is followed when federation_service is present.
"""

from __future__ import annotations

import copy
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from opi.services.project_service import ProjectSummary, ProjectUser
from opi.services.project_store import GitProjectStore
from opi.services.services import service_entry_config, service_entry_name

if TYPE_CHECKING:
    from collections.abc import Iterator

    from fastapi import FastAPI

SAMPLE_TASK_ID = "550e8400-e29b-41d4-a716-446655440000"
API_KEY = "test-api-key-12345"
HEADERS = {"X-API-Key": API_KEY}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_task(*, task_type: str = "upsert_deployment", status: str = "pending") -> dict[str, Any]:
    return {"task_id": SAMPLE_TASK_ID, "task_type": task_type, "status": status}


def _test_project_data() -> dict[str, Any]:
    """The project file behind ``test-project``, with the components and deployments the
    writes below address."""
    return {
        "name": "test-project",
        # A create fills cluster, namespace and repository in from the project.
        "clusters": ["local"],
        "repositories": [{"name": "main-repo"}],
        # A created project has members: the creator as admin with the hash of their token,
        # and the service account the API calls with. A write that edits neither must leave
        # both alone instead of reading itself as a change to the member list.
        "users": [
            {
                "email": "user@example.com",
                "roles": ["admin"],
                "tokens": [{"name": "cli", "hash": "argon2id$dummy", "created": "2026-01-01T00:00:00+00:00"}],
            },
            {"name": "ci", "type": "service-account", "roles": ["developer"]},
        ],
        "components": [
            {"name": "backend", "type": "single"},
            {"name": "api", "type": "single"},
            {"name": "web", "type": "single"},
        ],
        "deployments": [
            {
                "name": "main",
                "cluster": "local",
                "components": [{"reference": "backend"}, {"reference": "api"}, {"reference": "web"}],
            },
            {"name": "staging", "cluster": "local", "components": [{"reference": "web"}]},
            {"name": "production", "cluster": "local", "components": [{"reference": "web"}]},
        ],
    }


@pytest.fixture
def mock_task_service() -> AsyncMock:
    service = AsyncMock()
    service.create_task.return_value = _make_task()
    return service


@pytest.fixture
def commit_messages() -> list[str]:
    """The commit message of each save, in order; filled by the ``saved`` fixture."""
    return []


@pytest.fixture(autouse=True)
def saved(commit_messages: list[str]) -> Iterator[list[dict[str, Any]]]:
    """The write boundary: since RC-530 a project-file route writes in the request itself,
    and only the rollout goes to the queue. Yields the project as each save offered it."""
    writes: list[dict[str, Any]] = []

    async def _save(data: dict[str, Any], message: str, **_kw: Any) -> None:
        writes.append(copy.deepcopy(data))
        commit_messages.append(message)

    manager = MagicMock()
    manager.get_contents = AsyncMock(side_effect=lambda **_kw: _test_project_data())
    manager.save_and_commit_project = AsyncMock(side_effect=_save)
    manager.close = AsyncMock(return_value=None)
    with (
        patch("opi.http.project_edit.ProjectManager", return_value=manager),
        patch("opi.http.project_edit.require_api_action"),
    ):
        yield writes


def _last_save(writes: list[dict[str, Any]]) -> dict[str, Any]:
    assert writes, "the route saved nothing, so this test measures nothing"
    return writes[-1]


def _written_config(writes: list[dict[str, Any]], service_name: str, *, component: str | None = None) -> Any:
    """The config of *service_name* as the last save left it, on the project or a component."""
    saved_project = _last_save(writes)
    if component is None:
        entries = saved_project.get("services") or []
    else:
        entries = next(c for c in saved_project["components"] if c["name"] == component).get("services") or []
    entry = next(e for e in entries if service_entry_name(e) == service_name)
    return service_entry_config(entry)


@pytest.fixture
def mock_auth_project_service() -> Any:
    """The store, standing in for authentication AND for the existence check the
    config-write routes do before they enqueue: without ``data`` every write below is
    a 404 for a component that the project supposedly does not have."""
    mock_service = MagicMock(spec=GitProjectStore)
    test_project = ProjectSummary(
        name="test-project",
        api_key=API_KEY,
        filename="test-project.yaml",
        users=[ProjectUser(email="user@example.com", role="Developer")],
        data=_test_project_data(),
    )

    def get_project(name: str) -> ProjectSummary | None:
        return test_project if name == "test-project" else None

    mock_service.get = get_project

    with (
        patch("opi.http.auth.endpoint_util.get_project_store", return_value=mock_service),
        patch("opi.api.task_router.get_project_store", return_value=mock_service),
        patch("opi.api.v2.router.get_project_store", return_value=mock_service),
        # The removal guard (RC-484) reads the store from its own module.
        patch("opi.http.task_helpers.get_project_store", return_value=mock_service),
    ):
        yield mock_service


@pytest.fixture
def v2_client(
    mock_settings: Any,
    mock_task_service: AsyncMock,
    mock_auth_project_service: Any,
    app_schoon: FastAPI,
) -> TestClient:
    app_schoon.state.task_service = mock_task_service
    return TestClient(app_schoon)


# ---------------------------------------------------------------------------
# Upsert Deployment - payload flow
# ---------------------------------------------------------------------------


class TestUpsertDeploymentFlow:
    """What an upsert writes, and the rollout it leaves behind."""

    def test_the_rollout_is_scoped_to_that_deployment(
        self, v2_client: TestClient, mock_task_service: AsyncMock
    ) -> None:
        v2_client.post(
            "/api/v2/projects/test-project/:upsert-deployment",
            headers=HEADERS,
            json={
                "deploymentName": "staging",
                "components": [{"reference": "api", "image": "python:3.11"}],
            },
        )

        mock_task_service.create_task.assert_awaited_once()
        call_kwargs = mock_task_service.create_task.call_args[1]
        assert call_kwargs["task_type"] == "rollout_project"
        assert call_kwargs["project_name"] == "test-project"
        assert call_kwargs["deployment_name"] == "staging"

    def test_every_field_of_the_body_lands_on_the_deployment(
        self, v2_client: TestClient, saved: list[dict[str, Any]]
    ) -> None:
        response = v2_client.post(
            "/api/v2/projects/test-project/:upsert-deployment",
            headers=HEADERS,
            json={
                "deploymentName": "pr-7",
                "components": [{"reference": "api", "image": "python:3.11"}],
                "domain_format": "component-deployment-project",
                "subdomain": "myapp",
                "base_domain": "example.com",
            },
        )

        assert response.status_code == 202, response.text
        written = next(d for d in _last_save(saved)["deployments"] if d["name"] == "pr-7")
        assert written["components"] == [{"reference": "api", "image": "python:3.11"}]
        assert "myapp" in str(written)
        assert "example.com" in str(written)

    def test_an_update_commits_what_it_changed_and_not_a_create(
        self, v2_client: TestClient, commit_messages: list[str]
    ) -> None:
        """The message is asked for after the merge, so it knows what the merge did.

        Fixed before it, an update called itself "Add deployment" and lost the image:
        ``change_parts`` is by definition still empty at that point.
        """
        response = v2_client.post(
            "/api/v2/projects/test-project/:upsert-deployment",
            headers=HEADERS,
            json={
                "deploymentName": "staging",
                "components": [{"reference": "web", "image": "python:3.11"}],
            },
        )

        assert response.status_code == 202, response.text
        assert commit_messages == ["Update deployment 'staging' in project 'test-project': web image to python:3.11"]

    def test_a_create_commits_as_a_create(self, v2_client: TestClient, commit_messages: list[str]) -> None:
        response = v2_client.post(
            "/api/v2/projects/test-project/:upsert-deployment",
            headers=HEADERS,
            json={
                "deploymentName": "pr-9",
                "components": [{"reference": "api", "image": "python:3.11"}],
            },
        )

        assert response.status_code == 202, response.text
        assert commit_messages == ["Add deployment 'pr-9' to project 'test-project'"]

    def test_a_clone_source_the_project_does_not_have_is_refused(self, v2_client: TestClient, saved) -> None:
        response = v2_client.post(
            "/api/v2/projects/test-project/:upsert-deployment",
            headers=HEADERS,
            json={
                "deploymentName": "pr-8",
                "components": [{"reference": "api", "image": "python:3.11"}],
                "cloneFrom": "bestaat-niet",
            },
        )

        assert response.status_code == 422, response.text
        assert not saved, "a refused upsert writes nothing"


# ---------------------------------------------------------------------------
# Refresh Project - payload flow
# ---------------------------------------------------------------------------


class TestRefreshProjectFlow:
    """Verify create_async_task is called correctly for refresh project."""

    def test_task_type_and_names(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        mock_task_service.create_task.return_value = _make_task(task_type="refresh_project")

        v2_client.post("/api/v2/projects/test-project/:refresh", headers=HEADERS)

        call_kwargs = mock_task_service.create_task.call_args[1]
        assert call_kwargs["task_type"] == "refresh_project"
        assert call_kwargs["project_name"] == "test-project"
        # refresh_project has no deployment_name
        assert call_kwargs.get("deployment_name") is None

    def test_force_clone_passed_in_payload(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        mock_task_service.create_task.return_value = _make_task(task_type="refresh_project")

        v2_client.post("/api/v2/projects/test-project/:refresh?force_clone=true", headers=HEADERS)

        payload = mock_task_service.create_task.call_args[1]["payload"]
        assert payload["project_name"] == "test-project"
        assert payload["force_clone"] is True

    def test_force_clone_defaults_false(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        mock_task_service.create_task.return_value = _make_task(task_type="refresh_project")

        v2_client.post("/api/v2/projects/test-project/:refresh", headers=HEADERS)

        payload = mock_task_service.create_task.call_args[1]["payload"]
        assert payload["force_clone"] is False


# ---------------------------------------------------------------------------
# Delete Deployment - payload flow
# ---------------------------------------------------------------------------


class TestDeleteDeploymentFlow:
    """Verify create_async_task is called correctly for delete deployment."""

    def test_task_type_and_names(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        mock_task_service.create_task.return_value = _make_task(task_type="delete_deployment")

        v2_client.delete("/api/v2/projects/test-project/production", headers=HEADERS)

        call_kwargs = mock_task_service.create_task.call_args[1]
        assert call_kwargs["task_type"] == "delete_deployment"
        assert call_kwargs["project_name"] == "test-project"
        assert call_kwargs["deployment_name"] == "production"

    def test_payload_contains_names(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        mock_task_service.create_task.return_value = _make_task(task_type="delete_deployment")

        v2_client.delete("/api/v2/projects/test-project/staging", headers=HEADERS)

        payload = mock_task_service.create_task.call_args[1]["payload"]
        assert payload["project_name"] == "test-project"
        assert payload["deployment_name"] == "staging"


# ---------------------------------------------------------------------------
# Update Image - payload flow
# ---------------------------------------------------------------------------


class TestUpdateImageFlow:
    """What an image replacement writes, and the rollout it leaves behind."""

    def test_the_rollout_is_scoped_to_that_deployment(
        self, v2_client: TestClient, mock_task_service: AsyncMock
    ) -> None:
        v2_client.put(
            "/api/v2/projects/test-project/deployments/main/image",
            headers=HEADERS,
            json={"componentName": "web", "newImageUrl": "nginx:1.22"},
        )

        call_kwargs = mock_task_service.create_task.call_args[1]
        assert call_kwargs["task_type"] == "rollout_project"
        assert call_kwargs["project_name"] == "test-project"
        assert call_kwargs["deployment_name"] == "main"

    def test_the_image_lands_on_that_component_only(self, v2_client: TestClient, saved: list[dict[str, Any]]) -> None:
        response = v2_client.put(
            "/api/v2/projects/test-project/deployments/staging/image",
            headers=HEADERS,
            json={"componentName": "web", "newImageUrl": "registry.example.com/api:v2.0"},
        )

        assert response.status_code == 202, response.text
        project = _last_save(saved)
        staging = next(d for d in project["deployments"] if d["name"] == "staging")
        assert staging["components"][0]["image"] == "registry.example.com/api:v2.0"
        main = next(d for d in project["deployments"] if d["name"] == "main")
        assert all("image" not in entry for entry in main["components"]), "another deployment is not touched"

    def test_the_answer_reports_what_it_replaced(self, v2_client: TestClient) -> None:
        response = v2_client.put(
            "/api/v2/projects/test-project/deployments/main/image",
            headers=HEADERS,
            json={"componentName": "web", "newImageUrl": "nginx:latest"},
        )

        assert response.status_code == 202, response.text
        answer = response.json()
        assert answer["image"] == "nginx:latest"
        assert answer["component"] == "web"
        assert answer["deployment"] == "main"
        assert answer["storage_generations"] == {}

    def test_an_uppercase_image_is_refused_rather_than_lowercased(self, v2_client: TestClient, saved) -> None:
        """The shared editable judges the image on every entrance, so the refusal comes
        before anything is written; the normalization behind it is the task path's fallback."""
        response = v2_client.put(
            "/api/v2/projects/test-project/deployments/main/image",
            headers=HEADERS,
            json={"componentName": "web", "newImageUrl": "NGINX:latest"},
        )

        assert response.status_code == 422
        assert "newImageUrl" in response.json()["detail"]["field_errors"]
        assert not saved


# ---------------------------------------------------------------------------
# Clone Database - payload flow
# ---------------------------------------------------------------------------


class TestCloneDatabaseFlow:
    """Verify create_async_task is called correctly for clone database."""

    def test_task_type_and_names(
        self, v2_client: TestClient, mock_task_service: AsyncMock, clone_route_without_guard_and_encryption: None
    ) -> None:
        mock_task_service.create_task.return_value = _make_task(task_type="clone_database")

        v2_client.post(
            "/api/v2/projects/test-project/deployments/staging/:clone-database",
            headers=HEADERS,
            json={
                "sourceHost": "db.example.com",
                "sourcePort": 5432,
                "sourceUsername": "admin",
                "sourcePassword": "secret",
                "sourceDatabase": "appdb",
                "sourceSchema": "app",
            },
        )

        call_kwargs = mock_task_service.create_task.call_args[1]
        assert call_kwargs["task_type"] == "clone_database"
        assert call_kwargs["project_name"] == "test-project"
        assert call_kwargs["deployment_name"] == "staging"

    def test_payload_contains_clone_data(
        self, v2_client: TestClient, mock_task_service: AsyncMock, clone_route_without_guard_and_encryption: None
    ) -> None:
        mock_task_service.create_task.return_value = _make_task(task_type="clone_database")

        v2_client.post(
            "/api/v2/projects/test-project/deployments/production/:clone-database",
            headers=HEADERS,
            json={
                "sourceHost": "db.example.com",
                "sourcePort": 5432,
                "sourceUsername": "admin",
                "sourcePassword": "secret",
                "sourceDatabase": "appdb",
                "sourceSchema": "app",
                "forceClone": True,
            },
        )

        payload = mock_task_service.create_task.call_args[1]["payload"]
        assert payload["project_name"] == "test-project"
        assert payload["deployment_name"] == "production"
        assert payload["source_host"] == "db.example.com"
        assert payload["source_port"] == 5432
        assert payload["source_username"] == "admin"
        assert payload["source_database"] == "appdb"
        assert payload["source_schema"] == "app"
        assert payload["force_clone"] is True


# ---------------------------------------------------------------------------
# Clone Bucket - payload flow
# ---------------------------------------------------------------------------


class TestCloneBucketFlow:
    """Verify create_async_task is called correctly for clone bucket."""

    def test_task_type_and_names(
        self, v2_client: TestClient, mock_task_service: AsyncMock, clone_route_without_guard_and_encryption: None
    ) -> None:
        mock_task_service.create_task.return_value = _make_task(task_type="clone_bucket")

        v2_client.post(
            "/api/v2/projects/test-project/deployments/staging/:clone-bucket",
            headers=HEADERS,
            json={
                "sourceHost": "minio.example.com",
                "sourcePort": 9000,
                "sourceAccessKey": "admin",
                "sourceSecretKey": "secret",
                "sourceBucket": "data",
            },
        )

        call_kwargs = mock_task_service.create_task.call_args[1]
        assert call_kwargs["task_type"] == "clone_bucket"
        assert call_kwargs["project_name"] == "test-project"
        assert call_kwargs["deployment_name"] == "staging"

    def test_payload_contains_clone_data(
        self, v2_client: TestClient, mock_task_service: AsyncMock, clone_route_without_guard_and_encryption: None
    ) -> None:
        mock_task_service.create_task.return_value = _make_task(task_type="clone_bucket")

        v2_client.post(
            "/api/v2/projects/test-project/deployments/main/:clone-bucket",
            headers=HEADERS,
            json={
                "sourceHost": "minio.example.com",
                "sourcePort": 9000,
                "sourceAccessKey": "admin",
                "sourceSecretKey": "secret",
                "sourceBucket": "data",
                "sourceSecure": True,
                "forceClone": True,
            },
        )

        payload = mock_task_service.create_task.call_args[1]["payload"]
        assert payload["project_name"] == "test-project"
        assert payload["deployment_name"] == "main"
        assert payload["source_host"] == "minio.example.com"
        assert payload["source_access_key"] == "admin"
        assert payload["source_bucket"] == "data"
        assert payload["source_secure"] is True
        assert payload["force_clone"] is True


# ---------------------------------------------------------------------------
# Refresh Deployment - payload flow
# ---------------------------------------------------------------------------


class TestRefreshDeploymentFlow:
    """Verify create_async_task is called correctly for refresh deployment."""

    def test_task_type_and_names(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        mock_task_service.create_task.return_value = _make_task(task_type="refresh_deployment")

        v2_client.post(
            "/api/v2/projects/test-project/deployments/main/:refresh",
            headers=HEADERS,
        )

        call_kwargs = mock_task_service.create_task.call_args[1]
        assert call_kwargs["task_type"] == "refresh_deployment"
        assert call_kwargs["project_name"] == "test-project"
        assert call_kwargs["deployment_name"] == "main"

    def test_force_clone_in_payload(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        mock_task_service.create_task.return_value = _make_task(task_type="refresh_deployment")

        v2_client.post(
            "/api/v2/projects/test-project/deployments/staging/:refresh?force_clone=true",
            headers=HEADERS,
        )

        payload = mock_task_service.create_task.call_args[1]["payload"]
        assert payload["force_clone"] is True
        assert payload["project_name"] == "test-project"
        assert payload["deployment_name"] == "staging"


# ---------------------------------------------------------------------------
# Add Component - payload flow
# ---------------------------------------------------------------------------


class TestAddComponentFlow:
    """What an add writes, and the rollout it leaves behind."""

    def test_the_rollout_is_scoped_to_the_deployments_it_touched(
        self, v2_client: TestClient, mock_task_service: AsyncMock
    ) -> None:
        v2_client.post(
            "/api/v2/projects/test-project/components",
            headers=HEADERS,
            json={"name": "mgr", "image": "python:3.13", "deployment_names": ["main"]},
        )

        call_kwargs = mock_task_service.create_task.call_args[1]
        assert call_kwargs["task_type"] == "rollout_project"
        assert call_kwargs["project_name"] == "test-project"
        # The round is read off the difference: only the deployment the component was
        # referenced in has anything to apply.
        assert call_kwargs["payload"]["deployment_names"] == ["main"]

    def test_every_field_of_the_body_lands_on_the_component(
        self, v2_client: TestClient, saved: list[dict[str, Any]]
    ) -> None:
        v2_client.post(
            "/api/v2/projects/test-project/components",
            headers=HEADERS,
            json={
                "name": "mgr",
                "type": "backend",
                "image": "python:3.13",
                "port": 8080,
                "path": "/api",
                "cpu_limit": "500m",
                "memory_limit": "512Mi",
                "root": True,
                "deployment_names": ["main", "staging"],
            },
        )

        written = next(c for c in _last_save(saved)["components"] if c["name"] == "mgr")
        assert written["type"] == "backend"
        assert written["ports"]["inbound"] == [8080]
        assert written["path"] == [{"match": "/api"}]
        assert written["resources"]["limits"] == {"cpu": "500m", "memory": "512Mi"}
        for deployment_name in ("main", "staging"):
            deployment = next(d for d in _last_save(saved)["deployments"] if d["name"] == deployment_name)
            assert any(entry["reference"] == "mgr" for entry in deployment["components"])

    def test_optional_fields_default(self, v2_client: TestClient, saved: list[dict[str, Any]]) -> None:
        v2_client.post(
            "/api/v2/projects/test-project/components",
            headers=HEADERS,
            json={"name": "mgr", "image": "nginx:latest", "deployment_names": ["main"]},
        )

        written = next(c for c in _last_save(saved)["components"] if c["name"] == "mgr")
        assert written["type"] == "single"
        assert written["path"] == [{"match": "/"}]
        assert "resources" not in written


# ---------------------------------------------------------------------------
# Add Component to Deployment - payload flow
# ---------------------------------------------------------------------------


class TestAddComponentToDeploymentFlow:
    """Verify create_async_task is called correctly for add component to deployment."""

    def test_the_rollout_is_scoped_to_that_deployment(
        self, v2_client: TestClient, mock_task_service: AsyncMock
    ) -> None:
        v2_client.post(
            "/api/v2/projects/test-project/deployments/staging/components",
            headers=HEADERS,
            json={"component_name": "api", "image": "nginx:latest"},
        )

        call_kwargs = mock_task_service.create_task.call_args[1]
        assert call_kwargs["task_type"] == "rollout_project"
        assert call_kwargs["project_name"] == "test-project"
        assert call_kwargs["deployment_name"] == "staging"
        assert call_kwargs["payload"]["deployment_names"] == ["staging"]

    def test_the_reference_lands_in_that_deployment(self, v2_client: TestClient, saved: list[dict[str, Any]]) -> None:
        v2_client.post(
            "/api/v2/projects/test-project/deployments/staging/components",
            headers=HEADERS,
            json={"component_name": "api", "image": "python:3.13"},
        )

        deployment = next(d for d in _last_save(saved)["deployments"] if d["name"] == "staging")
        assert {"reference": "api", "image": "python:3.13"} in deployment["components"]


# ---------------------------------------------------------------------------
# Add Service - payload flow
# ---------------------------------------------------------------------------


class TestAddServiceFlow:
    """Verify create_async_task is called correctly for add service."""

    def test_the_rollout_covers_the_whole_project(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        v2_client.post(
            "/api/v2/projects/test-project/services",
            headers=HEADERS,
            json={"service": "postgresql-database"},
        )

        call_kwargs = mock_task_service.create_task.call_args[1]
        assert call_kwargs["task_type"] == "rollout_project"
        assert call_kwargs["project_name"] == "test-project"
        assert call_kwargs["payload"]["deployment_names"] is None

    def test_the_named_components_get_the_service_too(self, v2_client: TestClient, saved: list[dict[str, Any]]) -> None:
        v2_client.post(
            "/api/v2/projects/test-project/services",
            headers=HEADERS,
            json={"service": "minio-storage", "components": ["web", "api"]},
        )

        project = _last_save(saved)
        assert "minio-storage" in [service_entry_name(e) for e in project["services"]]
        for name in ("web", "api"):
            component = next(c for c in project["components"] if c["name"] == name)
            assert "minio-storage" in [service_entry_name(e) for e in component["services"]]

    def test_without_components_only_the_project_gets_it(
        self, v2_client: TestClient, saved: list[dict[str, Any]]
    ) -> None:
        v2_client.post(
            "/api/v2/projects/test-project/services",
            headers=HEADERS,
            json={"service": "postgresql-database"},
        )

        project = _last_save(saved)
        assert "postgresql-database" in [service_entry_name(e) for e in project["services"]]
        for component in project["components"]:
            assert "postgresql-database" not in [service_entry_name(e) for e in component.get("services") or []]

    def test_not_marked_deprecated_in_the_spec(self, v2_client: TestClient) -> None:
        # It was marked deprecated with a successor that never shipped; as it is the
        # append-bind that touches nothing else, the mark has been lifted.
        spec = v2_client.get("/openapi.json").json()
        op = spec["paths"]["/api/v2/projects/{project_name}/services"]["post"]
        assert op.get("deprecated") is not True


# ---------------------------------------------------------------------------
# Configure Service - unified service-config endpoint
# ---------------------------------------------------------------------------


class TestConfigureServiceFlow:
    """Verify the unified service-config surface: the catalog list, the typed
    per-service upsert/clear endpoints, and the read."""

    def test_list_services_is_public_and_registry_driven(self, v2_client: TestClient) -> None:
        response = v2_client.get("/api/v2/services")
        assert response.status_code == 200
        names = {item["name"]: item for item in response.json()["services"]}
        assert names["keycloak"]["targets"] == ["project"]
        assert names["keycloak"]["configurable"] is True
        assert names["namespace-redis"]["configurable"] is False

    def test_openapi_documents_a_typed_body_per_service(self, v2_client: TestClient) -> None:
        # The whole point: each service's fields+enums are explicit on its route,
        # so a client can be generated from the spec (no generic config dict).
        spec = v2_client.get("/openapi.json").json()
        put = spec["paths"]["/api/v2/projects/{project_name}/services/keycloak/config/project"]["put"]
        ref = put["requestBody"]["content"]["application/json"]["schema"]["$ref"]
        assert ref.endswith("KeycloakConfig")
        hc_path = "/api/v2/projects/{project_name}/services/health-check/config/component/{component_name}"
        hc_ref = spec["paths"][hc_path]["put"]["requestBody"]["content"]["application/json"]["schema"]["$ref"]
        scheme = spec["components"]["schemas"][hc_ref.split("/")[-1]]["properties"]["scheme"]
        assert {"none", "tcp", "http", "https"} <= set(scheme["anyOf"][0]["enum"])

    def test_upsert_project_target_writes_the_typed_config(
        self, v2_client: TestClient, mock_task_service: AsyncMock, saved: list[dict[str, Any]]
    ) -> None:
        response = v2_client.put(
            "/api/v2/projects/test-project/services/keycloak/config/project",
            headers=HEADERS,
            json={"template": "algor"},
        )
        assert response.status_code == 202, response.text
        assert mock_task_service.create_task.call_args[1]["task_type"] == "rollout_project"
        assert _written_config(saved, "keycloak") == {"template": "algor"}

    def test_upsert_component_target_writes_on_that_component(
        self, v2_client: TestClient, saved: list[dict[str, Any]]
    ) -> None:
        response = v2_client.put(
            "/api/v2/projects/test-project/services/health-check/config/component/backend",
            headers=HEADERS,
            json={"scheme": "http", "port": 8080},
        )
        assert response.status_code == 202, response.text
        assert _written_config(saved, "health-check", component="backend") == {"scheme": "http", "port": 8080}
        other = next(c for c in _last_save(saved)["components"] if c["name"] == "api")
        assert not any(service_entry_name(e) == "health-check" for e in other.get("services") or [])

    def test_invalid_value_rejected_by_typed_body_before_enqueue(
        self, v2_client: TestClient, mock_task_service: AsyncMock
    ) -> None:
        # The typed body validates at request time: an out-of-enum value -> 422,
        # before any task is enqueued (health-check.scheme is a Literal).
        response = v2_client.put(
            "/api/v2/projects/test-project/services/health-check/config/component/backend",
            headers=HEADERS,
            json={"scheme": "ftp"},
        )
        assert response.status_code == 422
        mock_task_service.create_task.assert_not_called()

    def test_a_wildcard_redirect_uri_is_rejected_before_enqueue(
        self, v2_client: TestClient, mock_task_service: AsyncMock
    ) -> None:
        # De API is de tweede weg naar additional_redirect_uris, naast het formulier:
        # dezelfde regel, en een afwijzing voordat er een taak staat.
        response = v2_client.put(
            "/api/v2/projects/test-project/services/keycloak/config/project",
            headers=HEADERS,
            json={"template": "sso-only", "additional_redirect_uris": ["*"]},
        )
        assert response.status_code == 422
        mock_task_service.create_task.assert_not_called()

        ok = v2_client.put(
            "/api/v2/projects/test-project/services/keycloak/config/project",
            headers=HEADERS,
            json={"template": "sso-only", "additional_redirect_uris": ["https://app.rijksapps.nl/*"]},
        )
        assert ok.status_code == 202

    def test_unsupported_target_has_no_route(self, v2_client: TestClient) -> None:
        # keycloak carries no config at the component layer, so no such route exists.
        response = v2_client.put(
            "/api/v2/projects/test-project/services/keycloak/config/component/backend",
            headers=HEADERS,
            json={"template": "x"},
        )
        assert response.status_code == 404

    def test_unknown_service_has_no_route(self, v2_client: TestClient) -> None:
        response = v2_client.put(
            "/api/v2/projects/test-project/services/not-a-service/config/project",
            headers=HEADERS,
            json={},
        )
        assert response.status_code == 404

    def test_upsert_requires_api_key(self, v2_client: TestClient) -> None:
        response = v2_client.put(
            "/api/v2/projects/test-project/services/keycloak/config/project",
            json={"template": "x"},
        )
        assert response.status_code == 401

    def test_read_returns_config_across_targets(self, v2_client: TestClient) -> None:
        from types import SimpleNamespace

        stored = SimpleNamespace(data={"services": [{"name": "keycloak", "config": {"template": "algor"}}]})
        with patch("opi.api.v2.router.get_project_store") as get_store:
            get_store.return_value.get.return_value = stored
            response = v2_client.get("/api/v2/projects/test-project/services/keycloak/config", headers=HEADERS)
        assert response.status_code == 200
        assert response.json()["configurations"] == [{"target": "project", "config": {"template": "algor"}}]

    def test_clear_on_a_config_that_is_not_there_changes_nothing(self, v2_client: TestClient) -> None:
        response = v2_client.delete(
            "/api/v2/projects/test-project/services/keycloak/config/project",
            headers=HEADERS,
        )
        # Clearing config that is not there is still a success; the rollout task reports a
        # round it did not have to make.
        assert response.status_code == 202, response.text
        assert response.json()["changed"] is False


@contextmanager
def _stored_invites(*active: dict[str, Any]) -> Iterator[list[dict[str, Any]]]:
    """`invite.active` holds exactly these entries, for the read AND for the write.

    Yields the project as each save offered it: the write happens in the request since
    RC-530, so both the pre-check in the router and the merge read this same state.
    """
    from types import SimpleNamespace

    def stored() -> dict[str, Any]:
        return {
            "name": "test-project",
            "services": [{"name": "invite", "config": {"default-language": "nl", "active": list(active)}}],
        }

    writes: list[dict[str, Any]] = []

    async def _save(data: dict[str, Any], _message: str, **_kw: Any) -> None:
        writes.append(copy.deepcopy(data))

    store = MagicMock()
    store.get.return_value = SimpleNamespace(data=stored())
    manager = MagicMock()
    manager.get_contents = AsyncMock(side_effect=lambda **_kw: stored())
    manager.save_and_commit_project = AsyncMock(side_effect=_save)
    manager.close = AsyncMock(return_value=None)
    with (
        patch("opi.api.v2.router.get_project_store", return_value=store),
        patch("opi.http.project_edit.ProjectManager", return_value=manager),
    ):
        yield writes


class TestSingularServiceConfigSurface:
    """`invite.active` is a list in the file and ONE entry over the API.

    A facade, declared by the service itself (`api_singular_lists`), and it may only
    exist while it is true: a file holding more than one entry is refused, never shown
    as one and never overwritten by one. The project file is the only place an invitation
    exists, so that overwrite would be unrecoverable.
    """

    _PATH = "/api/v2/projects/test-project/services/invite/config/project"

    def test_openapi_takes_one_invite_and_no_array(self, v2_client: TestClient) -> None:
        spec = v2_client.app.openapi()  # type: ignore[attr-defined]
        put = spec["paths"][self._PATH.replace("test-project", "{project_name}")]["put"]
        ref = put["requestBody"]["content"]["application/json"]["schema"]["$ref"]
        assert ref.endswith("InviteConfigSingular")
        active = spec["components"]["schemas"][ref.split("/")[-1]]["properties"]["active"]
        # No array anywhere in the field: an entry, or null. This is the whole point.
        branches = [active, *active.get("anyOf", [])]
        assert not any(branch.get("type") == "array" for branch in branches)
        assert any(branch.get("$ref", "").endswith("InviteEntry") for branch in branches)
        assert active["x-api-singular"] is True

    def test_openapi_keeps_the_list_on_the_patch_route(self, v2_client: TestClient) -> None:
        # The way out of the facade stays list-shaped, and stays documented as such.
        spec = v2_client.app.openapi()  # type: ignore[attr-defined]
        path = self._PATH.replace("test-project", "{project_name}") + "/active"
        patch_op = spec["paths"][path]["patch"]
        ref = patch_op["requestBody"]["content"]["application/json"]["schema"]["$ref"]
        add = spec["components"]["schemas"][ref.split("/")[-1]]["properties"]["add"]
        assert any(branch.get("type") == "array" for branch in [add, *add.get("anyOf", [])])
        assert "single-entry surface" in patch_op["description"]

    def test_put_takes_one_invite_and_stores_a_list(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        with _stored_invites() as writes:
            response = v2_client.put(
                self._PATH,
                headers=HEADERS,
                json={"default-language": "en", "active": {"key": "geheim", "realm-roles": ["editor"]}},
            )
        assert response.status_code == 202
        # The storage shape is untouched: what lands is the list it always was.
        assert _written_config(writes, "invite") == {
            "default-language": "en",
            "active": [{"key": "geheim", "realm-roles": ["editor"]}],
        }

    def test_put_without_the_list_writes_no_list(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        with _stored_invites({"key": "eerste"}) as writes:
            response = v2_client.put(self._PATH, headers=HEADERS, json={"default-language": "en"})
        assert response.status_code == 202
        assert _written_config(writes, "invite") == {"default-language": "en"}

    def test_put_null_clears_the_list(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        with _stored_invites({"key": "eerste"}) as writes:
            response = v2_client.put(self._PATH, headers=HEADERS, json={"active": None})
        assert response.status_code == 202
        assert _written_config(writes, "invite") == {"active": []}

    def test_put_is_refused_when_the_file_holds_two(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        with _stored_invites({"key": "eerste"}, {"key": "tweede"}):
            response = v2_client.put(
                self._PATH, headers=HEADERS, json={"active": {"key": "derde", "realm-roles": ["editor"]}}
            )
        assert response.status_code == 409
        detail = response.json()["detail"]
        assert "2 entries" in detail
        assert "PATCH /api/v2/projects/{project_name}/services/invite/config/project/active" in detail
        mock_task_service.create_task.assert_not_called()

    def test_a_put_that_ignores_the_list_is_refused_too(
        self, v2_client: TestClient, mock_task_service: AsyncMock
    ) -> None:
        # The dangerous case: the PUT replaces the whole block, so a body that never
        # mentions `active` deletes both invites just as thoroughly.
        with _stored_invites({"key": "eerste"}, {"key": "tweede"}):
            response = v2_client.put(self._PATH, headers=HEADERS, json={"default-language": "en"})
        assert response.status_code == 409
        mock_task_service.create_task.assert_not_called()

    def test_read_returns_the_one_invite_as_an_object(self, v2_client: TestClient) -> None:
        with _stored_invites({"key": "eerste", "realm-roles": ["viewer"]}):
            response = v2_client.get("/api/v2/projects/test-project/services/invite/config", headers=HEADERS)
        assert response.status_code == 200
        config = response.json()["configurations"][0]["config"]
        assert config["active"] == {"key": "eerste", "realm-roles": ["viewer"]}

    def test_read_of_an_empty_list_is_no_invite(self, v2_client: TestClient) -> None:
        with _stored_invites():
            response = v2_client.get("/api/v2/projects/test-project/services/invite/config", headers=HEADERS)
        assert response.status_code == 200
        assert response.json()["configurations"][0]["config"]["active"] is None

    def test_read_is_refused_when_the_file_holds_two(self, v2_client: TestClient) -> None:
        with _stored_invites({"key": "eerste"}, {"key": "tweede"}):
            response = v2_client.get("/api/v2/projects/test-project/services/invite/config", headers=HEADERS)
        assert response.status_code == 409
        assert "hide the others" in response.json()["detail"]

    def test_patch_is_the_way_to_a_second_invite(self, v2_client: TestClient, saved: list[dict[str, Any]]) -> None:
        response = v2_client.patch(
            self._PATH + "/active",
            headers=HEADERS,
            json={"add": [{"key": "tweede", "realm-roles": ["editor"]}]},
        )

        assert response.status_code == 202, response.text
        assert _written_config(saved, "invite")["active"] == [{"key": "tweede", "realm-roles": ["editor"]}]

    def test_delete_still_clears_the_whole_block(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        # Deliberately NOT refused: DELETE says "clear this config" and does exactly that,
        # facade or no facade. Refusing it would leave a project with several invites no
        # way back at all.
        with _stored_invites({"key": "eerste"}, {"key": "tweede"}) as writes:
            response = v2_client.delete(self._PATH, headers=HEADERS)
        assert response.status_code == 202
        # The service stays selected; only its config goes, invites included.
        assert _written_config(writes, "invite") in (None, {})


class TestDeUitnodigingscodeIsTerugTeLezen:
    """De code IS de uitnodiging, dus een leesantwoord geeft hem terug.

    Dit was eerder andersom bedoeld, en het is een besluit van de eigenaar dat het nu zo
    is. Drie argumenten, en ze staan voluit in de moduletoelichting van
    ``opi/services/catalog/invite``: (1) wie de code niet kan teruglezen kan de
    uitnodiging niet versturen, alleen vervangen, waarmee een link die al onderweg is
    ongeldig wordt; (2) hij is niet geheim in de gewone zin, want wie de link heeft kan
    hem inwisselen; (3) verbergen voor de projecteigenaar beschermt niemand, die heeft de
    projectsleutel al.

    Deze klasse legt de belofte net zo hard vast als de oude belofte lag, en houdt de
    enkelvoudige gevel eromheen (``api_singular_lists``) in stand.
    """

    _READ = "/api/v2/projects/test-project/services/invite/config"

    def test_de_lezing_geeft_de_code_terug(self, v2_client: TestClient) -> None:
        with _stored_invites({"key": "de-echte-code", "realm-roles": ["viewer"]}):
            response = v2_client.get(self._READ, headers=HEADERS)

        assert response.status_code == 200
        config = response.json()["configurations"][0]["config"]
        # Door de enkelvoudige gevel heen, en met de code erin.
        assert config["active"]["key"] == "de-echte-code"

    def test_de_spec_zegt_dat_de_code_terugkomt(self, v2_client: TestClient) -> None:
        """Een belofte die niet in het document staat, bestaat niet voor een client."""
        spec = v2_client.app.openapi()  # type: ignore[attr-defined]
        key = spec["components"]["schemas"]["InviteEntry"]["properties"]["key"]

        assert "RETURNED by a read" in key["description"]

    def test_het_aanmaken_kan_een_gegenereerde_code_melden(self, v2_client: TestClient) -> None:
        """De andere helft van het besluit: bij het aanmaken krijg je hem ook."""
        spec = v2_client.app.openapi()  # type: ignore[attr-defined]
        generated = spec["components"]["schemas"]["ServiceConfigWrittenResponse"]["properties"]["generated"]

        assert generated["description"]
        assert "invite" in generated["description"]

    def test_a_list_service_without_the_marker_keeps_its_list(self, v2_client: TestClient) -> None:
        # The facade is a declaration, not a rule about lists: sleep-mode.match and
        # cross-domain-access declare nothing, so their bodies stay list-shaped.
        spec = v2_client.app.openapi()  # type: ignore[attr-defined]
        put = spec["paths"]["/api/v2/projects/{project_name}/services/sleep-mode/config/project"]["put"]
        ref = put["requestBody"]["content"]["application/json"]["schema"]["$ref"]
        assert ref.endswith("SleepModeConfig")
        match = spec["components"]["schemas"][ref.split("/")[-1]]["properties"]["match"]
        assert any(branch.get("type") == "array" for branch in [match, *match.get("anyOf", [])])


# ---------------------------------------------------------------------------
# Federation routing - task_service vs federation_service
# ---------------------------------------------------------------------------


class TestFederationRouting:
    """When federation_service is on app.state, tasks route through it."""

    @pytest.fixture
    def mock_federation_service(self) -> AsyncMock:
        service = AsyncMock()
        service.resolve_cluster.return_value = "target-cluster-1"
        service.create_task.return_value = _make_task(task_type="upsert_deployment")
        return service

    @pytest.fixture
    def v2_client_with_federation(
        self,
        mock_settings: Any,
        mock_task_service: AsyncMock,
        mock_auth_project_service: Any,
        mock_federation_service: AsyncMock,
    ) -> TestClient:
        from opi.server import create_app

        app: FastAPI = create_app()
        app.state.task_service = mock_task_service
        app.state.federation_service = mock_federation_service
        return TestClient(app)

    def test_federation_resolves_cluster_and_creates_task(
        self,
        v2_client_with_federation: TestClient,
        mock_federation_service: AsyncMock,
        mock_task_service: AsyncMock,
    ) -> None:
        """When federation_service exists, it should be used instead of task_service."""
        v2_client_with_federation.post(
            "/api/v2/projects/test-project/:upsert-deployment",
            headers=HEADERS,
            json={
                "deploymentName": "main",
                "components": [{"reference": "web", "image": "nginx:latest"}],
            },
        )

        # Federation service should be called
        mock_federation_service.resolve_cluster.assert_awaited_once_with("test-project", "main")
        mock_federation_service.create_task.assert_awaited_once()
        federation_call = mock_federation_service.create_task.call_args[1]
        assert federation_call["task_type"] == "rollout_project"
        assert federation_call["project_name"] == "test-project"
        assert federation_call["target_cluster"] == "target-cluster-1"

        # Local task_service.create_task should NOT be called
        mock_task_service.create_task.assert_not_awaited()

    def test_without_federation_uses_local_task_service(
        self,
        v2_client: TestClient,
        mock_task_service: AsyncMock,
    ) -> None:
        """Without federation_service, task_service.create_task is called directly."""
        mock_task_service.create_task.return_value = _make_task(task_type="delete_deployment")

        v2_client.delete("/api/v2/projects/test-project/staging", headers=HEADERS)

        mock_task_service.create_task.assert_awaited_once()
        call_kwargs = mock_task_service.create_task.call_args[1]
        assert call_kwargs["task_type"] == "delete_deployment"
        assert call_kwargs["cluster"] == "local"  # from mock_settings.CLUSTER_MANAGER

    def test_federation_receives_full_payload(
        self,
        v2_client_with_federation: TestClient,
        mock_federation_service: AsyncMock,
    ) -> None:
        """Federation create_task receives the complete payload dict."""
        mock_federation_service.create_task.return_value = _make_task(task_type="rollout_project")

        v2_client_with_federation.put(
            "/api/v2/projects/test-project/deployments/main/image",
            headers=HEADERS,
            json={"componentName": "web", "newImageUrl": "nginx:1.22"},
        )

        federation_call = mock_federation_service.create_task.call_args[1]
        assert federation_call["payload"]["project_name"] == "test-project"
        assert federation_call["payload"]["deployment_names"] == ["main"]


# ---------------------------------------------------------------------------
# Task service not called before create_async_task returns
# ---------------------------------------------------------------------------


class TestNoBlockingBehavior:
    """V2 endpoints must return immediately - no wait_for_task_completion."""

    def test_upsert_does_not_wait(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        """Ensure task_service.get_task is never called by the endpoint itself."""
        mock_task_service.create_task.return_value = _make_task(task_type="upsert_deployment")

        v2_client.post(
            "/api/v2/projects/test-project/:upsert-deployment",
            headers=HEADERS,
            json={
                "deploymentName": "main",
                "components": [{"reference": "web", "image": "nginx:latest"}],
            },
        )

        # The endpoint should never poll for task status
        mock_task_service.get_task.assert_not_awaited()

    def test_add_component_does_not_wait(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        mock_task_service.create_task.return_value = _make_task(task_type="add_component")

        v2_client.post(
            "/api/v2/projects/test-project/components",
            headers=HEADERS,
            json={"name": "web", "image": "nginx:latest", "deployment_names": ["main"]},
        )

        mock_task_service.get_task.assert_not_awaited()

    def test_delete_does_not_wait(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        mock_task_service.create_task.return_value = _make_task(task_type="delete_deployment")

        v2_client.delete("/api/v2/projects/test-project/staging", headers=HEADERS)

        mock_task_service.get_task.assert_not_awaited()
