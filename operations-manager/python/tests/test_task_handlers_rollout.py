"""``handle_rollout_project``: the task that reconciles a change the request already saved.

No other handler calls ``configure_service`` or ``set_component_values`` to write
anything here -- the save already happened before the task was enqueued (the env-vars
window, see ``opi/web/router_env_vars.py``). This handler only has to resolve the
``ProjectManager``, process the deployments the payload names, and close it again.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.api.task_models import RolloutProjectResult
from opi.connectors.kubectl import KubectlConnectionError
from opi.services.oom_watcher import ComponentFailure, DeploymentHealthError
from opi.services.tasks.task_supersede import TaskSuperseded
from tests.test_verdwenen_applicatie_tijdens_wacht import DEPLOYMENT, _project_manager

PM_PATH = "opi.manager.project_manager.ProjectManager"


def _progress() -> MagicMock:
    progress = MagicMock()
    progress.add_task.side_effect = lambda name, subject=None: f"task-{name}"
    return progress


def _manager(
    *,
    processed: bool = True,
    error: str | None = None,
    deployments: list[str] | None = None,
    exception: BaseException | None = None,
) -> MagicMock:
    pm = AsyncMock()
    pm.process_project_from_git = AsyncMock(return_value=processed)
    pm.get_processing_error = MagicMock(return_value=error)
    pm.get_processing_exception = MagicMock(return_value=exception)
    pm.get_deployments = AsyncMock(return_value=[{"name": name} for name in deployments or ["prod"]])
    # Sync on the real manager, and the handler reads the web addresses off it (RC-530).
    pm.get_deployment_results = MagicMock(return_value={})
    # Sync too, and part of the processing block: a healthy round has no failures.
    pm.get_component_failures = MagicMock(return_value=None)
    pm.close = AsyncMock()
    return pm


@pytest.mark.asyncio
async def test_a_processed_change_reports_success_and_the_project_name() -> None:
    from opi.runtime.tasks.task_handlers_rollout import handle_rollout_project

    pm = _manager(processed=True)
    with patch(PM_PATH, return_value=pm):
        result = await handle_rollout_project({"project_name": "demo"}, _progress())

    assert result == {"status": "success", "project_name": "demo", "processing": {"status": "completed"}, "urls": {}}
    pm.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_the_deployment_names_from_the_payload_reach_the_processing() -> None:
    from opi.runtime.tasks.task_handlers_rollout import handle_rollout_project

    pm = _manager(processed=True)
    with patch(PM_PATH, return_value=pm):
        await handle_rollout_project({"project_name": "demo", "deployment_names": ["prod"]}, _progress())

    assert pm.process_project_from_git.await_args.kwargs["deployment_names"] == ["prod"]


@pytest.mark.asyncio
async def test_an_absent_scope_rolls_out_the_whole_project() -> None:
    from opi.runtime.tasks.task_handlers_rollout import handle_rollout_project

    pm = _manager(processed=True)
    with patch(PM_PATH, return_value=pm):
        await handle_rollout_project({"project_name": "demo"}, _progress())

    assert pm.process_project_from_git.await_args.kwargs["deployment_names"] is None


@pytest.mark.asyncio
async def test_a_failed_processing_reports_failure_and_still_closes() -> None:
    from opi.runtime.tasks.task_handlers_rollout import handle_rollout_project

    pm = _manager(processed=False, error="argocd zei nee")
    with patch(PM_PATH, return_value=pm):
        result = await handle_rollout_project({"project_name": "demo"}, _progress())

    assert result == {
        "status": "failed",
        "project_name": "demo",
        "processing": {"status": "failed", "error": "argocd zei nee"},
        "urls": {},
    }
    pm.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_the_oom_state_of_the_rolled_out_deployments_is_cleared_first() -> None:
    """A user-started round is a new workload, so its budget starts at zero.

    Before the round, not after: the sync wait inside it tunes and records which pod
    generation it answered, and clearing afterwards would throw that away.
    """
    from opi.runtime.tasks.task_handlers_rollout import handle_rollout_project

    pm = _manager(processed=True, deployments=["prod"])
    order: list[str] = []
    pm.process_project_from_git = AsyncMock(side_effect=lambda *a, **k: order.append("rollout") or True)

    with (
        patch(PM_PATH, return_value=pm),
        patch(
            "opi.runtime.tasks.task_handlers_rollout.reset_oom_tune_attempts",
            side_effect=lambda *a: order.append(f"reset {a[1]}"),
        ),
    ):
        await handle_rollout_project({"project_name": "demo", "deployment_names": ["prod"]}, _progress())

    assert order == ["reset prod", "rollout"]


@pytest.mark.asyncio
async def test_a_project_wide_round_clears_every_deployment() -> None:
    """Without a scope the round does all of them, so all of them start clean."""
    from opi.runtime.tasks.task_handlers_rollout import handle_rollout_project

    pm = _manager(processed=True, deployments=["prod", "staging"])
    cleared: list[str] = []

    with (
        patch(PM_PATH, return_value=pm),
        patch(
            "opi.runtime.tasks.task_handlers_rollout.reset_oom_tune_attempts",
            side_effect=lambda *a: cleared.append(a[1]),
        ),
    ):
        await handle_rollout_project({"project_name": "demo"}, _progress())

    assert cleared == ["prod", "staging"]
    assert pm.get_deployments.await_args.kwargs["deployment_names"] is None


@pytest.mark.asyncio
async def test_a_successful_rollout_arms_the_oom_watcher_for_each_deployment() -> None:
    """A user-started round watches for an OOM kill, the same as the other entrances."""
    from opi.runtime.tasks.task_handlers_rollout import handle_rollout_project

    pm = _manager(processed=True, deployments=["prod", "staging"])
    armed: list[str] = []

    with (
        patch(PM_PATH, return_value=pm),
        patch("opi.services.oom_watcher.schedule_oom_check", side_effect=lambda project, name: armed.append(name)),
    ):
        await handle_rollout_project({"project_name": "demo"}, _progress())

    assert armed == ["prod", "staging"]


@pytest.mark.asyncio
async def test_a_failed_rollout_does_not_arm_the_oom_watcher() -> None:
    """A round that did not reach the cluster has nothing to watch for an OOM kill on."""
    from opi.runtime.tasks.task_handlers_rollout import handle_rollout_project

    pm = _manager(processed=False, error="argocd zei nee", deployments=["prod"])

    with (
        patch(PM_PATH, return_value=pm),
        patch("opi.services.oom_watcher.schedule_oom_check") as schedule,
    ):
        await handle_rollout_project({"project_name": "demo"}, _progress())

    schedule.assert_not_called()


@pytest.mark.asyncio
async def test_an_empty_scope_reports_a_round_it_did_not_have_to_make() -> None:
    """A write that leaves the cluster nothing to do still gets a task to poll (RC-530, B7)."""
    from opi.runtime.tasks.task_handlers_rollout import handle_rollout_project

    pm = _manager(processed=True)
    with patch(PM_PATH, return_value=pm):
        result = await handle_rollout_project({"project_name": "demo", "deployment_names": []}, _progress())

    assert result == {"status": "success", "project_name": "demo", "processing": {"status": "skipped"}, "urls": {}}
    pm.process_project_from_git.assert_not_awaited()
    pm.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_rollout_false_reports_the_deferred_round_and_rolls_nothing_out() -> None:
    from opi.runtime.tasks.task_handlers_rollout import handle_rollout_project
    from opi.services.tasks.task_rollout import SKIPPED_REASON

    pm = _manager(processed=True)
    with patch(PM_PATH, return_value=pm):
        result = await handle_rollout_project(
            {"project_name": "demo", "deployment_names": ["prod"], "rollout": False}, _progress()
        )

    assert result["processing"]["reason"] == SKIPPED_REASON
    pm.process_project_from_git.assert_not_awaited()


# ---------------------------------------------------------------------------
# A short outage must not end the rollout (RC-585): the round goes again, with a
# fresh manager, until the platform answers or the attempts run out.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_dropped_cluster_connection_is_tried_again_and_then_succeeds() -> None:
    from opi.core.connect_retry import backoff_delays
    from opi.runtime.tasks.task_handlers_rollout import (
        _FIRST_PAUSE_SECONDS,
        _PAUSE_CAP_SECONDS,
        handle_rollout_project,
    )

    broken = _manager(processed=False, error="kubectl weg", exception=KubectlConnectionError("niet beschikbaar"))
    healed = _manager(processed=True)
    with (
        patch(PM_PATH, side_effect=[broken, healed]),
        patch("opi.runtime.tasks.task_handlers_rollout.asyncio.sleep", AsyncMock()) as slept,
    ):
        result = await handle_rollout_project({"project_name": "demo"}, _progress())

    assert result["status"] == "success"
    assert slept.await_args_list[0].args[0] == next(backoff_delays(_FIRST_PAUSE_SECONDS, _PAUSE_CAP_SECONDS))
    # Every attempt gets its own manager, and closes it.
    broken.close.assert_awaited_once()
    healed.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_the_pause_shows_as_a_step_in_the_progress_panel() -> None:
    from opi.runtime.tasks.task_handlers_rollout import _MAX_ATTEMPTS, handle_rollout_project
    from opi.services.tasks.progress_steps import waiting_for_cluster

    broken = _manager(processed=False, error="kubectl weg", exception=KubectlConnectionError("niet beschikbaar"))
    progress = _progress()
    with (
        patch(PM_PATH, side_effect=[broken, _manager(processed=True)]),
        patch("opi.runtime.tasks.task_handlers_rollout.asyncio.sleep", AsyncMock()),
    ):
        await handle_rollout_project({"project_name": "demo"}, progress)

    progress.add_task.assert_any_call(waiting_for_cluster(2, _MAX_ATTEMPTS))


@pytest.mark.asyncio
async def test_a_failure_that_is_not_an_outage_is_not_tried_again() -> None:
    """An image that does not exist does not start existing on a second attempt."""
    from opi.runtime.tasks.task_handlers_rollout import handle_rollout_project

    pm = _manager(processed=False, error="image bestaat niet", exception=ValueError("image bestaat niet"))
    with (
        patch(PM_PATH, return_value=pm),
        patch("opi.runtime.tasks.task_handlers_rollout.asyncio.sleep", AsyncMock()) as slept,
    ):
        result = await handle_rollout_project({"project_name": "demo"}, _progress())

    assert result["status"] == "failed"
    slept.assert_not_awaited()
    pm.process_project_from_git.assert_awaited_once()


@pytest.mark.asyncio
async def test_an_outage_that_lasts_ends_as_a_failed_task() -> None:
    from opi.runtime.tasks.task_handlers_rollout import _MAX_ATTEMPTS, handle_rollout_project

    managers = [
        _manager(processed=False, error="kubectl weg", exception=KubectlConnectionError("niet beschikbaar"))
        for _ in range(_MAX_ATTEMPTS)
    ]
    with (
        patch(PM_PATH, side_effect=managers),
        patch("opi.runtime.tasks.task_handlers_rollout.asyncio.sleep", AsyncMock()) as slept,
    ):
        result = await handle_rollout_project({"project_name": "demo"}, _progress())

    assert result["status"] == "failed"
    assert slept.await_count == _MAX_ATTEMPTS - 1


@pytest.mark.asyncio
async def test_a_task_that_ran_out_of_its_window_does_not_start_another_attempt() -> None:
    """A round can itself take a connector timeout, so the attempts are bounded on time too."""
    from opi.runtime.tasks.task_handlers_rollout import handle_rollout_project

    pm = _manager(processed=False, error="kubectl weg", exception=KubectlConnectionError("niet beschikbaar"))
    with (
        patch(PM_PATH, return_value=pm),
        patch("opi.runtime.tasks.task_handlers_rollout._RETRY_WINDOW_SECONDS", 0.0),
        patch("opi.runtime.tasks.task_handlers_rollout.asyncio.sleep", AsyncMock()) as slept,
    ):
        result = await handle_rollout_project({"project_name": "demo"}, _progress())

    assert result["status"] == "failed"
    slept.assert_not_awaited()
    pm.process_project_from_git.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_newer_task_that_covers_this_scope_takes_the_round_over() -> None:
    """The ArgoCD wait gives way the same way: the newer task reprocesses from git anyway."""
    from opi.runtime.tasks.task_handlers_rollout import handle_rollout_project

    broken = _manager(processed=False, error="kubectl weg", exception=KubectlConnectionError("niet beschikbaar"))
    newer = {"task_id": "t2", "task_type": "refresh_project", "project_name": "demo"}
    with (
        patch(PM_PATH, return_value=broken),
        patch("opi.services.tasks.task_supersede.find_superseding_task", AsyncMock(return_value=newer)),
        patch("opi.runtime.tasks.task_handlers_rollout.asyncio.sleep", AsyncMock()) as slept,
        pytest.raises(TaskSuperseded) as handover,
    ):
        await handle_rollout_project({"project_name": "demo"}, _progress())

    assert handover.value.task_id == "t2"
    slept.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_healed_round_leaves_no_failure_on_the_real_progress_manager() -> None:
    """The worker also reads the progress manager, so a retried round must report nothing.

    The tests above mock progress, where ``fail_project`` keeps nothing; on the real manager
    the first round used to mark the task failed and the worker made that permanent (RC-585).
    """
    from opi.runtime.tasks.persistent_task_progress import PersistentTaskProgressManager
    from opi.runtime.tasks.task_handlers_rollout import handle_rollout_project
    from opi.runtime.tasks.task_worker import reported_failure

    task_service = AsyncMock()
    progress = PersistentTaskProgressManager("task-1", "demo", task_service)
    broken = _manager(processed=False, error="kubectl weg", exception=KubectlConnectionError("niet beschikbaar"))
    with (
        patch(PM_PATH, side_effect=[broken, _manager(processed=True)]),
        patch("opi.runtime.tasks.task_handlers_rollout._FIRST_PAUSE_SECONDS", 0.0),
    ):
        result = await handle_rollout_project({"project_name": "demo"}, progress)
    await progress.close()

    assert result["status"] == "success"
    assert reported_failure(result, progress) is None
    task_service.fail_task.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_outage_that_lasts_does_report_the_failure_on_the_real_progress_manager() -> None:
    from opi.runtime.tasks.persistent_task_progress import PersistentTaskProgressManager
    from opi.runtime.tasks.task_handlers_rollout import _MAX_ATTEMPTS, handle_rollout_project
    from opi.runtime.tasks.task_worker import reported_failure

    managers = [
        _manager(processed=False, error="kubectl weg", exception=KubectlConnectionError("niet beschikbaar"))
        for _ in range(_MAX_ATTEMPTS)
    ]
    progress = PersistentTaskProgressManager("task-1", "demo", AsyncMock())
    with (
        patch(PM_PATH, side_effect=managers),
        patch("opi.runtime.tasks.task_handlers_rollout.asyncio.sleep", AsyncMock()),
    ):
        result = await handle_rollout_project({"project_name": "demo"}, progress)
    await progress.close()

    assert reported_failure(result, progress) is not None
    assert progress.project_failure == "kubectl weg"


@pytest.mark.asyncio
async def test_an_image_that_does_not_exist_is_a_success_with_a_component_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What a client polls after replacing an image: not a failed task, but the reason.

    An image that is not built yet is normal in CI, so the round succeeds and the component
    that cannot start is a row in ``processing.component_failures`` (RC-607). Measured on the
    real ProjectManager, from the ``DeploymentHealthError`` of the wait up to the task result.
    """
    from opi.runtime.tasks.task_handlers_rollout import handle_rollout_project

    failure = ComponentFailure(
        component_name="pr-244-web",
        component_reference="web",
        failure_type="image_pull",
        message="manifest unknown",
        deployment_name=DEPLOYMENT["name"],
        image="ghcr.io/example/web:does-not-exist",
    )
    manager = _project_manager(
        monkeypatch, wacht_fout=DeploymentHealthError(failures=[failure], namespace=DEPLOYMENT["namespace"])
    )
    with patch(PM_PATH, return_value=manager):
        result = await handle_rollout_project(
            {"project_name": "mpfb-8wh", "deployment_names": [DEPLOYMENT["name"]]}, _progress()
        )

    answer = RolloutProjectResult.model_validate(result)
    assert answer.status == "success"
    assert answer.processing is not None
    rows = answer.processing.component_failures or []
    assert [(row.component, row.deployment, row.failure_type, row.image) for row in rows] == [
        ("web", "pr-244", "image_pull", "ghcr.io/example/web:does-not-exist")
    ]
