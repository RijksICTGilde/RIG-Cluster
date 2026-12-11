"""Incoming events (RC-574): the two ways in, the merge window, and the audit row.

Everything is measured with a source that only exists here, because the generic layer
may not know a single source by name; the last test checks exactly that.
"""

from __future__ import annotations

import asyncio
import json
import socket
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from opi.api.internal_events_router import receive_event
from opi.connectors.kubectl import KubectlConnectionError
from opi.core.config import settings
from opi.middleware.body_limit import body_limit_for
from opi.services.deployment_restart import ComponentRestart, DeploymentNotFoundError, RestartOutcome, RestartResult
from opi.services.incoming_events.declaration import MAX_MESSAGE_BYTES, EventSource, RestartRequest
from opi.services.incoming_events.listener import EventSocketListener
from opi.services.incoming_events.runner import IncomingEvents
from opi.services.incoming_events.sources import event_sources, find_source
from opi.services.project_service import ProjectSummary
from opi.utils.client_ip import PEER_SCOPE_KEY
from starlette.requests import Request

#: The name of the source that exists only in this file.
SOURCE = "testsource"

CAUSE = "key gewijzigd in de testbron"

WINDOW = 0.01
#: Long enough for a window of ``WINDOW`` to run out and the restart to be awaited.
AFTER_WINDOW = 0.15

PROJECT = {
    "name": "demo",
    "components": [{"name": "web"}, {"name": "worker"}],
    "deployments": [
        {
            "name": "prod",
            "cluster": "local",
            "environment": "productie",
            "components": [{"reference": "web"}, {"reference": "worker"}],
        }
    ],
}


def _translate(message: str) -> list[RestartRequest]:
    """The handler of the test source: a JSON line names a deployment to restart."""
    payload = json.loads(message)
    components = payload.get("components")
    return [
        RestartRequest(
            project=payload["project"],
            deployment=payload["deployment"],
            cause=CAUSE,
            components=tuple(components) if components else None,
        )
    ]


def _source(**kwargs: Any) -> EventSource:
    return EventSource(name=SOURCE, translate=_translate, **kwargs)


def _message(deployment: str = "prod", components: list[str] | None = None) -> str:
    return json.dumps({"project": "demo", "deployment": deployment, "components": components})


def _restarted(deployment: str = "prod", components: tuple[str, ...] = ("web", "worker")) -> RestartResult:
    return RestartResult(deployment, [ComponentRestart(name, RestartOutcome.RESTARTED) for name in components])


@pytest.fixture
def project_store():
    """A store that knows project 'demo', as the runner reads it."""
    store = MagicMock()
    store.get.side_effect = lambda name: (
        ProjectSummary(name="demo", filename="demo.yaml", data=PROJECT) if name == "demo" else None
    )
    with patch("opi.services.incoming_events.runner.get_project_store", return_value=store):
        yield store


@pytest.fixture
def restart():
    """The restart operation, so a test sees what the runner asked of it."""
    with patch("opi.services.incoming_events.runner.restart_deployment", new_callable=AsyncMock) as mocked:
        mocked.return_value = _restarted()
        yield mocked


@pytest.fixture
def audit():
    with patch("opi.services.incoming_events.runner.record_action", new_callable=AsyncMock) as mocked:
        yield mocked


async def _accept(events: IncomingEvents, *messages: str) -> None:
    for message in messages:
        await events.accept(_source(), message)


@pytest.mark.asyncio
async def test_a_message_restarts_the_named_deployment(project_store, restart, audit):
    events = IncomingEvents(WINDOW)
    await _accept(events, _message(components=["web"]))
    await asyncio.sleep(AFTER_WINDOW)

    restart.assert_awaited_once()
    project_data, deployment, components = restart.await_args.args
    assert project_data["name"] == "demo"
    assert deployment == "prod"
    assert components == ["web"]


