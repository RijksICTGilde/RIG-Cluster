"""The decisions of RC-484: every entrance of a deployment removal runs the same steps.

Two implementations used to stand next to each other: an explicit delete and the removal of
a deployment that left the project file. They differed in retention, order, Redis, backup
data, the force sweep and the outcome. These measure the merged behaviour, one test per
decision of the plan.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from opi.http.task_helpers import require_removable_deployment
from opi.manager.delete_project_manager import DeleteProjectManager, StuckApplicationOutcome
from opi.manager.project.deployment_removal import DeploymentRemoval, RemovalTrigger, remove_deployment
from opi.utils.sops import sops_filenames
from tests.deployment_removal_helper import (
    remove_from_project_file_edit,
    repository_secret_paths,
    write_argo_project_folder,
)
from tests.test_delete_project_manager import _make_deployment, _make_project_data, _make_project_manager_mock

if TYPE_CHECKING:
    from pathlib import Path


def _argo(application_exists: bool = False, deleted: bool = True) -> AsyncMock:
    argo = AsyncMock()
    argo.refresh_application = AsyncMock(return_value=True)
    argo.application_exists = AsyncMock(return_value=application_exists)
    argo.wait_for_application_deletion = AsyncMock(return_value=deleted)
    return argo


def _store() -> MagicMock:
    store = MagicMock()
    store.get.return_value = MagicMock(filename="test-project.yaml")
    return store


def _uses_everything(mock_pm: MagicMock) -> None:
    """Let every service check say yes, so every service branch runs."""
    mock_pm._project_file_handler.deployment_uses_service = MagicMock(return_value=True)
    for manager in (mock_pm._minio_manager, mock_pm._seaweedfs_manager, mock_pm._redis_manager, mock_pm._mail_manager):
        manager.handle_service_removal = AsyncMock(return_value={"operations": [], "errors": []})
    mock_pm._ensure_database_manager.return_value.handle_service_removal = AsyncMock(
        return_value={"operations": [], "errors": []}
    )


async def _explicit_delete(mock_pm: MagicMock, marked: Any, argo: AsyncMock | None = None) -> dict[str, Any]:
    """An explicit delete of ``pr-42``, with ``marked`` as the marking service."""
    deployment = _make_deployment()
    mock_pm.get_contents = AsyncMock(return_value=_make_project_data(deployments=[deployment]))
    mock_pm.get_deployment_by_name = AsyncMock(return_value=deployment)
    with (
        patch("opi.manager.project.deployment_removal.create_argo_connector", return_value=argo or _argo()),
        patch("opi.manager.project.deployment_removal.get_project_store", return_value=_store()),
        patch("opi.manager.project.deployment_removal.marking_service", AsyncMock(return_value=marked)),
        patch("os.path.exists", return_value=False),
    ):
        return await DeleteProjectManager(mock_pm).delete_deployment("test-project", "pr-42")


def _argo_folder_harness(tmp_path: Path, deployments: list[dict[str, Any]]) -> tuple[MagicMock, Path]:
    """A removal whose argo workspace is a real folder with these deployments in it."""
    mock_pm = _make_project_manager_mock()
    working_dir = tmp_path / "argo-applications"
    project_dir = write_argo_project_folder(
        working_dir, "local", "test-project", "test-project", [d["name"] for d in deployments]
    )
    mock_pm.get_argo_workspace.return_value.get_working_dir = AsyncMock(return_value=str(working_dir))
    return mock_pm, project_dir


async def _remove_from_folder(
    mock_pm: MagicMock,
    deployment: dict[str, Any],
    project_data: dict[str, Any],
    leaving: tuple[str, ...] = (),
    argo: AsyncMock | None = None,
) -> dict[str, Any]:
    request = DeploymentRemoval(
        project_name="test-project",
        deployment_name=deployment["name"],
        trigger=RemovalTrigger.PROJECT_FILE_EDIT,
        deployment=deployment,
        project_data=project_data,
        force=True,
        leaving=leaving,
    )
    with (
        patch("opi.manager.project.deployment_removal.create_argo_connector", return_value=argo or _argo()),
        patch("opi.manager.project.deployment_removal.marking_service", AsyncMock(return_value=None)),
    ):
        return (await remove_deployment(request, DeleteProjectManager(mock_pm))).details


class TestD3SameServicesOnBothPaths:
    """D3: an explicit delete cleans up the Redis ACL user and marks the backup data too."""

    @pytest.mark.asyncio
    async def test_explicit_delete_removes_the_redis_acl_user(self) -> None:
        mock_pm = _make_project_manager_mock()
        _uses_everything(mock_pm)

        await _explicit_delete(mock_pm, marked=AsyncMock())

        mock_pm._redis_manager.handle_service_removal.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_explicit_delete_marks_the_backup_data(self) -> None:
        mock_pm = _make_project_manager_mock()
        _uses_everything(mock_pm)
        marked = AsyncMock()

        with patch("opi.manager.backup.base.BaseBackupManager._derive_backup_key", AsyncMock(return_value="geheim")):
            await _explicit_delete(mock_pm, marked=marked)

        types = {call.kwargs["resource_type"] for call in marked.mark_resource.await_args_list}
        assert "backup_data" in types, types


class TestD4ForceOnBothPaths:
    """D4: the project-file path sweeps a stuck application away and re-measures, as the
    explicit delete does."""

    @pytest.mark.asyncio
    async def test_a_stuck_application_is_swept(self) -> None:
        mock_pm = _make_project_manager_mock()
        manager = DeleteProjectManager(mock_pm)
        manager._force_delete_or_await_cascade = AsyncMock(
            return_value=StuckApplicationOutcome(application_gone=True, finalizer_removed=True)
        )

        with (
            patch(
                "opi.manager.project.deployment_removal.create_argo_connector",
                return_value=_argo(application_exists=True, deleted=False),
            ),
            patch("os.path.exists", return_value=False),
        ):
            await remove_from_project_file_edit(
                manager, "test-project", _make_deployment(), _make_project_data(deployments=[])
            )

        # The project level leaves with this last deployment, so its application is swept too.
        swept = {call.args[0] for call in manager._force_delete_or_await_cascade.await_args_list}
        assert "test-project-pr-42" in swept, swept

    @pytest.mark.asyncio
    async def test_the_outcome_comes_from_a_remeasurement(self) -> None:
        mock_pm = _make_project_manager_mock()
        mock_pm._kubectl_connector.argocd_application_exists = AsyncMock(return_value=True)

        with (
            patch("opi.manager.project.deployment_removal.create_argo_connector", return_value=_argo()),
            patch("os.path.exists", return_value=False),
        ):
            result = await remove_from_project_file_edit(
                DeleteProjectManager(mock_pm), "test-project", _make_deployment(), _make_project_data(deployments=[])
            )

        assert result["success"] is False, result
        assert any("still stands" in error for error in result["errors"]), result["errors"]


class TestForceModeKeepsTheExceptionForARetry:
    """RC-608: under force, a critical error only survives as text in the result, so a
    caller that wants to recognise a platform outage needs the exception itself."""

    @pytest.mark.asyncio
    async def test_a_critical_error_is_noted_on_the_project_manager(self) -> None:
        mock_pm = _make_project_manager_mock()
        outage = RuntimeError("git weg")
        mock_pm.get_argo_workspace = AsyncMock(side_effect=outage)
        # note_processing_exception is a sync method; the base mock is an AsyncMock, whose
        # unconfigured attributes default to AsyncMock too.
        mock_pm.note_processing_exception = MagicMock()
        deployment = _make_deployment()
        request = DeploymentRemoval(
            project_name="test-project",
            deployment_name="pr-42",
            trigger=RemovalTrigger.EXPLICIT,
            deployment=deployment,
            project_data=_make_project_data(deployments=[deployment]),
            force=True,
        )

        with (
            patch("opi.manager.project.deployment_removal.create_argo_connector", return_value=_argo()),
            patch("opi.manager.project.deployment_removal.marking_service", AsyncMock(return_value=None)),
            patch("os.path.exists", return_value=False),
        ):
            result = await remove_deployment(request, DeleteProjectManager(mock_pm))

        assert result.success is False
        assert any("git weg" in error for error in result.errors), result.errors
        mock_pm.note_processing_exception.assert_called_once_with(outage)


class TestD5TheProjectFileEditReadsTheResult:
    """D5, kaartje #402: a half-failed removal used to end as a green round, because only an
    exception reached the caller and the removal catches nearly everything itself."""

    @pytest.mark.asyncio
    async def test_a_failed_removal_becomes_a_failure_of_the_round(self) -> None:
        from opi.manager.project_manager import ProjectManager

        project_manager = ProjectManager.__new__(ProjectManager)
        project_manager._begin_step = MagicMock(return_value=None)
        project_manager._end_step = MagicMock()
        project_manager._delete_project_manager = MagicMock()
        analysis = {"current_yaml": {"name": "p"}, "previous_yaml": {"name": "p"}}

        failed = MagicMock(success=False, error_detail="namespace bleef staan")
        with patch("opi.manager.project_manager.remove_deployment", AsyncMock(return_value=failed)):
            failures = await project_manager._remove_deployment_from_edit("p", {"name": "pr-42"}, analysis)

        assert failures == ["Failed to delete removed deployment 'pr-42': namespace bleef staan"]


class TestD7AndD8TheEntranceChecks:
    """D7 and D8: every entrance answers 404 straight away, filtered on CLUSTER_MANAGER."""

    def test_a_deployment_of_another_cluster_is_not_found(self) -> None:
        store = MagicMock()
        store.get.return_value = MagicMock(
            data={"name": "demo", "deployments": [{"name": "prod", "cluster": "een-ander-cluster"}]}
        )

        with patch("opi.http.task_helpers.get_project_store", return_value=store), pytest.raises(HTTPException) as e:
            require_removable_deployment("demo", "prod")

        assert e.value.status_code == 404

    def test_an_unknown_project_is_not_found(self) -> None:
        store = MagicMock()
        store.get.return_value = None

        with patch("opi.http.task_helpers.get_project_store", return_value=store), pytest.raises(HTTPException) as e:
            require_removable_deployment("bestaat-niet", "prod")

        assert e.value.status_code == 404


class TestD9AFailedNamespaceDeleteIsAnError:
    """D9: the project-file path reported a failed namespace delete as "not_found"."""

    @pytest.mark.asyncio
    async def test_a_refused_namespace_delete_fails_the_removal(self) -> None:
        mock_pm = _make_project_manager_mock()
        mock_pm._kubectl_connector.delete_namespace = AsyncMock(return_value=False)

        with (
            patch("opi.manager.project.deployment_removal.create_argo_connector", return_value=_argo()),
            patch("os.path.exists", return_value=False),
        ):
            result = await remove_from_project_file_edit(
                DeleteProjectManager(mock_pm), "test-project", _make_deployment(), _make_project_data(deployments=[])
            )

        namespace_ops = [op for op in result["operations"] if op["type"] == "namespace_deletion"]
        assert [op["status"] for op in namespace_ops] == ["error"], namespace_ops
        assert any("rig-test-project" in error for error in result["errors"]), result["errors"]


class TestBothTriggersRunTheSameSteps:
    """The point of the merge: the step list no longer depends on who asked."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("trigger", [RemovalTrigger.EXPLICIT, RemovalTrigger.PROJECT_FILE_EDIT])
    async def test_the_services_run_before_the_namespace(self, trigger: RemovalTrigger) -> None:
        mock_pm = _make_project_manager_mock()
        _uses_everything(mock_pm)
        order: list[str] = []
        mock_pm._keycloak_manager.delete_resources_for_deployment = AsyncMock(
            side_effect=lambda *_a, **_k: order.append("services") or {"operations": [], "errors": []}
        )
        mock_pm._kubectl_connector.delete_namespace = AsyncMock(
            side_effect=lambda *_a, **_k: order.append("namespace") or True
        )
        deployment = _make_deployment()
        mock_pm.get_contents = AsyncMock(return_value=_make_project_data(deployments=[deployment]))
        mock_pm.get_deployment_by_name = AsyncMock(return_value=deployment)
        request = DeploymentRemoval(
            project_name="test-project",
            deployment_name="pr-42",
            trigger=trigger,
            deployment=deployment if trigger is RemovalTrigger.PROJECT_FILE_EDIT else None,
            project_data=_make_project_data(deployments=[]) if trigger is RemovalTrigger.PROJECT_FILE_EDIT else None,
            force=True,
        )

        with (
            patch("opi.manager.project.deployment_removal.create_argo_connector", return_value=_argo()),
            patch("opi.manager.project.deployment_removal.get_project_store", return_value=_store()),
            patch("opi.manager.project.deployment_removal.marking_service", AsyncMock(return_value=None)),
            patch("os.path.exists", return_value=False),
        ):
            await remove_deployment(request, DeleteProjectManager(mock_pm))

        assert order == ["services", "namespace"], order


