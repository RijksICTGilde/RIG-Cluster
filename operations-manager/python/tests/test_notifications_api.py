"""The notification API's project feed: one credential, two answers.

A project key reads the project's events without a read state; the person's postvak and
marking are exercised in ``tests/test_notifications.py`` and the web routes in the sandbox
end-to-end test. What is measured here is the shape of the API answer and its cache header.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from opi.api.v2.notifications_router import notifications_router
from opi.services.notifications import ROLLOUT_FAILED, Notification

URL = "/api/v2/projects/demo/notifications"
HEADERS = {"X-API-Key": "test-key"}


def _event() -> Notification:
    return Notification(
        id=uuid.uuid4(),
        type=ROLLOUT_FAILED,
        category="uitrol",
        severity="outage",
        time=datetime.now(UTC),
        project="demo",
        deployment="web",
        summary="demo/web: uitrol mislukt",
        task_id=uuid.uuid4(),
        read=None,
        position=datetime.now(UTC),
    )


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(notifications_router)
    return TestClient(app)


def _store() -> MagicMock:
    project = MagicMock()
    project.name = "demo"
    project.api_key = "test-key"
    store = MagicMock()
    store.get.return_value = project
    return store


def test_a_project_key_reads_events_without_a_read_state() -> None:
    event = _event()
    with (
        patch("opi.http.auth.endpoint_util.get_project_store", return_value=_store()),
        patch(
            "opi.api.v2.notifications_router.list_project_events",
            new=AsyncMock(return_value=[event]),
        ),
    ):
        answer = _client().get(URL, headers=HEADERS)

    assert answer.status_code == 200
    assert answer.headers["cache-control"] == "no-store"
    item = answer.json()["notifications"][0]
    assert item["type"] == ROLLOUT_FAILED
    assert item["read"] is None
    assert item["link"] == f"/projects/progress/{event.task_id}"


def test_a_project_key_may_not_mark_anything_read() -> None:
    with patch("opi.http.auth.endpoint_util.get_project_store", return_value=_store()):
        answer = _client().post(f"{URL}/read", headers=HEADERS, json={"all": True})

    assert answer.status_code == 403
    assert answer.json()["detail"]["cause"] == "principal-kind-not-allowed"


def test_without_a_key_there_is_no_answer() -> None:
    answer = _client().get(URL)
    assert answer.status_code == 401


# ---------------------------------------------------------------------------
# The person's own postvak and the human branch of the project feed. Called on
# the route body with a recorded request, so what is measured is that the route
# answers for THIS caller and nobody else.
# ---------------------------------------------------------------------------

from types import SimpleNamespace  # noqa: E402

from opi.api.v2.models import NotificationReadRequest  # noqa: E402
from opi.api.v2.notifications_router import (  # noqa: E402
    list_own_notifications,
    list_project_notifications,
    mark_own_notifications,
    mark_project_notifications,
    own_unread_count,
)
from opi.core.authz.engine import PrincipalKind  # noqa: E402
from starlette.requests import Request  # noqa: E402
from starlette.responses import Response  # noqa: E402


def _request(email: str, principal: object | None = None) -> Request:
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b""})
    request.state.user = {"email": email}
    if principal is not None:
        request.state.authz_principal = principal
    return request


async def test_the_bearer_reads_their_own_postvak() -> None:
    seen: dict[str, object] = {}

    async def fake_list(email: str, **kwargs: object) -> list:
        seen["email"] = email
        seen.update(kwargs)
        return []

    response = Response()
    with patch("opi.api.v2.notifications_router.list_notifications", new=fake_list):
        answer = await list_own_notifications.__wrapped__(  # type: ignore[attr-defined]
            request=_request("a@x.nl"), response=response, limit=5
        )

    assert seen["email"] == "a@x.nl"
    assert seen["limit"] == 6, "one extra row tells the route there is another page"
    assert response.headers["cache-control"] == "no-store"
    assert answer.notifications == []


async def test_the_unread_count_is_the_bearers() -> None:
    seen: dict[str, str] = {}

    async def fake_count(email: str) -> int:
        seen["email"] = email
        return 4

    response = Response()
    with patch("opi.api.v2.notifications_router.unread_count", new=fake_count):
        answer = await own_unread_count.__wrapped__(request=_request("a@x.nl"), response=response)  # type: ignore[attr-defined]

    assert seen["email"] == "a@x.nl"
    assert answer.unread == 4
    assert response.headers["cache-control"] == "no-store"


async def test_marking_read_uses_the_bearers_identity() -> None:
    calls: list[tuple[str, list[uuid.UUID]]] = []

    async def fake_mark(email: str, ids: object) -> int:
        calls.append((email, list(ids)))  # type: ignore[arg-type]
        return len(list(ids))  # type: ignore[arg-type]

    ids = [uuid.uuid4(), uuid.uuid4()]
    response = Response()
    with patch("opi.api.v2.notifications_router.mark_read", new=fake_mark):
        answer = await mark_own_notifications.__wrapped__(  # type: ignore[attr-defined]
            request=_request("a@x.nl"),
            response=response,
            body=NotificationReadRequest(ids=ids),
        )

    assert calls == [("a@x.nl", ids)]
    assert answer.marked == 2


async def test_marking_all_read_is_scoped_to_the_bearer() -> None:
    seen: dict[str, str] = {}

    async def fake_all(email: str) -> int:
        seen["email"] = email
        return 3

    response = Response()
    with patch("opi.api.v2.notifications_router.mark_all_read", new=fake_all):
        answer = await mark_own_notifications.__wrapped__(  # type: ignore[attr-defined]
            request=_request("a@x.nl"),
            response=response,
            body=NotificationReadRequest(all=True),
        )

    assert seen["email"] == "a@x.nl"
    assert answer.marked == 3


async def test_a_human_project_token_sees_their_own_read_state() -> None:
    seen: dict[str, object] = {}
    row = _event()
    row = Notification(
        id=row.id,
        type=row.type,
        category=row.category,
        severity=row.severity,
        time=row.time,
        project=row.project,
        deployment=row.deployment,
        summary=row.summary,
        task_id=row.task_id,
        read=True,
        position=row.position,
    )

    async def fake_list(email: str, **kwargs: object) -> list[Notification]:
        seen["email"] = email
        seen.update(kwargs)
        return [row]

    principal = SimpleNamespace(kind=PrincipalKind.HUMAN, name="a@x.nl")
    response = Response()
    with patch("opi.api.v2.notifications_router.list_notifications", new=fake_list):
        answer = await list_project_notifications.__wrapped__(  # type: ignore[attr-defined]
            request=_request("a@x.nl", principal),
            response=response,
            project_name="demo",
        )

    assert seen["email"] == "a@x.nl"
    assert seen["project"] == "demo"
    assert answer.notifications[0].read is True
    assert response.headers["cache-control"] == "no-store"


async def test_a_human_marks_their_own_project_notifications() -> None:
    calls: list[tuple[str, object]] = []

    async def fake_mark(email: str, ids: object, *, project: str | None = None) -> int:
        calls.append(("ids", (email, list(ids), project)))  # type: ignore[arg-type]
        return len(list(ids))  # type: ignore[arg-type]

    async def fake_all(email: str, *, project: str | None = None) -> int:
        calls.append(("all", (email, project)))
        return 3

    ids = [uuid.uuid4(), uuid.uuid4()]
    principal = SimpleNamespace(kind=PrincipalKind.HUMAN, name="a@x.nl")
    with (
        patch("opi.api.v2.notifications_router.mark_read", new=fake_mark),
        patch("opi.api.v2.notifications_router.mark_all_read", new=fake_all),
    ):
        one = await mark_project_notifications.__wrapped__(  # type: ignore[attr-defined]
            request=_request("a@x.nl", principal),
            response=Response(),
            project_name="demo",
            body=NotificationReadRequest(ids=ids),
        )
        every = await mark_project_notifications.__wrapped__(  # type: ignore[attr-defined]
            request=_request("a@x.nl", principal),
            response=Response(),
            project_name="demo",
            body=NotificationReadRequest(all=True),
        )

    assert calls == [("ids", ("a@x.nl", ids, "demo")), ("all", ("a@x.nl", "demo"))]
    assert one.marked == 2
    assert every.marked == 3


def test_a_token_of_another_project_is_refused_like_an_unknown_project() -> None:
    store = _store()
    store.get.side_effect = lambda name: None if name == "other" else store.get.return_value
    with patch("opi.http.auth.endpoint_util.get_project_store", return_value=store):
        answer = _client().get("/api/v2/projects/other/notifications", headers=HEADERS)

    assert answer.status_code == 401
    assert answer.json()["detail"] == "Invalid API key"


# ---------------------------------------------------------------------------
# Following: the cursor a follower gets back has to move forward, or a follower
# replays the same rows. These walk the route on a fixed set, so what is measured
# is the page-cutting in ``_page``, not the query in the service.
# ---------------------------------------------------------------------------

from opi.services.notifications import (  # noqa: E402
    DeliveryCursor,
    EventCursor,
    cursor_text,
)


def _series(count: int) -> list[Notification]:
    start = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    return [
        Notification(
            id=uuid.uuid4(),
            type=ROLLOUT_FAILED,
            category="uitrol",
            severity="outage",
            time=start + timedelta(minutes=index),
            project="demo",
            deployment="web",
            summary=f"demo/web: uitrol mislukt ({index})",
            task_id=uuid.uuid4(),
            read=False,
            position=start + timedelta(minutes=index),
        )
        for index in range(count)
    ]


def _position(row: Notification) -> tuple[datetime, uuid.UUID]:
    return row.position, row.id


def _fake_postvak(rows: list[Notification]):
    """The service's order and cursor rules over a fixed set."""

    async def fake(
        email: str,
        *,
        limit: int,
        project: str | None = None,
        before: DeliveryCursor | None = None,
        since: DeliveryCursor | None = None,
        unread_only: bool = False,
    ) -> list[Notification]:
        ordered = sorted(rows, key=_position)
        if since is not None:
            selected = [row for row in ordered if _position(row) > (since.time, since.id)]
        elif before is not None:
            selected = [row for row in reversed(ordered) if _position(row) < (before.time, before.id)]
        else:
            selected = list(reversed(ordered))
        return selected[:limit]

    return fake


