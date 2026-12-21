"""A delete that broke on a platform outage gets another round (RC-608).

An unreachable git server left a delete failed with the deployment still in the project
file. The rounds are the same ones the rollout uses, so a server that is away for a minute
no longer costs the delete.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.connectors.git import GitRemoteUnavailableError
from opi.manager.project.deployment_removal import DeploymentRemovalResult
from opi.runtime.tasks.task_handlers_deployment import handle_delete_deployment
from opi.runtime.tasks.task_handlers_project import handle_delete_project

_PM_PATH = "opi.manager.project_manager.create_project_manager"


def _progress() -> MagicMock:
    progress = MagicMock()
    progress.add_task = MagicMock(return_value="task-handle")
    return progress


def _manager(
    *, deployment: dict | None = None, project: dict | None = None, raises: Exception | None = None
) -> MagicMock:
    """A ProjectManager whose delete answers this result, or breaks on this exception."""
    manager = MagicMock()
    manager.close = AsyncMock()
    manager.get_processing_exception = MagicMock(return_value=raises)
    if raises is not None:
        manager.delete_deployment = AsyncMock(side_effect=raises)
        manager.delete_project = AsyncMock(side_effect=raises)
    else:
        manager.delete_deployment = AsyncMock(return_value=DeploymentRemovalResult(deployment or {}))
        manager.delete_project = AsyncMock(return_value=project or {})
    return manager


_DONE = {"success": True, "errors": [], "operations": []}
_PROJECT_DONE = {"success": True, "errors": [], "operations": []}
_OUTAGE = GitRemoteUnavailableError("De git-server is niet bereikbaar", "Could not resolve host")


@pytest.mark.asyncio
async def test_an_unreachable_git_server_gets_another_round() -> None:
    broken = _manager(raises=_OUTAGE)
    healed = _manager(deployment=_DONE)
    with (
        patch(_PM_PATH, side_effect=[broken, healed]),
        patch("opi.runtime.tasks.platform_rounds.asyncio.sleep", AsyncMock()) as slept,
    ):
        result = await handle_delete_deployment({"project_name": "p", "deployment_name": "pr-1"}, _progress())

    assert result["status"] == "completed"
    slept.assert_awaited_once()
    # Every round gets its own manager, and closes it.
    broken.close.assert_awaited_once()
    healed.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_removal_that_broke_on_an_outage_gets_another_round() -> None:
    """The removal reports "not fully deleted" and carries the outage as the cause."""
    broken = _manager(deployment={"success": False, "errors": ["git weg"], "operations": []})
    broken.get_processing_exception = MagicMock(return_value=_OUTAGE)
    with (
        patch(_PM_PATH, side_effect=[broken, _manager(deployment=_DONE)]),
        patch("opi.runtime.tasks.platform_rounds.asyncio.sleep", AsyncMock()) as slept,
    ):
        result = await handle_delete_deployment({"project_name": "p", "deployment_name": "pr-1"}, _progress())

    assert result["status"] == "completed"
    slept.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_failure_that_is_not_an_outage_gets_no_second_round() -> None:
    """A deployment on another cluster does not move to this one on a second attempt."""
    broken = _manager(deployment={"success": False, "errors": ["andere cluster"], "operations": []})
    progress = _progress()
    with (
        patch(_PM_PATH, return_value=broken),
        patch("opi.runtime.tasks.platform_rounds.asyncio.sleep", AsyncMock()) as slept,
        pytest.raises(RuntimeError, match="not fully deleted"),
    ):
        await handle_delete_deployment({"project_name": "p", "deployment_name": "pr-1"}, progress)

    slept.assert_not_awaited()
    broken.delete_deployment.assert_awaited_once()
    progress.fail_project.assert_called()


@pytest.mark.asyncio
async def test_a_lasting_outage_still_fails_the_delete() -> None:
    from opi.runtime.tasks.platform_rounds import MAX_ATTEMPTS

    managers = [_manager(raises=_OUTAGE) for _ in range(MAX_ATTEMPTS)]
    progress = _progress()
    with (
        patch(_PM_PATH, side_effect=managers),
        patch("opi.runtime.tasks.platform_rounds.asyncio.sleep", AsyncMock()) as slept,
        pytest.raises(GitRemoteUnavailableError),
    ):
        await handle_delete_deployment({"project_name": "p", "deployment_name": "pr-1"}, progress)

    assert slept.await_count == MAX_ATTEMPTS - 1
    progress.fail_project.assert_called()


@pytest.mark.asyncio
async def test_a_project_delete_gets_another_round_too() -> None:
    with (
        patch(_PM_PATH, side_effect=[_manager(raises=_OUTAGE), _manager(project=_PROJECT_DONE)]),
        patch("opi.runtime.tasks.platform_rounds.asyncio.sleep", AsyncMock()) as slept,
    ):
        result = await handle_delete_project({"project_name": "p"}, _progress())

    assert result["status"] == "completed"
    slept.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_project_delete_on_another_cluster_gets_no_second_round() -> None:
    blocked = _manager(project={"success": False, "remaining_deployments": [{"cluster": "odcn-production"}]})
    with (
        patch(_PM_PATH, return_value=blocked),
        patch("opi.runtime.tasks.platform_rounds.asyncio.sleep", AsyncMock()) as slept,
        pytest.raises(RuntimeError, match="andere clusters"),
    ):
        await handle_delete_project({"project_name": "p"}, _progress())

    slept.assert_not_awaited()
    blocked.delete_project.assert_awaited_once()
