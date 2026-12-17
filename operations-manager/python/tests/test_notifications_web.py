"""The web postvak: the bell in the header, the count fragment and the routes.

The bell carries its count in the label and only draws a badge above zero; an anonymous
visitor has no bell; and a POST without a CSRF token is refused. The page routes answer for
the signed-in person, and opening a notification marks exactly that delivery read.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
from opi.http.render.templates_lotc import templates_lotc
from opi.services.notifications import Notification
from opi.web.router_notifications import (
    notification_read,
    notifications_count,
    notifications_page,
    notifications_read_all,
    notifications_web_router,
)


def _bell(unread: int) -> str:
    return templates_lotc.env.get_template("bg/_meldingen-teller.html.j2").render(unread=unread)


def test_the_label_carries_the_count_and_a_badge_appears_above_zero() -> None:
    html = _bell(3)

    assert "Meldingen, 3 ongelezen" in html
    assert "nldd-badge" in html
    assert 'number="3"' in html


def test_zero_shows_no_badge() -> None:
    html = _bell(0)

    assert "Meldingen, geen ongelezen" in html
    assert "nldd-badge" not in html


def test_the_bell_is_absent_for_an_anonymous_visitor(test_client: TestClient) -> None:
    html = test_client.get("/introductie").text

    assert "/meldingen/teller" not in html


# ---------------------------------------------------------------------------
# The routes answer for the signed-in person.
# ---------------------------------------------------------------------------


def _request(email: str, *, form: dict[str, str] | None = None) -> Any:
    from starlette.requests import Request

    body = b"&".join(f"{k}={v}".encode() for k, v in (form or {}).items())
    request = Request(
        {
            "type": "http",
            "method": "POST" if form is not None else "GET",
            "path": "/meldingen",
            "headers": [(b"content-type", b"application/x-www-form-urlencoded")] if form is not None else [],
            "query_string": b"",
        }
    )
    request.state.user = {"email": email}
    request.state.csrf_token = "tok"
    request.state.csp_nonce = "nonce"
    if form is not None:
        sent = {"done": False}

        async def receive() -> dict[str, Any]:
            if sent["done"]:
                return {"type": "http.disconnect"}
            sent["done"] = True
            return {"type": "http.request", "body": body, "more_body": False}

        request._receive = receive  # type: ignore[attr-defined]
    return request


def _row() -> Notification:
    return Notification(
        id=uuid.uuid4(),
        type="nl.rig.zad.rollout.failed.v1",
        category="uitrol",
        severity="outage",
        time=datetime.now(UTC),
        project="demo",
        deployment="web",
        summary="demo/web: uitrol mislukt",
        task_id=uuid.uuid4(),
        read=False,
        position=datetime.now(UTC),
    )


async def test_the_page_shows_the_bearers_rows_and_the_unread_count() -> None:
    captured: dict[str, Any] = {}

    def fake_render(request: Any, *, template: str, context: dict[str, Any], status_code: int = 200) -> Any:
        captured["template"] = template
        captured["context"] = context
        return MagicMock(headers={})

    with (
        patch("opi.web.router_notifications.list_notifications", new=AsyncMock(return_value=[_row()])),
        patch("opi.web.router_notifications.unread_count", new=AsyncMock(return_value=1)),
        patch("opi.web.router_notifications.render", new=fake_render),
        patch("opi.web.router_notifications.build_lotc_admin", return_value={}),
    ):
        await notifications_page.__wrapped__(request=_request("a@x.nl"))  # type: ignore[attr-defined]

    assert captured["template"] == "meldingen/index.html.j2"
    context = captured["context"]
    assert context["unread"] == 1
    assert context["rows"][0]["summary"] == "demo/web: uitrol mislukt"
    assert context["rows"][0]["destination"].startswith("/projects/progress/")


def _page_shell() -> dict[str, Any]:
    """The minimum ``base_lotc`` reads for a signed-in reader."""
    request = SimpleNamespace(
        url=SimpleNamespace(path="/meldingen", query=""),
        cookies={},
        state=SimpleNamespace(csrf_token="tok", user={"email": "a@x.nl"}, csp_nonce="nonce"),
        scope={},
    )
    return {
        "request": request,
        "navigation": {"utility": [{"link": "/account", "label": "A. User"}], "main": [], "sections": []},
        "verhoogd_tot": None,
        "kan_verhogen": False,
        "csp_nonce": "nonce",
    }


def _render_page(*, rows: list[Notification], unread: int, older_url: str | None = None) -> str:
    """Render the whole ``/meldingen`` page the way the route hands it to the shell."""
    return templates_lotc.env.get_template("meldingen/index.html.j2").render(
        {
            **_page_shell(),
            "rows": [
                {
                    "id": row.id,
                    "time": row.time,
                    "summary": row.summary,
                    "project": row.project,
                    "read": row.read,
                    "destination": "/projects/demo/details",
                }
                for row in rows
            ],
            "unread": unread,
            "older_url": older_url,
        }
    )


def test_the_page_renders_from_the_nldd_template_not_legacy_markup() -> None:
    """The rework rebuilt the page on NLDD; reverting to the legacy c-* markup must fail."""
    html = _render_page(rows=[_row()], unread=1, older_url="/meldingen?before=x")

    # The summary must be the element's content, not a text= attribute: ``nldd-text``
    # renders only its default slot, so a text= attribute stays invisible on the page.
    assert ">demo/web: uitrol mislukt<" in html, "the summary renders as the text node"
    assert 'text="demo/web: uitrol mislukt"' not in html, "the summary is not a text= attribute"
    assert "<h1>Meldingen</h1>" in html, "the page title is content inside nldd-title"
    assert 'text="Meldingen"' not in html, "the page title is not a text= attribute"
    assert "Alleen van projecten waar je lid van bent." in html, "the explanation is shown"
    assert "nldd-table" in html, "the row is drawn with an NLDD table"
    assert "nldd-tag" in html, "an unread row carries an NLDD tag"
    assert "Oudere meldingen" in html
    assert 'href="/meldingen?before=x"' in html, "the older-page button points at the cursor"
    assert 'action="/meldingen/' in html, "the Openen form POSTs to mark this delivery read"
    assert 'name="next" value="/projects/demo/details"' in html, (
        "the Openen form carries the destination in the 'next' field the route reads"
    )
    for legacy in ("c-table", "c-button", "c-tag", "c-alert"):
        assert legacy not in html, f"the page still renders legacy {legacy} markup"


def test_the_empty_page_renders_the_nldd_banner() -> None:
    html = _render_page(rows=[], unread=0)

    assert "nldd-banner" in html
    assert "Geen meldingen" in html
    assert "c-table" not in html
    assert "c-alert" not in html


async def test_the_bell_fragment_passes_the_count() -> None:
    captured: dict[str, Any] = {}

    def fake_fragment(request: Any, *, template: str, context: dict[str, Any]) -> str:
        captured["template"] = template
        captured["context"] = context
        return "<span></span>"

    with (
        patch("opi.web.router_notifications.unread_count", new=AsyncMock(return_value=7)),
        patch("opi.web.router_notifications.render_fragment", new=fake_fragment),
    ):
        await notifications_count.__wrapped__(request=_request("a@x.nl"))  # type: ignore[attr-defined]

    assert captured["template"] == "bg/_meldingen-teller.html.j2"
    assert captured["context"]["unread"] == 7


async def test_opening_marks_that_delivery_and_goes_to_the_target() -> None:
    notification_id = uuid.uuid4()
    marked: list[tuple[str, list[uuid.UUID]]] = []

    async def fake_mark(email: str, ids: list[uuid.UUID]) -> int:
        marked.append((email, ids))
        return 1

    with patch("opi.web.router_notifications.mark_read", new=fake_mark):
        answer = await notification_read.__wrapped__(  # type: ignore[attr-defined]
            request=_request(
                "a@x.nl",
                form={"next": "/projects/demo/details"},
            ),
            notification_id=notification_id,
        )

    assert marked == [("a@x.nl", [notification_id])]
    assert answer.status_code == 303
    assert answer.headers["location"] == "/projects/demo/details"


async def test_mark_all_read_marks_the_readers_rows_and_redirects() -> None:
    seen: dict[str, str] = {}

    async def fake_all(email: str) -> int:
        seen["email"] = email
        return 4

    with patch("opi.web.router_notifications.mark_all_read", new=fake_all):
        answer = await notifications_read_all.__wrapped__(request=_request("a@x.nl", form={}))  # type: ignore[attr-defined]

    assert seen["email"] == "a@x.nl"
    assert answer.status_code == 303
    assert answer.headers["location"] == "/meldingen"


async def test_an_offsite_target_is_dropped() -> None:
    with patch("opi.web.router_notifications.mark_read", new=AsyncMock(return_value=0)):
        answer = await notification_read.__wrapped__(  # type: ignore[attr-defined]
            request=_request("a@x.nl", form={"next": "//evil.example"}),
            notification_id=uuid.uuid4(),
        )

    assert answer.headers["location"] == "/meldingen"


async def test_an_absolute_url_target_is_dropped() -> None:
    """A value without a leading slash is not a path on this site."""
    with patch("opi.web.router_notifications.mark_read", new=AsyncMock(return_value=0)):
        answer = await notification_read.__wrapped__(  # type: ignore[attr-defined]
            request=_request("a@x.nl", form={"next": "https://evil.example"}),
            notification_id=uuid.uuid4(),
        )

    assert answer.headers["location"] == "/meldingen"


async def test_a_backslash_target_is_dropped() -> None:
    """A browser reads ``/\\evil.com`` as another site, so the slash trick is refused."""
    with patch("opi.web.router_notifications.mark_read", new=AsyncMock(return_value=0)):
        answer = await notification_read.__wrapped__(  # type: ignore[attr-defined]
            request=_request("a@x.nl", form={"next": "/\\evil.com"}),
            notification_id=uuid.uuid4(),
        )

    assert answer.headers["location"] == "/meldingen"


async def test_a_double_slash_inside_the_path_is_dropped() -> None:
    with patch("opi.web.router_notifications.mark_read", new=AsyncMock(return_value=0)):
        answer = await notification_read.__wrapped__(  # type: ignore[attr-defined]
            request=_request("a@x.nl", form={"next": "/projects//evil"}),
            notification_id=uuid.uuid4(),
        )

    assert answer.headers["location"] == "/meldingen"


def test_a_post_without_a_csrf_token_is_refused() -> None:
    """The mutation routes sit under the shared CSRF middleware, like every portal POST."""
    from fastapi import FastAPI
    from opi.utils.csrf import CSRFMiddleware

    app = FastAPI()
    app.include_router(notifications_web_router)
    app.add_middleware(CSRFMiddleware)

    with patch("opi.core.config.settings") as settings:
        settings.DEBUG = False
        client = TestClient(app, base_url="http://opi.example.nl")
        client.get("/meldingen")
        answer = client.post(f"/meldingen/{uuid.uuid4()}/gelezen", data={"next": "/meldingen"})

    assert answer.status_code == 403