def _fake_events(rows: list[Notification]):
    async def fake(
        project_name: str,
        *,
        limit: int,
        before: EventCursor | None = None,
        since: EventCursor | None = None,
    ) -> list[Notification]:
        ordered = sorted(rows, key=_position)
        if since is not None:
            selected = [row for row in ordered if _position(row) > (since.time, since.id)]
        elif before is not None:
            selected = [row for row in reversed(ordered) if _position(row) < (before.time, before.id)]
        else:
            selected = list(reversed(ordered))
        return [replace(row, read=None) for row in selected[:limit]]

    return fake


async def _own_page(fake, *, since: str | None, limit: int):
    with patch("opi.api.v2.notifications_router.list_notifications", new=fake):
        return await list_own_notifications.__wrapped__(  # type: ignore[attr-defined]
            request=_request("a@x.nl"), response=Response(), since=since, limit=limit
        )


async def test_following_since_walks_newer_rows_without_repeating() -> None:
    rows = _series(6)
    fake = _fake_postvak(rows)
    seen: list[uuid.UUID] = []

    page = await _own_page(fake, since=cursor_text(rows[0]), limit=2)
    assert [item.id for item in page.notifications] == [rows[1].id, rows[2].id]
    assert page.next_since == cursor_text(rows[2]), "next_since is the newest row of the page"
    assert page.next_before == cursor_text(rows[1]), "next_before is the oldest row of the page"
    seen.extend(item.id for item in page.notifications)

    page = await _own_page(fake, since=page.next_since, limit=2)
    assert [item.id for item in page.notifications] == [rows[3].id, rows[4].id]
    assert page.next_since == cursor_text(rows[4])
    seen.extend(item.id for item in page.notifications)

    page = await _own_page(fake, since=page.next_since, limit=2)
    assert [item.id for item in page.notifications] == [rows[5].id]
    assert page.next_since == cursor_text(rows[5]), "the cursor stays on the newest row shown"
    seen.extend(item.id for item in page.notifications)

    assert len(seen) == len(set(seen)), "no row comes twice"
    assert seen == [row.id for row in rows[1:]], "every newer row appears once, oldest first"

    page = await _own_page(fake, since=page.next_since, limit=2)
    assert page.notifications == [], "a poll on the kept cursor returns nothing new"
    assert page.next_since is None, "only an empty page has no cursor"


