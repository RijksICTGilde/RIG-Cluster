"""The postvak: the four notification kinds and one project member's copy of each.

:class:`~opi.services.persistence.notification_events.NotificationEvent` is the platform's
fact; :class:`~opi.services.persistence.notification_deliveries.NotificationDelivery` is one
member's copy with its own read state. This module writes both and is the only writer of the
delivery table; the audit (:mod:`opi.services.audit`) is the other writer of the event table.
A project without members still gets the event, for its service account's project feed.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from prometheus_client.core import CounterMetricFamily
from sqlalchemy import delete, func, literal, select, tuple_, update

from opi.core.actor import ActorKind, actor_from_stored, get_actor
from opi.core.config import settings
from opi.core.db import session_scope
from opi.core.flow_id import get_flow_id
from opi.core.logging_redact import sanitize_for_log
from opi.core.metrics import register_metric_source
from opi.services.approvals import collect_approval_items
from opi.services.audit import (
    LIST_DEFAULT_LIMIT,
    event_source,
    subject_of,
)
from opi.services.catalog.approval import ApprovalStatus
from opi.services.persistence.notification_deliveries import NotificationDelivery
from opi.services.persistence.notification_events import NotificationEvent
from opi.services.project_members import human_emails
from opi.services.project_store import get_project_store
from opi.services.tasks.task_rollout import PROCESSING_TASK_TYPES

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement

    from opi.core.actor import Actor

logger = logging.getLogger(__name__)

#: The four kinds this version produces. A closed set, like the audit's.
APPROVAL_APPROVED = "nl.rig.zad.approval.approved.v1"
APPROVAL_DENIED = "nl.rig.zad.approval.denied.v1"
ROLLOUT_FAILED = "nl.rig.zad.rollout.failed.v1"
BACKUP_FAILED = "nl.rig.zad.backup.failed.v1"
NOTIFICATION_TYPES = (APPROVAL_APPROVED, APPROVAL_DENIED, ROLLOUT_FAILED, BACKUP_FAILED)

CATEGORY_APPROVAL = "aanvraag-besloten"
CATEGORY_ROLLOUT = "uitrol"
CATEGORY_DATA = "gegevens"

SEVERITY_INFORMATIONAL = "informational"
SEVERITY_ACTIONABLE = "actionable"
SEVERITY_OUTAGE = "outage"

#: The only reason this version writes. A later channel or preference is its own value.
REASON_PROJECT_MEMBER = "project-member"

#: The same two clocks as the audit, applied to the notification kinds only.
PSEUDONYMIZE_AFTER = timedelta(days=90)
DELETE_AFTER = timedelta(days=365)
#: A delivery that was read is gone 90 days after it was read, even while its event lives on.
READ_DELETE_AFTER = timedelta(days=90)

_write_failures = 0


def write_failures() -> int:
    """The number of failed notification writes since startup."""
    return _write_failures


def note_write_failure() -> None:
    """Count a write that failed; the caller has already made sure the main write stands."""
    global _write_failures
    _write_failures += 1


def notification_metrics() -> list[Any]:
    """The notification write failures, for the Prometheus scrape."""
    failures = CounterMetricFamily(
        "opi_notification_write_failures",
        "Mislukte schrijfacties van meldingen sinds de start",
    )
    failures.add_metric([], _write_failures)
    return [failures]


register_metric_source(notification_metrics)


def _lowered_emails(*emails: Iterable[str]) -> list[str]:
    """The recipients in the one form the table stores: lowercase, without duplicates."""
    seen: dict[str, None] = {}
    for group in emails:
        for email in group:
            if email:
                seen[email.strip().lower()] = None
    return list(seen)


def member_emails(project_name: str | None) -> list[str]:
    """The people of a project, lowercase. Read from the store the handlers already use."""
    if not project_name:
        return []
    project = get_project_store().get(project_name)
    if project is None:
        return []
    return _lowered_emails(human_emails(project))


def member_projects(email: str) -> set[str]:
    """The projects this person is a member of right now."""
    wanted = email.strip().lower()
    return {
        project.name
        for project in get_project_store().get_all()
        if wanted in {address.lower() for address in human_emails(project)}
    }


def _without_personal_data(text: str) -> str:
    """A summary line with no email address in it."""
    if "@" not in text:
        return text
    return "".join(part for part in text.split(" ") if "@" not in part).strip()


def _actor_fields(actor: Actor) -> tuple[str | None, str]:
    """The ``actor`` and ``actor_kind`` columns for an event."""
    return (actor.identity[:255] if actor.identity else None, actor.kind.value)


async def _emit(session: AsyncSession, event: NotificationEvent, recipients: Sequence[str]) -> None:
    """Add one event and its delivery rows to ``session``; raises when the write fails."""
    session.add(event)
    await session.flush()
    session.add_all(
        NotificationDelivery(event_id=event.id, recipient=recipient, reason=REASON_PROJECT_MEMBER)
        for recipient in recipients
    )
    await session.flush()


@dataclass(frozen=True, slots=True)
class FailedTask:
    """The columns of a task that just went to ``failed`` for good."""

    id: uuid.UUID
    task_type: str
    project_name: str | None
    deployment_name: str | None
    created_by: str | None


def _task_kind(task_type: str) -> tuple[str, str, str] | None:
    """The event kind a failed task yields, or None for a task that yields nothing."""
    if task_type == "backup":
        return (BACKUP_FAILED, CATEGORY_DATA, SEVERITY_OUTAGE)
    # ``restore`` processes the project too, but a failed restore is not a failed rollout of a
    # saved change; it starts from data, not from the project file.
    if task_type in PROCESSING_TASK_TYPES and task_type != "restore":
        return (ROLLOUT_FAILED, CATEGORY_ROLLOUT, SEVERITY_OUTAGE)
    return None


def _deployment_thread(project: str | None, deployment: str | None) -> str | None:
    if project is None:
        return None
    return f"deployment:{project}/{deployment}" if deployment else f"deployment:{project}"


async def record_task_failures(session: AsyncSession, rows: Iterable[FailedTask]) -> None:
    """Write the notifications of tasks that just failed for good, in ``session``.

    The caller puts this in the same transaction as the status change and in its own
    savepoint. Raises when the write fails; the caller rolls back the savepoint, keeps the
    task ``failed`` and counts the failure.
    """
    for row in rows:
        if row.project_name is None:
            continue
        kind = _task_kind(row.task_type)
        if kind is None:
            continue
        event_type, category, severity = kind
        actor = actor_from_stored(row.created_by)
        actor_identity, actor_kind = _actor_fields(actor)
        target = subject_of(row.project_name, row.deployment_name)
        word = "back-up" if event_type == BACKUP_FAILED else "uitrol"
        event = NotificationEvent(
            source=event_source(),
            type=event_type,
            subject=target,
            category=category,
            severity=severity,
            cluster=settings.CLUSTER_MANAGER,
            project=row.project_name,
            deployment=row.deployment_name,
            actor=actor_identity,
            actor_kind=actor_kind,
            summary=_without_personal_data(f"{target}: {word} mislukt")[:255],
            flow_id=get_flow_id(),
            task_id=row.id,
            thread_key=_deployment_thread(row.project_name, row.deployment_name),
            dedup_key=f"task:{row.id}",
            data={"task_type": row.task_type},
        )
        await _emit(session, event, member_emails(row.project_name))


#: The two verdicts that move a request out of ``requested`` and warrant a notification.
_VERDICTS = (ApprovalStatus.APPROVED, ApprovalStatus.DENIED)


def _approval_statuses(project_data: dict[str, Any] | None) -> dict[tuple[str, str, str], dict[str, Any]]:
    """The approvable items of a project, keyed on the identity a verdict moves."""
    if not project_data:
        return {}
    return {
        (str(item.get("service", "")), str(item.get("type", "")), str(item.get("subject", ""))): item
        for item in collect_approval_items(project_data)
    }


async def record_approval_notifications(
    project_name: str, before: dict[str, Any] | None, after: dict[str, Any] | None
) -> None:
    """One event per approval that just moved to approved or denied. Never raises.

    Called after the project file is committed to git: the verdict is in git, not in
    Postgres, so this is its own transaction.
    """
    old = _approval_statuses(before)
    moved = [
        (key, item)
        for key, item in _approval_statuses(after).items()
        if str(item.get("current_status")) in _VERDICTS
        and str(old.get(key, {}).get("current_status")) != str(item.get("current_status"))
    ]
    if not moved:
        return

    actor = get_actor()
    decider = actor.identity.lower() if actor.kind is ActorKind.USER and actor.identity else None

    try:
        async with session_scope() as session:
            for (service, spec, subject), item in moved:
                approved = str(item.get("current_status")) == ApprovalStatus.APPROVED
                event_type = APPROVAL_APPROVED if approved else APPROVAL_DENIED
                word = "goedgekeurd" if approved else "afgewezen"
                shown = str(item.get("subject") or item.get("label") or spec)
                actor_identity, actor_kind = _actor_fields(actor)
                event = NotificationEvent(
                    source=event_source(),
                    type=event_type,
                    subject=subject_of(project_name, None),
                    category=CATEGORY_APPROVAL,
                    severity=SEVERITY_INFORMATIONAL if approved else SEVERITY_ACTIONABLE,
                    cluster=settings.CLUSTER_MANAGER,
                    project=project_name,
                    actor=actor_identity,
                    actor_kind=actor_kind,
                    summary=_without_personal_data(f"{project_name}: {shown} {word}")[:255],
                    flow_id=get_flow_id(),
                    task_id=None,
                    thread_key=f"approval:{project_name}/{service}/{subject}"[:255],
                    dedup_key=f"approval:{project_name}/{service}/{spec}/{subject}:{item.get('current_status')}"[:160],
                    data={"service": service, "spec": spec},
                )
                recipients = [email for email in member_emails(project_name) if email != decider]
                await _emit(session, event, recipients)
    except Exception:
        # Comply-or-explain: broad, because whatever the database or the network gives, the
        # verdict itself is already saved and must stand. The counter keeps it visible.
        note_write_failure()
        logger.exception(
            "Notification write failed for approval decision on project %s",
            sanitize_for_log(project_name),
        )


@dataclass(frozen=True, slots=True)
class Notification:
    """One row of a postvak or of a project's event feed, as the readers hand it out."""

    id: uuid.UUID
    type: str
    category: str
    severity: str
    time: datetime
    project: str | None
    deployment: str | None
    summary: str
    task_id: uuid.UUID | None
    read: bool | None
    #: The cursor position: the delivery's ``created_at`` for a postvak, the event's ``time``
    #: for a project feed.
    position: datetime


