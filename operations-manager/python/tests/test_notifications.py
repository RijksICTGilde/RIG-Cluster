"""The postvak against a real Postgres (``orm_db``): who gets what, and how they read it.

The writers sit in the transaction of the task or the approval, the readers filter on the
membership of NOW, and the retention follows the events' own term.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from opi.core.actor import Actor, ActorKind
from opi.core.db import session_scope
from opi.services import audit, persistence  # noqa: F401  -- registers the ORM models
from opi.services.members import MemberKind
from opi.services.notifications import (
    APPROVAL_APPROVED,
    APPROVAL_DENIED,
    BACKUP_FAILED,
    ROLLOUT_FAILED,
    DeliveryCursor,
    FailedTask,
    Notification,
    cursor_text,
    destination,
    list_notifications,
    list_project_events,
    mark_all_read,
    mark_read,
    parse_cursor,
    record_approval_notifications,
    record_task_failures,
    run_retention,
    unread_count,
    write_failures,
)
from opi.services.persistence.async_tasks import AsyncTask
from opi.services.persistence.notification_deliveries import NotificationDelivery
from opi.services.persistence.notification_events import NotificationEvent
from opi.services.tasks.async_task_service import AsyncTaskService
from opi.services.user_admin_service import UserAdminService
from sqlalchemy import func, select, update


def _project(name: str, *emails: str) -> SimpleNamespace:
    users = [SimpleNamespace(email=email, principal=email, type=MemberKind.PERSON) for email in emails]
    return SimpleNamespace(name=name, users=users)


class _Store:
    def __init__(self, *projects: SimpleNamespace) -> None:
        self._projects = {project.name: project for project in projects}

    def get(self, name: str) -> SimpleNamespace | None:
        return self._projects.get(name)

    def get_all(self) -> list[SimpleNamespace]:
        return list(self._projects.values())


def _store(*projects: SimpleNamespace):
    return patch(
        "opi.services.notifications.get_project_store",
        return_value=_Store(*projects),
    )


async def _events() -> list[NotificationEvent]:
    async with session_scope() as db:
        return list((await db.execute(select(NotificationEvent))).scalars())


async def _deliveries() -> list[NotificationDelivery]:
    async with session_scope() as db:
        return list((await db.execute(select(NotificationDelivery))).scalars())


async def _seed_rollout() -> uuid.UUID:
    task_id = uuid.uuid4()
    async with session_scope() as db:
        await record_task_failures(
            db,
            [
                FailedTask(
                    id=task_id,
                    task_type="rollout_project",
                    project_name="demo",
                    deployment_name="web",
                    created_by="maker@x.nl",
                )
            ],
        )
    return task_id


async def test_failed_rollout_reaches_the_members(orm_db: None) -> None:
    with _store(_project("demo", "A@x.nl", "b@x.nl")):
        task_id = await _seed_rollout()

    events = await _events()
    assert len(events) == 1
    event = events[0]
    assert event.type == ROLLOUT_FAILED
    assert event.subject == "demo/web"
    assert event.task_id == task_id
    assert event.dedup_key == f"task:{task_id}"
    assert event.actor == "maker@x.nl"
    assert "@" not in event.summary

    assert sorted(row.recipient for row in await _deliveries()) == ["a@x.nl", "b@x.nl"]


async def test_failed_backup_and_a_restore(orm_db: None) -> None:
    with _store(_project("demo", "a@x.nl")):
        async with session_scope() as db:
            await record_task_failures(
                db,
                [
                    FailedTask(uuid.uuid4(), "backup", "demo", None, None),
                    FailedTask(uuid.uuid4(), "restore", "demo", None, None),
                ],
            )

    events = await _events()
    assert [event.type for event in events] == [BACKUP_FAILED]
    assert len(await _deliveries()) == 1


async def test_reading_and_the_count_follow_current_membership(orm_db: None) -> None:
    with _store(_project("demo", "a@x.nl", "b@x.nl")):
        task_id = await _seed_rollout()

        assert await unread_count("A@X.NL") == 1
        rows = await list_notifications("a@x.nl")
        assert len(rows) == 1
        assert rows[0].read is False
        assert destination(rows[0]) == f"/projects/progress/{task_id}"

        assert await mark_read("a@x.nl", [rows[0].id]) == 1
        assert await unread_count("a@x.nl") == 0
        assert await unread_count("b@x.nl") == 1
        assert await mark_read("a@x.nl", [rows[0].id]) == 0, "reading twice does not count twice"

    with _store(_project("demo", "b@x.nl")):
        assert await list_notifications("a@x.nl") == []
        assert await unread_count("a@x.nl") == 0


async def test_mark_all_read_and_a_project_filter(orm_db: None) -> None:
    with _store(_project("demo", "a@x.nl"), _project("ander", "a@x.nl")):
        await _seed_rollout()
        async with session_scope() as db:
            await record_task_failures(db, [FailedTask(uuid.uuid4(), "backup", "ander", None, None)])

        assert await mark_all_read("a@x.nl", project="demo") == 1
        rows = await list_notifications("a@x.nl")
        assert [(row.project, row.read) for row in rows] == [("ander", False), ("demo", True)]


async def test_mark_read_with_a_project_does_not_touch_another_project(orm_db: None) -> None:
    with _store(_project("demo", "a@x.nl"), _project("ander", "a@x.nl")):
        await _seed_rollout()
        async with session_scope() as db:
            await record_task_failures(db, [FailedTask(uuid.uuid4(), "backup", "ander", None, None)])

        rows = await list_notifications("a@x.nl")
        demo_row = next(row for row in rows if row.project == "demo")
        other_row = next(row for row in rows if row.project == "ander")

        assert await mark_read("a@x.nl", [other_row.id], project="demo") == 0
        assert await mark_read("a@x.nl", [demo_row.id], project="demo") == 1
        remaining = await list_notifications("a@x.nl")
        assert [(row.project, row.read) for row in remaining] == [("ander", False), ("demo", True)]


async def test_the_cursor_pages_and_follows(orm_db: None) -> None:
    with _store(_project("demo", "a@x.nl")):
        await _seed_rollout()

        rows = await list_notifications("a@x.nl")
        moment, key = parse_cursor(cursor_text(rows[0])) or (None, None)
        assert moment is not None
        assert key == rows[0].id

        assert await list_notifications("a@x.nl", before=DeliveryCursor(moment, key)) == []
        following = await list_notifications("a@x.nl", since=DeliveryCursor(moment - timedelta(seconds=1), key))
    assert [row.id for row in following] == [rows[0].id]


async def test_an_approval_decision_is_a_notification_without_the_decider(orm_db: None) -> None:
    store = _store(_project("demo", "a@x.nl", "beslisser@x.nl"))

    def items(data: dict) -> list[dict]:
        return data["items"]

    before = {"items": [{"service": "web", "type": "domein", "subject": "demo.nl", "current_status": "pending"}]}
    after = {"items": [{"service": "web", "type": "domein", "subject": "demo.nl", "current_status": "approved"}]}
    with (
        store,
        patch("opi.services.notifications.collect_approval_items", side_effect=items),
        patch(
            "opi.services.notifications.get_actor",
            return_value=Actor(ActorKind.USER, "Beslisser@x.nl"),
        ),
    ):
        await record_approval_notifications("demo", before, after)

    events = await _events()
    assert [event.type for event in events] == [APPROVAL_APPROVED]
    assert events[0].project == "demo"
    assert [row.recipient for row in await _deliveries()] == ["a@x.nl"]


async def test_retention_removes_read_notifications_and_old_events(orm_db: None) -> None:
    with _store(_project("demo", "a@x.nl")):
        await _seed_rollout()
        rows = await list_notifications("a@x.nl")
        assert len(rows) == 1

    async with session_scope() as db:
        delivery = (await db.execute(select(NotificationDelivery))).scalar_one()
        delivery.read_at = datetime.now(UTC) - timedelta(days=91)
        event = (await db.execute(select(NotificationEvent))).scalar_one()
        event.time = datetime.now(UTC) - timedelta(days=366)

    assert await run_retention() == {"pseudonymized": 1, "read_deleted": 1, "deleted": 1}
    assert await _deliveries() == []
    with _store(_project("demo", "a@x.nl")):
        assert await list_notifications("a@x.nl") == []


async def test_a_service_accounts_project_feed_has_no_read_state(orm_db: None) -> None:
    with _store(_project("demo", "a@x.nl")):
        task_id = await _seed_rollout()

    events = await list_project_events("demo")
    assert [event.task_id for event in events] == [task_id]
    assert all(event.read is None for event in events)

    async with session_scope() as db:
        count = (await db.execute(select(func.count()).select_from(NotificationEvent))).scalar_one()
    assert count == 1


# ---------------------------------------------------------------------------
# The producers write through the real task and approval path, not only through
# the helper. A retry, a second write and a status write that never happened must
# leave no notification behind.
# ---------------------------------------------------------------------------


async def _new_task(
    svc: AsyncTaskService,
    *,
    deployment: str = "web",
    max_attempts: int = 3,
    task_type: str = "rollout_project",
) -> str:
    row = await svc.create_task(
        task_type=task_type,
        project_name="demo",
        deployment_name=deployment,
        cluster="c1",
        payload={"deployment": deployment},
        max_attempts=max_attempts,
    )
    return row["task_id"]


async def test_a_permanent_failure_notifies_once_and_a_retry_does_not(orm_db: None) -> None:
    svc = AsyncTaskService(cluster="c1")
    with _store(_project("demo", "a@x.nl", "b@x.nl")):
        task_id = await _new_task(svc)

        # A failed attempt with retries left goes back to pending: no notification.
        await svc.fail_task(task_id, error_message="poging", attempt_count=1, max_attempts=3)
        assert await _events() == []

        # The permanent failure is the one that writes.
        await svc.fail_task(task_id, error_message="definitief", attempt_count=3, max_attempts=3)
        assert [event.type for event in await _events()] == [ROLLOUT_FAILED]
        assert sorted(row.recipient for row in await _deliveries()) == ["a@x.nl", "b@x.nl"]

        # A second write on an already-failed task adds nothing.
        await svc.fail_task(task_id, error_message="nogmaals", attempt_count=3, max_attempts=3)
        assert len(await _events()) == 1
        assert len(await _deliveries()) == 2


async def test_a_failed_notification_write_keeps_the_task_failed_and_counts(orm_db: None) -> None:
    svc = AsyncTaskService(cluster="c1")
    before = write_failures()
    with (
        _store(_project("demo", "a@x.nl")),
        patch(
            "opi.services.tasks.async_task_service.record_task_failures",
            side_effect=RuntimeError("database weg"),
        ),
    ):
        task_id = await _new_task(svc)
        await svc.fail_task(task_id, error_message="stuk", attempt_count=3, max_attempts=3)

    assert (await svc.get_task(task_id))["status"] == "failed", "the status change stands"
    assert await _events() == [], "the notification was rolled back with its savepoint"
    assert write_failures() == before + 1


async def test_a_failed_status_write_leaves_no_notification(orm_db: None) -> None:
    svc = AsyncTaskService(cluster="c1")
    with _store(_project("demo", "a@x.nl")):
        task_id = await _new_task(svc)

    # The status write itself failing means nothing was written, and nothing may be told.
    with (
        _store(_project("demo", "a@x.nl")),
        patch("opi.services.tasks.async_task_service.update", side_effect=RuntimeError("weg")),
        pytest.raises(RuntimeError),
    ):
        await svc.fail_task(task_id, error_message="stuk", attempt_count=3, max_attempts=3)

    assert await _events() == []


async def test_recover_stale_tasks_notifies_each_row_it_fails(orm_db: None) -> None:
    svc = AsyncTaskService(cluster="c1")
    with _store(_project("demo", "a@x.nl")):
        first = await _new_task(svc, deployment="een")
        second = await _new_task(svc, deployment="twee")
        async with session_scope() as db:
            await db.execute(
                update(AsyncTask)
                .where(AsyncTask.id.in_([uuid.UUID(first), uuid.UUID(second)]))
                .values(
                    status="claimed",
                    attempt_count=3,
                    heartbeat_at=func.now() - func.make_interval(0, 0, 0, 0, 0, 60),
                )
            )

        await svc.recover_stale_tasks(stale_threshold_seconds=300)

    events = await _events()
    assert sorted(str(event.task_id) for event in events) == sorted([first, second])
    assert {event.type for event in events} == {ROLLOUT_FAILED}
    assert len(await _deliveries()) == 2


async def test_a_project_without_humans_gets_the_event_but_no_delivery(orm_db: None) -> None:
    account = SimpleNamespace(email=None, principal="robot", type=MemberKind.SERVICE_ACCOUNT)
    robot = SimpleNamespace(name="demo", users=[account])
    with _store(robot):
        await _seed_rollout()

    assert [event.type for event in await _events()] == [ROLLOUT_FAILED]
    assert await _deliveries() == [], "a service account has no postvak"


# ---------------------------------------------------------------------------
# The inbox itself: another person's row is not yours, audit rows never come,
# and the cursor may not skip a row that shares its timestamp.
# ---------------------------------------------------------------------------


async def test_an_audit_row_never_reaches_the_inbox(orm_db: None) -> None:
    async with session_scope() as db:
        event = NotificationEvent(
            source=audit.event_source(),
            type=audit.TYPE_PERFORMED,
            subject="demo",
            category=audit.CATEGORY,
            severity=audit.SEVERITY_ALLOWED,
            cluster="local",
            project="demo",
            actor="a@x.nl",
            actor_kind=ActorKind.USER.value,
            summary="demo: iets",
            dedup_key="audit:demo:1",
            data={"action": "project.update"},
            time=datetime.now(UTC),
        )
        db.add(event)
        await db.flush()
        db.add(NotificationDelivery(event_id=event.id, recipient="a@x.nl", reason="project-member"))

    with _store(_project("demo", "a@x.nl")):
        assert await list_notifications("a@x.nl") == []
        assert await unread_count("a@x.nl") == 0


async def test_marking_another_persons_delivery_changes_nothing(orm_db: None) -> None:
    with _store(_project("demo", "a@x.nl", "b@x.nl")):
        await _seed_rollout()
        rows = await _deliveries()
        a_row = next(row for row in rows if row.recipient == "a@x.nl")
        b_row = next(row for row in rows if row.recipient == "b@x.nl")

        assert await mark_read("a@x.nl", [b_row.id]) == 0
        assert await mark_read("a@x.nl", [a_row.id]) == 1
        assert await unread_count("b@x.nl") == 1, "b's row is untouched"


async def test_the_cursor_does_not_skip_a_row_with_the_same_timestamp(orm_db: None) -> None:
    with _store(_project("demo", "a@x.nl")):
        async with session_scope() as db:
            await record_task_failures(
                db,
                [
                    FailedTask(uuid.uuid4(), "rollout_project", "demo", "een", None),
                    FailedTask(uuid.uuid4(), "rollout_project", "demo", "twee", None),
                ],
            )
        rows = await list_notifications("a@x.nl")
        assert len(rows) == 2
        # Both deliveries were written in one transaction, so they share created_at.
        assert rows[0].position == rows[1].position
        older = await list_notifications("a@x.nl", before=DeliveryCursor(rows[0].position, rows[0].id))
        newer = await list_notifications("a@x.nl", since=DeliveryCursor(rows[1].position, rows[1].id))

    assert [row.id for row in older] == [rows[1].id]
    assert [row.id for row in newer] == [rows[0].id]


# ---------------------------------------------------------------------------
# Approval verdicts: both outcomes notify, a non-move does not, and the decider
# is left out.
# ---------------------------------------------------------------------------


def _approval(data_status: str) -> dict[str, list[dict[str, str]]]:
    return {"items": [{"service": "web", "type": "domein", "subject": "demo.nl", "current_status": data_status}]}


async def test_a_denied_approval_notifies_the_members_without_the_decider(orm_db: None) -> None:
    actor = Actor(ActorKind.USER, "Beslisser@x.nl")
    with (
        _store(_project("demo", "a@x.nl", "beslisser@x.nl")),
        patch("opi.services.notifications.collect_approval_items", side_effect=lambda data: data["items"]),
        patch("opi.services.notifications.get_actor", return_value=actor),
    ):
        await record_approval_notifications("demo", _approval("requested"), _approval("denied"))

    events = await _events()
    assert [event.type for event in events] == [APPROVAL_DENIED]
    assert events[0].severity == "actionable"
    assert "@" not in events[0].summary
    assert [row.recipient for row in await _deliveries()] == ["a@x.nl"]


async def test_an_approval_that_did_not_move_writes_nothing(orm_db: None) -> None:
    actor = Actor(ActorKind.USER, "beslisser@x.nl")
    cases = [
        ("requested", "requested"),  # unchanged
        ("approved", "approved"),  # decided earlier, read again
        ("requested", "skipped"),  # neither approved nor denied
    ]
    with (
        _store(_project("demo", "a@x.nl")),
        patch("opi.services.notifications.collect_approval_items", side_effect=lambda data: data["items"]),
        patch("opi.services.notifications.get_actor", return_value=actor),
    ):
        for before, after in cases:
            await record_approval_notifications("demo", _approval(before), _approval(after))

    assert await _events() == []
    assert await _deliveries() == []


# ---------------------------------------------------------------------------
# Retention of the notification kinds, and the user administrator's cleanup.
# ---------------------------------------------------------------------------


async def test_an_unread_delivery_stays_while_its_event_lives(orm_db: None) -> None:
    with _store(_project("demo", "a@x.nl")):
        await _seed_rollout()

    async with session_scope() as db:
        delivery = (await db.execute(select(NotificationDelivery))).scalar_one()
        # The delivery is old, but its event is young and it was never read.
        delivery.created_at = datetime.now(UTC) - timedelta(days=200)
        delivery.read_at = None

    result = await run_retention()
    assert result["read_deleted"] == 0
    assert result["deleted"] == 0
    assert len(await _deliveries()) == 1


async def test_deleting_a_user_removes_their_deliveries(orm_db: None) -> None:
    created = await UserAdminService().create_user(email="Lid@x.nl", full_name="Lid")
    with _store(_project("demo", "lid@x.nl", "ander@x.nl")):
        await _seed_rollout()

    assert {row.recipient for row in await _deliveries()} == {"lid@x.nl", "ander@x.nl"}

    assert await UserAdminService().delete_user(str(created["id"])) is True

    assert {row.recipient for row in await _deliveries()} == {"ander@x.nl"}, (
        "the case of the stored email does not matter"
    )


# ---------------------------------------------------------------------------
# Where a notification leads, and the writer that may not raise.
# ---------------------------------------------------------------------------


def _notification(*, type_: str, project: str | None, task_id: uuid.UUID | None) -> Notification:
    now = datetime.now(UTC)
    return Notification(
        id=uuid.uuid4(),
        type=type_,
        category="c",
        severity="s",
        time=now,
        project=project,
        deployment=None,
        summary="samenvatting",
        task_id=task_id,
        read=False,
        position=now,
    )


def test_a_verdict_points_at_the_project_details() -> None:
    row = _notification(type_=APPROVAL_APPROVED, project="demo", task_id=None)
    assert destination(row) == "/projects/demo/details"


def test_a_notification_without_a_project_goes_to_the_projects_list() -> None:
    row = _notification(type_=APPROVAL_APPROVED, project=None, task_id=None)
    assert destination(row) == "/projects"


async def test_the_unread_filter_leaves_out_what_was_read(orm_db: None) -> None:
    with _store(_project("demo", "a@x.nl")):
        await _seed_rollout()
        async with session_scope() as db:
            await record_task_failures(db, [FailedTask(uuid.uuid4(), "backup", "demo", None, None)])
        rows = await list_notifications("a@x.nl")
        assert len(rows) == 2
        await mark_read("a@x.nl", [rows[0].id])

        unread = await list_notifications("a@x.nl", unread_only=True)

    assert [row.id for row in unread] == [rows[1].id]
    assert unread[0].read is False


async def test_a_failed_approval_notification_counts_and_never_raises(orm_db: None) -> None:
    before = write_failures()
    with (
        _store(_project("demo", "a@x.nl")),
        patch("opi.services.notifications.collect_approval_items", side_effect=lambda data: data["items"]),
        patch(
            "opi.services.notifications.get_actor",
            return_value=Actor(ActorKind.USER, "beslisser@x.nl"),
        ),
        patch("opi.services.notifications._emit", side_effect=RuntimeError("database weg")),
    ):
        # The verdict is already in git, so a failed write must not bubble up.
        await record_approval_notifications("demo", _approval("requested"), _approval("approved"))

    assert write_failures() == before + 1
    assert await _events() == []
