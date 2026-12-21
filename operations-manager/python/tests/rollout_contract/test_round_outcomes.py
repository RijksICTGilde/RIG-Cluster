"""How one rollout round ends, per outcome of the wait on its Application.

R4 of ``docs/development/wanneer-een-wijziging-live-is.md`` sorts every failure into
transient, definitively failed, an application problem, or removed. What each one does to
the round is pinned here; the image-pull, crash-loop and OOM cases sit in
``tests/test_rollout_unhealthy_outcomes.py`` and the removed Application in
``tests/test_verdwenen_applicatie_tijdens_wacht.py``.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from opi.manager.argo_manager import ApplicationNotReadyError
from opi.runtime.tasks.persistent_task_progress import TaskStatus
from tests.test_verdwenen_applicatie_tijdens_wacht import DEPLOYMENT, _progress, _project_manager


def _subtask_subjects(progress: Any, name: str) -> list[str]:
    return [info.get("subject") for info in progress._subtasks.values() if info["name"] == name]


async def test_a_timeout_fails_the_round_and_ends_the_operation_without_threshold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wait that ran out is definitive, and the operation it waited on is terminated.

    Threshold 0, unlike the sweep before a push: this operation is younger than the
    threshold by construction, and "still busy" is no possibility after a 300s wait.
    """
    manager = _project_manager(monkeypatch, wacht_fout=TimeoutError("timed out"))
    terminated: list[tuple[str, int]] = []

    async def record_terminate(_kubectl: Any, app_name: str, _namespace: str, threshold_seconds: int) -> bool:
        terminated.append((app_name, threshold_seconds))
        return True

    monkeypatch.setattr("opi.manager.project.argocd_sync.terminate_stuck_operation", record_terminate)
    progress = _progress()

    succeeded = await manager.process_project_from_git("projects/mpfb-8wh.yaml", task_progress_manager=progress)

    assert succeeded is False
    assert "timed out after" in (manager.get_processing_error() or "")
    assert terminated == [("mpfb-8wh-pr-244", 0)], terminated


async def test_not_ready_within_the_wait_completes_the_round_with_a_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ArgoCD was done and the application was not: an application problem, so the task passes."""
    manager = _project_manager(monkeypatch, wacht_fout=ApplicationNotReadyError("synced but was not ready"))
    progress = _progress()

    succeeded = await manager.process_project_from_git("projects/mpfb-8wh.yaml", task_progress_manager=progress)

    assert succeeded is True, manager.get_processing_error()
    assert manager.get_processing_error() is None
    steps = {info["name"]: info["status"] for info in progress._subtasks.values()}
    assert steps[DEPLOYMENT["name"]] == TaskStatus.FAILED.value, "the deployment row says it did not get ready"


@pytest.mark.contract_deviation("D9")
async def test_without_health_wait_the_round_reports_rolled_out_after_the_render(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1 wants proof; a refresh plus a render reports "uitgerold" without waiting at all."""
    waited = AsyncMock(side_effect=AssertionError("the round waited for Synced/Healthy"))
    manager = _project_manager(monkeypatch, wacht=waited)
    progress = _progress()

    succeeded = await manager.process_project_from_git(
        "projects/mpfb-8wh.yaml", task_progress_manager=progress, wait_for_healthy=False
    )

    assert succeeded is True, manager.get_processing_error()
    assert waited.await_count == 0
    assert _subtask_subjects(progress, DEPLOYMENT["name"]) == ["uitgerold"]