def destination(notification: Notification) -> str:
    """Where a notification leads, derived from its kind and columns at read time."""
    if notification.type in (ROLLOUT_FAILED, BACKUP_FAILED) and notification.task_id is not None:
        # The full progress page, not the project-scoped fragment route: that one renders a
        # bare fragment, and once the task row is cleaned up it is a bare 404.
        return f"/projects/progress/{notification.task_id}"
    if notification.project:
        return f"/projects/{notification.project}/details"
    return "/projects"


@dataclass(frozen=True, slots=True)
class DeliveryCursor:
    """A position in a postvak: the ``(created_at, id)`` pair of one delivery."""

    time: datetime
    id: uuid.UUID


def _at(cursor: DeliveryCursor) -> ColumnElement[tuple[Any, ...]]:
    """The cursor as a row value, with the column types so the bind is right."""
    return tuple_(
        literal(cursor.time, NotificationDelivery.created_at.type),
        literal(cursor.id, NotificationDelivery.id.type),
    )


def _follow_filters(
    statement: Any,  # noqa: ANN401  # a SQLAlchemy select under construction
    *,
    before: DeliveryCursor | None,
    since: DeliveryCursor | None,
) -> Any:  # noqa: ANN401  # the same select
    """Apply the one cursor that is set, and the order that belongs to it."""
    row = tuple_(NotificationDelivery.created_at, NotificationDelivery.id)
    if before is not None:
        return statement.where(row < _at(before)).order_by(
            NotificationDelivery.created_at.desc(), NotificationDelivery.id.desc()
        )
    if since is not None:
        return statement.where(row > _at(since)).order_by(
            NotificationDelivery.created_at.asc(), NotificationDelivery.id.asc()
        )
    return statement.order_by(NotificationDelivery.created_at.desc(), NotificationDelivery.id.desc())


