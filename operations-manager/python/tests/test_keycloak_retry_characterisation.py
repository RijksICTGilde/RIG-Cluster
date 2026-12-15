"""How much the Keycloak wait and the client deletion actually retry.

- ``wait_for_keycloak_availability`` retries the ordinary "not ready yet" answer: the probe
  raises ``KeycloakNotReadyError`` and the wait keeps trying within its budget. A transport
  error or a 5xx is retried too; a 401 or 403 fails at once.
- the client deletion in ``delete_resources_for_deployment`` does not retry at all:
  ``delete_deployment_client`` catches its own failures and answers ``False``.

The wait is a measurement of the intended behaviour and is pinned so a change to it is a
deliberate one. The deletion is still a measurement, not a wish.
"""

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from keycloak.exceptions import KeycloakAuthenticationError, KeycloakConnectionError, KeycloakError
from opi.connectors.keycloak import KeycloakConnector
from opi.manager.keycloak_manager import KeycloakManager
from opi.runtime.startup import startup


def _recording_sleep() -> tuple[AsyncMock, list[float]]:
    delays: list[float] = []

    async def record(seconds: float) -> None:
        delays.append(seconds)

    return AsyncMock(side_effect=record), delays


async def test_an_unavailable_keycloak_is_retried():
    connector = object.__new__(KeycloakConnector)
    connector.admin = MagicMock()
    connector.admin.get_realm.side_effect = [
        KeycloakConnectionError("connection refused"),
        KeycloakConnectionError("connection refused"),
        None,
    ]
    sleep, delays = _recording_sleep()

    with (
        patch.object(startup, "create_keycloak_connector", new=AsyncMock(return_value=connector)),
        patch("asyncio.sleep", new=sleep),
    ):
        assert await startup.wait_for_keycloak_availability() is True

    assert len(delays) == 1, "two failed checks, one pause, then it answers"


async def test_a_real_401_from_the_connector_is_not_retried():
    """The probe goes through the connector itself, so a refused 401 must not be waited on."""
    connector = object.__new__(KeycloakConnector)
    connector.admin = MagicMock()
    connector.admin.get_realm.side_effect = KeycloakAuthenticationError("unauthorized", response_code=401)
    sleep, delays = _recording_sleep()

    with (
        patch.object(startup, "create_keycloak_connector", new=AsyncMock(return_value=connector)),
        patch("asyncio.sleep", new=sleep),
        pytest.raises(KeycloakError) as exc_info,
    ):
        await startup.wait_for_keycloak_availability()

    assert exc_info.value.response_code == 401, "the refused 401 comes back unchanged"
    assert delays == [], "a real 401 from the connector is not retried"


async def test_a_real_transport_failure_from_the_connector_is_retried():
    connector = object.__new__(KeycloakConnector)
    connector.admin = MagicMock()
    connector.admin.get_realm.side_effect = KeycloakConnectionError("connection refused")
    sleep, delays = _recording_sleep()

    with (
        patch.object(startup, "create_keycloak_connector", new=AsyncMock(return_value=connector)),
        patch("asyncio.sleep", new=sleep),
        pytest.raises(startup.KeycloakNotReadyError) as exc_info,
    ):
        await startup.wait_for_keycloak_availability()

    assert isinstance(exc_info.value.__cause__, KeycloakConnectionError)
    assert sum(delays) == 360.0, "a transport failure is retried until the budget is spent"


async def test_the_admin_password_fallback_answers_when_the_service_account_is_refused():
    """On a fresh cluster OPI's service account does not exist yet; the admin password answers."""
    connector = object.__new__(KeycloakConnector)
    connector.admin = MagicMock()
    connector.admin.get_realm.side_effect = [
        KeycloakAuthenticationError("unauthorized", response_code=401),
        None,
    ]
    sleep, delays = _recording_sleep()

    with (
        patch.object(startup, "create_keycloak_connector", new=AsyncMock(return_value=connector)),
        patch("asyncio.sleep", new=sleep),
    ):
        assert await startup.wait_for_keycloak_availability() is True

    assert delays == [], "a refused service account is not a retry: the admin fallback answers"


async def test_a_401_is_not_retried():
    unauthorized = httpx.HTTPStatusError(
        "unauthorized", request=httpx.Request("GET", "http://keycloak/"), response=httpx.Response(401)
    )
    sleep, delays = _recording_sleep()

    with (
        patch.object(startup, "create_keycloak_connector", new=AsyncMock(side_effect=unauthorized)),
        patch("asyncio.sleep", new=sleep),
        pytest.raises(httpx.HTTPStatusError) as exc_info,
    ):
        await startup.wait_for_keycloak_availability()

    assert exc_info.value is unauthorized, "the 401 comes back unchanged"
    assert delays == [], "a permanent 401 is not retried"


async def test_a_503_is_retried_until_the_budget_is_spent():
    unavailable = httpx.HTTPStatusError(
        "unavailable", request=httpx.Request("GET", "http://keycloak/"), response=httpx.Response(503)
    )
    sleep, delays = _recording_sleep()

    with (
        patch.object(startup, "create_keycloak_connector", new=AsyncMock(side_effect=unavailable)),
        patch("asyncio.sleep", new=sleep),
        pytest.raises(httpx.HTTPStatusError) as exc_info,
    ):
        await startup.wait_for_keycloak_availability()

    assert sum(delays) == 360.0
    assert exc_info.value is unavailable, "after the budget the last error comes back unchanged"


