"""Add the two tables of the refused and undelivered mail of a deployment.

Two and not one: the detail rows are what a project member reads, the day counter keeps
counting when a deployment passes the cap on detail rows. See features/send-email.md.

Revision ID: 018
Revises: 017
Create Date: 2026-12-15
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "018"
down_revision: str | None = "017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS mail_delivery_failures (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    project VARCHAR(63) NOT NULL,
    deployment VARCHAR(63) NOT NULL,
    occurred_at TIMESTAMPTZ NOT NULL,
    recipient VARCHAR(320) NOT NULL,
    reason TEXT NOT NULL,
    received_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_mail_delivery_failures_deployment
    ON mail_delivery_failures (project, deployment, occurred_at DESC);

CREATE TABLE IF NOT EXISTS mail_delivery_failure_days (
    project VARCHAR(63) NOT NULL,
    deployment VARCHAR(63) NOT NULL,
    day DATE NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (project, deployment, day)
);
"""

DROP_SQL = """
DROP TABLE IF EXISTS mail_delivery_failures;
DROP TABLE IF EXISTS mail_delivery_failure_days;
"""


def upgrade() -> None:
    op.execute(CREATE_SQL)


def downgrade() -> None:
    op.execute(DROP_SQL)
