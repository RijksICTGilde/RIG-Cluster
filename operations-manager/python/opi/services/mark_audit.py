"""The audit row of what really happened to a resource marked for deletion.

One row per purge, per mark that was dropped because the resource is in use again, and per
refusal, written through ``opi/services/audit.py``.

The run travels as a contextvar, like the actor in ``opi/core/actor.py``: its grace period
and its dry-run flag are properties of the run, and handing those to each of the twelve
purge functions would be plumbing for one log line. The dry-run flag refuses a row here and
not only at the call sites: several purge functions refuse or fail before they ever look at
``dry_run``, so a preview would otherwise still write.
"""

from __future__ import annotations

import contextvars
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from opi.core.actor import get_actor
from opi.core.authz.actions import Action
from opi.core.config import settings
from opi.services.audit import record_action, subject_of

logger = logging.getLogger(__name__)

MarkOutcome = Literal["purged", "unmarked", "refused"]

#: Short Dutch names per resource type, so a summary reads without explanation.
_RESOURCE_KINDS = {
    "postgresql_database": "database",
    "postgresql_user": "databasegebruiker",
    "minio_bucket": "bucket",
    "minio_user": "opslaggebruiker",
    "minio_policy": "opslagpolicy",
    "seaweedfs_bucket": "bucket",
    "seaweedfs_user": "opslaggebruiker",
    "seaweedfs_policy": "opslagpolicy",
    "keycloak_client": "Keycloak-client",
    "keycloak_realm": "realm",
    "backup_data": "backup",
    "pvc": "PVC",
    "deployment_manifests": "deploymentmanifesten",
    "namespace": "namespace",
    "argocd_application": "ArgoCD-Application",
}

#: The reason a refusal shows in its summary, per short cause the callers pass.
_REFUSAL_REASONS = {
    "active-connections": "actieve verbindingen",
    "system-realm": "platform- of systeemrealm",
    "error": "verwijderen mislukt",
}


@dataclass(frozen=True, slots=True)
class ReconciliationRun:
    """What the current run purges against, and whether it is only previewing."""

    grace_period_days: int
    dry_run: bool = False


_run: contextvars.ContextVar[ReconciliationRun | None] = contextvars.ContextVar("mark_audit_run", default=None)


def set_run(grace_period_days: int, dry_run: bool) -> None:
    """Record the run every outcome below belongs to."""
    _run.set(ReconciliationRun(grace_period_days, dry_run))


def _current_run() -> ReconciliationRun:
    return _run.get() or ReconciliationRun(settings.DELETION_GRACE_PERIOD_DAYS)


def _marked_at(mark: dict) -> datetime | None:
    """The moment of marking, whatever shape it arrived in."""
    value = mark.get("marked_at")
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _mark_origin(mark: dict) -> str:
    """Where the mark came from, and nothing else out of its metadata.

    The metadata of a ``backup_data`` mark carries a Kopia password, so no other key of it
    may ever reach a row that stays for a year.
    """
    metadata = mark.get("metadata") or {}
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            metadata = {}
    if isinstance(metadata, dict) and metadata.get("confirmed_via") == "orphans/confirm":
        return "orphans/confirm"
    return "deployment-removal"


def _summary_line(mark: dict, outcome: MarkOutcome, *, cause: str | None, marked_at: datetime | None) -> str:
    subject = subject_of(mark.get("project_name"), mark.get("deployment_name")) or "platform"
    kind = _RESOURCE_KINDS.get(mark["resource_type"], mark["resource_type"])
    name = mark["resource_name"]

    if outcome == "unmarked":
        return f"{subject}: mark op {kind} {name} weggehaald, weer in gebruik"
    if outcome == "refused":
        reason = _REFUSAL_REASONS.get(cause or "", cause or "")
        refused = f"{subject}: verwijderen van {kind} {name} geweigerd"
        return f"{refused} ({reason})" if reason else refused

    marked = f" (gemarkeerd op {marked_at.strftime('%d-%m-%Y')})" if marked_at else ""
    days = _current_run().grace_period_days
    return f"{subject}: {kind} {name} verwijderd na grace period van {days} dagen{marked}"


async def record_mark_outcome(
    mark: dict,
    outcome: MarkOutcome,
    *,
    cause: str | None = None,
    summary: str | None = None,
) -> None:
    """Record what happened to one marked resource. Never raises: the purge goes on.

    ``summary`` replaces the generated line where the outcome needs more than the three
    standard ones say (a realm that was already gone, whose admin and platform client were
    still there).
    """
    run = _current_run()
    if run.dry_run:
        return
    try:
        marked_at = _marked_at(mark)
        age_days = (datetime.now(UTC) - marked_at).days if marked_at and marked_at.tzinfo else None
        await record_action(
            actor=get_actor(),
            action=Action.PLATFORM_CLEANUP.value,
            resource_path=f"marked-for-deletion/{mark.get('id', '')}",
            project=mark.get("project_name") or None,
            deployment=mark.get("deployment_name") or None,
            environment=None,
            allowed=outcome != "refused",
            cause=cause,
            grant=None,
            step_up=False,
            status_code=None,
            commit_shas=[],
            task_id=None,
            origin=None,
            fields={
                "resource_type": mark["resource_type"],
                "resource_name": mark["resource_name"],
                "mark_id": str(mark.get("id", "")),
                "marked_at": marked_at.isoformat() if marked_at else None,
                "grace_period_days": run.grace_period_days,
                "age_days": age_days,
                "outcome": outcome,
                "mark_origin": _mark_origin(mark),
            },
            summary=summary or _summary_line(mark, outcome, cause=cause, marked_at=marked_at),
        )
    except (AttributeError, KeyError, TypeError, ValueError) as e:
        logger.warning("Could not record the audit row of a '%s' mark outcome: %s", outcome, e)
