"""Re-sync an Application whose last sync failed on the revision it still points at.

ArgoCD skips auto-sync after a failed sync. A sync the controller timed out on therefore
never finishes, and OPI starts it again: on the revision already in git, pruning only where
the Application's own sync policy allows.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from opi.core.metrics import resync_after_failed_sync_total
from opi.services.argocd_operation import read_sync_operation

if TYPE_CHECKING:
    from opi.connectors.argo import ArgoConnector

logger = logging.getLogger(__name__)

#: Phases of a sync that ended badly. `Error` is ArgoCD's phase for an operation that never
#: got going, `Failed` for one that ran and did not finish.
FAILED_PHASES = frozenset({"Failed", "Error"})

#: Backoff per Application: the first attempt is immediate, then 1, 2, 4, ... minutes up to
#: the ceiling, and from there on every attempt at the ceiling.
FIRST_BACKOFF_SECONDS = 60
MAX_BACKOFF_SECONDS = 1800

#: Recovery syncs one tick starts at most, so a cluster full of genuinely broken apps does
#: not flood ArgoCD on the first round after a restart.
MAX_RESYNCS_PER_TICK = 5

#: The source plugin of OPI's Application render. Platform Applications use
#: `kustomize-sops-platform-v1.0`, so the name tells the two apart.
OPI_SOURCE_PLUGIN_NAME = "kustomize-sops-v1.0"

#: The zone the reader of the deployment page is in; the OPI pod sets no `TZ`.
_TZ = ZoneInfo("Europe/Amsterdam")


@dataclass(frozen=True)
class FailedSync:
    """A sync that failed on the revision the Application is still compared against."""

    revision: str
    message: str | None
    #: Whether the Application's own sync policy prunes. OPI never prunes more than that
    #: policy already allows, so the recovery sync can do nothing auto-sync could not.
    prune: bool


def is_opi_rendered_application(application: dict[str, Any] | None) -> bool:
    """Whether this Application comes from OPI's own render.

    The namespace-wide reconciler may only touch those. The platform Applications live in the
    same namespace and their render comes from RIG-Cluster.git and the argo-applications repo,
    so a recovery sync there would overrule the brake ArgoCD put on them on behalf of a
    render OPI does not own. Both marks come straight from the template: the `project` label
    and the source plugin.
    """
    application = application or {}
    if not ((application.get("metadata") or {}).get("labels") or {}).get("project"):
        return False
    plugin = (((application.get("spec") or {}).get("source") or {}).get("plugin") or {}).get("name")
    return plugin == OPI_SOURCE_PLUGIN_NAME


def _would_wipe_out_everything(application: dict[str, Any]) -> bool:
    """Whether a sync with prune would remove every resource that remains.

    `allowEmpty: false` only reaches the controller's auto-sync, not the API's sync endpoint
    (measured in argo-cd v3.5.6), so OPI mirrors it here.
    """
    resources = (application.get("status") or {}).get("resources") or []
    return bool(resources) and all(resource.get("requiresPruning") for resource in resources)


def read_failed_sync(application: dict[str, Any] | None) -> FailedSync | None:
    """The failed sync that a recovery sync would repair, or ``None``.

    ``None`` for a sync that failed on an older revision: git has moved on since, so the
    next render decides and re-running the old one proves nothing.
    """
    application = application or {}
    operation = read_sync_operation(application)
    if operation.phase not in FAILED_PHASES or operation.attached:
        return None
    target = ((application.get("status") or {}).get("sync") or {}).get("revision")
    if not target or operation.revision != target:
        return None
    automated = ((application.get("spec") or {}).get("syncPolicy") or {}).get("automated")
    if not automated:
        # Without auto-sync ArgoCD would not have synced this revision either, so a recovery
        # sync would overrule whoever switched it off.
        return None
    prune = bool(automated.get("prune"))
    if prune and not automated.get("allowEmpty") and _would_wipe_out_everything(application):
        logger.warning(
            "Geen herstelsync op '%s': een sync met prune zou elke resource verwijderen, en allowEmpty staat uit",
            ((application.get("metadata") or {}).get("name")) or "onbekend",
        )
        return None
    return FailedSync(revision=target, message=operation.message, prune=prune)


async def resync_after_failed_sync(
    connector: ArgoConnector, app_name: str, failed: FailedSync, backoff: ResyncBackoff
) -> bool:
    """Start the sync ArgoCD skips and record the attempt."""
    backoff.record_attempt(app_name, failed.revision)
    logger.warning(
        "Sync van '%s' is mislukt op revisie %s (%s); OPI synchroniseert opnieuw (prune=%s), want "
        "ArgoCD slaat auto-sync over tot de render verandert",
        app_name,
        failed.revision,
        failed.message or "geen bericht",
        failed.prune,
    )
    accepted = await connector.sync_application(app_name, prune=failed.prune)
    resync_after_failed_sync_total.labels("accepted" if accepted else "rejected").inc()
    return accepted


@dataclass
class _Attempt:
    """What the last recovery sync of one Application was, and when the next one may go."""

    revision: str
    attempts: int
    next_at: datetime


class ResyncBackoff:
    """When each Application may be re-synced again.

    In memory, so a restart of OPI starts the counters over; that costs one extra sync of
    the render already in git. OPI runs with one replica, and with more than one this state
    belongs in the database.
    """

    def __init__(self) -> None:
        self._attempts: dict[str, _Attempt] = {}

    def due(self, app_name: str, revision: str, *, now: datetime | None = None) -> bool:
        """Whether this Application may be re-synced now."""
        attempt = self._attempts.get(app_name)
        if attempt is None or attempt.revision != revision:
            return True
        return (now or datetime.now(UTC)) >= attempt.next_at

    def record_attempt(self, app_name: str, revision: str, *, now: datetime | None = None) -> None:
        """Note an attempt, and push the next one out by the doubled delay."""
        now = now or datetime.now(UTC)
        attempt = self._attempts.get(app_name)
        count = attempt.attempts + 1 if attempt is not None and attempt.revision == revision else 1
        delay = min(FIRST_BACKOFF_SECONDS * 2 ** (count - 1), MAX_BACKOFF_SECONDS)
        self._attempts[app_name] = _Attempt(revision=revision, attempts=count, next_at=now + timedelta(seconds=delay))

    def forget_all_except(self, app_names: set[str]) -> None:
        """Drop the state of every Application that is no longer failing."""
        for gone in set(self._attempts) - app_names:
            del self._attempts[gone]

    def recovery_note(self, app_name: str) -> str | None:
        """What a reader of the deployment page should know about the recovery, or ``None``."""
        attempt = self._attempts.get(app_name)
        if attempt is None:
            return None
        return (
            f"ZAD heeft de sync {attempt.attempts} keer opnieuw gestart; "
            f"volgende poging om {attempt.next_at.astimezone(_TZ).strftime('%H:%M')}"
        )


_backoff = ResyncBackoff()


def get_resync_backoff() -> ResyncBackoff:
    """The process-wide backoff state, shared by the reconciler and the deployment page."""
    return _backoff
