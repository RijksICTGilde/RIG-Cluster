"""The drain flag resets per lifespan, not once per process.

Without the reset, a second OPI in one pytest process refuses all tasks after teardown.
"""

from __future__ import annotations

import ast
import inspect
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from opi import server
from opi.core.shutdown import begin_drain, is_draining, reset_drain
from opi.http.task_helpers import create_async_task


@pytest.fixture(autouse=True)
def _clean_flag():
    reset_drain()
    yield
    reset_drain()


class TestTheFlag:
    def test_draining_and_resetting(self) -> None:
        begin_drain()
        assert is_draining() is True

        reset_drain()
        assert is_draining() is False


class TestTheTaskRoute:
    @pytest.mark.asyncio
    async def test_no_task_is_accepted_while_draining(self) -> None:
        begin_drain()
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))

        with pytest.raises(HTTPException) as refusal:
            await create_async_task(request, "create_project", "demo")  # type: ignore[arg-type]

        assert refusal.value.status_code == 503
        assert "shutting down" in str(refusal.value.detail)

    @pytest.mark.asyncio
    async def test_a_second_start_accepts_a_task_again(self) -> None:
        """Without the reset this stayed the 503 of the previous lifespan."""
        begin_drain()
        reset_drain()
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))

        with pytest.raises(HTTPException) as refusal:
            await create_async_task(request, "create_project", "demo")  # type: ignore[arg-type]

        assert refusal.value.status_code == 503
        assert refusal.value.detail == "Task service not available"


class TestTheWiring:
    def test_the_lifespan_resets_the_flag_before_the_yield(self) -> None:
        """Without this link nothing resets the flag and the coverage above is dead."""
        tree = ast.parse(inspect.getsource(server))
        lifespan = next(
            node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef) and node.name == "lifespan"
        )

        resets = [
            node.lineno
            for node in ast.walk(lifespan)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "reset_drain"
        ]
        yields = [node.lineno for node in ast.walk(lifespan) if isinstance(node, ast.Yield)]

        assert resets, "the lifespan does not call reset_drain"
        assert max(resets) < min(yields), "reset_drain stands after the yield, so it only runs on shutdown"

    def test_the_task_worker_stops_before_the_other_schedulers(self) -> None:
        """The worker's handover time has to come out of the 30s between SIGTERM and SIGKILL.

        Without this ordering the worker only starts handing tasks back once every other
        scheduler has already stopped, eating into the same budget.
        """
        tree = ast.parse(inspect.getsource(server))
        lifespan = next(
            node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef) and node.name == "lifespan"
        )

        drains = [
            node.lineno
            for node in ast.walk(lifespan)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "begin_drain"
        ]
        worker_stops = [
            node.lineno
            for node in ast.walk(lifespan)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "stop"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "_worker_instance"
        ]
        other_scheduler_stops = [
            node.lineno
            for node in ast.walk(lifespan)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "stop"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "backup_scheduler"
        ]

        assert drains, "the lifespan does not call begin_drain"
        assert worker_stops, "the lifespan does not stop the task worker"
        assert other_scheduler_stops, "the lifespan does not stop the backup scheduler"
        assert max(drains) < min(worker_stops), "the task worker stops before begin_drain"
        assert max(worker_stops) < min(other_scheduler_stops), (
            "the task worker stops after another scheduler, so its handover time no longer "
            "comes out of the start of the shutdown budget"
        )