async def test_a_follow_that_reaches_the_end_returns_the_next_new_row() -> None:
    rows = _series(2)
    fake = _fake_postvak(rows)

    page = await _own_page(fake, since=cursor_text(rows[-1]), limit=10)
    assert page.notifications == []
    assert page.next_since is None

    new_row = _series(3)[-1]
    rows.append(new_row)
    page = await _own_page(fake, since=cursor_text(rows[-2]), limit=10)
    assert [item.id for item in page.notifications] == [new_row.id]
    assert page.next_since == cursor_text(new_row), "the new row's cursor is kept to poll from"


async def test_the_service_account_follows_newer_events_with_the_same_cursor() -> None:
    rows = _series(4)
    fake = _fake_events(rows)
    principal = SimpleNamespace(kind=PrincipalKind.SERVICE_ACCOUNT, name="demo")

    with patch("opi.api.v2.notifications_router.list_project_events", new=fake):
        page = await list_project_notifications.__wrapped__(  # type: ignore[attr-defined]
            request=_request("", principal),
            response=Response(),
            project_name="demo",
            since=cursor_text(rows[0]),
            limit=2,
        )

    assert [item.id for item in page.notifications] == [rows[1].id, rows[2].id]
    assert all(item.read is None for item in page.notifications)
    assert page.next_since == cursor_text(rows[2]), "the service account follows like a person"

    with patch("opi.api.v2.notifications_router.list_project_events", new=fake):
        page = await list_project_notifications.__wrapped__(  # type: ignore[attr-defined]
            request=_request("", principal),
            response=Response(),
            project_name="demo",
            since=cursor_text(rows[-1]),
            limit=2,
        )

    assert page.notifications == []
    assert page.next_since is None
