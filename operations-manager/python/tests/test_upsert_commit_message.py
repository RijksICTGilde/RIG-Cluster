"""Tests for the commit message of upsert_deployment image updates.

The message builder previously compared the new image against project_data
*after* the update loop had already written the new image into it, so every
image bump committed as the generic "...: configuration" instead of naming
the changed components.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


@pytest.fixture(autouse=True)
def _accept_component_references():
    """The project fixtures here name components the project itself does not define.

    The stub used to sit on the manager instance; since RC-443 the validator lives on
    DeploymentMutations, one object further, so an instance stub would silently stop
    reaching it.
    """
    with patch(
        "opi.manager.project.deployment_mutations.validate_component_references",
        return_value={"success": True, "error": None},
    ):
        yield


def _make_manager():
    with (
        patch("opi.manager.project_manager.KubectlConnector"),
        patch("opi.services.project_key_secret.ProjectKeySecretHandler"),
        patch("opi.generation.manifests.ManifestGenerator"),
        patch("opi.manager.argo_manager.ArgoManager", return_value=MagicMock()),
        patch("opi.manager.bootstrap_manager.BootstrapManager", return_value=MagicMock()),
        patch("opi.manager.delete_project_manager.DeleteProjectManager", return_value=MagicMock()),
        patch("opi.manager.keycloak_manager.KeycloakManager", return_value=MagicMock()),
        patch("opi.manager.minio_manager.MinioManager", return_value=MagicMock()),
        patch("opi.manager.redis_manager.RedisManager", return_value=MagicMock()),
        patch("opi.manager.pvc_manager.PVCManager", return_value=MagicMock()),
    ):
        from opi.manager.project_manager import ProjectManager

        pm = ProjectManager()
        return pm


def _wire_update_mocks(pm, project_data: dict) -> AsyncMock:
    """Mock the collaborators of the update path; returns the save_and_commit mock."""
    pm.get_contents = AsyncMock(return_value=project_data)
    pm.get_name = AsyncMock(return_value="demo")
    pm.get_deployments = AsyncMock(return_value=project_data["deployments"])
    save = AsyncMock()
    pm.save_and_commit_project = save
    return save


def _project(image: str) -> dict:
    return {
        "name": "demo",
        "deployments": [
            {
                "name": "pr-372",
                "components": [{"reference": "frontend", "image": image}],
            }
        ],
    }


class TestUpsertCommitMessage:
    async def test_image_bump_is_named_in_commit_message(self):
        pm = _make_manager()
        project_data = _project("ghcr.io/org/app:v1")
        save = _wire_update_mocks(pm, project_data)

        with patch("opi.manager.project.deployment_mutations.ensure_approval_requests"):
            result = await pm.upsert_deployment(
                deployment_name="pr-372",
                components=[SimpleNamespace(reference="frontend", image="ghcr.io/org/app:v2", env_vars=None)],
            )

        assert result["success"] is True
        message = save.call_args.args[1]
        assert message == "Update deployment 'pr-372' in project 'demo': frontend image to ghcr.io/org/app:v2"

    async def test_new_component_is_named_in_commit_message(self):
        pm = _make_manager()
        project_data = _project("ghcr.io/org/app:v1")
        save = _wire_update_mocks(pm, project_data)

        with patch("opi.manager.project.deployment_mutations.ensure_approval_requests"):
            result = await pm.upsert_deployment(
                deployment_name="pr-372",
                components=[SimpleNamespace(reference="worker", image="ghcr.io/org/worker:v1", env_vars=None)],
            )

        assert result["success"] is True
        message = save.call_args.args[1]
        assert "add component worker" in message

    async def test_unchanged_image_falls_back_to_configuration(self):
        pm = _make_manager()
        project_data = _project("ghcr.io/org/app:v1")
        save = _wire_update_mocks(pm, project_data)

        with patch("opi.manager.project.deployment_mutations.ensure_approval_requests"):
            result = await pm.upsert_deployment(
                deployment_name="pr-372",
                components=[SimpleNamespace(reference="frontend", image="ghcr.io/org/app:v1", env_vars=None)],
            )

        assert result["success"] is True
        message = save.call_args.args[1]
        assert message == "Update deployment 'pr-372' in project 'demo': configuration"


class TestUpsertConflictRetry:
    """A concurrent-edit conflict must be retried on a fresh read, not fail the task.

    Busy projects (regelrecht) push many image updates per second, so two writers touch
    the same deployment at once and the store raises ConflictError. A single-shot upsert
    failed the task and depended on the caller's pipeline to push again.
    """

    async def test_conflict_is_retried_until_it_lands(self):
        pm = _make_manager()
        save = _wire_update_mocks(pm, _project("ghcr.io/org/app:v1"))
        from opi.services.project_store import ConflictError

        # Conflict once (another writer landed first), then succeed on the fresh re-read.
        save.side_effect = [ConflictError("gewijzigd sinds u begon"), None]

        with patch("opi.manager.project.deployment_mutations.ensure_approval_requests"):
            result = await pm.upsert_deployment(
                deployment_name="pr-372",
                components=[SimpleNamespace(reference="frontend", image="ghcr.io/org/app:v2", env_vars=None)],
            )

        assert result["success"] is True
        assert save.await_count == 2, "the conflict must be retried, not failed"

    async def test_persistent_conflict_returns_a_conflict_not_a_crash(self):
        pm = _make_manager()
        save = _wire_update_mocks(pm, _project("ghcr.io/org/app:v1"))
        from opi.manager.project.deployment_mutations import _UPSERT_CONFLICT_RETRIES
        from opi.services.project_store import ConflictError

        save.side_effect = ConflictError("gewijzigd sinds u begon")  # never resolves

        with patch("opi.manager.project.deployment_mutations.ensure_approval_requests"):
            result = await pm.upsert_deployment(
                deployment_name="pr-372",
                components=[SimpleNamespace(reference="frontend", image="ghcr.io/org/app:v2", env_vars=None)],
            )

        assert result["success"] is False
        assert result["error_type"] == "conflict", result
        assert save.await_count == _UPSERT_CONFLICT_RETRIES, "bounded, not infinite"