async def list_notifications(  # noqa: PLR0913 (the cursor and the filters are each a keyword)
    email: str,
    *,
    project: str | None = None,
    limit: int = LIST_DEFAULT_LIMIT,
    before: DeliveryCursor | None = None,
    since: DeliveryCursor | None = None,
    unread_only: bool = False,
) -> list[Notification]:
    """One person's postvak, newest first, or oldest first when following ``since``.

    Filters on the recipient and on the projects they are a member of now, so a delivery
    from a project they left drops out of both the list and the counter.
    """
    if before is not None and since is not None:
        raise ValueError("before and since are mutually exclusive")
    projects = member_projects(email)
    if project is not None:
        if project not in projects:
            return []
        projects = {project}
    if not projects:
        return []

    statement = (
        select(NotificationDelivery, NotificationEvent)
        .join(NotificationEvent, NotificationDelivery.event_id == NotificationEvent.id)
        .where(
            NotificationDelivery.recipient == email.strip().lower(),
            NotificationEvent.project.in_(projects),
            NotificationEvent.type.in_(NOTIFICATION_TYPES),
        )
    )
    if unread_only:
        statement = statement.where(NotificationDelivery.read_at.is_(None))
    statement = _follow_filters(statement, before=before, since=since)

    async with session_scope() as session:
        found = (await session.execute(statement.limit(limit))).all()
    return [_notification_of(delivery, event) for delivery, event in found]


