"""ORM models for the mail that was refused or never delivered (migration 018).

Two tables, because they answer two questions: the detail rows are what a project member
reads on the deployment page, the day counter keeps counting when a deployment passes the
cap on detail rows for that day. Both are written by
``opi/services/catalog/send_email/delivery_failures.py`` and nothing else.
"""

from __future__ import annotations

import uuid  # noqa: TC003 (runtime-resolved by SQLAlchemy Mapped)
from datetime import date, datetime  # noqa: TC003 (runtime-resolved by SQLAlchemy Mapped)

from sqlalchemy import Date, DateTime, Index, Integer, String, Text, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from opi.core.db import Base


class MailDeliveryFailure(Base):
    """One recipient the upstream refused, for one deployment. Insert only."""

    __tablename__ = "mail_delivery_failures"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, server_default=text("gen_random_uuid()"))
    project: Mapped[str] = mapped_column(String(63), nullable=False)
    deployment: Mapped[str] = mapped_column(String(63), nullable=False)
    #: When the relay saw the refusal, from the event itself.
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: The full address, which is what the member needs to fix their own list.
    recipient: Mapped[str] = mapped_column(String(320), nullable=False)
    #: What the upstream said, truncated by the writer.
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )

    __table_args__ = (
        Index("idx_mail_delivery_failures_deployment", text("project"), text("deployment"), text("occurred_at DESC")),
    )


class MailDeliveryFailureDay(Base):
    """How many refusals one deployment had on one day, detail rows capped or not."""

    __tablename__ = "mail_delivery_failure_days"

    project: Mapped[str] = mapped_column(String(63), primary_key=True)
    deployment: Mapped[str] = mapped_column(String(63), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