async def test_a_connect_error_is_retried_until_the_budget_is_spent():
    refused = httpx.ConnectError("connection refused")
    sleep, delays = _recording_sleep()

    with (
        patch.object(startup, "create_keycloak_connector", new=AsyncMock(side_effect=refused)),
        patch("asyncio.sleep", new=sleep),
        pytest.raises(httpx.ConnectError) as exc_info,
    ):
        await startup.wait_for_keycloak_availability()

    assert sum(delays) == 360.0
    assert exc_info.value is refused, "after the budget the last error comes back unchanged"


async def test_a_keycloak_error_with_a_401_is_not_retried():
    unauthorized = KeycloakError("unauthorized", response_code=401)
    sleep, delays = _recording_sleep()

    with (
        patch.object(startup, "create_keycloak_connector", new=AsyncMock(side_effect=unauthorized)),
        patch("asyncio.sleep", new=sleep),
        pytest.raises(KeycloakError) as exc_info,
    ):
        await startup.wait_for_keycloak_availability()

    assert exc_info.value is unauthorized
    assert delays == []


async def test_a_keycloak_error_with_a_403_is_not_retried():
    forbidden = KeycloakError("forbidden", response_code=403)
    sleep, delays = _recording_sleep()

    with (
        patch.object(startup, "create_keycloak_connector", new=AsyncMock(side_effect=forbidden)),
        patch("asyncio.sleep", new=sleep),
        pytest.raises(KeycloakError) as exc_info,
    ):
        await startup.wait_for_keycloak_availability()

    assert exc_info.value is forbidden
    assert delays == []


async def test_a_keycloak_error_on_the_connector_itself_is_retried():
    """Not every unavailability goes through connection_works: a raising connector is retried."""
    unavailable = KeycloakError("service unavailable", response_code=503)
    sleep, delays = _recording_sleep()

    with (
        patch.object(startup, "create_keycloak_connector", new=AsyncMock(side_effect=unavailable)),
        patch("asyncio.sleep", new=sleep),
        pytest.raises(KeycloakError) as exc_info,
    ):
        await startup.wait_for_keycloak_availability()

    assert sum(delays) == 360.0
    assert exc_info.value is unavailable


def _status_error(status_code: int) -> httpx.HTTPStatusError:
    return httpx.HTTPStatusError(
        f"status {status_code}",
        request=httpx.Request("GET", "http://keycloak/"),
        response=httpx.Response(status_code),
    )


@pytest.mark.parametrize(
    "error",
    [
        httpx.TimeoutException("timed out"),
        httpx.RemoteProtocolError("remote protocol error"),
        OSError("connection reset"),
        KeycloakError("no status code"),
        _status_error(408),
        _status_error(429),
    ],
    ids=["timeout", "remote-protocol-error", "os-error", "keycloak-without-status", "408", "429"],
)
async def test_a_transient_keycloak_failure_is_retried(error: BaseException) -> None:
    connector = MagicMock(connection_works=AsyncMock(return_value=True))
    sleep, delays = _recording_sleep()
    factory = AsyncMock(side_effect=[error, connector])

    with (
        patch.object(startup, "create_keycloak_connector", new=factory),
        patch("asyncio.sleep", new=sleep),
    ):
        assert await startup.wait_for_keycloak_availability() is True

    assert len(delays) == 1, "a failure that may clear up is retried once before it answers"


@pytest.mark.parametrize(
    "error",
    [
        _status_error(403),
        _status_error(404),
        KeycloakError("not found", response_code=404),
        ValueError("an unexpected failure"),
    ],
    ids=["http-403", "http-404", "keycloak-404", "unknown-exception"],
)
async def test_a_permanent_or_unknown_keycloak_failure_is_not_retried(error: BaseException) -> None:
    sleep, delays = _recording_sleep()

    with (
        patch.object(startup, "create_keycloak_connector", new=AsyncMock(side_effect=error)),
        patch("asyncio.sleep", new=sleep),
        pytest.raises(type(error)) as exc_info,
    ):
        await startup.wait_for_keycloak_availability()

    assert exc_info.value is error, "the failure comes back unchanged"
    assert delays == [], "a permanent or unknown failure is not retried"


def _manager_deleting_one_sso_component() -> tuple[KeycloakManager, dict[str, Any]]:
    project_manager = MagicMock(get_name=AsyncMock(return_value="demo"))
    manager = KeycloakManager(project_manager)
    manager._get_project_keycloak_config_for_cluster = AsyncMock(return_value=None)  # type: ignore[method-assign]
    manager._get_sso_components_for_deployment = AsyncMock(return_value=["component-1"])
    deployment = {"name": "deployment-1", "cluster": "odcn-production"}
    return manager, deployment


async def test_the_client_deletion_is_attempted_exactly_once():
    delete_client = AsyncMock(return_value=False)
    manager, deployment = _manager_deleting_one_sso_component()

    with (
        patch(
            "opi.manager.keycloak_manager.create_keycloak_connector",
            new=AsyncMock(return_value=MagicMock(delete_deployment_client=delete_client)),
        ),
        patch("asyncio.sleep", new=AsyncMock()),
    ):
        results = await manager.delete_resources_for_deployment({"name": "demo"}, deployment)

    assert delete_client.await_count == 1, "a False answer is not retried"
    assert results["operations"][0]["status"] == "not_found"
