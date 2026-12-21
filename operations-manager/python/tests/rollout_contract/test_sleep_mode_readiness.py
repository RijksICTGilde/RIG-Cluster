"""What proves a wake arrived.

R1 of ``docs/development/wanneer-een-wijziging-live-is.md`` wants the rolled-out revision and
a fresh Healthy; a wake settles for a ready pod, and its first round does not wait at all.
"""

from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.services.catalog.sleep_mode.flow import app_is_ready

_FLOW = Path(__file__).resolve().parents[1].parent / "opi" / "services" / "catalog" / "sleep_mode" / "flow.py"


@pytest.mark.contract_deviation("D9")
async def test_app_is_ready_counts_a_ready_pod_of_any_generation() -> None:
    """Nothing ties the ready pod to the spec the wake just pushed."""
    kubectl = MagicMock()
    kubectl.get_deployment_status = AsyncMock(return_value=[{"ready": "1/1"}])
    config = MagicMock(waker_component="waker")
    deployment = {"name": "d1", "namespace": "wies", "cluster": "local"}

    with (
        patch("opi.connectors.kubectl.KubectlConnector", return_value=kubectl),
        patch(
            "opi.services.catalog.sleep_mode.manifests.select_waker_component",
            return_value={"reference": "waker"},
        ),
    ):
        assert await app_is_ready({"name": "wies"}, deployment, config) is True

    kubectl.get_deployment_status.assert_awaited_once()


@pytest.mark.contract_deviation("D9")
def test_the_first_round_of_a_wake_does_not_wait_for_health() -> None:
    """``wake`` reprocesses with ``wait_for_healthy=False``; ``finish_wake`` does wait."""
    waits: dict[str, bool] = {}
    for node in ast.walk(ast.parse(_FLOW.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        for call in ast.walk(node):
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)):
                continue
            if call.func.id != "trigger_reprocessing":
                continue
            healthy = [kw for kw in call.keywords if kw.arg == "wait_for_healthy"]
            waits[node.name] = bool(healthy[0].value.value) if healthy else True

    assert waits["wake"] is False
    assert waits["finish_wake"] is True
