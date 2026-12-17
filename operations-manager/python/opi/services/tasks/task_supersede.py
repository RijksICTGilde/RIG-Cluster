"""Let a long ArgoCD wait give way to a newer task that will redo its work.

Processing a project ends in waits on ArgoCD: wait for the Application to appear,
wait for it to sync. Those waits run their full timeout, so a deployment that
never becomes healthy blocks the worker slot for minutes while the next task for
that same project sits in the queue - and that next task reprocesses from the
committed state anyway, so the wait it is blocked behind is wasted.

The wait may be abandoned, but only from the ArgoCD phase onward. Everything
before it - committing the project file, generating manifests - must finish:
that is the durable state. Once it is committed, giving up is safe *provided the
newer task actually covers the same ground*.

That proviso is the subtle part. A task's real scope is not the deployment_name
column: an ``add_component`` task reprocesses only ``payload.deployment_names``
(a list) while its column is NULL, and an ``update_component`` reprocesses the
whole project while its column is also NULL. ``scope_of()`` below is what works
that out, and it does so once per task: ``create_task`` stores the answer in
``async_tasks.affects_deployments``, and every reader - the claim guard in
``claim_next_task`` and the check here - reads that column. So a newer task
supersedes the current one only when its deployment scope is a SUPERSET of the
current task's scope - then it is guaranteed to re-sync everything the current
task was waiting on. Superseding a wider task with a narrower one would strand
the deployments the narrower task never touches.

Only a task that reprocesses the project may give way at all. The worker binds a
``RunningTask`` for a task type in ``PROCESSING_TASK_TYPES`` and for no other, so for a
deletion nothing is bound and ``find_superseding_task`` reports "not superseded". A newer
task redoes reprocessing, but provisioning a deployment never undoes a deletion of it.

``TaskSuperseded`` deliberately subclasses ``BaseException``, not ``Exception``,
so the broad ``except Exception`` handlers along the processing path do not catch
it and turn a deliberate hand-over into a failed task. This mirrors how
``asyncio.CancelledError`` propagates. Only the worker catches it, and records the
task as completed-superseded rather than failed.

It carries the identity of the task that took over - ``task_id``, ``task_type`` and
``project_name`` - beside its message. The message is for people and is logged in
several places; the three fields are what the worker writes into the task result and
what the API lifts to ``superseded_by``, so a client can see that its work was handed
over, and to whom, without reading a sentence.
"""

from __future__ import annotations

import logging
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


class TaskSuperseded(BaseException):
    """Abandon a task whose remaining ArgoCD work a newer, wider-or-equal task will redo.

    BaseException on purpose: a broad ``except Exception`` must not catch this, or
    a clean hand-over is reported as a failure. See module docstring.

    Carries the identity of the task that took over (``task_id``, ``task_type``,
    ``project_name``) beside the human-readable message, so the worker can record
    WHO took over in a form a client can act on without parsing a sentence.
    """

    def __init__(self, message: str, *, task_id: str, task_type: str, project_name: str) -> None:
        super().__init__(message)
        self.task_id = task_id
        self.task_type = task_type
        self.project_name = project_name


# A task's deployment scope is either "the whole project" (project-wide, expressed
# as None) or a concrete set of deployment names. Project-wide covers everything; a
# set covers exactly its members. None is used rather than a sentinel object so the
# type checker can narrow ``is None`` in covers().
Scope = frozenset[str] | None

# Task types that reprocess the entire project (every deployment), regardless of
# any deployment_name column. Kept explicit so a new task type defaults to the
# safe "project-wide" scope rather than being silently treated as deployment-scoped.
_PROJECT_WIDE_TASK_TYPES = frozenset(
    {
        "refresh_project",
    }
)

# Task types whose scope is a LIST in the payload rather than the deployment_name column:
# the change sits on a component or a service, and the affected deployments are resolved
# where the task is created (``affected_deployments``). No list in the payload means the
# change could not be narrowed, and then the scope is project-wide; an EMPTY list means the
# change touched no deployment at all, and such a round covers nothing and supersedes nothing.
_SCOPE_FROM_PAYLOAD_TASK_TYPES = frozenset(
    {
        "add_component",
        "add_service",
        "configure_service",
        "configure_service_values",
        "rollout_project",
        "update_component",
    }
)


