"""Tests for opi.http.auth.session_guard.get_user and valid_session_user."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

from opi.http.auth.session_guard import get_user, valid_session_user

if TYPE_CHECKING:
    import pytest


def _request(session: dict | None) -> MagicMock:
    request = MagicMock(spec=["session"] if session is not None else [])
    if session is not None:
        request.session = session
    return request


def _logged_in_user(email: str = "user@example.com") -> dict:
    return {"email": email, "login_at": time.time()}


class TestGetUser:
    def test_returns_the_user_from_a_valid_session(self) -> None:
        user = _logged_in_user()
        with patch("opi.http.auth.session_guard.get_user_service") as get_service:
            get_service.return_value.are_sessions_revoked.return_value = False
            assert get_user(_request({"user": user})) == user

    def test_returns_none_without_a_session_attribute(self) -> None:
        assert get_user(_request(None)) is None

    def test_returns_none_without_a_user_in_the_session(self) -> None:
        assert get_user(_request({})) is None

    def test_a_valid_session_logs_no_email(self, caplog: pytest.LogCaptureFixture) -> None:
        with (
            patch("opi.http.auth.session_guard.get_user_service") as get_service,
            caplog.at_level(logging.DEBUG, logger="opi.http.auth.session_guard"),
        ):
            get_service.return_value.are_sessions_revoked.return_value = False
            get_user(_request({"user": _logged_in_user()}))
        assert all("@" not in record.getMessage() for record in caplog.records)

    def test_missing_session_attribute_logs_without_an_email(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.DEBUG, logger="opi.http.auth.session_guard"):
            get_user(_request(None))
        assert caplog.records
        assert all("@" not in record.getMessage() for record in caplog.records)

    def test_missing_user_in_session_logs_without_an_email(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.DEBUG, logger="opi.http.auth.session_guard"):
            get_user(_request({}))
        assert caplog.records
        assert all("@" not in record.getMessage() for record in caplog.records)


class TestValidSessionUser:
    def test_a_session_without_login_at_is_refused(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.INFO, logger="opi.http.auth.session_guard"):
            result = valid_session_user({"user": {"email": "user@example.com"}})
        assert result is None
        assert any("Sessie geweigerd" in record.getMessage() for record in caplog.records)
