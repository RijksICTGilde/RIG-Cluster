"""What ``pending_rollout`` counts, and from which moment a change stops counting.

R5 of ``docs/development/wanneer-een-wijziging-live-is.md`` wants an open change to stay
visible until it is live; today it stops counting as soon as the push succeeded.

No database here, deliberately: a fixture against a real Postgres puts the whole file in the
broad layer, and both deviations are about WHICH moment and WHICH task types count, not about
the rows. ``tests/test_project_reconciliation.py`` measures the rows themselves.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from opi.services.tasks.async_task_service import _unrolled_rollout
from tests.test_project_reconciliation import _manager


@pytest.mark.contract_deviation("D4")
async def test_reconciliation_is_recorded_before_the_argocd_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """The row is written by a run that has not waited on ArgoCD at all.

    ``process_project`` records it right after the push of the manifests and the ArgoCD
    resources; the wait per deployment application runs afterwards, in
    ``process_project_from_git``.
    """
    recorded: list[tuple[str, list[str], bool]] = []

    async def record(project_name: str, deployments: list[str], *, project_wide: bool, **_: Any) -> None:
        recorded.append((project_name, deployments, project_wide))

    monkeypatch.setattr("opi.manager.project_manager.record_reconciliation", record)
    manager = _manager(monkeypatch)
    manager._argo_manager.wait_for_application_synced = AsyncMock()

    assert await manager.process_project() is True

    assert recorded == [("demo", ["dev", "prod"], True)], recorded
    assert manager._argo_manager.wait_for_application_synced.await_count == 0


@pytest.mark.contract_deviation("D4")
def test_only_a_rollout_project_can_leave_a_change_pending_after_it_failed() -> None:
    """A ``refresh_deployment`` that fails after its own push leaves the count on zero."""
    clause = str(_unrolled_rollout().compile(compile_kwargs={"literal_binds": True}))

    assert "'rollout_project'" in clause
    assert "refresh_deployment" not in clause
    assert "upsert_deployment" not in clause
