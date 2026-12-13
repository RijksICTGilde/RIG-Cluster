"""A wake whose render never landed is rendered again (RC-586).

Measured on production on 11-12-2026 (``pocpl-0g8/oc-boris-hoytema``): the waker asked for
a wake, OPI committed ``waking`` but its processing failed on a Keycloak that was migrating,
and the sweeper put the project file back to ``awake``. The render of that wake never
reached the cluster, so the app stayed at zero pods with the waker in front of it and the
project file saying there was nothing to do.

A waker only exists while a deployment is rendered asleep, so a waker asking to wake an
``awake`` deployment whose app is down is the proof that its render is missing. These tests
hold the answer: one ``refresh_deployment`` per pause, and nothing at all for the cases
where the file is right.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.core.config import settings
from opi.services.catalog.deployment_shutdown.state import shut_down
from opi.services.catalog.sleep_mode import flow
from opi.services.catalog.sleep_mode.state import STATE_AWAKE, STATE_SLEEPING, STATE_WAKING

pytestmark = pytest.mark.asyncio

PROJECT = "pocpl"
DEPLOYMENT = "oc-boris"
CLUSTER = "local"
TOKEN = "presented-token"


def _project_data(state: str = STATE_AWAKE) -> dict:
    deployment: dict[str, Any] = {
        "name": DEPLOYMENT,
        "cluster": CLUSTER,
        "namespace": PROJECT,
        "components": [{"reference": "frontend"}],
        "sleep": {"state": state, "wake-token": "encrypted"},
    }
    return {
        "name": PROJECT,
        "services": [{"name": "sleep-mode", "config": {"enabled": True, "waker": True, "match": ["oc-*"]}}],
        "components": [{"name": "frontend", "services": ["publish-on-web"]}],
        "deployments": [deployment],
    }


class _Environment:
    """The task service of the re-render path: its open refresh and its last completed one."""

    def __init__(self, last_completed: datetime | None, open_task: bool) -> None:
        last = None
        if last_completed is not None:
            last = {"task_id": "earlier", "completed_at": last_completed.isoformat()}
        self.service = MagicMock()
        self.service.has_open_task = AsyncMock(return_value=open_task)
        self.service.get_last_completed_task = AsyncMock(return_value=last)
        self.service.create_task = AsyncMock(return_value={"task_id": "queued"})

    @property
    def payloads(self) -> list[dict]:
        return [call.kwargs["payload"] for call in self.service.create_task.await_args_list]


def _environment(
    monkeypatch: pytest.MonkeyPatch,
    *,
    project_data: dict,
    app_ready: bool,
    last_completed: datetime | None = None,
    open_task: bool = False,
) -> _Environment:
    """The wake path with git, kubectl and the task queue replaced."""
    environment = _Environment(last_completed, open_task)

    project = MagicMock()
    project.name = PROJECT
    project.filename = f"{PROJECT}.yaml"
    project.data = project_data
    store = MagicMock()
    store.get.return_value = project
    monkeypatch.setattr("opi.services.project_store.get_project_store", lambda: store)

    manager = AsyncMock()
    manager.get_contents = AsyncMock(return_value=project_data)
    manager.close = AsyncMock(return_value=None)
    monkeypatch.setattr("opi.manager.project_manager.ProjectManager", lambda **kwargs: manager)
    monkeypatch.setattr("opi.services.resource_tuning_service.trigger_reprocessing", AsyncMock(return_value=True))

    monkeypatch.setattr(flow, "app_is_ready", AsyncMock(return_value=app_ready))
    monkeypatch.setattr(flow, "_verify_token", AsyncMock(return_value=None))
    monkeypatch.setattr("opi.services.tasks.async_task_service.AsyncTaskService", lambda **kwargs: environment.service)
    return environment


async def test_a_waker_on_an_awake_deployment_without_its_app_queues_one_rerender(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environment = _environment(monkeypatch, project_data=_project_data(), app_ready=False)

    result = await flow.wake(PROJECT, DEPLOYMENT, presented_token=TOKEN)

    assert result.changed is False
    assert result.state == STATE_AWAKE
    assert result.rerender_queued is True
    assert len(environment.payloads) == 1
    assert environment.payloads[0]["deployment_name"] == DEPLOYMENT
    # Nobody pressed reset, so a rollout somebody else started is not cut short.
    assert "reset_running_sync" not in environment.payloads[0]
    assert environment.service.create_task.await_args.kwargs["task_type"] == "refresh_deployment"


async def test_an_awake_deployment_whose_app_runs_queues_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The file is right and the app is serving: there is nothing to re-render."""
    environment = _environment(monkeypatch, project_data=_project_data(), app_ready=True)

    result = await flow.wake(PROJECT, DEPLOYMENT, presented_token=TOKEN)

    assert result.rerender_queued is False
    assert environment.payloads == []


