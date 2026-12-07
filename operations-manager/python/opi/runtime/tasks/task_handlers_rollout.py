"""The task that rolls an already saved project-file change out to its deployments.

An entrance that writes inside the request still needs the cluster to catch up, and it
needs a progress panel to show while that happens. Until now such an entrance borrowed
the ``create_project`` task with ``project_file_already_saved=True``, which says the wrong
thing in the task list and cannot narrow the round to the deployments that changed.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from opi.services.oom_watcher import reset_oom_tune_attempts
from opi.services.tasks.task_rollout import rollout_requested

if TYPE_CHECKING:
    from opi.manager.project_manager import ProjectManager
    from opi.runtime.tasks.persistent_task_progress import PersistentTaskProgressManager

logger = logging.getLogger(__name__)


async def handle_rollout_project(payload: dict, progress: PersistentTaskProgressManager) -> dict:
    """Process the deployments a saved change touched.

    Expected payload keys:
        project_name, deployment_names (absent or None means every deployment, an empty list
        none at all), rollout (false reports the deferred round instead of rolling out)
    """
    from opi.manager.project_manager import ProjectManager
    from opi.manager.service.rollout import RolloutRequest, roll_out

    project_name: str = payload["project_name"]
    deployment_names: list[str] | None = payload.get("deployment_names")
    requested = rollout_requested(payload)
    # An empty scope is a write that left the cluster nothing to apply. The task exists all
    # the same, so every entrance answers one shape and the caller polls one task.
    changed = deployment_names != []
    rolls_out = requested and changed

    logger.info("Rolling out the saved change in project '%s' (deployments: %s)", project_name, deployment_names)
    project_manager = ProjectManager(project_file_relative_path=f"projects/{project_name}.yaml")
    try:
        rolled_out = await _deployments_in_scope(project_manager, deployment_names) if rolls_out else []
        # Before the round and not after: the sync wait inside it tunes and records which
        # pod generation it answered, and clearing afterwards throws exactly that away.
        for name in rolled_out:
            reset_oom_tune_attempts(project_name, name)

        processing = await roll_out(
            RolloutRequest(
                project_name=project_name, deployment_names=deployment_names, changed=changed, requested=requested
            ),
            project_manager,
            progress,
        )
        if processing.get("status") != "failed":
            await _arm_the_oom_watcher(project_name, rolled_out)
        urls = _web_addresses(project_manager, rolled_out, progress)
    finally:
        await project_manager.close()

    return {
        "status": "failed" if processing.get("status") == "failed" else "success",
        "project_name": project_name,
        "processing": processing,
        "urls": urls,
    }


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
