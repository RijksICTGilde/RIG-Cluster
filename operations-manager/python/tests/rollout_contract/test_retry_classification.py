"""Which failures get another attempt, and which tasks get one at all.

R4 of ``docs/development/wanneer-een-wijziging-live-is.md`` wants the same classification
everywhere; today it depends on the task type and on the connector that failed.
"""

from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.connectors.argo import ArgoTransportError
from opi.connectors.kubectl import KubectlConnectionError
from opi.runtime.tasks.platform_rounds import platform_outage
from opi.services import resource_tuning_service
from opi.services.oom_watcher import check_pod_health

_HANDLERS = Path(__file__).resolve().parents[1].parent / "opi" / "runtime" / "tasks"

#: The task handlers that wrap their round in ``rounds_until_the_platform_answers``.
RETRYING_HANDLERS = {
    "handle_rollout_project",
    "handle_delete_deployment",
    "handle_delete_project",
}


@pytest.mark.contract_deviation("D5")
def test_an_argocd_transport_error_is_no_platform_failure() -> None:
    """An ArgoCD that does not answer is as much the platform as a kubectl that does not."""
    assert platform_outage(KubectlConnectionError("no cluster")) is not None
    assert platform_outage(ArgoTransportError("TimeoutError")) is None


@pytest.mark.contract_deviation("D5")
def test_only_rollout_project_and_the_deletes_retry_a_platform_outage() -> None:
    """Every other task that rolls out gives up on the first outage."""
    wrapping: set[str] = set()
    for path in sorted(_HANDLERS.glob("task_handlers_*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.AsyncFunctionDef) or not node.name.startswith("handle_"):
                continue
            for call in ast.walk(node):
                if (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Name)
                    and call.func.id == "rounds_until_the_platform_answers"
                ):
                    wrapping.add(node.name)

    assert wrapping == RETRYING_HANDLERS, sorted(wrapping)


@pytest.mark.contract_deviation("D8")
async def test_pod_health_with_kubectl_disconnected_reports_no_problem(monkeypatch: pytest.MonkeyPatch) -> None:
    """R4 wants blind to be transient; an empty result reads to the caller as healthy."""
    monkeypatch.setattr("opi.services.oom_watcher.KubectlConnector.is_connected", False)

    result = await check_pod_health("rig-wies", "d1-web")

    assert result.oom_detected is False
    assert result.image_pull_error is None
    assert result.crash_loop_detected is False
    assert result.generation_pending is False, "nothing says the answer was not measured"


@pytest.mark.contract_deviation("D7")
async def test_a_wake_from_the_waker_rolls_out_outside_the_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    """R6 wants every rollout in the queue; ``trigger_reprocessing`` calls the pipeline itself."""
    manager = MagicMock()
    manager.process_project_from_git = AsyncMock(return_value=True)
    manager.close = AsyncMock(return_value=None)
    queued: list[object] = []

    with (
        patch.object(resource_tuning_service, "create_project_manager", return_value=manager),
        patch("opi.services.tasks.async_task_service.queue_automated_refresh", new=queued.append),
    ):
        assert await resource_tuning_service.trigger_reprocessing("wies", "wies.yaml", deployment_name="d1") is True

    manager.process_project_from_git.assert_awaited_once()
    assert queued == [], "no task was put in the queue for this rollout"
