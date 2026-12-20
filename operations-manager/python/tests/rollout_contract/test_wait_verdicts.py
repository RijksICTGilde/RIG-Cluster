"""What ends an ArgoCD wait, and with which verdict.

The contract is in ``docs/development/wanneer-een-wijziging-live-is.md``. These tests pin
the behaviour as it is, deviations included; a marked test says which deviation.

Not repeated here, because they already pin a rule the code holds:
``tests/test_argo_manager.py`` (a terminal condition on a fresh status, Degraded on a stale
one, an application that disappears, Synced without a running operation and not healthy) and
``tests/test_argocd_wacht_transportfout.py`` (ArgoCD unreachable for the whole wait).
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.manager.argo_manager import ArgoManager, ExpectedRevision
from tests.rollout_contract.conftest import argo_application, terminal_condition

#: Our own refresh answered with this moment, so anything before it is a status from before
#: the push.
OUR_REFRESH = "2026-12-18T12:00:00Z"
BEFORE_OUR_REFRESH = "2026-12-18T11:59:00Z"

#: The wait counts wall-clock time, so a test that has to reach the time-out gets a short
#: budget and a real pause; a mocked sleep would make it a hot loop.
SHORT_BUDGET = 0.3
SHORT_POLL = 0.01


@pytest.fixture
def manager() -> ArgoManager:
    return ArgoManager(MagicMock())


@pytest.fixture
def connector() -> AsyncMock:
    connector = AsyncMock()
    connector.login = AsyncMock(return_value=True)
    connector.refresh_application = AsyncMock(return_value=None)
    return connector


@pytest.fixture(autouse=True)
def _short_pauses(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shorten the poll pause without removing it, so no loop runs hot."""
    real_sleep = asyncio.sleep

    async def pause(_seconds: float) -> None:
        await real_sleep(0.005)

    monkeypatch.setattr("opi.manager.argo_manager.asyncio.sleep", pause)


def _repo_that_never_answers() -> MagicMock:
    """A repository whose ancestry question would fail the test if it were asked."""
    repo = MagicMock()
    repo.is_ancestor = AsyncMock(side_effect=AssertionError("the wait asked for ancestry"))
    return repo


@pytest.mark.contract_deviation("D1")
async def test_synced_and_healthy_ends_the_wait_on_a_status_from_before_our_refresh(
    manager: ArgoManager, connector: AsyncMock
) -> None:
    """R1 wants a fresh status; the success test runs before the freshness test."""
    connector.get_application_status = AsyncMock(
        return_value=argo_application(sync="Synced", health="Healthy", reconciled_at=BEFORE_OUR_REFRESH)
    )

    with patch("opi.connectors.argo.create_argo_connector", return_value=connector):
        assert await manager.wait_for_application_synced("wies-d1", refreshed_after=OUR_REFRESH) is True


@pytest.mark.contract_deviation("D1")
async def test_synced_and_healthy_ends_the_wait_before_our_commit_is_compared(
    manager: ArgoManager, connector: AsyncMock
) -> None:
    """R1 wants our revision; the success test never consults the expected revision."""
    connector.get_application_status = AsyncMock(
        return_value=argo_application(
            sync="Synced", health="Healthy", reconciled_at=OUR_REFRESH, compared_revision="0" * 40
        )
    )
    expected = ExpectedRevision(commit="f" * 40, repo=_repo_that_never_answers(), credentials=MagicMock())

    with patch("opi.connectors.argo.create_argo_connector", return_value=connector):
        assert (
            await manager.wait_for_application_synced(
                "wies-d1", refreshed_after=OUR_REFRESH, expected_revision=expected
            )
            is True
        )


@pytest.mark.contract_deviation("D1")
async def test_infrastructure_wait_ends_on_synced_and_healthy_before_freshness(
    manager: ArgoManager, connector: AsyncMock
) -> None:
    """The infrastructure wait makes the same call in the same order."""
    connector.get_application_status = AsyncMock(
        return_value=argo_application(
            name="wies-infrastructure", sync="Synced", health="Healthy", reconciled_at=BEFORE_OUR_REFRESH
        )
    )

    with patch("opi.connectors.argo.create_argo_connector", return_value=connector):
        assert await manager.wait_for_infrastructure_ready("wies", "local", refreshed_after=OUR_REFRESH) is True