@pytest.mark.asyncio
async def test_a_broken_message_restarts_nothing(project_store, restart, audit):
    events = IncomingEvents(WINDOW)
    assert await events.accept(_source(), "dit is geen json") == 0
    await asyncio.sleep(AFTER_WINDOW)

    restart.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_message_of_the_wrong_shape_restarts_nothing(project_store, restart, audit):
    """Valid JSON that is not a message of this source: nothing happens, no exception."""
    events = IncomingEvents(WINDOW)
    assert await events.accept(_source(), "[1, 2]") == 0
    await asyncio.sleep(AFTER_WINDOW)

    restart.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unknown_project_restarts_nothing(project_store, restart, audit):
    events = IncomingEvents(WINDOW)
    await events.accept(_source(), json.dumps({"project": "bestaat-niet", "deployment": "prod"}))
    await asyncio.sleep(AFTER_WINDOW)

    restart.assert_not_awaited()
    audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unknown_deployment_restarts_nothing(project_store, restart, audit):
    restart.side_effect = DeploymentNotFoundError("no deployment 'weg' in project 'demo'")
    events = IncomingEvents(WINDOW)
    await _accept(events, _message(deployment="weg"))
    await asyncio.sleep(AFTER_WINDOW)

    audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_three_events_within_the_window_give_one_restart(project_store, restart, audit):
    events = IncomingEvents(WINDOW)
    await _accept(events, _message(components=["web"]), _message(components=["worker"]), _message(components=["web"]))
    await asyncio.sleep(AFTER_WINDOW)

    restart.assert_awaited_once()
    assert restart.await_args.args[2] == ["web", "worker"]


@pytest.mark.asyncio
async def test_the_whole_deployment_absorbs_a_narrower_request(project_store, restart, audit):
    events = IncomingEvents(WINDOW)
    await _accept(events, _message(components=["web"]), _message())
    await asyncio.sleep(AFTER_WINDOW)

    restart.assert_awaited_once()
    assert restart.await_args.args[2] is None


@pytest.mark.asyncio
async def test_two_events_a_window_apart_give_two_restarts(project_store, restart, audit):
    events = IncomingEvents(WINDOW)
    await _accept(events, _message())
    await asyncio.sleep(AFTER_WINDOW)
    await _accept(events, _message())
    await asyncio.sleep(AFTER_WINDOW)

    assert restart.await_count == 2


@pytest.mark.asyncio
async def test_every_restart_writes_an_audit_row_with_the_source_as_actor(project_store, restart, audit):
    events = IncomingEvents(WINDOW)
    await _accept(events, _message())
    await asyncio.sleep(AFTER_WINDOW)

    audit.assert_awaited_once()
    row = audit.await_args.kwargs
    assert str(row["actor"]) == f"system:{SOURCE}"
    assert row["action"] == "deployment.restart"
    assert row["project"] == "demo"
    assert row["deployment"] == "prod"
    assert row["environment"] == "productie"
    assert row["step_up"] is False
    assert CAUSE in row["summary"]
    assert row["fields"]["cause"] == CAUSE
    assert row["fields"]["source"] == SOURCE


@pytest.mark.asyncio
async def test_stop_drops_a_waiting_restart(project_store, restart, audit):
    events = IncomingEvents(10)
    await _accept(events, _message())
    await events.stop()
    await asyncio.sleep(AFTER_WINDOW)

    restart.assert_not_awaited()


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.mark.asyncio
async def test_an_overlong_line_closes_the_connection_and_not_the_listener():
    events = MagicMock()
    events.accept = AsyncMock(return_value=1)
    port = _free_port()
    listener = EventSocketListener(_source(socket_port=port, socket_sender={"app": "zender"}), events)
    await listener.start()

    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"x" * (MAX_MESSAGE_BYTES + 10) + b"\n")
        await writer.drain()
        assert await reader.read() == b""
        writer.close()
        events.accept.assert_not_awaited()

        # The listener survived it: the next sender is served.
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(_message().encode() + b"\n")
        await writer.drain()
        writer.close()
        await asyncio.sleep(AFTER_WINDOW)
        events.accept.assert_awaited_once()
    finally:
        await listener.stop()


@pytest.mark.asyncio
async def test_a_socket_without_a_declared_sender_stays_closed():
    port = _free_port()
    listener = EventSocketListener(_source(socket_port=port), MagicMock())
    await listener.start()

    try:
        with pytest.raises(ConnectionRefusedError):
            await asyncio.open_connection("127.0.0.1", port)
    finally:
        await listener.stop()


def _request(body: bytes = b"", *, ip: str = "203.0.113.7") -> Request:
    """A real request: the failure buckets around the TokenReview read the client off it."""

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/internal/events/" + SOURCE,
            "headers": [],
            "query_string": b"",
            "client": (ip, 44444),
            PEER_SCOPE_KEY: ip,
        },
        receive,
    )


