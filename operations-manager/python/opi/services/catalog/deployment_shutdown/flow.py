"""Switching a deployment off and on: the one path that writes ``shutdown`` via git.

The web route, the v2 route and the task handler all come through here, so the
load -> transition -> commit -> reprocess sequence lives in exactly one place. Only the
deployment that changed is regenerated; its databases, storage, secrets, Keycloak clients
and Route are untouched, which is what makes switching off reversible without data loss.

Heavy imports (ProjectManager, the reprocessing) are done inside the functions so
importing this module, or the catalog, stays light.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from opi.services.catalog.deployment_shutdown import state as shutdown_state
from opi.services.project import Project
from opi.services.tasks import progress_steps

if TYPE_CHECKING:
    from collections.abc import Callable

    from opi.runtime.tasks.persistent_task_progress import PersistentTaskProgressManager

logger = logging.getLogger(__name__)


class DeploymentNotFoundError(Exception):
    """The project or deployment does not exist."""


@dataclass(frozen=True)
class Shutdown:
    """Why a deployment goes off, and on whose behalf. ``by`` is the server's own view."""

    reason: str
    by: str


@dataclass
class ShutdownResult:
    """Outcome of a transition: whether anything changed, and the state it is in now."""

    changed: bool
    is_shut_down: bool


@dataclass(frozen=True)
class _Move:
    """One off/on move: what to change in the project file, and how to record it."""

    apply: Callable[[dict], bool]
    commit_message: str
    step: str


async def shut_down(
    project_name: str,
    deployment_name: str,
    shutdown: Shutdown,
    progress: PersistentTaskProgressManager | None = None,
) -> ShutdownResult:
    """Switch a deployment off and regenerate it at zero replicas.

    Idempotent: a deployment that is already off is a no-op with no commit, so a second
    click does not overwrite the first reason or who gave it.
    """
    move = _Move(
        apply=lambda data: shutdown_state.shut_down(data, deployment_name, shutdown.reason, shutdown.by),
        commit_message=f"deployment-shutdown: switch off {deployment_name} in {project_name}",
        step=progress_steps.SHUTDOWN_STATE_COMMIT,
    )
    return await _apply_move(project_name, deployment_name, move, progress)


async def start(
    project_name: str,
    deployment_name: str,
    progress: PersistentTaskProgressManager | None = None,
) -> ShutdownResult:
    """Switch a deployment back on and regenerate it at its normal replicas.

    Idempotent in the same way: a deployment that is already on is a no-op.
    """
    move = _Move(
        apply=lambda data: shutdown_state.start(data, deployment_name),
        commit_message=f"deployment-shutdown: switch on {deployment_name} in {project_name}",
        step=progress_steps.START_STATE_COMMIT,
    )
    return await _apply_move(project_name, deployment_name, move, progress)


async def _apply_move(
    project_name: str,
    deployment_name: str,
    move: _Move,
    progress: PersistentTaskProgressManager | None,
) -> ShutdownResult:
    """Load from git, apply the move, commit it and regenerate this one deployment."""
    from opi.manager.project_manager import ProjectManager
    from opi.services.project_store import get_project_store
    from opi.services.resource_tuning_service import trigger_reprocessing

    project = get_project_store().get(project_name)
    if not project:
        raise DeploymentNotFoundError(f"Project '{project_name}' not found")
    filename = project.filename

    project_manager = ProjectManager(project_file_relative_path=f"projects/{filename}")
    try:
        project_data = await project_manager.get_contents()
        if Project(project_data).find("deployments", name=deployment_name) is None:
            raise DeploymentNotFoundError(f"Deployment '{deployment_name}' not found in project '{project_name}'")

        if not move.apply(project_data):
            return ShutdownResult(
                changed=False, is_shut_down=shutdown_state.is_shut_down(project_data, deployment_name)
            )

        if progress is not None:
            progress.complete_task(progress.add_task(move.step))
        await project_manager.save_and_commit_project(project_data, move.commit_message)
        now_off = shutdown_state.is_shut_down(project_data, deployment_name)
        # Only this one deployment is regenerated; Application/AppProject are untouched.
        # Healthy is reachable either way (zero replicas is Healthy, and the switched-off
        # page has an ordinary readiness probe), so the wait is kept: it is what tells the
        # user the application really is off instead of only recorded as off.
        await trigger_reprocessing(
            project_name,
            filename,
            deployment_name,
            argocd_resources_changed=False,
            task_progress_manager=progress,
        )
        logger.info("deployment-shutdown: %s/%s is now %s", project_name, deployment_name, "off" if now_off else "on")
        return ShutdownResult(changed=True, is_shut_down=now_off)
    finally:
        await project_manager.close()