@pytest.mark.contract_deviation("D2")
async def test_a_failed_refresh_makes_every_status_count_as_fresh(manager: ArgoManager, connector: AsyncMock) -> None:
    """R2 says no refresh moment is never fresh; without one, everything counts as fresh.

    ``refresh_application`` answers ``None`` on every failure, so its caller passes nothing
    and a status from before the push decides the verdict.
    """
    assert ArgoManager.status_reflects_refresh(argo_application(reconciled_at=BEFORE_OUR_REFRESH), None) is True

    connector.get_application_status = AsyncMock(
        return_value=argo_application(sync="OutOfSync", health="Degraded", reconciled_at=BEFORE_OUR_REFRESH)
    )

    with (
        patch("opi.connectors.argo.create_argo_connector", return_value=connector),
        pytest.raises(RuntimeError, match="is degraded"),
    ):
        await manager.wait_for_application_synced("wies-d1", refreshed_after=None)


async def test_a_failed_operation_gets_one_resync_then_fails_the_wait(
    manager: ArgoManager, connector: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R4: a sync that fails on our revision is definitive only after a recovery sync."""
    failed = argo_application(
        sync="OutOfSync",
        health="Degraded",
        reconciled_at=OUR_REFRESH,
        compared_revision="a" * 40,
        rolled_out_revision="a" * 40,
        operation_phase="Failed",
        operation_message="one or more objects failed to apply",
        automated_sync=True,
    )
    connector.get_application_status = AsyncMock(return_value=failed)
    resyncs: list[str] = []

    async def record_resync(_connector: Any, app_name: str, _failed: Any, _backoff: Any) -> None:
        resyncs.append(app_name)

    monkeypatch.setattr("opi.manager.argo_manager.resync_after_failed_sync", record_resync)
    monkeypatch.setattr("opi.manager.argo_manager.settings.ARGOCD_RESYNC_AFTER_FAILED_SYNC", True)

    with (
        patch("opi.connectors.argo.create_argo_connector", return_value=connector),
        pytest.raises(RuntimeError, match="sync failed: Failed"),
    ):
        await manager.wait_for_application_synced(
            "wies-d1", timeout=SHORT_BUDGET, poll_interval=SHORT_POLL, refreshed_after=OUR_REFRESH
        )

    assert resyncs == ["wies-d1"], "exactly one recovery sync, then the wait ends"


async def test_pods_are_not_judged_before_our_commit_is_compared(manager: ArgoManager, connector: AsyncMock) -> None:
    """The failure side does demand our revision: the health callback waits for it."""
    connector.get_application_status = AsyncMock(
        return_value=argo_application(
            sync="OutOfSync", health="Progressing", reconciled_at=OUR_REFRESH, compared_revision="0" * 40
        )
    )
    judged: list[int] = []

    async def on_progressing(elapsed: int, _status: dict[str, Any]) -> None:
        judged.append(elapsed)

    repo = MagicMock()
    repo.is_ancestor = AsyncMock(return_value=False)
    expected = ExpectedRevision(commit="f" * 40, repo=repo, credentials=MagicMock())

    with (
        patch("opi.connectors.argo.create_argo_connector", return_value=connector),
        pytest.raises(TimeoutError),
    ):
        await manager.wait_for_application_synced(
            "wies-d1",
            timeout=SHORT_BUDGET,
            poll_interval=SHORT_POLL,
            refreshed_after=OUR_REFRESH,
            expected_revision=expected,
            on_progressing=on_progressing,
        )

    assert judged == [], "no pod judged while the Application compared another commit"


async def test_a_terminal_condition_on_a_fresh_status_is_not_retried(
    manager: ArgoManager, connector: AsyncMock
) -> None:
    """R4: a render or compare error is definitive, so it ends the wait on the first poll."""
    connector.get_application_status = AsyncMock(
        return_value=argo_application(
            sync="Unknown",
            health="Healthy",
            reconciled_at=OUR_REFRESH,
            conditions=[terminal_condition(message="failed to generate manifests")],
        )
    )

    with (
        patch("opi.connectors.argo.create_argo_connector", return_value=connector),
        pytest.raises(RuntimeError, match="cannot be rendered/compared"),
    ):
        await manager.wait_for_application_synced("wies-d1", refreshed_after=OUR_REFRESH)

    assert connector.get_application_status.await_count == 1
