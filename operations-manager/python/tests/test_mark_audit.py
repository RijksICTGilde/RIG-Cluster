"""``record_mark_outcome`` (RC-554): the audit row of a purge, an unmark or a refusal.

Tested against a real Postgres (``orm_db``), like ``tests/test_audit.py``: the summary,
the fields, the invariant that no personal data and no mark metadata (the Kopia password
of a ``backup_data`` mark) ever reaches a row, dry-run writing nothing, and that a
malformed mark never raises.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from freezegun import freeze_time
from opi.core.actor import scheduler_actor, set_actor, user_actor
from opi.core.db import session_scope
from opi.services import (
    persistence,  # noqa: F401  -- registers the ORM models on Base.metadata
)
from opi.services.mark_audit import record_mark_outcome, set_run
from opi.services.persistence.notification_events import NotificationEvent
from sqlalchemy import select


async def _rows() -> list[NotificationEvent]:
    async with session_scope() as db:
        return list((await db.execute(select(NotificationEvent).order_by(NotificationEvent.time))).scalars())


def _mark(**overrides) -> dict:
    mark: dict = {
        "id": "mark-1",
        "resource_type": "postgresql_database",
        "resource_name": "regel_k4c_pr250",
        "project_name": "regel-k4c",
        "deployment_name": "pr250",
        "cluster": "odcn-production",
        "marked_at": "2026-11-01T10:00:00+00:00",
        "metadata": {},
    }
    mark.update(overrides)
    return mark


@freeze_time("2026-11-08T10:00:00+00:00")
async def test_a_purged_resource_gets_a_readable_summary_and_the_right_fields(orm_db: None) -> None:
    await record_mark_outcome(_mark(), "purged")

    (row,) = await _rows()
    assert (
        row.summary
        == "regel-k4c/pr250: database regel_k4c_pr250 verwijderd na grace period van 7 dagen (gemarkeerd op 01-11-2026)"
    )
    assert row.data["allowed"] is True
    assert row.data["action"] == "platform.cleanup"
    assert row.data["resource_path"] == "marked-for-deletion/mark-1"
    assert row.data["fields"] == {
        "resource_type": "postgresql_database",
        "resource_name": "regel_k4c_pr250",
        "mark_id": "mark-1",
        "marked_at": "2026-11-01T10:00:00+00:00",
        "grace_period_days": 7,
        "age_days": 7,
        "outcome": "purged",
        "mark_origin": "deployment-removal",
    }


async def test_an_unmarked_resource_says_it_is_in_use_again(orm_db: None) -> None:
    await record_mark_outcome(_mark(resource_type="minio_bucket", resource_name="regel-k4c-pr250"), "unmarked")

    (row,) = await _rows()
    assert row.summary == "regel-k4c/pr250: mark op bucket regel-k4c-pr250 weggehaald, weer in gebruik"
    assert row.data["allowed"] is True
    assert row.data["fields"]["outcome"] == "unmarked"


async def test_a_refusal_with_a_known_cause_translates_it_in_the_summary(orm_db: None) -> None:
    await record_mark_outcome(_mark(), "refused", cause="active-connections")

    (row,) = await _rows()
    assert row.summary == "regel-k4c/pr250: verwijderen van database regel_k4c_pr250 geweigerd (actieve verbindingen)"
    assert row.data["allowed"] is False
    assert row.data["cause"] == "active-connections"


async def test_a_refusal_with_an_unmapped_cause_falls_back_to_the_cause_itself(orm_db: None) -> None:
    await record_mark_outcome(_mark(), "refused", cause="een-onbekende-reden")

    (row,) = await _rows()
    assert "een-onbekende-reden" in row.summary


async def test_a_refusal_without_a_cause_has_no_empty_parentheses(orm_db: None) -> None:
    await record_mark_outcome(_mark(), "refused")

    (row,) = await _rows()
    assert row.summary == "regel-k4c/pr250: verwijderen van database regel_k4c_pr250 geweigerd"
    assert "(" not in row.summary


async def test_a_resource_without_a_project_falls_back_to_platform_as_subject(orm_db: None) -> None:
    await record_mark_outcome(_mark(project_name=None, deployment_name=None), "purged")

    (row,) = await _rows()
    assert row.summary.startswith("platform: ")
    assert row.project is None


async def test_dry_run_writes_no_row_at_all(orm_db: None) -> None:
    set_run(grace_period_days=7, dry_run=True)

    await record_mark_outcome(_mark(), "purged")
    await record_mark_outcome(_mark(), "unmarked")
    await record_mark_outcome(_mark(), "refused", cause="active-connections")

    assert await _rows() == []


async def test_a_dry_run_set_by_an_earlier_call_does_not_leak_into_the_next(orm_db: None) -> None:
    """Guards the contextvar reset: without it, this test alone would already fail if it
    ran after a dry-run test, because ``_run`` would still carry ``dry_run=True``."""
    set_run(grace_period_days=7, dry_run=True)
    await record_mark_outcome(_mark(), "purged")
    assert await _rows() == []

    set_run(grace_period_days=7, dry_run=False)
    await record_mark_outcome(_mark(), "purged")
    assert len(await _rows()) == 1


async def test_a_custom_grace_period_shows_up_in_the_summary_and_the_fields(orm_db: None) -> None:
    set_run(grace_period_days=0, dry_run=False)

    await record_mark_outcome(_mark(), "purged")

    (row,) = await _rows()
    assert "grace period van 0 dagen" in row.summary
    assert row.data["fields"]["grace_period_days"] == 0


async def test_the_actor_is_the_one_of_the_current_run(orm_db: None) -> None:
    set_actor(scheduler_actor("reconciliation"))

    await record_mark_outcome(_mark(), "purged")

    (row,) = await _rows()
    assert row.actor == "reconciliation"
    assert row.actor_kind == "scheduler"


async def test_a_manual_trigger_credits_the_administrator_who_called_it(orm_db: None) -> None:
    set_actor(user_actor("beheerder@rijksoverheid.nl"))

    await record_mark_outcome(_mark(), "purged")

    (row,) = await _rows()
    assert row.actor == "beheerder@rijksoverheid.nl"
    assert "@" not in row.summary
    assert "@" not in (row.subject or "")


async def test_the_kopia_password_of_a_backup_mark_never_reaches_the_row(orm_db: None) -> None:
    mark = _mark(
        resource_type="backup_data",
        resource_name="regel-k4c-pr250",
        metadata={"kopia_password": "dummy-kopia-password", "confirmed_via": "orphans/confirm"},
    )

    await record_mark_outcome(mark, "purged")

    (row,) = await _rows()
    assert "dummy-kopia-password" not in row.summary
    assert "dummy-kopia-password" not in str(row.data)
    assert row.data["fields"]["mark_origin"] == "orphans/confirm"
    assert set(row.data["fields"]) == {
        "resource_type",
        "resource_name",
        "mark_id",
        "marked_at",
        "grace_period_days",
        "age_days",
        "outcome",
        "mark_origin",
    }


async def test_mark_origin_defaults_to_deployment_removal_without_confirmed_via(orm_db: None) -> None:
    await record_mark_outcome(_mark(metadata={"something_else": "x"}), "purged")

    (row,) = await _rows()
    assert row.data["fields"]["mark_origin"] == "deployment-removal"


async def test_string_metadata_is_parsed_like_a_dict(orm_db: None) -> None:
    """A mark read straight from storage can carry its metadata as a JSON string."""
    await record_mark_outcome(_mark(metadata='{"confirmed_via": "orphans/confirm"}'), "purged")

    (row,) = await _rows()
    assert row.data["fields"]["mark_origin"] == "orphans/confirm"


async def test_unparseable_string_metadata_does_not_raise(orm_db: None) -> None:
    await record_mark_outcome(_mark(metadata="not json"), "purged")

    (row,) = await _rows()
    assert row.data["fields"]["mark_origin"] == "deployment-removal"


async def test_a_naive_marked_at_gives_no_age_but_keeps_the_timestamp(orm_db: None) -> None:
    await record_mark_outcome(_mark(marked_at="2026-11-01T10:00:00"), "purged")

    (row,) = await _rows()
    assert row.data["fields"]["age_days"] is None
    assert row.data["fields"]["marked_at"] == "2026-11-01T10:00:00"


async def test_an_unparseable_marked_at_leaves_it_out_of_the_summary(orm_db: None) -> None:
    await record_mark_outcome(_mark(marked_at="not-a-date"), "purged")

    (row,) = await _rows()
    assert "gemarkeerd" not in row.summary
    assert row.data["fields"]["marked_at"] is None


async def test_a_missing_marked_at_behaves_like_an_unparseable_one(orm_db: None) -> None:
    mark = _mark()
    del mark["marked_at"]

    await record_mark_outcome(mark, "purged")

    (row,) = await _rows()
    assert "gemarkeerd" not in row.summary


@freeze_time("2026-11-08T10:00:00+00:00")
async def test_age_in_days_matches_the_time_since_marking(orm_db: None) -> None:
    await record_mark_outcome(_mark(marked_at=(datetime.now(UTC) - timedelta(days=3)).isoformat()), "purged")

    (row,) = await _rows()
    assert row.data["fields"]["age_days"] == 3


async def test_a_custom_summary_replaces_the_generated_one(orm_db: None) -> None:
    await record_mark_outcome(_mark(), "purged", summary="regel-k4c/pr250: realm was al weg, admin verwijderd")

    (row,) = await _rows()
    assert row.summary == "regel-k4c/pr250: realm was al weg, admin verwijderd"
    assert row.data["fields"]["outcome"] == "purged"


@pytest.mark.parametrize(
    "broken_mark",
    [
        {},
        {"resource_type": "postgresql_database"},
    ],
)
async def test_a_malformed_mark_never_raises_and_writes_no_row(orm_db: None, broken_mark: dict) -> None:
    """``record_action`` already never raises; this guards the helper's own field
    extraction (``mark["resource_type"]``, parsing ``marked_at`` and ``metadata``)."""
    await record_mark_outcome(broken_mark, "purged")

    assert await _rows() == []
