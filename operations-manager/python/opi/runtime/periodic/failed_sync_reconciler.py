"""Finds Applications whose last sync failed on the current revision and re-syncs them.

The counterpart of the recovery sync inside a processing run (``wait_for_application_synced``):
an Application that strands outside a run, or whose run has long since ended, comes back
without anyone pressing refresh.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

from opi.connectors.argo import create_argo_connector
from opi.connectors.kubectl import KubectlConnectionError, KubectlExecutionError, create_kubectl_connector
from opi.core.actor import scheduler_actor, set_actor
from opi.core.config import settings
from opi.services.argocd_resync import (
    MAX_RESYNCS_PER_TICK,
    FailedSync,
    get_resync_backoff,
    is_opi_rendered_application,
    read_failed_sync,
    resync_after_failed_sync,
)

logger = logging.getLogger(__name__)

#: One kubectl list per round. A recovery that is a minute late costs nothing: the backoff
#: between two attempts of the same Application is a minute at its shortest.
INTERVAL_SECONDS = 60


class FailedSyncReconciler:
    """Polls the Applications OPI renders on this cluster and re-syncs the ones ArgoCD gave up on."""

    def __init__(self) -> None:
        self._running = False
        self._task: asyncio.Task | None = None
        self._backoff = get_resync_backoff()

    async def start(self) -> None:
        self._running = True
        self._task = asyncio.create_task(self._run())
        logger.info("Failed sync reconciler started (every %ds)", INTERVAL_SECONDS)

    async def stop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        logger.info("Failed sync reconciler stopped")

    async def _run(self) -> None:
        set_actor(scheduler_actor("failed-sync"))
        while self._running:
            try:
                await self.tick()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Error in the failed sync check")
            try:
                await asyncio.sleep(INTERVAL_SECONDS)
            except asyncio.CancelledError:
                break

    async def tick(self) -> None:
        """One round: read the Applications of this cluster and re-sync what is due."""
        failing = await self._failing_applications()
        if failing is None:
            return
        self._backoff.forget_all_except(set(failing))
        due = [(name, failed) for name, failed in failing.items() if self._backoff.due(name, failed.revision)]
        if not due:
            return

        if len(due) > MAX_RESYNCS_PER_TICK:
            logger.info(
                "%d Applications wachten op een herstelsync; deze ronde doet er %d, de rest volgt",
                len(due),
                MAX_RESYNCS_PER_TICK,
            )
            due = due[:MAX_RESYNCS_PER_TICK]

        connector = create_argo_connector()
        if not await connector.login():
            logger.warning("Geen login op ArgoCD, dus geen herstelsyncs deze ronde")
            return
        for name, failed in due:
            await resync_after_failed_sync(connector, name, failed, self._backoff)

    async def _failing_applications(self) -> dict[str, FailedSync] | None:
        """The failing Applications of OPI on this cluster, or ``None`` if unread.

        ``None`` preserves the backoff state; an empty dict clears it.
        """
        kubectl = create_kubectl_connector()
        failing: dict[str, FailedSync] = {}
        try:
            applications = await kubectl.list_argocd_applications()
        except (KubectlConnectionError, KubectlExecutionError) as error:
            logger.warning("De Applications zijn niet gelezen, dus deze ronde geen herstelsync: %s", error)
            return None
        if applications is None:
            logger.warning("De Applications zijn niet gelezen, dus deze ronde geen herstelsync")
            return None
        for application in applications:
            if not is_opi_rendered_application(application):
                continue
            name = (application.get("metadata") or {}).get("name")
            failed = read_failed_sync(application)
            if name and failed is not None:
                failing[name] = failed
        if failing:
            logger.info(
                "Mislukte syncs op onveranderde revisie in %s: %s",
                settings.CLUSTER_MANAGER,
                ", ".join(sorted(failing)),
            )
        return failing