def _token_review(username: str | None, *, error: Exception | None = None) -> MagicMock:
    connector = MagicMock()
    connector.review_token = AsyncMock(return_value=username, side_effect=error)
    return connector


async def _post(
    source_name: str,
    *,
    authorization: str | None,
    username: str | None = "system:serviceaccount:rig-system:zender",
    source: EventSource | None = None,
    review_error: Exception | None = None,
    body: bytes = b"",
    ip: str = "203.0.113.7",
    connector: MagicMock | None = None,
) -> Any:
    events = MagicMock()
    events.accept = AsyncMock(return_value=1)
    with (
        patch(
            "opi.api.internal_events_router.create_kubectl_connector",
            return_value=connector if connector is not None else _token_review(username, error=review_error),
        ),
        patch("opi.api.internal_events_router.find_source", return_value=source),
        patch("opi.api.internal_events_router.incoming_events", return_value=events),
    ):
        return await receive_event(source_name, _request(body, ip=ip), authorization)


@pytest.mark.asyncio
async def test_http_without_a_token_is_401():
    with pytest.raises(HTTPException) as refused:
        await _post(SOURCE, authorization=None, source=_source(service_accounts=("rig-system/zender",)))
    assert refused.value.status_code == 401


@pytest.mark.asyncio
async def test_http_with_a_token_the_cluster_rejects_is_401():
    with pytest.raises(HTTPException) as refused:
        await _post(
            SOURCE,
            authorization="Bearer wat-dan-ook",
            username=None,
            source=_source(service_accounts=("rig-system/zender",)),
        )
    assert refused.value.status_code == 401


@pytest.mark.asyncio
async def test_http_an_unknown_source_is_404():
    with pytest.raises(HTTPException) as refused:
        await _post("bestaat-niet", authorization="Bearer geldig", source=None)
    assert refused.value.status_code == 404


@pytest.mark.asyncio
async def test_http_a_source_without_an_http_way_in_is_404():
    with pytest.raises(HTTPException) as refused:
        await _post(SOURCE, authorization="Bearer geldig", source=_source(socket_port=9999))
    assert refused.value.status_code == 404


@pytest.mark.asyncio
async def test_http_another_service_account_is_403():
    with pytest.raises(HTTPException) as refused:
        await _post(
            SOURCE,
            authorization="Bearer geldig",
            username="system:serviceaccount:rig-demo:iemand-anders",
            source=_source(service_accounts=("rig-system/zender",)),
        )
    assert refused.value.status_code == 403


@pytest.mark.asyncio
async def test_http_the_declared_service_account_is_accepted():
    answer = await _post(
        SOURCE,
        authorization="Bearer geldig",
        source=_source(service_accounts=("rig-system/zender",)),
        body=_message().encode(),
    )
    assert answer.status_code == 202


@pytest.mark.asyncio
async def test_http_a_message_over_the_ceiling_is_413():
    with pytest.raises(HTTPException) as refused:
        await _post(
            SOURCE,
            authorization="Bearer geldig",
            source=_source(service_accounts=("rig-system/zender",)),
            body=b"x" * (MAX_MESSAGE_BYTES + 1),
        )
    assert refused.value.status_code == 413


@pytest.mark.asyncio
async def test_http_an_unreachable_api_server_is_503():
    with pytest.raises(HTTPException) as refused:
        await _post(
            SOURCE,
            authorization="Bearer geldig",
            review_error=KubectlConnectionError("no answer"),
            source=_source(service_accounts=("rig-system/zender",)),
        )
    assert refused.value.status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ip", "varying_token"),
    # A token that differs per attempt leaves the bucket per key full, so the bucket per
    # client is the one that has to refuse there.
    [("198.51.100.9", False), ("198.51.100.10", True)],
)
async def test_http_a_rejected_token_stops_reaching_the_tokenreview(ip: str, varying_token: bool):
    """The failure buckets cap how many TokenReviews a caller without a token can cause.

    Measured because the endpoint is reachable over the public ingress and a TokenReview
    is a subprocess plus a call to the API server.
    """
    connector = _token_review(None)
    answers: list[int] = []
    for attempt in range(100):
        with pytest.raises(HTTPException) as refused:
            await _post(
                SOURCE,
                authorization=f"Bearer onzin-{attempt}" if varying_token else "Bearer onzin-voor-de-emmer",
                source=_source(service_accounts=("rig-system/zender",)),
                ip=ip,
                connector=connector,
            )
        answers.append(refused.value.status_code)

    assert connector.review_token.await_count <= settings.AUTH_FAILURE_LIMIT_PER_MINUTE
    assert set(answers) == {401, 429}
    assert answers[-1] == 429


