"""Switching a deployment off or on as a followable task, instead of a request that hangs.

Both transitions commit to git and then run the whole reprocessing pipeline, ArgoCD sync
included; inline that is an open POST for tens of seconds with nothing to show. The
handler lives in the service package because the work is this service's; only the
registration is central, next to the other task types.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from opi.services.tasks import progress_steps as steps

if TYPE_CHECKING:
    from opi.runtime.tasks.persistent_task_progress import PersistentTaskProgressManager

logger = logging.getLogger(__name__)

SHUT_DOWN = "shut-down"
START = "start"

#: How each direction is named on the page, as a heading and as an outcome.
_STEPS = {
    SHUT_DOWN: (steps.SHUTDOWN_HEADING, steps.SHUTDOWN_DONE),
    START: (steps.START_HEADING, steps.START_DONE),
}


async def handle_shutdown_transition(
    payload: dict[str, Any], progress: PersistentTaskProgressManager
) -> dict[str, Any]:
    """Switch one deployment off or on, reporting progress while it runs.

    Args:
        payload: ``project_name``, ``deployment_name``, ``direction`` ("shut-down"/"start")
            and, for a shutdown, ``reason`` and ``by``.
        progress: PersistentTaskProgressManager for reporting progress.

    Returns:
        Whether anything changed and the state the deployment is in now. A no-op (already
        off, already on) completes rather than failing: the deployment is in the state the
        user asked for, which is not an error.
    """
    from opi.services.catalog.deployment_shutdown import flow

    project_name = payload["project_name"]
    deployment_name = payload["deployment_name"]
    direction = payload.get("direction", SHUT_DOWN)
    running, done = _STEPS.get(direction, _STEPS[SHUT_DOWN])

    heading = progress.add_task(running, subject=deployment_name)
    try:
        if direction == SHUT_DOWN:
            shutdown = flow.Shutdown(reason=payload.get("reason", ""), by=payload.get("by", ""))
            result = await flow.shut_down(project_name, deployment_name, shutdown, progress)
        else:
            result = await flow.start(project_name, deployment_name, progress)
    except Exception as exc:
        progress.fail_task(heading, str(exc))
        progress.fail_project(str(exc))
        raise
    progress.complete_task(heading)
    unchanged = "De deployment stond al uit" if result.is_shut_down else "De deployment stond al aan"
    progress.update_current_step(done if result.changed else unchanged)

    logger.info(
        "deployment-shutdown task %s for %s/%s: changed=%s off=%s",
        direction,
        project_name,
        deployment_name,
        result.changed,
        result.is_shut_down,
    )
    return {
        "status": "success",
        "message": done if result.changed else unchanged,
        "changed": result.changed,
        "shut_down": result.is_shut_down,
    }
