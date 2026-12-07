"""Integration tests for the clone-validation endpoint.

What a deployment can and cannot clone from is answered before anything runs. The other
project CRUD endpoints of this file were the v1 routes; they are gone (RC-530, B12) and
their v2 counterparts are measured in ``tests/test_v2_router.py`` and its neighbours.
"""

from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
from opi.services.project_service import ProjectSummary, ProjectUser
from opi.services.project_store import GitProjectStore

if TYPE_CHECKING:
    from fastapi.testclient import TestClient


@pytest.fixture
def mock_auth_project_service() -> Any:
    """Mock project service for authentication."""
    with patch("opi.http.auth.endpoint_util.get_project_store") as mock_get_service:
        mock_service = MagicMock(spec=GitProjectStore)

        test_project = ProjectSummary(
            name="test-project",
            api_key="test-api-key-12345",
            filename="test-project.yaml",
            users=[ProjectUser(email="user@example.com", role="Developer")],
        )

        def get_project(name: str) -> ProjectSummary | None:
            if name == "test-project":
                return test_project
            return None

        mock_service.get = get_project
        mock_get_service.return_value = mock_service
        yield mock_service


@pytest.mark.integration
class TestValidateCloneEndpoint:
    """Tests for the validate clone endpoint.

    These deliberately do NOT mock the validation itself. The previous version mocked
    ``project_manager._clone_manager``, an attribute that had been gone for months, so
    the tests stayed green while every real call answered
    "'ProjectManager' object has no attribute '_clone_manager'". Only the project file
    is faked here; the check that runs is the one the endpoint runs in production.
    """

    def _project_manager_returning(self, project_data: dict[str, Any]) -> MagicMock:
        mock_pm = MagicMock()

        async def mock_get_contents() -> dict[str, Any]:
            return project_data

        async def mock_close() -> None:
            pass

        mock_pm.get_contents = mock_get_contents
        mock_pm.close = mock_close
        return mock_pm

    def test_validate_clone_success(
        self,
        test_client: TestClient,
        mock_auth_project_service: Any,
    ) -> None:
        """A deployment cloning from a deployment that exists validates."""
        mock_pm = self._project_manager_returning(
            {
                "name": "test-project",
                "deployments": [
                    {"name": "productie"},
                    {"name": "staging", "clone-from": {"type": "deployment", "reference": "productie"}},
                ],
            }
        )

        with patch("opi.api.router.ProjectManager", return_value=mock_pm):
            response = test_client.post(
                "/api/projects/test-project/deployments/staging/:validate-clone",
                headers={"X-API-Key": "test-api-key-12345"},
            )

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "valid"
        assert data["validation"]["passed"] is True

    def test_validate_clone_failure(
        self,
        test_client: TestClient,
        mock_auth_project_service: Any,
    ) -> None:
        """A clone source that is not in the project fails, with the reason named."""
        mock_pm = self._project_manager_returning(
            {
                "name": "test-project",
                "deployments": [
                    {"name": "staging", "clone-from": {"type": "deployment", "reference": "verdwenen"}},
                ],
            }
        )

        with patch("opi.api.router.ProjectManager", return_value=mock_pm):
            response = test_client.post(
                "/api/projects/test-project/deployments/staging/:validate-clone",
                headers={"X-API-Key": "test-api-key-12345"},
            )

        assert response.status_code == 422
        data = response.json()
        assert data["status"] == "invalid"
        messages = " ".join(check["message"] for check in data["validation"]["checks"])
        assert "verdwenen" in messages

    def test_validate_clone_without_clone_configuration_is_a_user_error(
        self,
        test_client: TestClient,
        mock_auth_project_service: Any,
    ) -> None:
        """A deployment that clones from nothing answers 422, not 500."""
        mock_pm = self._project_manager_returning({"name": "test-project", "deployments": [{"name": "staging"}]})

        with patch("opi.api.router.ProjectManager", return_value=mock_pm):
            response = test_client.post(
                "/api/projects/test-project/deployments/staging/:validate-clone",
                headers={"X-API-Key": "test-api-key-12345"},
            )

        assert response.status_code == 422
        data = response.json()
        assert data["validation"]["checks"][0]["name"] == "clone_configuration"