@pytest.mark.asyncio
async def test_http_a_rejected_account_stops_reaching_the_tokenreview():
    """An account that may not report costs TokenReviews as well, so a 403 counts down too.

    The token is valid here, so the buckets would find it full on every attempt without
    that: any pod in the cluster carries one.
    """
    connector = _token_review("system:serviceaccount:rig-demo:iemand-anders")
    answers: list[int] = []
    for _ in range(100):
        with pytest.raises(HTTPException) as refused:
            await _post(
                SOURCE,
                authorization="Bearer geldig-van-een-ander-account",
                username="system:serviceaccount:rig-demo:iemand-anders",
                source=_source(service_accounts=("rig-system/zender",)),
                ip="198.51.100.11",
                connector=connector,
            )
        answers.append(refused.value.status_code)

    assert connector.review_token.await_count <= settings.AUTH_FAILURE_LIMIT_PER_MINUTE
    assert set(answers) == {403, 429}
    assert answers[-1] == 429


def test_the_event_path_has_a_streaming_ceiling():
    """The body limit middleware knows the path, so the 413 falls while the body is read."""
    assert body_limit_for("/api/internal/events/" + SOURCE) == MAX_MESSAGE_BYTES
    assert body_limit_for("/api/internal/other") is None


@pytest.mark.asyncio
async def test_http_an_unknown_source_costs_no_tokenreview():
    """The source is named before the token is reviewed, so a 404 costs no subprocess."""
    connector = _token_review("system:serviceaccount:rig-system:zender")
    with pytest.raises(HTTPException) as refused:
        await _post("bestaat-niet", authorization="Bearer geldig", source=None, connector=connector)
    assert refused.value.status_code == 404
    connector.review_token.assert_not_awaited()


def _fake_service(*, on_cluster: bool, sources: list[EventSource]) -> MagicMock:
    service = MagicMock()
    service.available_on_cluster.return_value = on_cluster
    service.event_sources.return_value = sources
    return service


def test_event_sources_skips_a_service_not_on_this_cluster():
    absent = _fake_service(on_cluster=False, sources=[_source()])
    with patch("opi.services.incoming_events.sources.SERVICES", {"absent": absent}):
        assert event_sources() == []
    absent.event_sources.assert_not_called()


def test_event_sources_collects_every_present_service_in_registry_order():
    first = EventSource(name="first", translate=_translate)
    second = EventSource(name="second", translate=_translate)
    with patch(
        "opi.services.incoming_events.sources.SERVICES",
        {
            "a": _fake_service(on_cluster=True, sources=[first]),
            "b": _fake_service(on_cluster=True, sources=[second]),
        },
    ):
        assert event_sources() == [first, second]


def test_find_source_returns_none_for_an_unknown_name():
    with patch("opi.services.incoming_events.sources.SERVICES", {"a": _fake_service(on_cluster=True, sources=[])}):
        assert find_source("bestaat-niet") is None


def test_find_source_returns_the_matching_source():
    wanted = EventSource(name="gewenst", translate=_translate)
    other = EventSource(name="een-ander", translate=_translate)
    with patch(
        "opi.services.incoming_events.sources.SERVICES",
        {"a": _fake_service(on_cluster=True, sources=[other, wanted])},
    ):
        assert find_source("gewenst") is wanted


@pytest.fixture
def _reset_incoming_events_singleton():
    import opi.services.incoming_events.runner as runner_module

    runner_module._events = None
    yield
    runner_module._events = None


@pytest.mark.usefixtures("_reset_incoming_events_singleton")
def test_incoming_events_is_a_singleton_using_the_configured_window():
    from opi.services.incoming_events.runner import incoming_events

    first = incoming_events()
    assert incoming_events() is first
    assert first._window == settings.INCOMING_EVENT_WINDOW_SECONDS


def test_generic_code_names_no_source():
    """The name of the test source occurs in the tests and nowhere in opi/."""
    code = Path(__file__).resolve().parent.parent / "opi"
    named = [path for path in code.rglob("*.py") if SOURCE in path.read_text(encoding="utf-8")]
    assert named == []