def _notification_of(delivery: NotificationDelivery, event: NotificationEvent) -> Notification:
    return Notification(
        id=delivery.id,
        type=event.type,
        category=event.category,
        severity=event.severity,
        time=event.time,
        project=event.project,
        deployment=event.deployment,
        summary=event.summary,
        task_id=event.task_id,
        read=delivery.read_at is not None,
        position=delivery.created_at,
    )


def cursor_text(notification: Notification) -> str:
    """A notification's cursor, as it appears in a paging link or a querystring."""
    return f"{notification.position.isoformat()}_{notification.id}"


def parse_cursor(value: str) -> tuple[datetime, uuid.UUID] | None:
    """``<iso-time>_<uuid>`` back into its two parts; unreadable is no cursor."""
    moment_text, _, key = value.rpartition("_")
    if not moment_text:
        return None
    try:
        moment = datetime.fromisoformat(moment_text)
        row = uuid.UUID(key)
    except ValueError:
        return None
    return None if moment.tzinfo is None else (moment, row)


async def unread_count(email: str) -> int:
    """How many unread deliveries this person has in the projects they are a member of now."""
    projects = member_projects(email)
    if not projects:
        return 0
    statement = (
        select(func.count())
        .select_from(NotificationDelivery)
        .join(NotificationEvent, NotificationDelivery.event_id == NotificationEvent.id)
        .where(
            NotificationDelivery.recipient == email.strip().lower(),
            NotificationDelivery.read_at.is_(None),
            NotificationEvent.project.in_(projects),
            NotificationEvent.type.in_(NOTIFICATION_TYPES),
        )
    )
    async with session_scope() as session:
        return int((await session.execute(statement)).scalar_one())


async def mark_read(email: str, ids: Iterable[uuid.UUID], *, project: str | None = None) -> int:
    """Mark these deliveries read. An id of someone else changes nothing.

    ``project`` narrows it to one project, so a token of project A cannot mark a delivery
    that belongs to project B.
    """
    wanted = list(ids)
    if not wanted:
        return 0
    conditions = [
        NotificationDelivery.id.in_(wanted),
        NotificationDelivery.recipient == email.strip().lower(),
        NotificationDelivery.read_at.is_(None),
    ]
    if project is not None:
        conditions.append(
            NotificationDelivery.event_id.in_(select(NotificationEvent.id).where(NotificationEvent.project == project))
        )
    async with session_scope() as session:
        result = await session.execute(update(NotificationDelivery).where(*conditions).values(read_at=func.now()))
        return result.rowcount or 0


