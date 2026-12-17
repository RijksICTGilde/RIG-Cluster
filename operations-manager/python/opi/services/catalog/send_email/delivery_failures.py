"""The mail the upstream refused, written down per deployment.

The relay sends permanent delivery failures to ``/api/internal/events/send-email``, signed
with the HMAC-SHA256 over the body. Only ``delivery.dsn-perm-fail`` becomes a row; nothing
else reaches the log. See ``features/send-email.md`` for the full architecture.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert

from opi.core.config import settings
from opi.core.db import session_scope
from opi.core.metrics import mail_delivery_failures_total
from opi.services.catalog.send_email import is_approved
from opi.services.incoming_events.declaration import EventTranslationError
from opi.services.persistence.mail_delivery_failures import MailDeliveryFailure, MailDeliveryFailureDay
from opi.services.project_store import get_project_store
from opi.utils.naming import mail_deployment_label

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from opi.services.catalog.base import Service

logger = logging.getLogger(__name__)

#: The header the relay signs its webhook body with: base64 of the HMAC-SHA256 over the body.
SIGNATURE_HEADER = "X-Signature"

#: The only event that becomes a row: the upstream refused this recipient for good.
#: ``delivery.rcpt-to-rejected`` is the same refusal one step earlier and would double every
#: row; ``delivery.double-bounce`` says the bounce itself bounced and names no recipient of
#: the original message.
FAILURE_EVENT = "delivery.dsn-perm-fail"

#: How long a refusal is kept, in both tables.
RETENTION = timedelta(days=30)

#: At most this many detail rows per deployment per day. Above it only the day counter
#: moves: a project with a broken address list must not be able to fill the table.
MAX_ROWS_PER_DAY = 200

#: The upstream writes its own message; this is how much of it is kept.
MAX_REASON_LENGTH = 500

#: What a POST of this source may be. The relay bundles everything that happened within its
#: throttle into one body, so one notification is not the unit here: ~400 bytes per event
#: leaves room for a few hundred refusals in one POST.
MAX_EVENT_BODY_BYTES = 256 * 1024


class MailFailureOwner(StrEnum):
    """Who the sender account of a refusal belongs to, as the metric counts it."""

    DEPLOYMENT = "deployment"
    PLATFORM = "platform"
    UNMATCHED = "unmatched"


def _label_of_sender(sender: str) -> str | None:
    """The plus part of an envelope sender, or None when it has none (the platform's own)."""
    local, _, _domain = sender.partition("@")
    _account, plus, label = local.partition("+")
    return label if plus and label else None


def deployments_by_label(service: Service) -> dict[str, tuple[str, str]]:
    """Every deployment of this instance that may send mail, keyed by its mail label.

    Computed forwards over the projects, because the label ends in a truncated hash and
    cannot be read backwards. Approval is part of the key question: a project whose
    approval was withdrawn has no account, so a label that claims to be its deployment is
    not one.
    """
    by_label: dict[str, tuple[str, str]] = {}
    for project in get_project_store().get_all():
        project_data = project.data or {}
        if not is_approved(project_data):
            continue
        project_name = str(project_data.get("name") or "")
        if not project_name:
            continue
        for deployment in project_data.get("deployments", []) or []:
            deployment_name = str(deployment.get("name") or "")
            if not deployment_name or deployment.get("cluster") != settings.CLUSTER_MANAGER:
                continue
            uses = service.components_of_deployment_using_service(
                project_data, deployment
            ) or service.helm_release_of_deployment_uses_service(project_data, deployment)
            if uses:
                by_label[mail_deployment_label(project_name, deployment_name)] = (project_name, deployment_name)
    return by_label


def _failure_events(message: str) -> list[dict[str, Any]]:
    """The failure events out of one webhook body, in the order the relay sent them."""
    payload = json.loads(message)
    if not isinstance(payload, dict):
        raise EventTranslationError("not a webhook body")
    events = payload.get("events")
    if not isinstance(events, list):
        raise EventTranslationError("a webhook body carries a list of events")
    return [event for event in events if isinstance(event, dict) and event.get("type") == FAILURE_EVENT]


def _occurred_at(event: dict[str, Any]) -> datetime:
    """When the relay saw the refusal; now when the event carries no usable moment."""
    moment = event.get("createdAt")
    if isinstance(moment, str):
        try:
            return datetime.fromisoformat(moment).astimezone(UTC)
        except ValueError:
            pass
    return datetime.now(UTC)


def _reason(data: dict[str, Any]) -> str:
    """The upstream's answer as one line: its code and its message, truncated."""
    code = data.get("code")
    details = str(data.get("details") or "").strip()
    reason = f"{code} {details}".strip() if code is not None else details
    return reason[:MAX_REASON_LENGTH]


async def record_delivery_failures(service: Service, message: str) -> int:
    """Write down the refusals in one webhook body, and say how many rows that was.

    Everything the relay reports is counted in the metric; only a refusal that belongs to a
    deployment of this instance becomes a row.
    """
    events = _failure_events(message)
    if not events:
        return 0

    by_label = deployments_by_label(service)
    rows: list[dict[str, Any]] = []
    owners: dict[MailFailureOwner, int] = dict.fromkeys(MailFailureOwner, 0)
    for event in events:
        data = event.get("data")
        if not isinstance(data, dict):
            owners[MailFailureOwner.UNMATCHED] += 1
            continue
        recipient = str(data.get("to") or "").strip()
        label = _label_of_sender(str(data.get("from") or ""))
        if label is None:
            owners[MailFailureOwner.PLATFORM] += 1
            continue
        placed = by_label.get(label)
        if placed is None or not recipient:
            owners[MailFailureOwner.UNMATCHED] += 1
            continue
        owners[MailFailureOwner.DEPLOYMENT] += 1
        project_name, deployment_name = placed
        rows.append(
            {
                "project": project_name,
                "deployment": deployment_name,
                "occurred_at": _occurred_at(event),
                "recipient": recipient[:320],
                "reason": _reason(data),
            }
        )

    for owner, count in owners.items():
        if count:
            mail_delivery_failures_total.labels(owner=owner.value).inc(count)

    written = await _store(rows) if rows else 0
    logger.info(
        "Mail delivery failures: %d reported, %d for a deployment, %d rows written",
        len(events),
        owners[MailFailureOwner.DEPLOYMENT],
        written,
    )
    return written


async def _store(rows: list[dict[str, Any]]) -> int:
    """Insert the detail rows that fit under the daily cap, and count every one of them.

    The day counter is upserted for all of them, also for those the cap holds back: the
    number a member reads must stay true when the list is capped.
    """
    written = 0
    async with session_scope() as session:
        for row in rows:
            day = row["occurred_at"].astimezone(UTC).date()
            await session.execute(
                insert(MailDeliveryFailureDay)
                .values(project=row["project"], deployment=row["deployment"], day=day, count=1)
                .on_conflict_do_update(
                    index_elements=[
                        MailDeliveryFailureDay.project,
                        MailDeliveryFailureDay.deployment,
                        MailDeliveryFailureDay.day,
                    ],
                    set_={"count": MailDeliveryFailureDay.count + 1},
                )
            )
            if await _rows_that_day(session, row["project"], row["deployment"], day) >= MAX_ROWS_PER_DAY:
                continue
            session.add(MailDeliveryFailure(**row))
            await session.flush()
            written += 1
    return written


async def _rows_that_day(session: AsyncSession, project: str, deployment: str, day: date) -> int:
    """How many detail rows that deployment already has on that day."""
    start = datetime.combine(day, datetime.min.time(), tzinfo=UTC)
    count = await session.scalar(
        select(func.count())
        .select_from(MailDeliveryFailure)
        .where(
            MailDeliveryFailure.project == project,
            MailDeliveryFailure.deployment == deployment,
            MailDeliveryFailure.occurred_at >= start,
            MailDeliveryFailure.occurred_at < start + timedelta(days=1),
        )
    )
    return int(count or 0)


async def recent_failures(project: str, deployment: str, limit: int) -> tuple[int, list[MailDeliveryFailure]]:
    """How many refusals this deployment had within the retention term, and the last ones."""
    since = datetime.now(UTC) - RETENTION
    async with session_scope() as session:
        total = await session.scalar(
            select(func.coalesce(func.sum(MailDeliveryFailureDay.count), 0)).where(
                MailDeliveryFailureDay.project == project,
                MailDeliveryFailureDay.deployment == deployment,
                MailDeliveryFailureDay.day >= since.date(),
            )
        )
        rows = await session.scalars(
            select(MailDeliveryFailure)
            .where(
                MailDeliveryFailure.project == project,
                MailDeliveryFailure.deployment == deployment,
                MailDeliveryFailure.occurred_at >= since,
            )
            .order_by(MailDeliveryFailure.occurred_at.desc())
            .limit(limit)
        )
        return int(total or 0), list(rows)


async def run_retention(now: datetime | None = None) -> dict[str, int]:
    """Drop everything past the retention term, in both tables.

    Called by the nightly audit retention run, so there is no second scheduler for a second
    term. Returns how many rows went in each table.
    """
    moment = now or datetime.now(UTC)
    async with session_scope() as session:
        failures = await session.execute(
            delete(MailDeliveryFailure).where(MailDeliveryFailure.occurred_at < moment - RETENTION)
        )
        days = await session.execute(
            delete(MailDeliveryFailureDay).where(MailDeliveryFailureDay.day < (moment - RETENTION).date())
        )
    return {"failures": failures.rowcount or 0, "days": days.rowcount or 0}