async def test_without_a_wake_token_nothing_is_queued(monkeypatch: pytest.MonkeyPatch) -> None:
    """A session or API-key caller is not a waker, so it proves nothing about the render."""
    environment = _environment(monkeypatch, project_data=_project_data(), app_ready=False)

    result = await flow.wake(PROJECT, DEPLOYMENT)

    assert result.rerender_queued is False
    assert environment.payloads == []


async def test_a_waking_deployment_queues_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """``finish_wake`` and the sweeper are both busy with it; the deadline decides."""
    environment = _environment(monkeypatch, project_data=_project_data(STATE_WAKING), app_ready=False)

    result = await flow.wake(PROJECT, DEPLOYMENT, presented_token=TOKEN)

    assert result.state == STATE_WAKING
    assert result.rerender_queued is False
    assert environment.payloads == []


async def test_a_sleeping_deployment_still_just_wakes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ordinary wake is untouched: a transition, not a re-render."""
    environment = _environment(monkeypatch, project_data=_project_data(STATE_SLEEPING), app_ready=False)

    result = await flow.wake(PROJECT, DEPLOYMENT, presented_token=TOKEN)

    assert result.changed is True
    assert result.state == STATE_WAKING
    assert result.rerender_queued is False
    assert environment.payloads == []


async def test_a_switched_off_deployment_is_refused_without_queueing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shutdown refusal comes first, so a leaked token cannot even queue work."""
    project_data = _project_data()
    shut_down(project_data, DEPLOYMENT, "security incident", "boss@example.com")
    environment = _environment(monkeypatch, project_data=project_data, app_ready=False)

    with pytest.raises(flow.DeploymentShutDownError):
        await flow.wake(PROJECT, DEPLOYMENT, presented_token=TOKEN)

    assert environment.payloads == []


async def test_a_second_wake_inside_the_pause_queues_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """One re-render per pause: whoever holds the wake token cannot drive the queue."""
    just_now = datetime.now(UTC) - timedelta(seconds=settings.SLEEP_MODE_RERENDER_MIN_INTERVAL_SECONDS // 2)
    environment = _environment(monkeypatch, project_data=_project_data(), app_ready=False, last_completed=just_now)

    result = await flow.wake(PROJECT, DEPLOYMENT, presented_token=TOKEN)

    assert result.rerender_queued is False
    assert environment.payloads == []


async def test_after_the_pause_a_wake_queues_again(monkeypatch: pytest.MonkeyPatch) -> None:
    earlier = datetime.now(UTC) - timedelta(seconds=settings.SLEEP_MODE_RERENDER_MIN_INTERVAL_SECONDS + 60)
    environment = _environment(monkeypatch, project_data=_project_data(), app_ready=False, last_completed=earlier)

    result = await flow.wake(PROJECT, DEPLOYMENT, presented_token=TOKEN)

    assert result.rerender_queued is True
    assert len(environment.payloads) == 1


async def test_a_refresh_that_is_still_open_queues_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """A second wake before the first refresh finished: the work is already on its way, so
    there is nothing to set in motion and the answer is the plain 200. ``create_task`` would
    deduplicate it away anyway, but then this call could not tell the caller that."""
    environment = _environment(monkeypatch, project_data=_project_data(), app_ready=False, open_task=True)

    result = await flow.wake(PROJECT, DEPLOYMENT, presented_token=TOKEN)

    assert result.rerender_queued is False
    assert environment.payloads == []


async def test_the_router_answers_202_with_awake(monkeypatch: pytest.MonkeyPatch) -> None:
    """The waker has to be able to tell this apart from "nothing to do"."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from opi.services.catalog.sleep_mode.router import sleep_mode_router

    app = FastAPI()
    app.include_router(sleep_mode_router)
    result = flow.WakeResult(changed=False, state=STATE_AWAKE, rerender_queued=True)
    with patch.object(flow, "wake", AsyncMock(return_value=result)):
        resp = TestClient(app).post(f"/api/sleep-mode/{PROJECT}/{DEPLOYMENT}/wake", headers={"X-Wake-Token": TOKEN})

    assert resp.status_code == 202
    assert resp.json() == {"state": STATE_AWAKE, "sleep_state": STATE_AWAKE}