class TestTheProjectLevelFollowsTheLastDeployment:
    """#600: the project application and its AppProject stayed behind while the namespace
    went, so the Application stood on a ComparisonError forever."""

    @pytest.mark.asyncio
    async def test_the_last_deployment_takes_both_out_in_one_commit(self, tmp_path: Path) -> None:
        deployment = _make_deployment()
        mock_pm, project_dir = _argo_folder_harness(tmp_path, [deployment])

        await _remove_from_folder(mock_pm, deployment, _make_project_data(deployments=[deployment]))

        assert sorted(p.name for p in project_dir.glob("*.yaml")) == []
        assert mock_pm.get_argo_workspace.return_value.mutate_and_push.await_count == 1

    @pytest.mark.asyncio
    async def test_both_applications_are_waited_out_before_the_namespace(self, tmp_path: Path) -> None:
        deployment = _make_deployment()
        mock_pm, _project_dir = _argo_folder_harness(tmp_path, [deployment])
        order: list[str] = []
        argo = _argo()
        argo.application_exists = AsyncMock(side_effect=lambda name: bool(order.append(f"wait {name}")))
        mock_pm._kubectl_connector.delete_namespace = AsyncMock(
            side_effect=lambda *_a, **_k: order.append("namespace") or True
        )

        await _remove_from_folder(mock_pm, deployment, _make_project_data(deployments=[deployment]), argo=argo)

        assert order == ["wait test-project-pr-42", "wait test-project-project", "namespace"], order

    @pytest.mark.asyncio
    async def test_a_sibling_that_stays_keeps_the_project_level(self, tmp_path: Path) -> None:
        leaving = _make_deployment()
        staying = _make_deployment(name="pr-43", namespace="pr-43")
        mock_pm, project_dir = _argo_folder_harness(tmp_path, [leaving, staying])

        await _remove_from_folder(mock_pm, leaving, _make_project_data(deployments=[leaving, staying]))

        assert "test-project-project-argocd-application.yaml" in {p.name for p in project_dir.glob("*.yaml")}

    @pytest.mark.asyncio
    async def test_a_sibling_leaving_in_the_same_round_does_not(self, tmp_path: Path) -> None:
        deployment = _make_deployment()
        sibling = _make_deployment(name="pr-43", namespace="pr-43")
        mock_pm, project_dir = _argo_folder_harness(tmp_path, [deployment, sibling])

        await _remove_from_folder(
            mock_pm, deployment, _make_project_data(deployments=[deployment, sibling]), leaving=("pr-43",)
        )

        assert "test-project-project-argocd-application.yaml" not in {p.name for p in project_dir.glob("*.yaml")}

    @pytest.mark.asyncio
    async def test_a_deployment_on_another_cluster_does_not(self, tmp_path: Path) -> None:
        deployment = _make_deployment()
        elsewhere = _make_deployment(name="pr-43", cluster="een-ander-cluster")
        mock_pm, project_dir = _argo_folder_harness(tmp_path, [deployment])

        await _remove_from_folder(mock_pm, deployment, _make_project_data(deployments=[deployment, elsewhere]))

        assert "test-project-project-argocd-application.yaml" not in {p.name for p in project_dir.glob("*.yaml")}

    @pytest.mark.asyncio
    async def test_a_stuck_project_application_holds_the_namespace(self, tmp_path: Path) -> None:
        """#600 the other way around: the project application deploys into the same
        namespace, so deleting that namespace while it stands makes the same orphan."""
        deployment = _make_deployment()
        mock_pm, _project_dir = _argo_folder_harness(tmp_path, [deployment])
        argo = _argo()
        argo.application_exists = AsyncMock(side_effect=lambda name: name == "test-project-project")
        argo.wait_for_application_deletion = AsyncMock(return_value=False)

        request = DeploymentRemoval(
            project_name="test-project",
            deployment_name="pr-42",
            trigger=RemovalTrigger.EXPLICIT,
            deployment=deployment,
            project_data=_make_project_data(deployments=[deployment]),
        )
        with (
            patch("opi.manager.project.deployment_removal.create_argo_connector", return_value=argo),
            patch("opi.manager.project.deployment_removal.marking_service", AsyncMock(return_value=None)),
        ):
            result = (await remove_deployment(request, DeleteProjectManager(mock_pm))).details

        mock_pm._kubectl_connector.delete_namespace.assert_not_awaited()
        assert any("test-project-project" in error for error in result["errors"]), result["errors"]

    @pytest.mark.asyncio
    async def test_the_skipped_namespace_warning_names_both_applications(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The warning names the deployment application and the project application."""
        deployment = _make_deployment()
        mock_pm, _project_dir = _argo_folder_harness(tmp_path, [deployment])
        argo = _argo()
        argo.application_exists = AsyncMock(side_effect=lambda name: name == "test-project-project")
        argo.wait_for_application_deletion = AsyncMock(return_value=False)

        request = DeploymentRemoval(
            project_name="test-project",
            deployment_name="pr-42",
            trigger=RemovalTrigger.EXPLICIT,
            deployment=deployment,
            project_data=_make_project_data(deployments=[deployment]),
        )
        with (
            caplog.at_level(logging.WARNING, logger="opi.manager.project.deployment_removal"),
            patch("opi.manager.project.deployment_removal.create_argo_connector", return_value=argo),
            patch("opi.manager.project.deployment_removal.marking_service", AsyncMock(return_value=None)),
        ):
            await remove_deployment(request, DeleteProjectManager(mock_pm))

        skipped = [m for m in caplog.messages if "Skipping namespace deletion" in m and "not confirmed" in m]
        assert skipped, caplog.messages
        assert all(name in skipped[0] for name in ("test-project-pr-42", "test-project-project")), skipped

    @pytest.mark.asyncio
    async def test_the_project_level_folder_goes_along(self, tmp_path: Path) -> None:
        deployment = _make_deployment()
        mock_pm, _project_dir = _argo_folder_harness(tmp_path, [deployment])

        result = await _remove_from_folder(mock_pm, deployment, _make_project_data(deployments=[deployment]))

        folders = [op for op in result["operations"] if op["type"] == "project_level_folder_deletion"]
        assert [op["status"] for op in folders] == ["success"], result["operations"]


class TestTheRepositorySecretLeavesWithTheRepository:
    """The repository secret goes with the last deployment that uses the repository."""

    @staticmethod
    def _write_secret(project_dir: Path, repository: str) -> list[Path]:
        paths = repository_secret_paths(project_dir, "test-project", repository)
        for path in paths:
            path.write_text("kind: Secret\n")
        return paths

    @pytest.mark.asyncio
    async def test_last_deployment_removes_the_encrypted_repository_secret(self, tmp_path: Path) -> None:
        deployment = _make_deployment()
        mock_pm, project_dir = _argo_folder_harness(tmp_path, [deployment])
        secrets = self._write_secret(project_dir, "main-repo")

        await _remove_from_folder(mock_pm, deployment, _make_project_data(deployments=[deployment]))

        assert [p for p in secrets if p.exists()] == []
        assert mock_pm.get_argo_workspace.return_value.mutate_and_push.await_count == 1

    @pytest.mark.asyncio
    async def test_a_sibling_on_the_same_repository_keeps_it(self, tmp_path: Path) -> None:
        leaving = _make_deployment()
        staying = _make_deployment(name="pr-43", namespace="pr-43")
        mock_pm, project_dir = _argo_folder_harness(tmp_path, [leaving, staying])
        secrets = self._write_secret(project_dir, "main-repo")

        await _remove_from_folder(mock_pm, leaving, _make_project_data(deployments=[leaving, staying]))

        assert [p for p in secrets if p.exists()] == secrets

    @pytest.mark.asyncio
    async def test_a_sibling_leaving_in_the_same_round_holds_nothing(self, tmp_path: Path) -> None:
        """A sibling on the same repository that goes away in this round keeps no secret."""
        leaving = _make_deployment()
        also_leaving = _make_deployment(name="pr-43", namespace="pr-43")
        mock_pm, project_dir = _argo_folder_harness(tmp_path, [leaving, also_leaving])
        secrets = self._write_secret(project_dir, "main-repo")

        await _remove_from_folder(
            mock_pm,
            leaving,
            _make_project_data(deployments=[leaving, also_leaving]),
            leaving=("pr-43",),
        )

        assert [p for p in secrets if p.exists()] == []

    @pytest.mark.asyncio
    async def test_a_sibling_on_another_cluster_holds_nothing(self, tmp_path: Path) -> None:
        """The secret is written per cluster, so a deployment elsewhere does not hold this one."""
        leaving = _make_deployment()
        elsewhere = _make_deployment(name="pr-43", cluster="odcn-production", namespace="pr-43")
        mock_pm, project_dir = _argo_folder_harness(tmp_path, [leaving])
        secrets = self._write_secret(project_dir, "main-repo")

        await _remove_from_folder(mock_pm, leaving, _make_project_data(deployments=[leaving, elsewhere]))

        assert [p for p in secrets if p.exists()] == []

    @pytest.mark.asyncio
    async def test_a_leftover_plaintext_secret_goes_too(self, tmp_path: Path) -> None:
        """A `.to-sops.yaml` left behind by a failed encryption holds the credential in clear."""
        deployment = _make_deployment()
        mock_pm, project_dir = _argo_folder_harness(tmp_path, [deployment])
        plaintext = [
            project_dir / sops_filenames(path.name).plaintext
            for path in repository_secret_paths(project_dir, "test-project", "main-repo")
        ]
        for path in plaintext:
            path.write_text("kind: Secret\n")

        await _remove_from_folder(mock_pm, deployment, _make_project_data(deployments=[deployment]))

        assert [p for p in plaintext if p.exists()] == []

    @pytest.mark.asyncio
    async def test_repository_secret_name_follows_the_writer_sanitizing(self, tmp_path: Path) -> None:
        """The writer lowercases the name and turns ``_`` into ``-``; the removal has to too."""
        deployment = _make_deployment() | {"repository": "Main_Repo"}
        mock_pm, project_dir = _argo_folder_harness(tmp_path, [deployment])
        secrets = self._write_secret(project_dir, "Main_Repo")

        await _remove_from_folder(mock_pm, deployment, _make_project_data(deployments=[deployment]))

        assert [p for p in secrets if p.exists()] == []
