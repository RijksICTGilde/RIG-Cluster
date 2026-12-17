"""The nightly second chance for a delete that failed on a platform outage (RC-608).

The guards are the point: a CI that deletes and recreates must never lose its new
deployment to a delete that is asked for again.
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.jobs.failed_deletes import requeue_failed_deletes

_FAILED_AT = datetime(2026, 12, 10, 2, 0, tzinfo=UTC)


def _failed_delete(
    *,
    task_type: str = "delete_deployment",
    project: str = "wies",
    deployment: str | None = "pr-1",
    created_at: datetime = _FAILED_AT,
) -> dict:
    return {
        "task_id": "11111111-1111-1111-1111-111111111111",
        "task_type": task_type,
        "project_name": project,
        "deployment_name": deployment,
        "cluster": "odcn-production",
        "payload": {},
        "created_at": created_at.isoformat(),
        "completed_at": (created_at + timedelta(minutes=5)).isoformat(),
        "affects_deployments": [deployment] if deployment else None,
    }


def _service(failed: list[dict], *, open_task: bool = False, since: list[dict] | None = None) -> MagicMock:
    service = MagicMock()
    service.find_failed_deletes = AsyncMock(return_value=failed)
    service.has_open_task = AsyncMock(return_value=open_task)
    service.find_tasks_since = AsyncMock(return_value=since or [])
    service.create_task = AsyncMock(return_value={"task_id": "22222222-2222-2222-2222-222222222222"})
    return service


def _store(projects: dict[str, dict | None]) -> MagicMock:
    """A project store holding these projects, by name and with this data."""
    store = MagicMock()
    summaries = {}
    for name, data in projects.items():
        summary = MagicMock()
        summary.data = data
        summaries[name] = summary
    store.get_all = MagicMock(return_value=list(summaries.values()))
    store.get = MagicMock(side_effect=summaries.get)
    return store


def _project_with(deployment_name: str) -> dict:
    return {
        "name": "wies",
        "deployments": [{"name": deployment_name, "cluster": "odcn-production", "namespace": "wies"}],
    }


@pytest.fixture
def _cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    """The deployment of the candidate belongs to the cluster this instance manages."""
    from opi.core.config import settings

    monkeypatch.setattr(settings, "CLUSTER_MANAGER", "odcn-production")


@pytest.mark.asyncio
@pytest.mark.usefixtures("_cluster")
async def test_a_deployment_that_is_still_there_is_asked_for_again() -> None:
    service = _service([_failed_delete()])
    with patch("opi.jobs.failed_deletes.get_project_store", return_value=_store({"wies": _project_with("pr-1")})):
        result = await requeue_failed_deletes(service, dry_run=False)

    assert [entry["deployment_name"] for entry in result["requeued"]] == ["pr-1"]
    assert result["skipped"] == []
    created = service.create_task.await_args.kwargs
    assert created["task_type"] == "delete_deployment"
    assert created["payload"] == {"project_name": "wies", "deployment_name": "pr-1"}
    assert created["cluster"] == "odcn-production"
    assert created["created_by"] == "scheduler:reconciliation"


@pytest.mark.asyncio
@pytest.mark.usefixtures("_cluster")
async def test_dry_run_only_reports() -> None:
    service = _service([_failed_delete()])
    with patch("opi.jobs.failed_deletes.get_project_store", return_value=_store({"wies": _project_with("pr-1")})):
        result = await requeue_failed_deletes(service, dry_run=True)

    assert len(result["requeued"]) == 1
    service.create_task.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_empty_project_store_does_nothing() -> None:
    service = _service([_failed_delete()])
    with patch("opi.jobs.failed_deletes.get_project_store", return_value=_store({})):
        result = await requeue_failed_deletes(service, dry_run=False)

    assert result == {"skipped": "empty project store"}
    service.find_failed_deletes.assert_not_awaited()
    service.create_task.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("_cluster")
async def test_a_deployment_that_is_gone_is_skipped() -> None:
    service = _service([_failed_delete()])
    with patch("opi.jobs.failed_deletes.get_project_store", return_value=_store({"wies": _project_with("pr-2")})):
        result = await requeue_failed_deletes(service, dry_run=False)

    assert result["requeued"] == []
    assert result["skipped"][0]["reason"] == "deployment staat niet meer in het projectbestand"
    service.create_task.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_project_that_is_gone_is_skipped() -> None:
    service = _service([_failed_delete(task_type="delete_project", deployment=None)])
    with patch("opi.jobs.failed_deletes.get_project_store", return_value=_store({"ander": {"name": "ander"}})):
        result = await requeue_failed_deletes(service, dry_run=False)

    assert result["skipped"][0]["reason"] == "project bestaat niet meer"
    service.create_task.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("_cluster")
async def test_an_open_task_for_the_same_scope_is_skipped() -> None:
    service = _service([_failed_delete()], open_task=True)
    with patch("opi.jobs.failed_deletes.get_project_store", return_value=_store({"wies": _project_with("pr-1")})):
        result = await requeue_failed_deletes(service, dry_run=False)

    assert result["skipped"][0]["reason"] == "er staat al een open taak"
    service.create_task.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("_cluster")
async def test_a_newer_task_for_the_same_scope_is_skipped() -> None:
    """The CI recreated the deployment after the delete failed: it stays."""
    newer = [{"task_type": "upsert_deployment", "affects_deployments": ["pr-1"]}]
    service = _service([_failed_delete()], since=newer)
    with patch("opi.jobs.failed_deletes.get_project_store", return_value=_store({"wies": _project_with("pr-1")})):
        result = await requeue_failed_deletes(service, dry_run=False)

    assert result["skipped"][0]["reason"] == "nieuwere taak"
    service.create_task.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("_cluster")
async def test_a_newer_task_for_another_deployment_does_not_count() -> None:
    newer = [{"task_type": "upsert_deployment", "affects_deployments": ["pr-9"]}]
    service = _service([_failed_delete()], since=newer)
    with patch("opi.jobs.failed_deletes.get_project_store", return_value=_store({"wies": _project_with("pr-1")})):
        result = await requeue_failed_deletes(service, dry_run=False)

    assert len(result["requeued"]) == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("_cluster")
async def test_the_cap_leaves_the_rest_for_the_next_run(monkeypatch: pytest.MonkeyPatch) -> None:
    from opi.core.config import settings

    monkeypatch.setattr(settings, "DELETE_RETRY_PER_NIGHT", 1)
    project = {
        "name": "wies",
        "deployments": [
            {"name": "pr-1", "cluster": "odcn-production", "namespace": "wies"},
            {"name": "pr-2", "cluster": "odcn-production", "namespace": "wies"},
        ],
    }
    service = _service([_failed_delete(deployment="pr-1"), _failed_delete(deployment="pr-2")])
    with patch("opi.jobs.failed_deletes.get_project_store", return_value=_store({"wies": project})):
        result = await requeue_failed_deletes(service, dry_run=False)

    assert len(result["requeued"]) == 1
    assert result["left_for_next_run"] == 1
    assert service.create_task.await_count == 1
