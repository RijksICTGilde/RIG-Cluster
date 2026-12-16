"""Unit tests for TaskWorker."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.core.actor import ACTOR_UNKNOWN, get_actor, user_actor
from opi.runtime.tasks.task_worker import TaskWorker


@pytest.fixture
def mock_task_service() -> AsyncMock:
    """Fully mocked AsyncTaskService."""
    service = AsyncMock()
    service.claim_next_task = AsyncMock(return_value=None)
    service.start_task = AsyncMock()
    service.send_heartbeat = AsyncMock()
    service.complete_task = AsyncMock()
    service.fail_task = AsyncMock()
    service.recover_stale_tasks = AsyncMock(return_value=0)
    service.cleanup_old_tasks = AsyncMock(return_value=0)
    service.update_progress = AsyncMock()
    service.find_conflicting_task = AsyncMock(return_value=None)
    return service


@pytest.fixture
def mock_worker_settings() -> Any:
    """Mock settings with short intervals for fast tests."""
    with patch("opi.runtime.tasks.task_worker.settings") as s:
        s.TASK_WORKER_POLL_INTERVAL = 0.05
        s.TASK_WORKER_HEARTBEAT_INTERVAL = 0.05
        s.TASK_WORKER_STALE_THRESHOLD = 120
        s.TASK_WORKER_MAX_ATTEMPTS = 3
        s.TASK_WORKER_CLEANUP_RETENTION_HOURS = 72
        s.TASK_WORKER_HEADER_RETENTION_DAYS = 90
        s.TASK_WORKER_CONCURRENCY = 1
        s.TASK_WORKER_MAX_DURATION = 1800
        yield s


def _make_task(
    task_id: str = "test-id",
    task_type: str = "upsert_deployment",
    project_name: str = "test",
    payload: dict[str, Any] | None = None,
    attempt_count: int = 0,
    max_attempts: int = 3,
    created_by: str | None = None,
) -> dict[str, Any]:
    """Helper to build a task dict."""
    return {
        "task_id": task_id,
        "task_type": task_type,
        "project_name": project_name,
        "payload": payload or {},
        "attempt_count": attempt_count,
        "max_attempts": max_attempts,
        "created_by": created_by,
    }


@pytest.fixture
def worker(mock_task_service: AsyncMock, mock_worker_settings: Any) -> TaskWorker:
    """Create a TaskWorker with mocked dependencies."""
    return TaskWorker(task_service=mock_task_service, cluster="test-cluster")


async def _run_worker_until(
    worker: TaskWorker,
    condition: asyncio.Event,
    timeout: float = 2.0,
) -> None:
    """Run the worker and cancel it once condition is set or timeout expires."""
    run_task = asyncio.create_task(worker.run())

    async def _wait_and_cancel() -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(condition.wait(), timeout=timeout)
        run_task.cancel()

    cancel_task = asyncio.create_task(_wait_and_cancel())

    try:
        await run_task
    except asyncio.CancelledError:
        pass
    finally:
        cancel_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await cancel_task


class TestRegisterHandler:
    """Tests for handler registration."""

    def test_register_handler(self, worker: TaskWorker) -> None:
        """Verify handlers can be registered and looked up by task type."""
        handler = AsyncMock()
        worker.register_handler("upsert_deployment", handler)

        assert "upsert_deployment" in worker._handlers
        assert worker._handlers["upsert_deployment"] is handler

    def test_register_multiple_handlers(self, worker: TaskWorker) -> None:
        """Multiple task types can each have their own handler."""
        handler_a = AsyncMock()
        handler_b = AsyncMock()
        worker.register_handler("type_a", handler_a)
        worker.register_handler("type_b", handler_b)

        assert worker._handlers["type_a"] is handler_a
        assert worker._handlers["type_b"] is handler_b


class TestWorkerClaimsAndDispatches:
    """Tests for the core claim-and-dispatch flow."""

    @patch("opi.runtime.tasks.persistent_task_progress.PersistentTaskProgressManager")
    async def test_worker_claims_and_dispatches(
        self,
        mock_progress_cls: MagicMock,
        worker: TaskWorker,
        mock_task_service: AsyncMock,
    ) -> None:
        """Worker claims a task and calls the registered handler."""
        task = _make_task()
        mock_task_service.claim_next_task.side_effect = [task, None]

        mock_progress_instance = AsyncMock()
        mock_progress_cls.return_value = mock_progress_instance

        handler = AsyncMock(return_value={"status": "ok"})
        worker.register_handler("upsert_deployment", handler)

        done = asyncio.Event()

        original_complete = mock_task_service.complete_task

        async def complete_and_signal(*args: Any, **kwargs: Any) -> None:
            await original_complete(*args, **kwargs)
            done.set()

        mock_task_service.complete_task = AsyncMock(side_effect=complete_and_signal)

        await _run_worker_until(worker, done)

        # Handler was called with the task payload and progress manager
        handler.assert_called_once_with(
            payload={},
            progress=mock_progress_instance,
        )
        mock_task_service.start_task.assert_called_once_with("test-id")
        mock_task_service.complete_task.assert_called_once_with("test-id", {"status": "ok"})
        mock_progress_instance.close.assert_called_once()


class TestWorkerNoHandler:
    """Tests for tasks with no registered handler."""

    @patch("opi.runtime.tasks.persistent_task_progress.PersistentTaskProgressManager")
    async def test_worker_no_handler(
        self,
        mock_progress_cls: MagicMock,
        worker: TaskWorker,
        mock_task_service: AsyncMock,
    ) -> None:
        """Worker fails the task when no handler is registered for the task type."""
        task = _make_task(task_type="unknown_type")
        mock_task_service.claim_next_task.side_effect = [task, None]

        done = asyncio.Event()

        original_fail = mock_task_service.fail_task

        async def fail_and_signal(*args: Any, **kwargs: Any) -> None:
            await original_fail(*args, **kwargs)
            done.set()

        mock_task_service.fail_task = AsyncMock(side_effect=fail_and_signal)

        await _run_worker_until(worker, done)

        mock_task_service.fail_task.assert_called_once()
        call_kwargs = mock_task_service.fail_task.call_args.kwargs
        assert call_kwargs["task_id"] == "test-id"
        assert "No handler registered" in call_kwargs["error_message"]
        # complete_task should NOT have been called
        mock_task_service.complete_task.assert_not_called()


class TestWorkerHandlerException:
    """Tests for handler exceptions."""

    @patch("opi.runtime.tasks.persistent_task_progress.PersistentTaskProgressManager")
    async def test_worker_handler_exception(
        self,
        mock_progress_cls: MagicMock,
        worker: TaskWorker,
        mock_task_service: AsyncMock,
    ) -> None:
        """When handler raises, worker calls fail_task and does not crash."""
        task = _make_task()
        mock_task_service.claim_next_task.side_effect = [task, None]

        mock_progress_instance = AsyncMock()
        mock_progress_cls.return_value = mock_progress_instance

        handler = AsyncMock(side_effect=RuntimeError("something broke"))
        worker.register_handler("upsert_deployment", handler)

        done = asyncio.Event()

        original_fail = mock_task_service.fail_task

        async def fail_and_signal(*args: Any, **kwargs: Any) -> None:
            await original_fail(*args, **kwargs)
            done.set()

        mock_task_service.fail_task = AsyncMock(side_effect=fail_and_signal)

        await _run_worker_until(worker, done)

        mock_task_service.fail_task.assert_called_once()
        call_kwargs = mock_task_service.fail_task.call_args.kwargs
        assert call_kwargs["task_id"] == "test-id"
        assert "something broke" in call_kwargs["error_message"]
        mock_task_service.complete_task.assert_not_called()
        # Progress manager should still be closed on failure
        mock_progress_instance.close.assert_called_once()


class TestWorkerStop:
    """Tests for graceful shutdown."""

    async def test_worker_stop(
        self,
        worker: TaskWorker,
        mock_task_service: AsyncMock,
    ) -> None:
        """Worker stops gracefully when stop() is called."""
        # No tasks available, worker just polls
        mock_task_service.claim_next_task.return_value = None

        run_task = asyncio.create_task(worker.run())

        # Let the worker poll at least once
        await asyncio.sleep(0.1)
        assert worker._running is True

        await worker.stop()
        assert worker._running is False

        # Cancel the run task (the background loops have long sleeps)
        run_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run_task

    @patch("opi.runtime.tasks.persistent_task_progress.PersistentTaskProgressManager")
    async def test_stop_hands_back_task_that_outlives_handover(
        self,
        mock_progress_cls: MagicMock,
        worker: TaskWorker,
        mock_task_service: AsyncMock,
        mock_worker_settings: Any,
    ) -> None:
        """A handler that outlives the handover time is cancelled and its row goes back."""
        mock_worker_settings.TASK_WORKER_HANDOVER_SECONDS = 0.1
        mock_progress_instance = AsyncMock()
        mock_progress_instance.begin_phase = MagicMock()
        mock_progress_cls.return_value = mock_progress_instance

        started = asyncio.Event()

        async def slow_handler(payload: dict, progress: Any) -> dict:
            started.set()
            await asyncio.sleep(30)
            return {"status": "success"}

        worker.register_handler("upsert_deployment", slow_handler)
        mock_task_service.claim_next_task.side_effect = [_make_task(), None, None, None, None]

        run_task = asyncio.create_task(worker.run())
        await asyncio.wait_for(started.wait(), timeout=2)

        async with asyncio.timeout(5):
            await worker.stop()

        run_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run_task

        mock_progress_instance.close.assert_awaited_once()
        mock_task_service.release_task.assert_awaited_once_with("test-id")
        mock_task_service.complete_task.assert_not_called()
        mock_task_service.fail_task.assert_not_called()

    @patch("opi.runtime.tasks.persistent_task_progress.PersistentTaskProgressManager")
    async def test_stop_waits_for_task_within_handover(
        self,
        mock_progress_cls: MagicMock,
        worker: TaskWorker,
        mock_task_service: AsyncMock,
        mock_worker_settings: Any,
    ) -> None:
        """A handler that finishes inside the handover time completes and is not handed back."""
        mock_worker_settings.TASK_WORKER_HANDOVER_SECONDS = 5
        mock_progress_instance = AsyncMock()
        mock_progress_instance.begin_phase = MagicMock()
        mock_progress_cls.return_value = mock_progress_instance

        started = asyncio.Event()

        async def short_handler(payload: dict, progress: Any) -> dict:
            started.set()
            await asyncio.sleep(0.1)
            return {"status": "success"}

        worker.register_handler("upsert_deployment", short_handler)
        mock_task_service.claim_next_task.side_effect = [_make_task(), None, None, None, None]

        run_task = asyncio.create_task(worker.run())
        await asyncio.wait_for(started.wait(), timeout=2)

        await worker.stop()

        run_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run_task

        mock_task_service.complete_task.assert_awaited_once()
        mock_task_service.release_task.assert_not_called()


class TestWorkerHeartbeat:
    """Tests for heartbeat during task execution."""

    @patch("opi.runtime.tasks.persistent_task_progress.PersistentTaskProgressManager")
    async def test_worker_heartbeat(
        self,
        mock_progress_cls: MagicMock,
        worker: TaskWorker,
        mock_task_service: AsyncMock,
    ) -> None:
        """Verify heartbeat is sent during task execution."""
        task = _make_task()
        mock_task_service.claim_next_task.side_effect = [task, None]

        mock_progress_instance = AsyncMock()
        mock_progress_cls.return_value = mock_progress_instance

        # Handler that takes long enough for a heartbeat to fire
        async def slow_handler(payload: dict[str, Any], progress: Any) -> dict[str, Any]:
            await asyncio.sleep(0.15)
            return {"done": True}

        worker.register_handler("upsert_deployment", slow_handler)

        done = asyncio.Event()

        original_complete = mock_task_service.complete_task

        async def complete_and_signal(*args: Any, **kwargs: Any) -> None:
            await original_complete(*args, **kwargs)
            done.set()

        mock_task_service.complete_task = AsyncMock(side_effect=complete_and_signal)

        await _run_worker_until(worker, done)

        # With heartbeat interval of 0.05s and handler taking 0.15s,
        # at least one heartbeat should have been sent
        assert mock_task_service.send_heartbeat.call_count >= 1
        mock_task_service.send_heartbeat.assert_any_call("test-id")


class TestWorkerSetsActor:
    """The handler must see the git-trailer actor the task was created with (RC-284)."""

    async def _run_with_handler(
        self,
        mock_progress_cls: MagicMock,
        worker: TaskWorker,
        mock_task_service: AsyncMock,
        task: dict[str, Any],
        seen: dict[str, str],
    ) -> None:
        mock_task_service.claim_next_task.side_effect = [task, None]

        mock_progress_instance = AsyncMock()
        mock_progress_cls.return_value = mock_progress_instance

        async def handler(payload: dict[str, Any], progress: Any) -> dict[str, Any]:
            seen["actor"] = get_actor()
            return {"status": "ok"}

        worker.register_handler("upsert_deployment", handler)

        done = asyncio.Event()
        original_complete = mock_task_service.complete_task

        async def complete_and_signal(*args: Any, **kwargs: Any) -> None:
            await original_complete(*args, **kwargs)
            done.set()

        mock_task_service.complete_task = AsyncMock(side_effect=complete_and_signal)

        await _run_worker_until(worker, done)

    @patch("opi.runtime.tasks.persistent_task_progress.PersistentTaskProgressManager")
    async def test_handler_ziet_de_actor_van_created_by(
        self,
        mock_progress_cls: MagicMock,
        worker: TaskWorker,
        mock_task_service: AsyncMock,
    ) -> None:
        seen: dict[str, str] = {}
        await self._run_with_handler(
            mock_progress_cls, worker, mock_task_service, _make_task(created_by="iemand@example.org"), seen
        )

        assert seen["actor"] == user_actor("iemand@example.org")

    @patch("opi.runtime.tasks.persistent_task_progress.PersistentTaskProgressManager")
    async def test_zonder_created_by_ziet_de_handler_onbekend(
        self,
        mock_progress_cls: MagicMock,
        worker: TaskWorker,
        mock_task_service: AsyncMock,
    ) -> None:
        seen: dict[str, str] = {}
        await self._run_with_handler(mock_progress_cls, worker, mock_task_service, _make_task(created_by=None), seen)

        assert seen["actor"] == ACTOR_UNKNOWN


class TestWorkerCleanupLoop:
    """RC-282: de kop blijft 90 dagen, de werkgegevens volgens het korte venster."""

    async def test_cleanup_loop_passes_both_retention_windows(
        self,
        worker: TaskWorker,
        mock_task_service: AsyncMock,
        mock_worker_settings: Any,
    ) -> None:
        async def _stop_after_call(**_kwargs: Any) -> int:
            worker._running = False
            return 0

        mock_task_service.cleanup_old_tasks.side_effect = _stop_after_call
        worker._running = True

        with patch("opi.runtime.tasks.task_worker.asyncio.sleep", new=AsyncMock()):
            await worker._cleanup_loop()

        mock_task_service.cleanup_old_tasks.assert_awaited_once_with(
            retention_hours=72,
            header_retention_days=90,
        )

    async def test_cleanup_loop_purges_expired_sessions(
        self,
        worker: TaskWorker,
        mock_task_service: AsyncMock,
        mock_worker_settings: Any,
    ) -> None:
        """RC-390: de uurlijkse lus ruimt ook de verlopen sessierijen op."""

        async def _stop_after_first_sleep(_seconds: float) -> None:
            worker._running = False

        store = AsyncMock()
        store.purge_expired = AsyncMock(return_value=3)
        otp_service = AsyncMock()
        otp_service.purge_expired_pending_registrations = AsyncMock(return_value=0)
        worker._running = True

        with (
            patch("opi.runtime.tasks.task_worker.asyncio.sleep", new=AsyncMock(side_effect=_stop_after_first_sleep)),
            patch("opi.runtime.tasks.task_worker.UserOtpService", return_value=otp_service),
            patch("opi.runtime.tasks.task_worker.get_session_store", return_value=store),
        ):
            await worker._cleanup_loop()

        store.purge_expired.assert_awaited_once()
