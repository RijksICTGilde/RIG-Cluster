"""A form body has an app-wide ceiling, so nothing reads it unbounded (RC-634).

``CSRFMiddleware`` reads a form body before the route does, and that read had no limit.
``BodyLimitMiddleware`` now gives every form-content-type request 1 MB
(``FORM_BODY_LIMIT_BYTES``), while JSON bodies and each route's own limit stay untouched.

What this measures:

* an oversized urlencoded, multipart and chunked form body is refused with 413 before the
  route reads it, and the app behind sees at most the limit plus one block;
* every unsafe method is bounded, DELETE included, because CSRF reads its body too;
* a form body under the limit passes unchanged, and a JSON body above it is not touched;
* a GET with a large body is not counted;
* ``CSRFMiddleware`` behind the middleware never sees an oversized body.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import FastAPI, Form, Request
from fastapi.testclient import TestClient
from opi.core.config import settings
from opi.middleware.body_limit import FORM_BODY_LIMIT_BYTES, BodyLimitMiddleware
from opi.utils.csrf import CSRFMiddleware

if TYPE_CHECKING:
    from collections.abc import Iterator

    import pytest
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

FORM_PATH = "/forms/wizard/x/step"
JSON_PATH = "/forms/wizard/x/json"
BLOCK_SIZE = 64 * 1024


async def _unused_push_endpoint() -> None:
    return None


class _CountingApp:
    """Records the body bytes the app behind the middleware receives."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.received = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def counting() -> Message:
            message = await receive()
            if message["type"] == "http.request":
                self.received += len(message.get("body", b""))
            return message

        await self.app(scope, counting, send)


def _app() -> FastAPI:
    app = FastAPI()
    app.state.ran = []

    @app.post(FORM_PATH)
    async def _step(field: str | None = Form(None)) -> dict[str, bool]:
        app.state.ran.append(True)
        return {"ok": field is not None}

    @app.get(FORM_PATH)
    async def _step_get(request: Request) -> dict[str, int]:
        return {"read": len(await request.body())}

    @app.delete(FORM_PATH)
    async def _step_delete(request: Request) -> dict[str, int]:
        app.state.ran.append(True)
        return {"read": len(await request.body())}

    @app.post(JSON_PATH)
    async def _json(request: Request) -> dict[str, int]:
        return {"read": len(await request.body())}

    return app


def _stack(app: FastAPI | None = None) -> tuple[TestClient, _CountingApp, FastAPI]:
    inner = app or _app()
    counter = _CountingApp(inner)
    return TestClient(BodyLimitMiddleware(counter, image_push_endpoint=_unused_push_endpoint)), counter, inner


def _chunks(total: int) -> Iterator[bytes]:
    """A form body in loose blocks, so no ``Content-Length`` is sent."""
    remaining = total
    while remaining > 0:
        size = min(BLOCK_SIZE, remaining)
        yield b"x" * size
        remaining -= size


def test_urlencoded_body_above_the_limit_is_refused() -> None:
    client, counter, app = _stack()

    response = client.post(
        FORM_PATH,
        content=b"x" * (FORM_BODY_LIMIT_BYTES + 1),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )

    assert response.status_code == 413
    assert "Body te groot" in response.json()["detail"]
    assert app.state.ran == [], "the route read the body after all"
    assert counter.received == 0


def test_multipart_body_above_the_limit_is_refused() -> None:
    client, counter, app = _stack()

    response = client.post(FORM_PATH, files={"field": ("a.txt", b"x" * (FORM_BODY_LIMIT_BYTES + 1))})

    assert response.status_code == 413
    assert "Body te groot" in response.json()["detail"]
    assert app.state.ran == [], "the route read the body after all"
    assert counter.received == 0


def test_chunked_form_body_without_content_length_is_refused() -> None:
    """Without ``Content-Length`` the limit only falls while reading, and still gives 413."""
    client, counter, app = _stack()

    response = client.post(
        FORM_PATH,
        content=_chunks(FORM_BODY_LIMIT_BYTES + 2 * BLOCK_SIZE),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )

    assert response.status_code == 413
    assert "Body te groot" in response.json()["detail"]
    assert app.state.ran == [], "the route read the body after all"
    # The app never sees more than the limit plus the block that crossed it.
    assert counter.received <= FORM_BODY_LIMIT_BYTES + BLOCK_SIZE


def test_form_body_under_the_limit_passes_unchanged() -> None:
    client, counter, app = _stack()

    response = client.post(FORM_PATH, data={"field": "value"})

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert app.state.ran == [True]
    assert counter.received > 0


def test_form_body_exactly_at_the_limit_is_allowed() -> None:
    """One byte over is refused, so exactly at the limit must still pass."""
    client, counter, app = _stack()
    body = b"field=" + b"x" * (FORM_BODY_LIMIT_BYTES - len(b"field="))

    response = client.post(FORM_PATH, content=body, headers={"Content-Type": "application/x-www-form-urlencoded"})

    assert response.status_code == 200
    assert app.state.ran == [True]
    assert counter.received == FORM_BODY_LIMIT_BYTES


