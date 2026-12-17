"""Taking an incoming event in, merging it per deployment, and restarting once.

The translation belongs to the source; everything here is generic and names no source.
There are two kinds of outcome: a restart, performed by ``deployment_restart``, and a row
written by the source itself.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass, field
from typing import Any

from opi.core.actor import system_actor
from opi.core.authz.actions import Action
from opi.core.config import settings
from opi.services.audit import record_action
from opi.services.deployment_restart import (
    DeploymentNotFoundError,
    DeploymentOnOtherClusterError,
    RestartOutcome,
    RestartResult,
    restart_deployment,
)
from opi.services.incoming_events.declaration import EventSource, EventTranslationError, RestartRequest
from opi.services.project_environment import environment_markings
from opi.services.project_store import get_project_store

logger = logging.getLogger(__name__)

#: One pending restart per source, project and deployment.
_Key = tuple[str, str, str]


@dataclass
class _Pending:
    """The restart that is waiting out its window, with everything merged into it."""

    #: The component references to restart, or None for the whole deployment.
    components: set[str] | None
    causes: list[str] = field(default_factory=list)
    timer: asyncio.Task[None] | None = None


class IncomingEvents:
    """Takes translated events in and restarts each deployment once per window.

    Someone who saves three keys in a row wants one restart, so events for the same
    deployment that arrive within ``window_seconds`` of the first one are merged. The
    window is not extended by a later event: a system that keeps reporting would
    otherwise postpone the restart indefinitely.
    """

    def __init__(self, window_seconds: float) -> None:
        self._window = window_seconds
        self._pending: dict[_Key, _Pending] = {}
        # The timers still running. Without a reference the garbage collector may collect a
        # task whose window has not run out yet, as ``opi/middleware/audit.py`` does it too.
        self._timers: set[asyncio.Task[None]] = set()

    async def accept(self, source: EventSource, message: str) -> int:
        """Carry out what one raw message asks for, and say how much that was.

        A message this source does not understand yields nothing: another system decides
        what it sends, so a broken message may not take the way in down. The catch list
        covers the shape as well: valid JSON of the wrong shape must not become a 500.
        """
        if source.record is not None:
            return await self._record_only(source, message)

        if source.translate is None:  # pragma: no cover -- EventSource refuses this source
            return 0
        try:
            requests = source.translate(message)
        except (EventTranslationError, ValueError, KeyError, TypeError, AttributeError, IndexError) as broken:
            # The type and not the message of the exception: the message may quote the
            # event, and that content never reaches the log.
            logger.warning("Event from '%s' could not be translated (%s)", source.name, type(broken).__name__)
            return 0

        for request in requests:
            self._queue(source.name, request)
        return len(requests)

    async def _record_only(self, source: EventSource, message: str) -> int:
        """A source whose outcome is a row and not a restart: write it down, count it.

        Same catch list as the translation: a broken message from another system may not
        take the way in down, and its content never reaches the log.
        """
        if source.record is None:  # pragma: no cover -- only called when it is not
            return 0
        try:
            return await source.record(message)
        except (EventTranslationError, ValueError, KeyError, TypeError, AttributeError, IndexError) as broken:
            logger.warning("Event from '%s' could not be recorded (%s)", source.name, type(broken).__name__)
            return 0

    def _queue(self, source_name: str, request: RestartRequest) -> None:
        """Merge the request into the pending restart of its deployment, or start one."""
        key = (source_name, request.project, request.deployment)
        pending = self._pending.get(key)
        if pending is None:
            pending = _Pending(components=set(request.components) if request.components else None)
            self._pending[key] = pending
            pending.timer = asyncio.create_task(self._fire_after_window(key))
            self._timers.add(pending.timer)
            pending.timer.add_done_callback(self._timers.discard)
        elif not request.components:
            # The whole deployment absorbs any narrower request.
            pending.components = None
        elif pending.components is not None:
            pending.components.update(request.components)

        if request.cause and request.cause not in pending.causes:
            pending.causes.append(request.cause)

    async def _fire_after_window(self, key: _Key) -> None:
        try:
            await asyncio.sleep(self._window)
        except asyncio.CancelledError:
            return
        pending = self._pending.pop(key, None)
        if pending is None:
            return
        try:
            await self._restart(key, pending)
        except asyncio.CancelledError:
            raise
        except Exception:  # a background task may not die without a line
            logger.exception("The restart for an event from '%s' failed", key[0])

    async def _restart(self, key: _Key, pending: _Pending) -> None:
        """Restart what the merged events ask for, and record why."""
        source_name, project_name, deployment_name = key
        cause = "; ".join(pending.causes)
        project = get_project_store().get(project_name)
        if project is None or not project.data:
            logger.warning(
                "Event from '%s' names project '%s', which this instance does not have", source_name, project_name
            )
            return

        components = sorted(pending.components) if pending.components is not None else None
        try:
            result = await restart_deployment(
                project.data, deployment_name, components, cause=f"event from {source_name}: {cause}"
            )
        except (DeploymentNotFoundError, DeploymentOnOtherClusterError, ValueError) as refused:
            logger.warning("Event from '%s' asks for a restart that cannot happen: %s", source_name, refused)
            return

        await self._record(key, project.data, result, cause)

    async def _record(self, key: _Key, project_data: dict[str, Any], result: RestartResult, cause: str) -> None:
        """One audit row per restart, with the source as the actor and the cause in it.

        ``allowed`` stays True and the cause goes into the summary and the fields: the
        parameter of that name carries the reason of a REFUSAL, and an event is never
        refused here. A component that did not come back is in the fields, not a refusal.
        """
        source_name, project_name, _ = key
        await record_action(
            actor=system_actor(source_name),
            action=Action.DEPLOYMENT_RESTART.value,
            resource_path=f"projects/{project_name}/restart-deployment/{result.deployment}",
            project=project_name,
            deployment=result.deployment,
            environment=environment_markings(project_data).get(result.deployment),
            allowed=True,
            cause=None,
            grant=None,
            step_up=False,
            status_code=None,
            commit_shas=[],
            task_id=None,
            origin=None,
            fields={
                "source": source_name,
                "cause": cause,
                "restarted": result.named(RestartOutcome.RESTARTED),
                "sleeping": result.named(RestartOutcome.SLEEPING),
                "missing": result.named(RestartOutcome.MISSING),
                "failed": result.named(RestartOutcome.FAILED),
            },
            summary=f"{project_name}/{result.deployment}: herstart door {source_name} ({cause})",
        )

    async def stop(self) -> None:
        """Drop every restart that is still inside its window.

        A pending restart is not caught up after a shutdown; the button on the deployment
        page is what a missed event leaves you with (features/inkomende-events.md).
        """
        timers = [pending.timer for pending in self._pending.values() if pending.timer is not None]
        self._pending.clear()
        for timer in timers:
            timer.cancel()
        for timer in timers:
            with contextlib.suppress(asyncio.CancelledError):
                await timer


_events: IncomingEvents | None = None


def incoming_events() -> IncomingEvents:
    """The process-wide taker of incoming events."""
    global _events
    if _events is None:
        _events = IncomingEvents(settings.INCOMING_EVENT_WINDOW_SECONDS)
    return _events
