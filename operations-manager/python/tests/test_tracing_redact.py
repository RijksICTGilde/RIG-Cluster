"""The invite key stays out of the span attributes.

The ASGI instrumentation writes the raw request path and URL onto the server span
(``http.target`` and ``http.url``, and in the new semconv mode ``url.path`` and
``url.full``). The server request hook in ``opi.core.tracing`` replaces the invite key
with the same fingerprint the log uses.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opi.core import tracing
from opi.core.config import settings
from opi.core.logging_redact import fingerprint_for_log
from opi.core.tracing import _redact_invite_key_on_span

if TYPE_CHECKING:
    import pytest

INVITE_KEY = "fake-invite-key-123"


def _build_app() -> FastAPI:
    app = FastAPI()

    @app.get("/invite/{key}")
    def invite(key: str) -> dict[str, str]:
        return {"ok": key}

    @app.get("/invite/{key}/register")
    def register(key: str) -> dict[str, str]:
        return {"ok": key}

    @app.get("/plain/{value}")
    def plain(value: str) -> dict[str, str]:
        return {"ok": value}

    return app


def _instrumented_client(app: FastAPI) -> tuple[TestClient, InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    FastAPIInstrumentor.instrument_app(
        app,
        tracer_provider=provider,
        server_request_hook=_redact_invite_key_on_span,
    )
    return TestClient(app), exporter


def _server_span(exporter: InMemorySpanExporter, route: str):
    spans = exporter.get_finished_spans()
    return next(span for span in spans if span.attributes and span.attributes.get("http.route") == route)


def test_the_key_does_not_appear_in_any_span_attribute() -> None:
    app = _build_app()
    client, exporter = _instrumented_client(app)

    client.get(f"/invite/{INVITE_KEY}")

    spans = exporter.get_finished_spans()
    assert spans, "no span was exported"
    for span in spans:
        assert INVITE_KEY not in (span.name or "")
        for value in (span.attributes or {}).values():
            assert INVITE_KEY not in str(value)


def test_the_target_and_url_show_the_fingerprint() -> None:
    app = _build_app()
    client, exporter = _instrumented_client(app)

    client.get(f"/invite/{INVITE_KEY}")

    fingerprint = fingerprint_for_log(INVITE_KEY)
    span = _server_span(exporter, "/invite/{key}")
    assert span.name == "GET /invite/{key}"
    assert span.attributes["http.target"] == f"/invite/{fingerprint}"
    assert fingerprint in str(span.attributes["http.url"])


def test_a_subroute_keeps_its_suffix_and_masks_the_key() -> None:
    app = _build_app()
    client, exporter = _instrumented_client(app)

    client.get(f"/invite/{INVITE_KEY}/register")

    fingerprint = fingerprint_for_log(INVITE_KEY)
    span = _server_span(exporter, "/invite/{key}/register")
    assert span.attributes["http.target"] == f"/invite/{fingerprint}/register"


def test_a_path_without_invite_is_unchanged() -> None:
    app = _build_app()
    client, exporter = _instrumented_client(app)

    client.get("/plain/waarde")

    span = _server_span(exporter, "/plain/{value}")
    assert span.attributes["http.target"] == "/plain/waarde"


class _FakeSpan:
    def __init__(self, attributes: dict[str, object] | None) -> None:
        self.attributes = attributes
        self.written: dict[str, object] = {}

    def set_attribute(self, key: str, value: object) -> None:
        self.written[key] = value


def test_the_new_semconv_url_attributes_are_redacted_too() -> None:
    span = _FakeSpan(
        {
            "url.path": f"/invite/{INVITE_KEY}/register",
            "url.full": f"http://testserver/invite/{INVITE_KEY}/register",
        }
    )

    _redact_invite_key_on_span(span, {})

    fingerprint = fingerprint_for_log(INVITE_KEY)
    assert span.written == {
        "url.path": f"/invite/{fingerprint}/register",
        "url.full": f"http://testserver/invite/{fingerprint}/register",
    }


def test_a_span_without_http_url_does_not_raise() -> None:
    span = _FakeSpan({"http.target": f"/invite/{INVITE_KEY}"})

    _redact_invite_key_on_span(span, {})

    assert span.written == {"http.target": f"/invite/{fingerprint_for_log(INVITE_KEY)}"}


def test_a_span_without_attributes_does_not_raise() -> None:
    span = _FakeSpan(None)

    _redact_invite_key_on_span(span, {})

    assert span.written == {}


def test_a_non_string_attribute_is_left_alone() -> None:
    span = _FakeSpan({"http.target": 42})

    _redact_invite_key_on_span(span, {})

    assert span.written == {}


class _NoopSpanProcessor:
    """Stands in for the batch exporter so the wiring test never opens a connection."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        pass

    def on_start(self, *args: object, **kwargs: object) -> None:
        pass

    def on_end(self, *args: object, **kwargs: object) -> None:
        pass

    def shutdown(self, *args: object, **kwargs: object) -> None:
        pass

    def force_flush(self, *args: object, **kwargs: object) -> bool:
        return True


def test_setup_tracing_wires_the_redaction_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    monkeypatch.setattr(settings, "OTEL_ENABLED", True)
    monkeypatch.setattr(tracing, "_tracer_provider", None)
    monkeypatch.setattr("opentelemetry.trace.set_tracer_provider", lambda *_args: None)
    monkeypatch.setattr(
        "opentelemetry.exporter.otlp.proto.grpc.trace_exporter.OTLPSpanExporter",
        lambda *_args, **_kwargs: object(),
    )
    monkeypatch.setattr("opentelemetry.sdk.trace.export.BatchSpanProcessor", _NoopSpanProcessor)
    for instrumentor in (
        "opentelemetry.instrumentation.httpx.HTTPXClientInstrumentor.instrument",
        "opentelemetry.instrumentation.aiohttp_client.AioHttpClientInstrumentor.instrument",
        "opentelemetry.instrumentation.asyncpg.AsyncPGInstrumentor.instrument",
        "opentelemetry.instrumentation.logging.LoggingInstrumentor.instrument",
    ):
        monkeypatch.setattr(instrumentor, lambda *_args, **_kwargs: None)

    real_instrument_app = FastAPIInstrumentor.instrument_app

    def instrument_with_local_provider(app: FastAPI, **kwargs: object) -> None:
        kwargs["tracer_provider"] = provider
        real_instrument_app(app, **kwargs)

    monkeypatch.setattr(FastAPIInstrumentor, "instrument_app", instrument_with_local_provider)

    app = _build_app()
    tracing.setup_tracing(app)
    TestClient(app).get(f"/invite/{INVITE_KEY}")

    span = _server_span(exporter, "/invite/{key}")
    assert span.attributes["http.target"] == f"/invite/{fingerprint_for_log(INVITE_KEY)}"
    assert INVITE_KEY not in str(span.attributes)
