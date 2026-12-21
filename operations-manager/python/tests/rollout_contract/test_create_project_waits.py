"""The second wait of ``create_project``, after its own round already proved the rollout.

R1 of ``docs/development/wanneer-een-wijziging-live-is.md`` is settled by the wait per
deployment application; this one re-asks the question over every Application of the project
and cannot answer it, because it never ends red.
"""

from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from opi.runtime.tasks.simple_background import _monitor_argocd_and_deployment

_HANDLER = Path(__file__).resolve().parents[1].parent / "opi" / "runtime" / "tasks" / "task_handlers_project.py"


class _Progress:
    """Captures what the monitor reported."""

    def __init__(self) -> None:
        self.subtasks: list[str] = []
        self.failed: list[tuple[str, str]] = []

    def add_subtask(self, _parent: str, name: str) -> str:
        self.subtasks.append(name)
        return name

    def complete_task(self, task_id: str) -> None:
        return None

    def fail_task(self, task_id: str, error: str) -> None:
        self.failed.append((task_id, error))


@pytest.mark.contract_deviation("D10")
def test_create_project_waits_again_after_a_successful_round() -> None:
    """The monitor is awaited inside ``if processing_result:``, so only after the round passed."""
    handler = next(
        node
        for node in ast.walk(ast.parse(_HANDLER.read_text(encoding="utf-8")))
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "handle_create_project"
    )
    guarded = [
        branch
        for branch in ast.walk(handler)
        if isinstance(branch, ast.If)
        and isinstance(branch.test, ast.Name)
        and branch.test.id == "processing_result"
        and any(
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
            and call.func.id == "_monitor_argocd_and_deployment"
            for call in ast.walk(branch)
        )
    ]

    assert len(guarded) == 1, "the second wait no longer follows a successful round"


@pytest.mark.contract_deviation("D10")
async def test_the_second_wait_reads_every_application_and_never_ends_red(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One list query per poll, over all Applications, and an unsynced project still passes."""
    monkeypatch.setattr("opi.runtime.tasks.simple_background.asyncio.sleep", AsyncMock())
    connector = AsyncMock()
    connector.list_applications = AsyncMock(
        return_value=[{"metadata": {"name": "wies-d1"}, "status": {"sync": {"status": "OutOfSync"}, "health": {}}}]
    )
    progress = _Progress()

    with patch("opi.connectors.argo.create_argo_connector", return_value=connector):
        await _monitor_argocd_and_deployment(
            _task_id="",
            project_name="wies",
            task_progress_manager=progress,  # type: ignore[arg-type]
            monitor_task="monitor",
            deployment_names=["d1"],
        )

    assert connector.list_applications.await_count == 15, "fifteen polls of every Application"
    assert progress.failed == []
    assert connector.get_application_status.await_count == 0, "nothing is asked of our own application"


def test_nothing_else_uses_the_second_wait() -> None:
    """So removing it later touches one caller."""
    callers: set[str] = set()
    for path in sorted((_HANDLER.parent).glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.AsyncFunctionDef):
                continue
            if any(
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Name)
                and call.func.id == "_monitor_argocd_and_deployment"
                for call in ast.walk(node)
            ):
                callers.add(node.name)

    assert callers == {"handle_create_project"}, sorted(callers)
