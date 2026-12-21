"""ORM model for ``notification_deliveries`` (migration 017): one person's copy of an event.

The event is the platform's immutable fact; a delivery records that one recipient got it
and whether they read it. The only change after writing is ``read_at``, set by
``opi/services/notifications.py``. The row goes away with its event (``ON DELETE CASCADE``)
or with its recipient (the user administrator).
"""

from __future__ import annotations

import uuid  # noqa: TC003 (runtime-resolved by SQLAlchemy Mapped)
from datetime import datetime  # noqa: TC003 (runtime-resolved by SQLAlchemy Mapped)

from sqlalchemy import DateTime, ForeignKey, Index, String, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from opi.core.db import Base


class NotificationDelivery(Base):
    """One recipient's copy of a notification event."""

    __tablename__ = "notification_deliveries"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, server_default=text("gen_random_uuid()"))
    event_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("notification_events.id", ondelete="CASCADE"), nullable=False
    )
    #: The email address of a project member, in lowercase.
    recipient: Mapped[str] = mapped_column(String(255), nullable=False)
    #: Why this person got the event. This version only writes ``project-member``.
    reason: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        # One copy per person per event: a second write of the same event is a no-op.
        Index("idx_notification_deliveries_unique", "event_id", "recipient", unique=True),
        # The unread counter's index: a read row drops out of it by itself.
        Index(
            "idx_notification_deliveries_unread",
            "recipient",
            postgresql_where=text("read_at IS NULL"),
        ),
        # The inbox listing, newest first.
        Index("idx_notification_deliveries_inbox", "recipient", text("created_at DESC")),
    )
