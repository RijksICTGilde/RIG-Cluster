"""Tests for KeycloakConnector.get_user_by_email: a plain lookup, no e-mail in its log."""

import logging
from unittest.mock import MagicMock

import pytest
from opi.connectors.keycloak import KeycloakConnector


def _connector(users: list[dict]) -> KeycloakConnector:
    connector = KeycloakConnector.__new__(KeycloakConnector)
    connector.admin = MagicMock()
    connector.admin.get_users = MagicMock(return_value=users)
    return connector


@pytest.mark.asyncio
async def test_a_found_user_is_returned(caplog: pytest.LogCaptureFixture) -> None:
    user = {"id": "u1", "email": "user@example.com"}
    connector = _connector([user])

    with caplog.at_level(logging.DEBUG, logger="opi.connectors.keycloak"):
        result = await connector.get_user_by_email("rig-platform", "user@example.com")

    assert result == user
    assert all("@" not in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_a_missing_user_logs_without_an_email(caplog: pytest.LogCaptureFixture) -> None:
    connector = _connector([])

    with caplog.at_level(logging.DEBUG, logger="opi.connectors.keycloak"):
        result = await connector.get_user_by_email("rig-platform", "user@example.com")

    assert result is None
    assert caplog.records
    assert all("@" not in record.getMessage() for record in caplog.records)
