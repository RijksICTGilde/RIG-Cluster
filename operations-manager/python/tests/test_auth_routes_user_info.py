"""Tests for the /auth/user endpoint handler."""

import logging
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from opi.api.auth_routes import get_current_user_info


def _request(session_user: dict | None) -> MagicMock:
    request = MagicMock()
    request.session.get.return_value = session_user
    return request


class TestGetCurrentUserInfo:
    async def test_returns_the_session_user(self) -> None:
        user = {"email": "user@example.com"}
        assert await get_current_user_info(_request(user)) == user

    async def test_raises_401_without_a_session_user(self) -> None:
        with pytest.raises(HTTPException) as exc:
            await get_current_user_info(_request(None))
        assert exc.value.status_code == 401

    async def test_logs_no_email(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.DEBUG, logger="opi.api.auth_routes"):
            await get_current_user_info(_request({"email": "user@example.com"}))
        assert all("@" not in record.getMessage() for record in caplog.records)
