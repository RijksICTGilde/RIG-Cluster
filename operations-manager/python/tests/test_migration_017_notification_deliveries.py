"""Migration 017 (notification_deliveries) against a real Postgres: up and down."""

from __future__ import annotations

import opi.services.persistence  # noqa: F401  -- registers the ORM models on Base.metadata
from sqlalchemy import create_engine, text
from tests.conftest import alembic_downgrade, alembic_upgrade

KOLOMMEN = {"id", "event_id", "recipient", "reason", "created_at", "read_at"}


def _kolommen(engine, tabel: str) -> set[str] | None:
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT column_name FROM information_schema.columns WHERE table_name = :t"),
            {"t": tabel},
        ).all()
    return {row[0] for row in rows} if rows else None


def test_017_runs_up_and_down(migration_db: str) -> None:
    engine = create_engine(migration_db)
    try:
        alembic_upgrade(engine, "head")
        assert _kolommen(engine, "notification_deliveries") == KOLOMMEN

        alembic_downgrade(engine, "016")
        assert _kolommen(engine, "notification_deliveries") is None
        assert _kolommen(engine, "notification_events") is not None, "the events stay"
    finally:
        engine.dispose()