async def mark_all_read(email: str, *, project: str | None = None) -> int:
    """Mark every unread delivery of this person in their current projects read.

    ``project`` narrows it to one project, for the project-scoped route.
    """
    projects = member_projects(email)
    if project is not None:
        if project not in projects:
            return 0
        projects = {project}
    if not projects:
        return 0
    event_ids = select(NotificationEvent.id).where(
        NotificationEvent.project.in_(projects), NotificationEvent.type.in_(NOTIFICATION_TYPES)
    )
    async with session_scope() as session:
        result = await session.execute(
            update(NotificationDelivery)
            .where(
                NotificationDelivery.recipient == email.strip().lower(),
                NotificationDelivery.read_at.is_(None),
                NotificationDelivery.event_id.in_(event_ids),
            )
            .values(read_at=func.now())
        )
        return result.rowcount or 0


@dataclass(frozen=True, slots=True)
class EventCursor:
    """A position in a project's event feed: the ``(time, id)`` pair of one event."""

    time: datetime
    id: uuid.UUID


async def list_project_events(
    project_name: str,
    *,
    limit: int = LIST_DEFAULT_LIMIT,
    before: EventCursor | None = None,
    since: EventCursor | None = None,
) -> list[Notification]:
    """A project's notification events, without a read state: a service account has no postvak."""
    if before is not None and since is not None:
        raise ValueError("before and since are mutually exclusive")
    statement = select(NotificationEvent).where(
        NotificationEvent.project == project_name, NotificationEvent.type.in_(NOTIFICATION_TYPES)
    )
    row = tuple_(NotificationEvent.time, NotificationEvent.id)
    if before is not None:
        statement = statement.where(row < _event_at(before)).order_by(
            NotificationEvent.time.desc(), NotificationEvent.id.desc()
        )
    elif since is not None:
        statement = statement.where(row > _event_at(since)).order_by(
            NotificationEvent.time.asc(), NotificationEvent.id.asc()
        )
    else:
        statement = statement.order_by(NotificationEvent.time.desc(), NotificationEvent.id.desc())

    async with session_scope() as session:
        found = list((await session.execute(statement.limit(limit))).scalars())
    return [
        Notification(
            id=event.id,
            type=event.type,
            category=event.category,
            severity=event.severity,
            time=event.time,
            project=event.project,
            deployment=event.deployment,
            summary=event.summary,
            task_id=event.task_id,
            read=None,
            position=event.time,
        )
        for event in found
    ]


def _event_at(cursor: EventCursor) -> ColumnElement[tuple[Any, ...]]:
    return tuple_(
        literal(cursor.time, NotificationEvent.time.type),
        literal(cursor.id, NotificationEvent.id.type),
    )


async def run_retention(now: datetime | None = None) -> dict[str, int]:
    """One round of the notification retention, on the events' own term.

    The four notification kinds live a year; their ``actor`` is cleared after 90 days. A
    read delivery goes 90 days after it was read; an unread one stays as long as its event.
    Scoped to :data:`NOTIFICATION_TYPES`, so the audit's rows keep their own term.
    """
    moment = now or datetime.now(UTC)
    async with session_scope() as session:
        pseudonymized = await session.execute(
            update(NotificationEvent)
            .where(
                NotificationEvent.time < moment - PSEUDONYMIZE_AFTER,
                NotificationEvent.type.in_(NOTIFICATION_TYPES),
                NotificationEvent.actor.is_not(None),
            )
            .values(actor=None)
        )
        read_deleted = await session.execute(
            delete(NotificationDelivery).where(
                NotificationDelivery.read_at.is_not(None),
                NotificationDelivery.read_at < moment - READ_DELETE_AFTER,
            )
        )
        deleted = await session.execute(
            delete(NotificationEvent).where(
                NotificationEvent.time < moment - DELETE_AFTER,
                NotificationEvent.type.in_(NOTIFICATION_TYPES),
            )
        )
    return {
        "pseudonymized": pseudonymized.rowcount or 0,
        "read_deleted": read_deleted.rowcount or 0,
        "deleted": deleted.rowcount or 0,
    }
