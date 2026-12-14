"""Ask again for a delete that failed on a platform outage.

A delete that ran out of its rounds and its worker attempts stays failed, and nothing
finished the job: on 13-10-2026 a github.com outage of five hours left four projects with a
deployment that was meant to be gone (RC-608). The nightly reconciliation run calls this,
and the admin trigger does too.

The window is seven days: a preview delete should be done by the next night at the latest,
and a week also covers a long weekend with an outage.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any

from opi.core.actor import scheduler_actor
from opi.core.config import settings
from opi.manager.project.deployment_removal import find_removable_deployment
from opi.services.project_store import get_project_store
from opi.services.tasks.async_task_service import TaskType
from opi.services.tasks.task_supersede import covers

if TYPE_CHECKING:
    from opi.services.tasks.async_task_service import AsyncTaskService

logger = logging.getLogger(__name__)

#: How far back a failed delete is asked for again. Older than this and nobody is waiting
#: for it any more.
WINDOW_DAYS = 7


async def requeue_failed_deletes(task_service: AsyncTaskService, dry_run: bool) -> dict[str, Any]:
    """Queue a delete task again for every failed delete that still has work to do.

    Skips what is already done, what a newer task for the same scope covers, and what is
    queued again already. At most ``DELETE_RETRY_PER_NIGHT`` per run, oldest first,
    so the first night after a rollout does not start a week of deletes at once.
    """
    if not get_project_store().get_all():
        # An empty store means the projects repo has not loaded, so every guard below would
        # read "the project is gone" and ask for deletes nobody wants.
        logger.warning("Requeue of failed deletes skipped: the project store is empty")
        return {"skipped": "empty project store"}

    requeued: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []
    left_for_tomorrow = 0
    for task in await task_service.find_failed_deletes(WINDOW_DAYS):
        reason = await _skip_reason(task, task_service)
        if reason is not None:
            skipped.append(_named(task) | {"reason": reason})
            logger.info("Failed delete %s for %s not asked for again: %s", task["task_id"], _subject(task), reason)
            continue
        if len(requeued) >= settings.DELETE_RETRY_PER_NIGHT:
            left_for_tomorrow += 1
            continue
        if dry_run:
            requeued.append(_named(task))
            continue
        new_task = await task_service.create_task(
            task_type=task["task_type"],
            project_name=task["project_name"],
            deployment_name=task["deployment_name"],
            cluster=task["cluster"],
            # From the columns and not from the stored payload: the cleanup empties that
            # after TASK_WORKER_CLEANUP_RETENTION_HOURS, well inside this window.
            payload=_payload(task),
            created_by=str(scheduler_actor("reconciliation")),
        )
        requeued.append(_named(task) | {"task_id": str(new_task["task_id"])})
        logger.info("Failed delete for %s asked for again as task %s", _subject(task), new_task["task_id"])

    logger.info(
        "Failed deletes: %d asked for again, %d skipped, %d left for the next run (dry_run=%s)",
        len(requeued),
        len(skipped),
        left_for_tomorrow,
        dry_run,
    )
    return {"requeued": requeued, "skipped": skipped, "left_for_next_run": left_for_tomorrow}


async def _skip_reason(task: dict[str, Any], task_service: AsyncTaskService) -> str | None:
    """Why this failed delete must not be asked for again, or None."""
    project_name = str(task["project_name"])
    deployment_name = task["deployment_name"]
    project = get_project_store().get(project_name)
    if project is None:
        return "project bestaat niet meer"
    if deployment_name and (not project.data or find_removable_deployment(project.data, deployment_name) is None):
        return "deployment staat niet meer in het projectbestand"
    if await task_service.has_open_task(task["task_type"], project_name, deployment_name):
        return "er staat al een open taak"
    if await _covered_by_a_newer_task(task, task_service):
        return "nieuwere taak"
    return None


async def _covered_by_a_newer_task(task: dict[str, Any], task_service: AsyncTaskService) -> bool:
    """Whether a task created after the failed one covers its scope.

    A CI that deletes and recreates must never lose its new deployment to a retried delete.
    """
    failed_scope = None if task["affects_deployments"] is None else frozenset(task["affects_deployments"])
    newer = await task_service.find_tasks_since(
        str(task["project_name"]), datetime.fromisoformat(str(task["created_at"]))
    )
    for candidate in newer:
        stored = candidate.get("affects_deployments")
        candidate_scope = None if stored is None else frozenset(stored)
        if covers(candidate_scope, failed_scope):
            return True
    return False


def _payload(task: dict[str, Any]) -> dict[str, str]:
    """The payload the handler of this delete expects: its project, and its deployment."""
    payload = {"project_name": str(task["project_name"])}
    if task["task_type"] == TaskType.DELETE_DEPLOYMENT:
        payload["deployment_name"] = str(task["deployment_name"])
    return payload


def _named(task: dict[str, Any]) -> dict[str, str]:
    """The candidate as it appears in the answer: what it was, and what it was for."""
    return {
        "task_type": str(task["task_type"]),
        "project_name": str(task["project_name"]),
        "deployment_name": str(task["deployment_name"] or ""),
        "failed_task_id": str(task["task_id"]),
    }


def _subject(task: dict[str, Any]) -> str:
    """Project and deployment of this delete, for the log."""
    deployment_name = task["deployment_name"]
    return f"{task['project_name']}/{deployment_name}" if deployment_name else str(task["project_name"])
