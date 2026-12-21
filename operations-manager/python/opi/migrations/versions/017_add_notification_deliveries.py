"""Add notification_deliveries: one row per person an event is delivered to.

The recipient side of ``notification_events`` (migration 013). The event is the platform's
fact; a delivery is one human's copy of it, with its own read state. ``reason`` names why
this person got it; this version only writes ``project-member``.

Revision ID: 017
Revises: 016
Create Date: 2026-12-15
"""

from collections.abc import Sequence  # noqa: TC003 (used only in annotations)

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "017"
down_revision: str | None = "016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS notification_deliveries (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    event_id UUID NOT NULL REFERENCES notification_events(id) ON DELETE CASCADE,
    recipient VARCHAR(255) NOT NULL,
    reason VARCHAR(64) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    read_at TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_notification_deliveries_unique
    ON notification_deliveries (event_id, recipient);
CREATE INDEX IF NOT EXISTS idx_notification_deliveries_unread
    ON notification_deliveries (recipient) WHERE read_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_notification_deliveries_inbox
    ON notification_deliveries (recipient, created_at DESC);
"""

DROP_SQL = "DROP TABLE IF EXISTS notification_deliveries;"


def upgrade() -> None:
    op.execute(CREATE_SQL)


def downgrade() -> None:
    op.execute(DROP_SQL)
