"""A processing run that strands on a failed sync sends one recovery sync and waits on.

Production, 12 November 2026: the application pod of a woken deployment took 35 minutes to
become Ready because the registry hung, so the controller broke the sync off on its
``--sync-timeout=600``. Everything after that waits for a render that does not change:
ArgoCD skips auto-sync ("failed previous sync attempt") and OPI only refreshed, so
``zad project refresh`` kept failing on that deployment until someone synced it by hand.

One recovery sync per wait. A second failure is a real failure, and the wait must end red
as fast as it did before.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from opi.core.config import settings
from opi.manager.argo_manager import ArgoManager

REVISION = "abc123"


def _status(
    sync: str = "OutOfSync",
    health: str = "Progressing",
    *,
    phase: str | None = None,
    result_revision: str = REVISION,
    attached: bool = False,
) -> dict[str, Any]:
    status: dict[str, Any] = {
        "sync": {"status": sync, "revision": REVISION},
        "health": {"status": health},
    }
    spec = {"syncPolicy": {"automated": {"prune": True, "selfHeal": True}}}
    if phase:
        status["operationState"] = {
            "phase": phase,
            "message": "Operation terminated, triggered by controller sync timeout",
            "syncResult": {"revision": result_revision},
        }
    application: dict[str, Any] = {"metadata": {"name": "app"}, "spec": spec, "status": status}
    if attached:
        application["operation"] = {"sync": {"revision": REVISION}}
    return application


def _connector(answers: list[dict[str, Any]]) -> AsyncMock:
    """A connector that works through ``answers`` and repeats the last one."""
    remaining = list(answers)

    async def status(_app_name: str | None = None) -> dict[str, Any]:
        return remaining.pop(0) if len(remaining) > 1 else remaining[0]

    connector = AsyncMock()
    connector.login = AsyncMock(return_value=True)
    connector.get_application_status = status
    connector.refresh_application = AsyncMock(return_value=None)
    connector.sync_application = AsyncMock(return_value=True)
    return connector


@pytest.fixture(autouse=True)
def _short_sleeps(monkeypatch: pytest.MonkeyPatch) -> None:
    real_sleep = asyncio.sleep

    async def pause(_seconds: float) -> None:
        await real_sleep(0.005)

    monkeypatch.setattr("opi.manager.argo_manager.asyncio.sleep", pause)


async def _wait(answers: list[dict[str, Any]], timeout: float = 0.3) -> tuple[Any, AsyncMock]:
    manager = ArgoManager.__new__(ArgoManager)
    connector = _connector(answers)
    with patch("opi.connectors.argo.create_argo_connector", return_value=connector):
        return await manager.wait_for_application_synced("app", timeout=timeout), connector  # type: ignore[arg-type]


async def test_a_failed_sync_on_the_current_revision_is_re_synced_once() -> None:
    result, connector = await _wait([_status(phase="Failed"), _status("Synced", "Healthy")])

    assert result is True
    connector.sync_application.assert_awaited_once_with("app", prune=True)


async def test_an_attached_operation_is_not_terminal() -> None:
    """ArgoCD leaves the old ``Failed`` in place until the controller picks our sync up."""
    result, connector = await _wait(
        [_status(phase="Failed"), _status(phase="Failed", attached=True), _status("Synced", "Healthy")]
    )

    assert result is True
    connector.sync_application.assert_awaited_once_with("app", prune=True)


async def test_a_second_failure_ends_the_wait() -> None:
    manager = ArgoManager.__new__(ArgoManager)
    connector = _connector([_status(phase="Failed")])
    with (
        patch("opi.connectors.argo.create_argo_connector", return_value=connector),
        pytest.raises(RuntimeError, match="sync failed: Failed"),
    ):
        await manager.wait_for_application_synced("app", timeout=0.3)  # type: ignore[arg-type]

    assert connector.sync_application.await_count == 1


async def test_a_failure_on_another_revision_stays_terminal() -> None:
    """Git has moved on since that sync, so re-running it proves nothing."""
    manager = ArgoManager.__new__(ArgoManager)
    connector = _connector([_status(phase="Failed", result_revision="older")])
    with (
        patch("opi.connectors.argo.create_argo_connector", return_value=connector),
        pytest.raises(RuntimeError, match="sync failed: Failed"),
    ):
        await manager.wait_for_application_synced("app", timeout=0.3)  # type: ignore[arg-type]

    connector.sync_application.assert_not_awaited()


async def test_switched_off_leaves_the_sync_to_a_human(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ARGOCD_RESYNC_AFTER_FAILED_SYNC", False)
    manager = ArgoManager.__new__(ArgoManager)
    connector = _connector([_status(phase="Failed")])
    with (
        patch("opi.connectors.argo.create_argo_connector", return_value=connector),
        pytest.raises(RuntimeError, match="sync failed: Failed"),
    ):
        await manager.wait_for_application_synced("app", timeout=0.3)  # type: ignore[arg-type]

    connector.sync_application.assert_not_awaited()
