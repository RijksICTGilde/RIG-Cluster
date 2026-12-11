"""Not ready within the wait is a warning, not a sync failure.

On 1 December 2026 ``mpfb-8wh-pr-507`` reported "Sync failures: ... timed out after 300s
waiting for sync" four times, while ArgoCD had rolled the change out already and only the
readiness check of the component did not pass. The rollout now books that outcome as a
``health_warning``, as it already did for CrashLoopBackOff: the task succeeds, the reason of
the component comes with it, and no ERROR line reaches the log watcher.
"""

import logging
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from opi.manager.argo_manager import ApplicationNotReadyError
from opi.runtime.tasks.persistent_task_progress import TaskStatus
from tests.test_verdwenen_applicatie_tijdens_wacht import _progress, _project_manager

#: A deployment with a component, so the wait loop can report a reason per component.
DEPLOYMENT: dict[str, Any] = {
    "name": "pr-507",
    "namespace": "mpfb-8wh",
    "cluster": "odcn-production",
    "components": [{"reference": "uitvraag"}],
}

REASON = "draait, maar is nog niet gereed (readiness-check nog niet geslaagd)"


def _wait_that_reports_then_times_out() -> AsyncMock:
    """A wait that fills the progress line like the real loop, and then reports not-ready."""

    async def _wait(**kwargs: Any) -> bool:
        await kwargs["on_poll"](120, {"status": {"sync": {"status": "Synced"}}}, True)
        raise ApplicationNotReadyError("Application 'mpfb-8wh-pr-507' synced but was not ready after 300s")

    return AsyncMock(side_effect=_wait)


def _subtask(progress: Any, name: str) -> dict[str, Any]:
    for info in progress._subtasks.values():
        if info["name"] == name:
            return info
    raise AssertionError(f"no subtask '{name}' in {[i['name'] for i in progress._subtasks.values()]}")


@pytest.mark.asyncio
async def test_not_ready_succeeds_and_names_the_component_and_the_reason(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    manager = _project_manager(monkeypatch, wacht=_wait_that_reports_then_times_out(), deployment=DEPLOYMENT)
    progress = _progress()
    terminate = AsyncMock()
    monkeypatch.setattr(manager, "_terminate_operation_we_waited_on", terminate)

    with (
        patch("opi.services.oom_watcher.describe_components_waiting", AsyncMock(return_value=[("uitvraag", REASON)])),
        caplog.at_level(logging.INFO, logger="opi.manager.project.rollout"),
    ):
        succeeded = await manager.process_project_from_git("projects/mpfb-8wh.yaml", task_progress_manager=progress)

    assert succeeded is True, manager.get_processing_error()
    assert manager.get_processing_error() is None, "not becoming ready is not a failure of this task"

    warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    not_ready = [m for m in warnings if "niet gereed binnen 300s" in m]
    assert not_ready, warnings
    assert "uitvraag" in not_ready[-1], not_ready[-1]
    assert REASON in not_ready[-1], not_ready[-1]

    assert not [r.message for r in caplog.records if r.levelno >= logging.ERROR], "an ERROR reached the log"
    terminate.assert_not_awaited()


@pytest.mark.asyncio
async def test_not_ready_closes_the_task_with_the_unhealthy_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _project_manager(monkeypatch, wacht=_wait_that_reports_then_times_out(), deployment=DEPLOYMENT)
    progress = _progress()

    with patch("opi.services.oom_watcher.describe_components_waiting", AsyncMock(return_value=[("uitvraag", REASON)])):
        succeeded = await manager.process_project_from_git("projects/mpfb-8wh.yaml", task_progress_manager=progress)

    assert succeeded is True, manager.get_processing_error()

    row = _subtask(progress, "pr-507")
    assert row["status"] == TaskStatus.FAILED.value, row
    assert row["error"] == "niet gereed binnen 300s", row
    assert REASON in row["subject"], row

    notice = next(info for info in progress._subtasks.values() if info["name"].startswith("Uitgerold"))
    assert "pr-507" in notice["subject"], notice
    assert "readiness-check die niet slaagt" in notice["subject"], notice


@pytest.mark.asyncio
async def test_a_plain_timeout_still_fails_the_task(monkeypatch: pytest.MonkeyPatch) -> None:
    """The counter-proof: a time-out from before the sync was done stays a sync failure."""
    manager = _project_manager(
        monkeypatch,
        wacht_fout=TimeoutError("Timeout waiting for application 'mpfb-8wh-pr-507' to be synced and healthy"),
        deployment=DEPLOYMENT,
    )
    progress = _progress()

    succeeded = await manager.process_project_from_git("projects/mpfb-8wh.yaml", task_progress_manager=progress)

    assert succeeded is False
    assert "timed out after 300s waiting for sync" in (manager.get_processing_error() or "")
