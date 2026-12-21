"""A delete whose step failed must not end on ``completed``.

Both delete flows let the re-measurement decide the outcome, and a few steps record their
error without touching it at all. Such a step is marked failed in the progress panel while
the manager still answers ``success: True``, and the task then ended green with the
leftover unreported. The first two tests measure those paths in the managers, the rest
measure the outcome of the task.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.manager.delete_project_manager import DeleteProjectManager, RemainingState
from opi.manager.project.deployment_removal import DeploymentRemovalResult
from opi.runtime.tasks.persistent_task_progress import PersistentTaskProgressManager
from opi.runtime.tasks.task_handlers_deployment import handle_delete_deployment
from opi.runtime.tasks.task_handlers_project import handle_delete_project
from opi.services.tasks import progress_steps as steps
from tests.deployment_removal_helper import remove_from_project_file_edit
from tests.test_delete_project_manager import _make_deployment, _make_project_data, _make_project_manager_mock

CREATE_PM_PATH = "opi.manager.project_manager.create_project_manager"


def _progress(failed_steps: dict[str, str] | None = None) -> MagicMock:
    """A progress manager that hands out a step id per step and reports failed steps."""
    progress = MagicMock()
    progress.add_task.side_effect = lambda name, subject=None: f"step-{name}"
    progress.failed_steps = dict(failed_steps or {})
    return progress


def _failed_step_ids(progress: MagicMock) -> list[str]:
    """The step ids this progress manager was told to fail."""
    return [call.args[0] for call in progress.fail_task.call_args_list]


def _pm_answering(result: dict[str, Any], progress: MagicMock, fails: dict[str, str]) -> MagicMock:
    """A project manager whose delete leaves ``fails`` behind in the progress panel."""
    pm = MagicMock()
    pm.set_progress_manager = MagicMock()
    pm.close = AsyncMock()

    async def _delete(*_args: object, **_kwargs: object) -> Any:
        progress.failed_steps = {**progress.failed_steps, **fails}
        return result

    pm.delete_project = AsyncMock(side_effect=_delete)
    pm.delete_deployment = AsyncMock(side_effect=_delete)
    pm.get_processing_exception = MagicMock(return_value=None)
    return pm


# ---------------------------------------------------------------------------
# The paths: a failed step next to success in the managers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_failed_subdomain_cleanup_keeps_the_project_delete_successful() -> None:
    """The subdomain cleanup records its error and deliberately leaves ``success`` alone."""
    mock_pm = _make_project_manager_mock()
    progress = _progress()
    mock_pm.get_progress_manager = MagicMock(return_value=progress)

    deployment = _make_deployment()
    project_data = _make_project_data(deployments=[deployment])
    mock_pm.get_contents = AsyncMock(return_value=project_data)
    mock_pm.get_deployments = AsyncMock(return_value=[deployment])

    store = MagicMock()
    store.get.return_value = MagicMock(filename="test-project.yaml")
    store.remove_project = MagicMock(return_value=True)

    manager = DeleteProjectManager(mock_pm)

    with (
        patch.object(manager, "delete_deployment", new_callable=AsyncMock) as delete_dep,
        patch.object(manager, "_cleanup_project_infrastructure", new_callable=AsyncMock),
        patch.object(manager, "_cleanup_project_keycloak_realm", new_callable=AsyncMock),
        patch.object(manager, "_delete_project_file", new_callable=AsyncMock) as delete_file,
        patch.object(manager, "_measure_remaining", new_callable=AsyncMock) as measure,
        patch("opi.manager.delete_project_manager.get_project_store", return_value=store),
        patch("opi.manager.delete_project_manager.settings") as mock_settings,
        patch("opi.manager.delete_project_manager.SubdomainConnector") as subdomains,
    ):
        mock_settings.CLUSTER_MANAGER = "local"
        delete_dep.return_value = {"success": True, "operations": [], "errors": []}
        delete_file.return_value = {"success": True, "operations": [], "errors": []}
        measure.return_value = RemainingState(present=[], unreadable=[])
        subdomains.return_value.delete_by_project = AsyncMock(side_effect=RuntimeError("subdomain table away"))

        result = await manager.delete_project("test-project")

    assert result["success"] is True
    assert f"step-{steps.SUBDOMAINS_CLEANUP}" in _failed_step_ids(progress)


@pytest.mark.asyncio
async def test_a_failed_subdomain_cleanup_keeps_the_deployment_removal_successful() -> None:
    """Same shape on the deployment path: the re-measurement explains the error away."""
    mock_pm = _make_project_manager_mock()
    progress = _progress()
    mock_pm.get_progress_manager = MagicMock(return_value=progress)

    deployment = _make_deployment()
    project_data = _make_project_data(deployments=[deployment])
    mock_pm.get_contents = AsyncMock(return_value=project_data)
    mock_pm.get_deployment_by_name = AsyncMock(return_value=deployment)

    manager = DeleteProjectManager(mock_pm)
    store = MagicMock()
    store.get.return_value = MagicMock(filename="test-project.yaml")

    with (
        patch.object(manager, "_measure_remaining", new_callable=AsyncMock) as measure,
        patch("opi.manager.project.deployment_removal.create_argo_connector", return_value=AsyncMock()),
        patch("opi.manager.project.deployment_removal.get_project_store", return_value=store),
        patch("opi.manager.project.deployment_removal.SubdomainConnector") as subdomains,
        patch("os.path.exists", return_value=False),
    ):
        measure.return_value = RemainingState(present=[], unreadable=[])
        subdomains.return_value.delete_by_deployment = AsyncMock(side_effect=RuntimeError("subdomain table away"))
        results = await remove_from_project_file_edit(manager, "test-project", deployment, project_data)

    assert results["success"] is True
    assert f"step-{steps.SUBDOMAIN_CLEANUP}" in _failed_step_ids(progress)


# ---------------------------------------------------------------------------
# The outcome: the task fails on a step that failed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_failed_step_fails_the_project_delete_task() -> None:
    progress = _progress()
    pm = _pm_answering({"success": True}, progress, {"step-1": "Subdomeinen opruimen"})

    with (
        patch(CREATE_PM_PATH, return_value=pm),
        pytest.raises(RuntimeError, match="Subdomeinen opruimen"),
    ):
        await handle_delete_project({"project_name": "demo"}, progress)

    progress.fail_project.assert_called_once()


@pytest.mark.asyncio
async def test_a_failed_step_fails_the_deployment_delete_task() -> None:
    progress = _progress()
    pm = _pm_answering(
        DeploymentRemovalResult({"success": True, "errors": [], "operations": []}),
        progress,
        {"step-1": "Subdomeinen opruimen"},
    )

    with (
        patch(CREATE_PM_PATH, return_value=pm),
        pytest.raises(RuntimeError, match="Subdomeinen opruimen"),
    ):
        await handle_delete_deployment({"project_name": "demo", "deployment_name": "pr-42"}, progress)

    progress.fail_project.assert_called_once()


@pytest.mark.asyncio
async def test_two_failed_steps_both_name_themselves_in_the_error() -> None:
    progress = _progress()
    pm = _pm_answering({"success": True}, progress, {"step-1": "Subdomeinen opruimen", "step-2": "ArgoCD opruimen"})

    with (
        patch(CREATE_PM_PATH, return_value=pm),
        pytest.raises(RuntimeError, match="Subdomeinen opruimen; ArgoCD opruimen"),
    ):
        await handle_delete_project({"project_name": "demo"}, progress)


@pytest.mark.asyncio
async def test_a_step_that_failed_in_an_earlier_round_does_not_fail_the_delete() -> None:
    """A round that broke on a platform outage leaves its failed steps behind."""
    progress = _progress({"step-0": "ArgoCD opruimen"})
    pm = _pm_answering({"success": True}, progress, {})

    with patch(CREATE_PM_PATH, return_value=pm):
        result = await handle_delete_project({"project_name": "demo"}, progress)

    assert result["status"] == "completed"
    progress.fail_project.assert_not_called()


# ---------------------------------------------------------------------------
# The reader: what the progress manager itself answers
# ---------------------------------------------------------------------------


def _real_progress() -> PersistentTaskProgressManager:
    """A real progress manager without its periodic flush loop."""
    with patch(
        "opi.runtime.tasks.persistent_task_progress.asyncio.get_running_loop",
        side_effect=RuntimeError,
    ):
        return PersistentTaskProgressManager(task_id="task-under-test", project_name="demo", task_service=MagicMock())


def test_failed_steps_names_only_the_failed_ones_with_their_subject() -> None:
    """The property both delete handlers read: failed steps only, as the panel shows them."""
    progress = _real_progress()
    done = progress.add_task(steps.PROJECT_DELETE, subject="demo")
    running = progress.add_task(steps.NAMESPACES_DELETE)
    broken = progress.add_task(steps.SUBDOMAINS_CLEANUP, subject="demo")

    progress.complete_task(done)
    progress.fail_task(broken, "subdomain table away")

    assert progress.failed_steps == {broken: f"{steps.SUBDOMAINS_CLEANUP} - demo"}
    assert running not in progress.failed_steps
