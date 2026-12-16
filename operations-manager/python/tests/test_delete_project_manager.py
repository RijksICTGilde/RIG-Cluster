"""Tests for DeleteProjectManager orchestration logic.

Verifies separation of concerns:
- delete_deployment() only handles deployment-level resources (no infrastructure cleanup)
- delete_project() handles project-level cleanup (infrastructure, Keycloak realm) after deployments
- _cleanup_project_infrastructure() runs only when project uses namespace-specific services
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.manager.delete_project_manager import DeleteProjectManager
from opi.utils.naming import (
    generate_argocd_appproject_prefix,
    generate_gitops_argocd_application_path,
    get_output_filename_from_template,
)
from tests.deployment_removal_helper import remove_from_project_file_edit

if TYPE_CHECKING:
    from pathlib import Path


def _make_project_manager_mock() -> MagicMock:
    """Create a mock ProjectManager with common defaults."""
    mock_pm = AsyncMock()
    mock_pm.get_name = AsyncMock(return_value="test-project")
    # Geen voortgangsmanager: de delete-stappen melden dan niets.
    mock_pm.get_progress_manager = MagicMock(return_value=None)
    mock_pm._kubectl_connector = AsyncMock()
    mock_pm._kubectl_connector.delete_namespace = AsyncMock(return_value=True)
    mock_pm._kubectl_connector.remove_argocd_application_finalizers = AsyncMock(return_value=True)
    mock_pm._kubectl_connector._run_kubectl_command = AsyncMock(return_value=("", "", 0))
    mock_pm._keycloak_manager = AsyncMock()
    mock_pm._keycloak_manager.delete_resources_for_deployment = AsyncMock(return_value={"operations": [], "errors": []})
    mock_pm._minio_manager = AsyncMock()
    mock_pm._minio_manager.delete_resources_for_deployment = AsyncMock(return_value={"operations": [], "errors": []})
    # Deze deployment noemt seaweedfs-storage niet, dus de guard in delete_deployment
    # slaat die tak over. Een AsyncMock zegt uit zichzelf overal ja.
    mock_pm._project_file_handler.deployment_uses_service = MagicMock(return_value=False)
    mock_pm._ensure_database_manager = AsyncMock()
    mock_pm._ensure_database_manager.return_value = AsyncMock()
    mock_pm._ensure_database_manager.return_value.delete_resources_for_deployment = AsyncMock(
        return_value={"operations": [], "errors": []}
    )
    mock_pm._manifest_generator = MagicMock()
    mock_pm._manifest_generator.create_kustomization_files = MagicMock(return_value=True)

    # Git connectors
    mock_gitops = AsyncMock()
    mock_gitops.ensure_repo_cloned = AsyncMock()
    mock_gitops.get_working_dir = AsyncMock(return_value="/tmp/gitops")
    mock_gitops.commit_and_push = AsyncMock()

    # Dezelfde vorm als GitConnector.mutate_and_push: de mutatie draait en zijn uitkomst komt
    # terug. Een kale AsyncMock zou de mutatie nooit aanroepen.
    async def _mutate_and_push(message, mutate):
        return await mutate()

    mock_gitops.mutate_and_push = AsyncMock(side_effect=_mutate_and_push)
    mock_pm.get_argo_workspace = AsyncMock(return_value=mock_gitops)

    mock_git_projects = AsyncMock()
    mock_git_projects.ensure_repo_cloned = AsyncMock()
    mock_git_projects.commit_and_push = AsyncMock()
    mock_git_projects.file_exists = AsyncMock(return_value=True)
    mock_git_projects.delete_file = AsyncMock()
    mock_pm.get_git_connector_for_project_files = AsyncMock(return_value=mock_git_projects)

    mock_git_deploy = AsyncMock()
    mock_git_deploy.ensure_repo_cloned = AsyncMock()
    mock_git_deploy.get_working_dir = AsyncMock(return_value="/tmp/deploy-repo")
    mock_pm.get_deployment_workspace = AsyncMock(return_value=mock_git_deploy)

    mock_pm.get_contents = AsyncMock()
    mock_pm.get_deployment_by_name = AsyncMock()
    mock_pm.get_deployments = AsyncMock()
    mock_pm._keycloak_manager._get_project_keycloak_config_for_cluster = AsyncMock(return_value=None)

    return mock_pm


def _make_project_data(
    services: list | None = None,
    deployments: list | None = None,
    repositories: list | None = None,
) -> dict:
    """Create minimal project data."""
    return {
        "name": "test-project",
        "services": services or [],
        "deployments": deployments
        or [
            {
                "name": "pr-42",
                "cluster": "local",
                "namespace": "test-project",
                "repository": "main-repo",
                "components": [{"reference": "web"}],
            }
        ],
        "repositories": repositories or [{"name": "main-repo", "path": ""}],
    }


def _make_deployment(name: str = "pr-42", cluster: str = "local", namespace: str = "test-project") -> dict:
    return {
        "name": name,
        "cluster": cluster,
        "namespace": namespace,
        "repository": "main-repo",
        "components": [{"reference": "web"}],
    }


# ---------------------------------------------------------------------------
# _cleanup_project_infrastructure tests
# ---------------------------------------------------------------------------


class TestCleanupProjectInfrastructure:
    """Test _cleanup_project_infrastructure method."""

    @pytest.mark.asyncio
    async def test_skipped_when_no_namespace_services(self):
        """Infrastructure cleanup should be skipped when project has no namespace-specific services."""
        mock_pm = _make_project_manager_mock()
        manager = DeleteProjectManager(mock_pm)

        project_data = _make_project_data(services=["postgresql-database"])
        deletion_results: dict = {"operations": [], "errors": []}

        await manager._cleanup_project_infrastructure("test-project", "local", project_data, deletion_results)

        # No infrastructure operations should have been added
        infra_ops = [op for op in deletion_results["operations"] if op["type"].startswith("infrastructure_")]
        assert len(infra_ops) == 0

    @pytest.mark.asyncio
    async def test_skipped_when_no_services_at_all(self):
        """Infrastructure cleanup should be skipped when project has no services."""
        mock_pm = _make_project_manager_mock()
        manager = DeleteProjectManager(mock_pm)

        project_data = _make_project_data(services=[])
        deletion_results: dict = {"operations": [], "errors": []}

        await manager._cleanup_project_infrastructure("test-project", "local", project_data, deletion_results)

        infra_ops = [op for op in deletion_results["operations"] if op["type"].startswith("infrastructure_")]
        assert len(infra_ops) == 0

    @pytest.mark.asyncio
    async def test_runs_when_namespace_postgresql_service(self):
        """Infrastructure cleanup should run when project uses namespace-postgresql-database."""
        mock_pm = _make_project_manager_mock()
        manager = DeleteProjectManager(mock_pm)

        project_data = _make_project_data(
            services=["namespace-postgresql-database"],
            repositories=[{"name": "main-repo", "path": ""}],
        )
        deletion_results: dict = {"operations": [], "errors": []}

        mock_argo = AsyncMock()
        mock_argo.refresh_application = AsyncMock(return_value=True)
        mock_argo.application_exists = AsyncMock(return_value=False)

        with (
            patch("opi.manager.delete_project_manager.create_argo_connector", return_value=mock_argo),
            patch("opi.manager.project.deployment_removal.create_argo_connector", return_value=mock_argo),
            patch("os.path.exists", return_value=False),
        ):
            await manager._cleanup_project_infrastructure("test-project", "local", project_data, deletion_results)

        # Should have infrastructure operations
        infra_ops = [op for op in deletion_results["operations"] if op["type"].startswith("infrastructure_")]
        assert len(infra_ops) > 0

    @pytest.mark.asyncio
    async def test_failed_infra_namespace_delete_is_surfaced_not_swallowed(self):
        """A failed namespace delete must fail loudly, not be reported as success.

        delete_namespace uses --ignore-not-found, so a genuinely absent namespace returns
        True; a False is a real failure (e.g. an RBAC 403). Regression: OPI used to label
        that False as "not_found" and return overall success, silently leaking the
        namespace.
        """
        mock_pm = _make_project_manager_mock()
        mock_pm._kubectl_connector.delete_namespace = AsyncMock(return_value=False)
        manager = DeleteProjectManager(mock_pm)

        project_data = _make_project_data(
            services=["namespace-postgresql-database"],
            repositories=[{"name": "main-repo", "path": ""}],
        )
        deletion_results: dict = {"operations": [], "errors": [], "success": True}

        mock_argo = AsyncMock()
        mock_argo.refresh_application = AsyncMock(return_value=True)
        mock_argo.application_exists = AsyncMock(return_value=False)

        with (
            patch("opi.manager.delete_project_manager.create_argo_connector", return_value=mock_argo),
            patch("opi.manager.project.deployment_removal.create_argo_connector", return_value=mock_argo),
            patch("os.path.exists", return_value=False),
        ):
            await manager._cleanup_project_infrastructure("test-project", "local", project_data, deletion_results)

        ns_ops = [op for op in deletion_results["operations"] if op["type"] == "infrastructure_namespace_deletion"]
        assert ns_ops, "expected an infrastructure_namespace_deletion operation"
        assert ns_ops[-1]["status"] == "error", "a failed delete must be reported as error, not not_found"
        assert deletion_results["success"] is False
        assert deletion_results["errors"], "the failure must be surfaced in errors"

    @pytest.mark.asyncio
    async def test_runs_when_namespace_redis_service(self):
        """Infrastructure cleanup should run when project uses namespace-redis."""
        mock_pm = _make_project_manager_mock()
        manager = DeleteProjectManager(mock_pm)

        project_data = _make_project_data(
            services=["namespace-redis"],
            repositories=[{"name": "main-repo", "path": ""}],
        )
        deletion_results: dict = {"operations": [], "errors": []}

        mock_argo = AsyncMock()
        mock_argo.refresh_application = AsyncMock(return_value=True)
        mock_argo.application_exists = AsyncMock(return_value=False)

        with (
            patch("opi.manager.delete_project_manager.create_argo_connector", return_value=mock_argo),
            patch("opi.manager.project.deployment_removal.create_argo_connector", return_value=mock_argo),
            patch("os.path.exists", return_value=False),
        ):
            await manager._cleanup_project_infrastructure("test-project", "local", project_data, deletion_results)

        infra_ops = [op for op in deletion_results["operations"] if op["type"].startswith("infrastructure_")]
        assert len(infra_ops) > 0

    @pytest.mark.asyncio
    async def test_runs_when_dict_service_format(self):
        """Infrastructure cleanup should work with dict-style service configuration."""
        mock_pm = _make_project_manager_mock()
        manager = DeleteProjectManager(mock_pm)

        project_data = _make_project_data(
            services=[{"namespace-postgresql-database": {"config": {"instances": 2}}}],
            repositories=[{"name": "main-repo", "path": ""}],
        )
        deletion_results: dict = {"operations": [], "errors": []}

        mock_argo = AsyncMock()
        mock_argo.refresh_application = AsyncMock(return_value=True)
        mock_argo.application_exists = AsyncMock(return_value=False)

        with (
            patch("opi.manager.delete_project_manager.create_argo_connector", return_value=mock_argo),
            patch("opi.manager.project.deployment_removal.create_argo_connector", return_value=mock_argo),
            patch("os.path.exists", return_value=False),
        ):
            await manager._cleanup_project_infrastructure("test-project", "local", project_data, deletion_results)

        infra_ops = [op for op in deletion_results["operations"] if op["type"].startswith("infrastructure_")]
        assert len(infra_ops) > 0

    @pytest.mark.asyncio
    async def test_deletes_argocd_folder_when_exists(self):
        """Should delete infrastructure ArgoCD folder and commit when it exists."""
        mock_pm = _make_project_manager_mock()
        manager = DeleteProjectManager(mock_pm)

        project_data = _make_project_data(
            services=["namespace-postgresql-database"],
            repositories=[{"name": "main-repo", "path": ""}],
        )
        deletion_results: dict = {"operations": [], "errors": []}

        mock_argo = AsyncMock()
        mock_argo.refresh_application = AsyncMock(return_value=True)
        mock_argo.application_exists = AsyncMock(return_value=False)

        with (
            patch("opi.manager.delete_project_manager.create_argo_connector", return_value=mock_argo),
            patch("opi.manager.project.deployment_removal.create_argo_connector", return_value=mock_argo),
            patch("os.path.exists", return_value=True),
            patch("shutil.rmtree") as mock_rmtree,
        ):
            await manager._cleanup_project_infrastructure("test-project", "local", project_data, deletion_results)

        # Verify rmtree was called for the ArgoCD folder
        mock_rmtree.assert_called()

        # Verify gitops commit was made
        gitops_connector = await mock_pm.get_argo_workspace()
        gitops_connector.mutate_and_push.assert_awaited()

        # Verify success operation recorded
        folder_ops = [
            op for op in deletion_results["operations"] if op["type"] == "infrastructure_argocd_folder_deletion"
        ]
        assert len(folder_ops) == 1
        assert folder_ops[0]["status"] == "success"

    @pytest.mark.asyncio
    async def test_errors_are_captured_not_raised(self):
        """Errors during infrastructure cleanup should be captured in results, not raised."""
        mock_pm = _make_project_manager_mock()
        mock_pm.get_argo_workspace = AsyncMock(side_effect=RuntimeError("git error"))
        manager = DeleteProjectManager(mock_pm)

        project_data = _make_project_data(services=["namespace-postgresql-database"])
        deletion_results: dict = {"operations": [], "errors": []}

        await manager._cleanup_project_infrastructure("test-project", "local", project_data, deletion_results)

        assert len(deletion_results["errors"]) > 0
        assert "git error" in deletion_results["errors"][0]


# ---------------------------------------------------------------------------
# _delete_project_argocd_folder tests
# ---------------------------------------------------------------------------


class TestDeleteProjectArgocdFolder:
    """Test _delete_project_argocd_folder method."""

    @pytest.mark.asyncio
    async def test_deletes_folder_and_refreshes_root_app(self):
        """Should delete the project ArgoCD folder, commit, and refresh user-applications."""
        mock_pm = _make_project_manager_mock()
        manager = DeleteProjectManager(mock_pm)
        deletion_results: dict = {"operations": [], "errors": []}

        mock_argo = AsyncMock()
        mock_argo.refresh_application = AsyncMock(return_value=True)

        with (
            patch("opi.manager.delete_project_manager.create_argo_connector", return_value=mock_argo),
            patch("opi.manager.project.deployment_removal.create_argo_connector", return_value=mock_argo),
            patch("os.path.exists", return_value=True),
            patch("shutil.rmtree") as mock_rmtree,
        ):
            verwijderd = await manager._delete_project_argocd_folder("test-project", "local", deletion_results)

        # True is het signaal voor de hermeting: de map ging uit git, dus het AppProject
        # komt eraan en er valt op te wachten.
        assert verwijderd is True
        mock_rmtree.assert_called_once_with("/tmp/gitops/local/test-project")

        gitops_connector = await mock_pm.get_argo_workspace()
        gitops_connector.mutate_and_push.assert_awaited()
        mock_argo.refresh_application.assert_called_once_with("user-applications", hard_refresh=True)

        folder_ops = [op for op in deletion_results["operations"] if op["type"] == "project_argocd_folder_deletion"]
        assert len(folder_ops) == 1
        assert folder_ops[0]["status"] == "success"
        assert folder_ops[0]["target"] == "local/test-project"

    @pytest.mark.asyncio
    async def test_not_found_when_folder_missing(self):
        """Should record not_found and not commit when the folder does not exist."""
        mock_pm = _make_project_manager_mock()
        manager = DeleteProjectManager(mock_pm)
        deletion_results: dict = {"operations": [], "errors": []}

        with patch("os.path.exists", return_value=False):
            verwijderd = await manager._delete_project_argocd_folder("test-project", "local", deletion_results)

        # False: de map ging niet uit git, dus de hermeting wacht niet op een AppProject
        # dat nooit is weggehaald.
        assert verwijderd is False
        commit_ops = [op for op in deletion_results["operations"] if op["type"] == "project_argocd_gitops_commit"]
        assert commit_ops == [], "zonder map valt er niets te committen"

        folder_ops = [op for op in deletion_results["operations"] if op["type"] == "project_argocd_folder_deletion"]
        assert len(folder_ops) == 1
        assert folder_ops[0]["status"] == "not_found"
        assert deletion_results["errors"] == []

    @pytest.mark.asyncio
    async def test_missing_folder_is_an_error_when_the_project_had_deployments(self):
        """Een map die er HOORT te zijn en er niet is, is een fout en geen schouderophalen.

        Dit is de wees uit de generale doorloop: vijf projecten waren weg (projectbestand
        404, namespace weg) terwijl hun map in zad-argo-user-applications bleef staan. De
        root-application maakte hun Application telkens opnieuw aan, die faalde op
        'app path does not exist', en met retry limit -1 gebeurde dat elke 30 seconden
        opnieuw. Ze waren met kubectl niet weg te krijgen.

        De poort is dat `success` op False gaat: daarop hangt of het projectbestand
        verwijderd wordt, en juist dat mag niet gebeuren zolang de map er nog staat.
        """
        mock_pm = _make_project_manager_mock()
        # The deployment's Application still stands, so the re-measurement proves something
        # really does hang off the folder.
        mock_pm._kubectl_connector.argocd_application_exists = AsyncMock(return_value=True)
        mock_pm._kubectl_connector.resource_exists = AsyncMock(return_value=True)
        manager = DeleteProjectManager(mock_pm)
        deletion_results: dict = {"operations": [], "errors": [], "success": True}

        with patch("os.path.exists", return_value=False):
            verwijderd = await manager._delete_project_argocd_folder(
                "test-project", "local", deletion_results, deployments=[{"name": "dep1", "namespace": "test-project"}]
            )

        assert verwijderd is False
        folder_ops = [op for op in deletion_results["operations"] if op["type"] == "project_argocd_folder_deletion"]
        assert len(folder_ops) == 1
        assert folder_ops[0]["status"] == "missing"
        assert deletion_results["errors"], "een ontbrekende map hoort een fout op te leveren"
        assert deletion_results["success"] is False, (
            "success moet False worden, anders wordt het projectbestand alsnog weggegooid "
            "en blijft de map als wees achter"
        )

    @pytest.mark.asyncio
    async def test_missing_folder_counts_as_done_when_argocd_resources_are_gone(self):
        """A second round of a deletion that already removed the folder carries on.

        The first round took the folder out of git and then stopped halfway. Without this the
        next round refuses on the missing folder forever, so the deletion can never finish.
        """
        mock_pm = _make_project_manager_mock()
        mock_pm._kubectl_connector.argocd_application_exists = AsyncMock(return_value=False)
        mock_pm._kubectl_connector.resource_exists = AsyncMock(return_value=False)
        manager = DeleteProjectManager(mock_pm)
        deletion_results: dict = {"operations": [], "errors": [], "success": True}

        with patch("os.path.exists", return_value=False):
            verwijderd = await manager._delete_project_argocd_folder(
                "test-project", "local", deletion_results, deployments=[{"name": "dep1", "namespace": "test-project"}]
            )

        assert verwijderd is False, "the folder did not leave git in THIS round, so there is nothing to wait for"
        folder_ops = [op for op in deletion_results["operations"] if op["type"] == "project_argocd_folder_deletion"]
        assert len(folder_ops) == 1
        assert folder_ops[0]["status"] == "already_gone"
        assert deletion_results["errors"] == []
        assert deletion_results["success"] is True

    @pytest.mark.asyncio
    async def test_missing_folder_stays_an_error_when_the_measurement_fails(self):
        """An unreadable measurement is no proof, so the step refuses as it did before."""
        mock_pm = _make_project_manager_mock()
        mock_pm._kubectl_connector.argocd_application_exists = AsyncMock(return_value=None)
        mock_pm._kubectl_connector.resource_exists = AsyncMock(return_value=None)
        manager = DeleteProjectManager(mock_pm)
        deletion_results: dict = {"operations": [], "errors": [], "success": True}

        with patch("os.path.exists", return_value=False):
            await manager._delete_project_argocd_folder(
                "test-project", "local", deletion_results, deployments=[{"name": "dep1", "namespace": "test-project"}]
            )

        folder_ops = [op for op in deletion_results["operations"] if op["type"] == "project_argocd_folder_deletion"]
        assert folder_ops[0]["status"] == "missing"
        assert deletion_results["success"] is False

    @pytest.mark.asyncio
    async def test_de_beslissing_valt_binnen_de_gelockte_mutatie(self):
        """De aanwezigheid van de map wordt op een VERSE checkout bepaald.

        De connector wordt gecached op de project-manager en `ensure_repo_cloned` fetcht
        hooguit eenmaal per proces, en `git fetch` verplaatst alleen de remote refs, niet de
        werkboom. `mutate_and_push` reset eerst naar de remote en past daarna de mutatie toe,
        dus de beslissing hoort IN die mutatie te staan en niet ervoor: beslissen op een oude
        checkout is hoe de vijf verweesde ArgoCD-mappen ontstonden.
        """
        mock_pm = _make_project_manager_mock()
        manager = DeleteProjectManager(mock_pm)
        deletion_results: dict = {"operations": [], "errors": [], "success": True}
        gitops_connector = await mock_pm.get_argo_workspace()

        bekeken: list[str] = []

        async def _mutate_and_push(message, mutate):
            assert not bekeken, f"de map is bekeken voordat de stand ververst werd: {bekeken}"
            return await mutate()

        gitops_connector.mutate_and_push = AsyncMock(side_effect=_mutate_and_push)

        def _exists(path):
            bekeken.append(path)
            return True

        with (
            patch("opi.manager.delete_project_manager.create_argo_connector", return_value=AsyncMock()),
            patch("opi.manager.project.deployment_removal.create_argo_connector", return_value=AsyncMock()),
            patch("os.path.exists", side_effect=_exists),
            patch("shutil.rmtree"),
        ):
            await manager._delete_project_argocd_folder("test-project", "local", deletion_results)

        assert "/tmp/gitops/local/test-project" in bekeken
        gitops_connector.mutate_and_push.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_errors_are_captured_not_raised(self):
        """Errors should be captured in results, not raised."""
        mock_pm = _make_project_manager_mock()
        mock_pm.get_argo_workspace = AsyncMock(side_effect=RuntimeError("git error"))
        manager = DeleteProjectManager(mock_pm)
        deletion_results: dict = {"operations": [], "errors": [], "success": True}

        verwijderd = await manager._delete_project_argocd_folder("test-project", "local", deletion_results)

        assert verwijderd is False
        assert len(deletion_results["errors"]) > 0
        assert "git error" in deletion_results["errors"][0]
        assert deletion_results["success"] is False, "een mislukte opruiming mag niet als geslaagd doorgaan"


# ---------------------------------------------------------------------------
# delete_deployment tests (separation of concerns)
# ---------------------------------------------------------------------------


class TestDeleteDeploymentSeparation:
    """Verify delete_deployment does NOT perform infrastructure cleanup."""

    @pytest.mark.asyncio
    async def test_argocd_403_is_not_reported_as_a_failed_deletion(self):
        """ArgoCD returns 403 for an app that is already gone, and for an app whose
        AppProject was deleted first. Either way the Application is gone or will be garbage
        collected, so this counts as deleted instead of as an error. Regression: a deployment
        whose app WAS deleted still showed 'Error waiting for ArgoCD app deletion'."""
        mock_pm = _make_project_manager_mock()
        manager = DeleteProjectManager(mock_pm)

        mock_argo = AsyncMock()
        mock_argo.refresh_application = AsyncMock(return_value=True)
        mock_argo.application_exists = AsyncMock(side_effect=PermissionError("permission denied"))

        with (
            patch("opi.manager.delete_project_manager.create_argo_connector", return_value=mock_argo),
            patch("opi.manager.project.deployment_removal.create_argo_connector", return_value=mock_argo),
            patch("os.path.exists", return_value=False),
        ):
            result = await remove_from_project_file_edit(
                manager,
                "test-project",
                _make_deployment("pr-42"),
                _make_project_data(deployments=[]),
            )

        assert not any("ArgoCD app deletion" in str(e) for e in result["errors"]), result["errors"]
        wait_ops = [op for op in result["operations"] if op["type"] == "argocd_app_gitops_deletion"]
        assert wait_ops, "the deletion must be recorded"
        assert wait_ops[0]["status"] == "success", wait_ops

    @pytest.mark.asyncio
    async def test_de_appproject_en_repo_bestanden_zijn_weg_voor_de_kustomization_herbouw(self, tmp_path: Path) -> None:
        """Dezelfde valkuil als bij delete_deployment (RC-265): de kustomization werd eerst
        herbouwd en noemde dan nog de AppProject en de repository-bestanden die er na de
        verwijdering niet meer waren. Nu gaat de herbouw NA die twee verwijderingen."""
        mock_pm = _make_project_manager_mock()
        manager = DeleteProjectManager(mock_pm)

        werkmap = tmp_path / "argo-applications"
        project_dir = werkmap / "local" / "test-project"
        project_dir.mkdir(parents=True)
        gitops = await mock_pm.get_argo_workspace()
        gitops.get_working_dir = AsyncMock(return_value=str(werkmap))

        argocd_app_path = werkmap / generate_gitops_argocd_application_path("local", "test-project", "pr-42")
        appproject_name = generate_argocd_appproject_prefix("test-project", "test-project")
        appproject_path = project_dir / get_output_filename_from_template(
            "argocd-appproject.yaml.jinja", appproject_name
        )
        repo_paths = [
            project_dir / get_output_filename_from_template(template, "test-project-main-repo")
            for template in ["argo-repository-https.yaml.jinja", "argo-repository.yaml.jinja"]
        ]
        for pad in [argocd_app_path, appproject_path, *repo_paths]:
            pad.write_text("kind: Placeholder\n")

        nog_aanwezig_bij_herbouw: list[bool] = []

        def _herbouw(output_dir: str, **kwargs) -> bool:
            nog_aanwezig_bij_herbouw.append(appproject_path.exists() or any(p.exists() for p in repo_paths))
            return True

        mock_pm._manifest_generator.create_kustomization_files = MagicMock(side_effect=_herbouw)

        mock_argo = AsyncMock()
        mock_argo.refresh_application = AsyncMock(return_value=True)
        mock_argo.application_exists = AsyncMock(return_value=False)

        with (
            patch("opi.manager.delete_project_manager.create_argo_connector", return_value=mock_argo),
            patch("opi.manager.project.deployment_removal.create_argo_connector", return_value=mock_argo),
            patch("os.path.exists", side_effect=os.path.exists),
        ):
            result = await remove_from_project_file_edit(
                manager, "test-project", _make_deployment("pr-42"), _make_project_data(deployments=[])
            )

        assert nog_aanwezig_bij_herbouw == [False], (
            "de AppProject en/of de repository-bestanden stonden nog toen de kustomization herbouwd werd"
        )
        assert not appproject_path.exists()
        assert not any(p.exists() for p in repo_paths)
        assert [op for op in result["operations"] if op["type"] == "argocd_cleanup"] == [], result["errors"]


class TestDeleteProjectOrchestration:
    """Verify delete_project calls infrastructure + realm cleanup after deployments."""

    @pytest.mark.asyncio
    async def test_keycloak_cleanup_uses_derived_names_when_no_config_exists(self):
        """Without a config entry the cleanup still runs, on names derived from project+cluster.

        It used to be skipped, which left the realm AND the master-realm admin user behind
        for good; that account carries the shared OTP credential. Both names come
        deterministically from project and cluster, so a missing config block is no reason
        to leave them. A project that never used Keycloak gets three ``not_found``
        operations out of it and no failures.
        """
        mock_pm = _make_project_manager_mock()
        mock_pm._keycloak_manager._get_project_keycloak_config_for_cluster = AsyncMock(return_value=None)

        deployment = _make_deployment()
        project_data = _make_project_data(deployments=[deployment])
        mock_pm.get_contents = AsyncMock(return_value=project_data)
        mock_pm.get_deployments = AsyncMock(return_value=[deployment])

        mock_project = MagicMock()
        mock_project.filename = "test-project.yaml"
        mock_project_service = MagicMock()
        mock_project_service.get = MagicMock(return_value=mock_project)
        mock_project_service.remove_project = MagicMock(return_value=True)

        manager = DeleteProjectManager(mock_pm)

        with (
            patch.object(manager, "delete_deployment", new_callable=AsyncMock) as mock_delete_dep,
            patch.object(manager, "_cleanup_project_infrastructure", new_callable=AsyncMock),
            patch.object(manager, "_cleanup_project_keycloak_realm", new_callable=AsyncMock) as mock_realm_cleanup,
            patch.object(manager, "_delete_project_file", new_callable=AsyncMock) as mock_delete_file,
            patch(
                "opi.manager.delete_project_manager.get_project_store",
                return_value=mock_project_service,
            ),
            patch("opi.manager.delete_project_manager.settings") as mock_settings,
            patch("opi.manager.delete_project_manager.SubdomainConnector") as mock_subdomain_cls,
        ):
            mock_settings.CLUSTER_MANAGER = "local"
            mock_delete_dep.return_value = {"success": True, "operations": [], "errors": []}
            mock_delete_file.return_value = {"success": True, "operations": [], "errors": []}
            mock_subdomain_cls.return_value.delete_by_project = AsyncMock(return_value=0)

            await manager.delete_project("test-project")

        mock_realm_cleanup.assert_called_once()
        kwargs = mock_realm_cleanup.call_args.kwargs
        assert kwargs["kc_config"]["realm"], "a realm name must be derived, not left empty"
        assert kwargs["kc_config"]["username"], "an admin username must be derived, not left empty"

    @pytest.mark.asyncio
    async def test_cleanup_skipped_when_deployment_deletion_fails(self):
        """Infrastructure/realm cleanup should be skipped when deployment deletion fails (non-force)."""
        mock_pm = _make_project_manager_mock()
        deployment = _make_deployment()
        project_data = _make_project_data(
            services=["namespace-postgresql-database"],
            deployments=[deployment],
        )
        mock_pm.get_contents = AsyncMock(return_value=project_data)
        mock_pm.get_deployments = AsyncMock(return_value=[deployment])

        mock_project = MagicMock()
        mock_project.filename = "test-project.yaml"
        mock_project_service = MagicMock()
        mock_project_service.get = MagicMock(return_value=mock_project)

        manager = DeleteProjectManager(mock_pm)

        with (
            patch.object(manager, "delete_deployment", new_callable=AsyncMock) as mock_delete_dep,
            patch.object(manager, "_cleanup_project_infrastructure", new_callable=AsyncMock) as mock_infra_cleanup,
            patch.object(manager, "_cleanup_project_keycloak_realm", new_callable=AsyncMock) as mock_realm_cleanup,
            patch(
                "opi.manager.delete_project_manager.get_project_store",
                return_value=mock_project_service,
            ),
            patch("opi.manager.delete_project_manager.settings") as mock_settings,
            patch("opi.manager.delete_project_manager.SubdomainConnector") as mock_subdomain_cls,
        ):
            mock_settings.CLUSTER_MANAGER = "local"
            # Deployment deletion fails
            mock_delete_dep.return_value = {
                "success": False,
                "operations": [],
                "errors": ["Namespace deletion failed"],
            }
            mock_subdomain_cls.return_value.delete_by_project = AsyncMock(return_value=0)

            result = await manager.delete_project("test-project")

        # Infrastructure and realm cleanup should NOT have been called
        mock_infra_cleanup.assert_not_called()
        mock_realm_cleanup.assert_not_called()
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_force_mode_continues_cleanup_on_failure(self):
        """In force mode, infrastructure cleanup should proceed even if deployment deletion fails."""
        mock_pm = _make_project_manager_mock()
        deployment = _make_deployment()
        project_data = _make_project_data(
            services=["namespace-postgresql-database"],
            deployments=[deployment],
        )
        mock_pm.get_contents = AsyncMock(return_value=project_data)
        mock_pm.get_deployments = AsyncMock(return_value=[deployment])

        mock_project = MagicMock()
        mock_project.filename = "test-project.yaml"
        mock_project_service = MagicMock()
        mock_project_service.get = MagicMock(return_value=mock_project)
        mock_project_service.remove_project = MagicMock(return_value=True)

        manager = DeleteProjectManager(mock_pm)

        with (
            patch.object(manager, "delete_deployment", new_callable=AsyncMock) as mock_delete_dep,
            patch.object(manager, "_cleanup_project_infrastructure", new_callable=AsyncMock) as mock_infra_cleanup,
            patch.object(manager, "_cleanup_project_keycloak_realm", new_callable=AsyncMock),
            patch.object(manager, "_delete_project_file", new_callable=AsyncMock) as mock_delete_file,
            patch(
                "opi.manager.delete_project_manager.get_project_store",
                return_value=mock_project_service,
            ),
            patch("opi.manager.delete_project_manager.settings") as mock_settings,
            patch("opi.manager.delete_project_manager.SubdomainConnector") as mock_subdomain_cls,
        ):
            mock_settings.CLUSTER_MANAGER = "local"
            mock_delete_dep.return_value = {
                "success": False,
                "operations": [],
                "errors": ["Some error"],
            }
            mock_delete_file.return_value = {"success": True, "operations": [], "errors": []}
            mock_subdomain_cls.return_value.delete_by_project = AsyncMock(return_value=0)

            await manager.delete_project("test-project", force=True)

        # In force mode, infrastructure cleanup SHOULD be called despite deployment error
        mock_infra_cleanup.assert_called_once()

    @pytest.mark.asyncio
    async def test_project_with_no_deployments(self):
        """delete_project should still clean up infrastructure when project has no deployments."""
        mock_pm = _make_project_manager_mock()
        project_data = _make_project_data(
            services=["namespace-postgresql-database"],
            deployments=[],
        )
        mock_pm.get_contents = AsyncMock(return_value=project_data)
        mock_pm.get_deployments = AsyncMock(return_value=[])

        mock_project = MagicMock()
        mock_project.filename = "test-project.yaml"
        mock_project_service = MagicMock()
        mock_project_service.get = MagicMock(return_value=mock_project)
        mock_project_service.remove_project = MagicMock(return_value=True)

        manager = DeleteProjectManager(mock_pm)

        with (
            patch.object(manager, "_cleanup_project_infrastructure", new_callable=AsyncMock) as mock_infra_cleanup,
            patch.object(manager, "_cleanup_project_keycloak_realm", new_callable=AsyncMock),
            patch.object(manager, "_cleanup_orphaned_argocd_resources", new_callable=AsyncMock),
            patch.object(manager, "_delete_project_file", new_callable=AsyncMock) as mock_delete_file,
            patch(
                "opi.manager.delete_project_manager.get_project_store",
                return_value=mock_project_service,
            ),
            patch("opi.manager.delete_project_manager.settings") as mock_settings,
            patch("opi.manager.delete_project_manager.SubdomainConnector") as mock_subdomain_cls,
        ):
            mock_settings.CLUSTER_MANAGER = "local"
            mock_delete_file.return_value = {"success": True, "operations": [], "errors": []}
            mock_subdomain_cls.return_value.delete_by_project = AsyncMock(return_value=0)

            result = await manager.delete_project("test-project")

        # Infrastructure cleanup should still be called (project-level, not deployment-level)
        mock_infra_cleanup.assert_called_once()
        assert result["success"] is True


class TestSeaweedfsUitgesteldOpruimen:
    """seaweedfs-storage declareert CleanupStrategy.DEFERRED, dus geen van de drie
    verwijderpaden mag de bucket, de identiteit of de policy direct weghalen zolang er
    een bewaartermijn geldt.
    """

    @staticmethod
    def _seaweedfs_deployment() -> dict:
        deployment = _make_deployment()
        deployment["services"] = ["seaweedfs-storage"]
        return deployment

    @staticmethod
    def _mock_pm() -> MagicMock:
        """Het mock-project uit _make_project_manager_mock, met de uitgestelde tak van elke
        manager op een echt antwoord: een kale AsyncMock geeft een coroutine terug waar de
        code een dict uitpakt.
        """
        mock_pm = _make_project_manager_mock()
        leeg = {"operations": [], "errors": []}
        for manager in (mock_pm._minio_manager, mock_pm._seaweedfs_manager):
            manager.handle_service_removal = AsyncMock(return_value=leeg)
        mock_pm._ensure_database_manager.return_value.handle_service_removal = AsyncMock(return_value=leeg)
        mock_pm._project_file_handler.deployment_uses_service = MagicMock(
            side_effect=lambda _yaml, _naam, soorten: "seaweedfs-storage" in soorten
        )
        return mock_pm

    @pytest.mark.asyncio
    async def test_yaml_change_geeft_de_markeringsdienst_door(self) -> None:
        mock_pm = self._mock_pm()
        deployment = self._seaweedfs_deployment()
        previous_yaml = _make_project_data(services=["seaweedfs-storage"], deployments=[deployment])
        marked = AsyncMock()

        mock_argo = AsyncMock()
        mock_argo.refresh_application = AsyncMock(return_value=True)
        mock_argo.application_exists = AsyncMock(return_value=False)

        with (
            patch("opi.manager.delete_project_manager.create_argo_connector", return_value=mock_argo),
            patch("opi.manager.project.deployment_removal.create_argo_connector", return_value=mock_argo),
            patch("os.path.exists", return_value=False),
        ):
            await remove_from_project_file_edit(
                DeleteProjectManager(mock_pm),
                "test-project",
                deployment,
                _make_project_data(deployments=[]),
                marked_for_deletion_service=marked,
                previous_yaml=previous_yaml,
            )

        aanroep = mock_pm._seaweedfs_manager.handle_service_removal.await_args
        assert aanroep is not None, "de dienst zat op de deployment, dus deze tak moet lopen"
        assert aanroep.kwargs["marked_for_deletion_service"] is marked

    @pytest.mark.asyncio
    async def test_yaml_change_laat_de_namespace_staan_bij_alleen_deze_dienst(self) -> None:
        # Zonder has_seaweedfs in has_deferred ging de namespace, en daarmee het secret
        # {deployment}-seaweedfs, meteen weg.
        mock_pm = self._mock_pm()
        deployment = self._seaweedfs_deployment()
        previous_yaml = _make_project_data(services=["seaweedfs-storage"], deployments=[deployment])
        marked = AsyncMock()

        mock_argo = AsyncMock()
        mock_argo.refresh_application = AsyncMock(return_value=True)
        mock_argo.application_exists = AsyncMock(return_value=False)

        with (
            patch("opi.manager.delete_project_manager.create_argo_connector", return_value=mock_argo),
            patch("opi.manager.project.deployment_removal.create_argo_connector", return_value=mock_argo),
            patch("os.path.exists", return_value=False),
        ):
            await remove_from_project_file_edit(
                DeleteProjectManager(mock_pm),
                "test-project",
                deployment,
                _make_project_data(deployments=[]),
                marked_for_deletion_service=marked,
                previous_yaml=previous_yaml,
            )

        gemarkeerd = {aanroep.kwargs["resource_type"] for aanroep in marked.mark_resource.await_args_list}
        assert "namespace" in gemarkeerd, gemarkeerd
        mock_pm._kubectl_connector.delete_namespace.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_delete_deployment_markeert_altijd(self) -> None:
        """RC-484, D1: an explicit delete marks first too, so the data stays recoverable
        for the grace period."""
        mock_pm = self._mock_pm()
        deployment = self._seaweedfs_deployment()
        project_data = _make_project_data(services=["seaweedfs-storage"], deployments=[deployment])
        mock_pm.get_contents = AsyncMock(return_value=project_data)
        mock_pm.get_deployment_by_name = AsyncMock(return_value=deployment)

        mock_argo = AsyncMock()
        mock_argo.refresh_application = AsyncMock(return_value=True)
        mock_argo.application_exists = AsyncMock(return_value=False)

        mock_project = MagicMock()
        mock_project.filename = "test-project.yaml"
        mock_project_store = MagicMock()
        mock_project_store.get = MagicMock(return_value=mock_project)

        with (
            patch("opi.manager.delete_project_manager.create_argo_connector", return_value=mock_argo),
            patch("opi.manager.project.deployment_removal.create_argo_connector", return_value=mock_argo),
            patch("opi.manager.delete_project_manager.get_project_store", return_value=mock_project_store),
            patch("opi.manager.project.deployment_removal.get_project_store", return_value=mock_project_store),
            patch("os.path.exists", return_value=False),
            patch("opi.core.database_pools.get_database_pool", return_value=MagicMock()),
            patch("opi.services.marked_for_deletion_service.MarkedForDeletionService", return_value=AsyncMock()),
        ):
            await DeleteProjectManager(mock_pm).delete_deployment("test-project", "pr-42")

        mock_pm._seaweedfs_manager.handle_service_removal.assert_awaited_once()
        mock_pm._seaweedfs_manager.delete_resources_for_deployment.assert_not_awaited()


class TestSendEmailOpruimenBijVerwijderen:
    """RC-401: het mailaccount van een deployment is van DIE deployment, dus het gaat mee
    als de deployment verdwijnt (toets 14) en ook als alleen de dienst van de deployment
    afgaat, zonder dat de hele deployment weg is.
    """

    @staticmethod
    def _deployment_met_mail() -> dict:
        deployment = _make_deployment()
        deployment["services"] = ["send-email"]
        return deployment

    @pytest.mark.asyncio
    async def test_delete_deployment_ruimt_het_mailaccount_op(self) -> None:
        mock_pm = _make_project_manager_mock()
        deployment = self._deployment_met_mail()
        project_data = _make_project_data(services=["send-email"], deployments=[deployment])
        mock_pm.get_contents = AsyncMock(return_value=project_data)
        mock_pm.get_deployment_by_name = AsyncMock(return_value=deployment)
        mock_pm._project_file_handler.deployment_uses_service = MagicMock(
            side_effect=lambda _yaml, _naam, soorten: "send-email" in soorten
        )
        mock_pm._mail_manager = AsyncMock()
        mock_pm._mail_manager.handle_service_removal = AsyncMock(
            return_value={
                "operations": [{"type": "mail_account_deleted", "account": "project-test-project-pr-42-abcdef"}],
                "errors": [],
            }
        )

        mock_argo = AsyncMock()
        mock_argo.refresh_application = AsyncMock(return_value=True)
        mock_argo.application_exists = AsyncMock(return_value=False)

        mock_project = MagicMock()
        mock_project.filename = "test-project.yaml"
        mock_project_service = MagicMock()
        mock_project_service.get = MagicMock(return_value=mock_project)

        with (
            patch("opi.manager.delete_project_manager.create_argo_connector", return_value=mock_argo),
            patch("opi.manager.project.deployment_removal.create_argo_connector", return_value=mock_argo),
            patch("opi.manager.delete_project_manager.get_project_store", return_value=mock_project_service),
            patch("opi.manager.project.deployment_removal.get_project_store", return_value=mock_project_service),
            patch("os.path.exists", return_value=False),
        ):
            result = await DeleteProjectManager(mock_pm).delete_deployment("test-project", "pr-42")

        aanroep = mock_pm._mail_manager.handle_service_removal.await_args
        assert aanroep is not None, "de dienst zat op de deployment, dus deze tak moet lopen"
        assert aanroep.kwargs["deployment_data"] == deployment
        op_types = {op["type"] for op in result["operations"]}
        assert "mail_account_deleted" in op_types, "de mailoperatie moet in de verzamelde uitkomst terechtkomen"

    @pytest.mark.asyncio
    async def test_dienst_van_de_deployment_afhalen_ruimt_het_account_ook_op(self) -> None:
        """Niet de hele deployment weg, alleen de dienst: ``handle_service_removal``."""
        mock_pm = _make_project_manager_mock()
        deployment = self._deployment_met_mail()
        previous_yaml = _make_project_data(services=["send-email"], deployments=[deployment])
        marked = AsyncMock()
        mock_pm._project_file_handler.deployment_uses_service = MagicMock(
            side_effect=lambda _yaml, _naam, soorten: "send-email" in soorten
        )
        mock_pm._mail_manager = AsyncMock()
        mock_pm._mail_manager.handle_service_removal = AsyncMock(return_value={"operations": [], "errors": []})

        mock_argo = AsyncMock()
        mock_argo.refresh_application = AsyncMock(return_value=True)
        mock_argo.application_exists = AsyncMock(return_value=False)

        with (
            patch("opi.manager.delete_project_manager.create_argo_connector", return_value=mock_argo),
            patch("opi.manager.project.deployment_removal.create_argo_connector", return_value=mock_argo),
            patch("os.path.exists", return_value=False),
        ):
            await remove_from_project_file_edit(
                DeleteProjectManager(mock_pm),
                "test-project",
                deployment,
                _make_project_data(deployments=[]),
                marked_for_deletion_service=marked,
                previous_yaml=previous_yaml,
            )

        mock_pm._mail_manager.handle_service_removal.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_zonder_send_email_wordt_de_mailmanager_niet_aangeroepen(self) -> None:
        """De tegenproef: een deployment zonder de dienst roept de mailmanager niet aan."""
        mock_pm = _make_project_manager_mock()
        deployment = _make_deployment()
        project_data = _make_project_data(deployments=[deployment])
        mock_pm.get_contents = AsyncMock(return_value=project_data)
        mock_pm.get_deployment_by_name = AsyncMock(return_value=deployment)
        mock_pm._mail_manager = AsyncMock()

        mock_argo = AsyncMock()
        mock_argo.refresh_application = AsyncMock(return_value=True)
        mock_argo.application_exists = AsyncMock(return_value=False)

        mock_project = MagicMock()
        mock_project.filename = "test-project.yaml"
        mock_project_service = MagicMock()
        mock_project_service.get = MagicMock(return_value=mock_project)

        with (
            patch("opi.manager.delete_project_manager.create_argo_connector", return_value=mock_argo),
            patch("opi.manager.project.deployment_removal.create_argo_connector", return_value=mock_argo),
            patch("opi.manager.delete_project_manager.get_project_store", return_value=mock_project_service),
            patch("opi.manager.project.deployment_removal.get_project_store", return_value=mock_project_service),
            patch("os.path.exists", return_value=False),
        ):
            await DeleteProjectManager(mock_pm).delete_deployment("test-project", "pr-42")

        mock_pm._mail_manager.delete_resources_for_deployment.assert_not_awaited()


class TestDeleteProjectRerun:
    """A deletion that stopped halfway has to be able to run again."""

    @pytest.mark.asyncio
    async def test_delete_project_rerun_after_completed_argocd_step_succeeds(self, tmp_path: Path) -> None:
        """Two rounds in a row on a cluster where the first round left nothing behind.

        The first round takes the ArgoCD folder out of git. Before the fix the second round
        refused on exactly that missing folder, so a deletion interrupted after this step
        could never finish.
        """
        deployment = _make_deployment()
        mock_pm = _make_project_manager_mock()
        mock_pm.get_contents = AsyncMock(return_value=_make_project_data(deployments=[deployment]))
        mock_pm.get_deployments = AsyncMock(return_value=[deployment])
        mock_pm._kubectl_connector.argocd_application_exists = AsyncMock(return_value=False)
        mock_pm._kubectl_connector.resource_exists = AsyncMock(return_value=False)
        mock_pm._kubectl_connector.namespace_absent = AsyncMock(return_value=True)

        gitops = await mock_pm.get_argo_workspace()
        gitops.get_working_dir = AsyncMock(return_value=str(tmp_path))
        project_folder = tmp_path / "local" / "test-project"
        project_folder.mkdir(parents=True)
        (project_folder / "kustomization.yaml").write_text("resources: []\n")

        store = MagicMock()
        store.get = MagicMock(return_value=MagicMock(filename="test-project.yaml"))
        store.remove_project = MagicMock(return_value=True)

        manager = DeleteProjectManager(mock_pm)

        async def _run() -> dict:
            with (
                patch.object(manager, "delete_deployment", new_callable=AsyncMock) as mock_delete_dep,
                patch.object(manager, "_release_project_applications", new_callable=AsyncMock, return_value=True),
                patch.object(manager, "_delete_project_level_folder", new_callable=AsyncMock),
                patch.object(manager, "_cleanup_project_infrastructure", new_callable=AsyncMock),
                patch.object(manager, "_cleanup_project_keycloak_realm", new_callable=AsyncMock),
                patch.object(manager, "_delete_project_file", new_callable=AsyncMock) as mock_delete_file,
                patch("opi.manager.delete_project_manager.get_project_store", return_value=store),
                patch("opi.manager.delete_project_manager.create_argo_connector", return_value=AsyncMock()),
                patch("opi.manager.delete_project_manager.settings") as mock_settings,
                patch("opi.manager.delete_project_manager.SubdomainConnector") as mock_subdomain_cls,
            ):
                mock_settings.CLUSTER_MANAGER = "local"
                mock_delete_dep.return_value = {"success": True, "operations": [], "errors": []}
                mock_delete_file.return_value = {"success": True, "operations": [], "errors": []}
                mock_subdomain_cls.return_value.delete_by_project = AsyncMock(return_value=0)
                return await manager.delete_project("test-project")

        first = await _run()
        assert first["success"] is True, first["errors"]
        assert not project_folder.exists(), "the first round must take the folder out of the working tree"

        second = await _run()
        assert second["success"] is True, second["errors"]
        folder_ops = [op for op in second["operations"] if op["type"] == "project_argocd_folder_deletion"]
        assert [op["status"] for op in folder_ops] == ["already_gone"]
