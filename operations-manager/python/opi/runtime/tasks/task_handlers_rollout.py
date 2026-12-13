"""The task that rolls an already saved project-file change out to its deployments.

An entrance that writes inside the request still needs the cluster to catch up, and it
needs a progress panel to show while that happens. Until now such an entrance borrowed
the ``create_project`` task with ``project_file_already_saved=True``, which says the wrong
thing in the task list and cannot narrow the round to the deployments that changed.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

from opi.core.connect_retry import backoff_delays
from opi.services.oom_watcher import reset_oom_tune_attempts
from opi.services.tasks.progress_steps import waiting_for_cluster
from opi.services.tasks.task_errors import PLATFORM_FAILURES
from opi.services.tasks.task_rollout import rollout_requested
from opi.services.tasks.task_supersede import raise_if_superseded

if TYPE_CHECKING:
    from opi.manager.project_manager import ProjectManager
    from opi.manager.service.rollout import RolloutRequest
    from opi.runtime.tasks.persistent_task_progress import PersistentTaskProgressManager

logger = logging.getLogger(__name__)

#: Rounds a platform outage gets, and the pauses in between: 30, 60, 120, 120 seconds, so
#: the pauses add up to five and a half minutes. The first pause is at least one run of the
#: kubectl connection probe (``_CONNECTION_PROBE_SECONDS``).
_MAX_ATTEMPTS = 5
_FIRST_PAUSE_SECONDS = 30.0
_PAUSE_CAP_SECONDS = 120.0

#: No new attempt once the task has been going this long. A round itself can take a connector
#: timeout (``GIT_CLONE_TIMEOUT_SECONDS`` is 300 s), so the attempts alone could outlast
#: ``TASK_WORKER_MAX_DURATION`` and have the worker kill the task mid-round.
_RETRY_WINDOW_SECONDS = 900.0


async def handle_rollout_project(payload: dict, progress: PersistentTaskProgressManager) -> dict:
    """Process the deployments a saved change touched.

    A round that failed on a platform outage is tried again, up to ``_MAX_ATTEMPTS`` times,
    so a cluster connection that drops for a minute does not end the rollout (RC-585).

    Expected payload keys:
        project_name, deployment_names (absent or None means every deployment, an empty list
        none at all), rollout (false reports the deferred round instead of rolling out)
    """
    from opi.manager.service.rollout import RolloutRequest

    project_name: str = payload["project_name"]
    deployment_names: list[str] | None = payload.get("deployment_names")
    # An empty scope is a write that left the cluster nothing to apply. The task exists all
    # the same, so every entrance answers one shape and the caller polls one task.
    request = RolloutRequest(
        project_name=project_name,
        deployment_names=deployment_names,
        changed=deployment_names != [],
        requested=rollout_requested(payload),
    )

    logger.info("Rolling out the saved change in project '%s' (deployments: %s)", project_name, deployment_names)
    result = await _rounds_until_the_platform_answers(request, progress)
    # Only now, so a round that still had an attempt left does not leave a project failure
    # behind that the worker turns into a permanent one (RC-585).
    if result["status"] == "failed":
        progress.fail_project(result["processing"].get("error") or "Project processing failed")
    return result


async def _rounds_until_the_platform_answers(request: RolloutRequest, progress: PersistentTaskProgressManager) -> dict:
    """The result of the first round that did not fail on a platform outage, or of the last.

    Stops trying after ``_MAX_ATTEMPTS`` rounds or once ``_RETRY_WINDOW_SECONDS`` has gone,
    whichever comes first.
    """
    pauses = backoff_delays(_FIRST_PAUSE_SECONDS, _PAUSE_CAP_SECONDS)
    give_up_after = time.monotonic() + _RETRY_WINDOW_SECONDS
    attempt = 0
    while True:
        attempt += 1
        result, outage = await _one_round(request, progress)
        if outage is None:
            return result
        pause = next(pauses)
        if attempt >= _MAX_ATTEMPTS or time.monotonic() + pause > give_up_after:
            return result
        await _pause_before_retry(progress, pause, attempt + 1, outage)


async def _one_round(
    request: RolloutRequest, progress: PersistentTaskProgressManager
) -> tuple[dict, BaseException | None]:
    """One rollout round with its own ProjectManager, plus the outage that broke it.

    A fresh manager per round, so an attempt does not carry on with what the failed one had
    half built up. The outage is None unless the round failed on a :data:`PLATFORM_FAILURES`.
    """
    from opi.manager.project_manager import ProjectManager
    from opi.manager.service.rollout import roll_out

    project_name = request.project_name
    rolls_out = request.requested and request.changed
    project_manager = ProjectManager(project_file_relative_path=f"projects/{project_name}.yaml")
    try:
        rolled_out = await _deployments_in_scope(project_manager, request.deployment_names) if rolls_out else []
        # Before the round and not after: the sync wait inside it tunes and records which
        # pod generation it answered, and clearing afterwards throws exactly that away.
        for name in rolled_out:
            reset_oom_tune_attempts(project_name, name)

        processing = await roll_out(request, project_manager, progress, report_failure=False)
        failed = processing.get("status") == "failed"
        if not failed:
            await _arm_the_oom_watcher(project_name, rolled_out)
        urls = _web_addresses(project_manager, rolled_out, progress)
        exception = project_manager.get_processing_exception() if failed else None
    finally:
        await project_manager.close()

    result = {
        "status": "failed" if failed else "success",
        "project_name": project_name,
        "processing": processing,
        "urls": urls,
    }
    return result, exception if isinstance(exception, PLATFORM_FAILURES) else None


async def _pause_before_retry(
    progress: PersistentTaskProgressManager, pause: float, attempt: int, outage: BaseException
) -> None:
    """Wait out a platform outage, as a step in the progress panel.

    Gives way first: a newer task that covers this scope will redo the round anyway.
    """
    await raise_if_superseded("waiting out a platform outage before rolling out again")
    logger.warning(
        "Rollout failed on %s, attempt %d of %d in %.0fs", type(outage).__name__, attempt, _MAX_ATTEMPTS, pause
    )
    step = progress.add_task(waiting_for_cluster(attempt, _MAX_ATTEMPTS))
    await asyncio.sleep(pause)
    progress.complete_task(step)


def _web_addresses(
    project_manager: ProjectManager, deployment_names: list[str], progress: PersistentTaskProgressManager
) -> dict[str, dict[str, Any]]:
    """The public addresses this round produced, per component, also for the progress panel.

    The answer of a write is the write itself; the addresses only exist once the round ran, so
    this is the one place that can report them (RC-530).
    """
    urls: dict[str, dict[str, Any]] = {}
    for deployment_name in deployment_names:
        for name, result in project_manager.get_deployment_results(deployment_name).items():
            urls[name] = {"cluster": result.cluster, "urls": result.urls}
            for url_name, url_value in (result.urls or {}).items():
                progress.update_component_web_address(url_name, url_value)
    return urls


async def _deployments_in_scope(project_manager: ProjectManager, deployment_names: list[str] | None) -> list[str]:
    """The names this round really processes, with None in the payload meaning all of them."""
    deployments = await project_manager.get_deployments(deployment_names=deployment_names)
    return [str(deployment["name"]) for deployment in deployments if deployment.get("name")]


async def _arm_the_oom_watcher(project_name: str, deployment_names: list[str]) -> None:
    """Watch the deployments of this round for an OOM kill, as a user-started round does."""
    from opi.core.config import settings
    from opi.services.oom_watcher import schedule_oom_check

    if not settings.OOM_WATCHER_ENABLED:
        return
    for name in deployment_names:
        schedule_oom_check(project_name, name)