def scope_of(task_type: str, deployment_name: str | None, payload: dict | None) -> Scope:
    """The set of deployments a task reprocesses, or None for project-wide.

    Reads the payload for the task types whose scope is a list there rather than in the
    column (a change on a component or a service can hit several deployments). Unknown
    task types default to project-wide: conservative, since a project-wide scope is only
    ever superseded by another project-wide task.

    Called once per task, by ``create_task``, which stores the result in
    ``async_tasks.affects_deployments``. Everything that asks about a task's scope
    later reads that column, so there is one definition and not several.
    """
    if task_type in _PROJECT_WIDE_TASK_TYPES:
        return None
    if task_type in _SCOPE_FROM_PAYLOAD_TASK_TYPES:
        names = (payload or {}).get("deployment_names")
        return None if names is None else frozenset(names)
    if deployment_name:
        return frozenset({deployment_name})
    return None


def stored_scope(value: list[str] | None) -> Scope:
    """The scope column as a Scope. NULL is project-wide; never re-derived."""
    return None if value is None else frozenset(value)


def supersede_message(what: str, *, task_id: str, task_type: str, project_name: str) -> str:
    """The sentence a handed-over task reports, for both supersede routes."""
    return (
        f"Superseded while {what}: task {task_id} ({task_type}) for project '{project_name}' covers this task's scope"
    )


def superseded_result(message: str, *, task_id: str, task_type: str, project_name: str) -> dict:
    """The result dict for both supersede routes. One shape for clients."""
    return {
        "status": "superseded",
        "message": message,
        "superseded_by": {
            "task_id": task_id,
            "task_type": task_type,
            "project_name": project_name,
        },
    }


def covers(newer_scope: Scope, current_scope: Scope) -> bool:
    """Whether a task with newer_scope re-syncs everything current_scope waits on.

    Project-wide (None) covers any scope. A concrete newer scope covers a concrete
    current scope only when it is a superset; it never covers project-wide (that
    would leave the other deployments un-synced).
    """
    if newer_scope is None:
        return True
    if current_scope is None:
        return False
    return newer_scope >= current_scope


@dataclass(frozen=True)
class RunningTask:
    """Identity and deployment scope of the task executing in the current context."""

    task_id: str
    project_name: str
    scope: Scope
    task_service: Any


_current_task: ContextVar[RunningTask | None] = ContextVar("current_running_task", default=None)


def set_current_task(task: RunningTask | None) -> Token[RunningTask | None]:
    """Bind the executing task to this context. Returns the token to reset with."""
    return _current_task.set(task)


def reset_current_task(token: Token[RunningTask | None]) -> None:
    _current_task.reset(token)


def get_current_task() -> RunningTask | None:
    return _current_task.get()


async def find_superseding_task() -> dict | None:
    """Return a newer task whose scope covers this task's, or None.

    Never raises: a failure to check must not turn into a failed task. On any
    lookup error it reports "not superseded" and the wait proceeds as before.
    """
    current = _current_task.get()
    if current is None or current.task_service is None:
        return None
    try:
        candidates = await current.task_service.find_newer_active_tasks(
            task_id=current.task_id,
            project_name=current.project_name,
        )
    except Exception as exc:  # noqa: BLE001  # a supersede lookup that fails must not stop the task
        logger.debug("Supersede lookup failed for task %s: %s", current.task_id, exc)
        return None

    for candidate in candidates:
        if covers(stored_scope(candidate.get("affects_deployments")), current.scope):
            return candidate
    return None


async def raise_if_superseded(what: str) -> None:
    """Abandon the current task when a newer, wider-or-equal task is queued.

    ``what`` names what is being waited on, for the log and the exception message.
    """
    newer = await find_superseding_task()
    if newer is None:
        return
    current = _current_task.get()
    newer_task_id = str(newer.get("task_id", "?"))
    newer_task_type = str(newer.get("task_type", "?"))
    newer_project_name = str(newer.get("project_name", "?"))
    message = supersede_message(
        what,
        task_id=newer_task_id,
        task_type=newer_task_type,
        project_name=newer_project_name,
    )
    logger.info("Task %s giving way: %s", current.task_id if current else "?", message)
    raise TaskSuperseded(
        message,
        task_id=newer_task_id,
        task_type=newer_task_type,
        project_name=newer_project_name,
    )