def test_chunked_form_body_exactly_at_the_limit_is_allowed() -> None:
    """The counting path also stops above the limit, not at it."""
    client, counter, app = _stack()

    response = client.post(
        FORM_PATH,
        content=_chunks(FORM_BODY_LIMIT_BYTES),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )

    assert response.status_code == 200
    assert app.state.ran == [True]
    assert counter.received == FORM_BODY_LIMIT_BYTES


def test_a_case_variant_form_content_type_is_still_bounded() -> None:
    """The form parser matches the content type case-insensitively, so the ceiling must too."""
    client, counter, app = _stack()

    response = client.post(
        FORM_PATH,
        content=b"field=" + b"x" * (FORM_BODY_LIMIT_BYTES + 1),
        headers={"Content-Type": "Application/X-WWW-Form-Urlencoded"},
    )

    assert response.status_code == 413
    assert app.state.ran == [], "the route read the body after all"
    assert counter.received == 0


def test_a_route_own_limit_wins_over_the_form_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """An attachment route keeps its own ceiling, even for a multipart body above 1 MB."""
    monkeypatch.setattr(settings, "ATTACHMENT_BODY_LIMIT_FACTOR", 32)  # 2 MB, above the form default
    app = FastAPI()
    app.state.ran = []

    @app.post("/forms/wizard/x/attachments/stage")
    async def _stage(request: Request) -> dict[str, int]:
        app.state.ran.append(True)
        return {"read": len(await request.body())}

    counter = _CountingApp(app)
    client = TestClient(BodyLimitMiddleware(counter, image_push_endpoint=_unused_push_endpoint))
    body = b"x" * (FORM_BODY_LIMIT_BYTES + BLOCK_SIZE)

    response = client.post(
        "/forms/wizard/x/attachments/stage",
        content=body,
        headers={"Content-Type": "multipart/form-data; boundary=b"},
    )

    assert response.status_code == 200
    assert response.json() == {"read": len(body)}
    assert app.state.ran == [True]


def test_json_body_above_the_limit_is_not_touched() -> None:
    client, counter, _ = _stack()
    body = b'{"x":"' + b"x" * (FORM_BODY_LIMIT_BYTES + 1) + b'"}'

    response = client.post(JSON_PATH, content=body, headers={"Content-Type": "application/json"})

    assert response.status_code == 200
    assert response.json() == {"read": len(body)}


def test_a_delete_form_body_above_the_limit_is_refused() -> None:
    """DELETE is unsafe too, so its form body gets the same ceiling as a POST."""
    client, counter, app = _stack()

    response = client.request(
        "DELETE",
        FORM_PATH,
        content=b"x" * (FORM_BODY_LIMIT_BYTES + 1),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )

    assert response.status_code == 413
    assert "Body te groot" in response.json()["detail"]
    assert app.state.ran == [], "the route read the body after all"
    assert counter.received == 0


def test_get_with_a_large_body_is_not_counted() -> None:
    client, counter, _ = _stack()
    body = b"x" * (FORM_BODY_LIMIT_BYTES + 1)

    response = client.request(
        "GET", FORM_PATH, content=body, headers={"Content-Type": "application/x-www-form-urlencoded"}
    )

    assert response.status_code == 200
    assert response.json() == {"read": len(body)}


def test_csrf_middleware_never_sees_an_oversized_body() -> None:
    """The 413 comes from the body limit, so CSRF never reads (nor denies) the body."""
    app = FastAPI()
    app.state.ran = []

    @app.post(FORM_PATH)
    async def _step(field: str | None = Form(None)) -> dict[str, bool]:
        app.state.ran.append(True)
        return {"ok": field is not None}

    app.add_middleware(CSRFMiddleware)
    counter = _CountingApp(app)
    client = TestClient(BodyLimitMiddleware(counter, image_push_endpoint=_unused_push_endpoint))

    response = client.post(
        FORM_PATH,
        content=b"x" * (FORM_BODY_LIMIT_BYTES + 1),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )

    assert response.status_code == 413
    assert app.state.ran == [], "the route read the body after all"
    assert counter.received == 0


def test_csrf_middleware_never_sees_an_oversized_delete_form_body() -> None:
    """DELETE is outside SAFE_METHODS, so CSRF reads it; the ceiling must stop it first."""
    app = FastAPI()
    app.state.ran = []

    @app.delete(FORM_PATH)
    async def _step(request: Request) -> dict[str, int]:
        app.state.ran.append(True)
        return {"read": len(await request.body())}

    app.add_middleware(CSRFMiddleware)
    counter = _CountingApp(app)
    client = TestClient(BodyLimitMiddleware(counter, image_push_endpoint=_unused_push_endpoint))

    response = client.request(
        "DELETE",
        FORM_PATH,
        content=b"x" * (FORM_BODY_LIMIT_BYTES + 1),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )

    assert response.status_code == 413
    assert app.state.ran == [], "the route read the body after all"
    assert counter.received == 0
