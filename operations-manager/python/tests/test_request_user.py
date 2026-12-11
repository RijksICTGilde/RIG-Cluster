"""Tests for opi.core.request_user.get_current_user."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

from opi.core.request_user import get_current_user

if TYPE_CHECKING:
    import pytest


def _request(user: dict | None) -> MagicMock:
    request = MagicMock()
    request.state = SimpleNamespace(user=user)
    return request


class TestGetCurrentUser:
    def test_returns_the_user_from_request_state(self) -> None:
        user = {"email": "user@example.com"}
        assert get_current_user(_request(user)) == user

    def test_returns_none_without_a_user(self) -> None:
        assert get_current_user(_request(None)) is None

    def test_a_found_user_logs_no_email(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.DEBUG, logger="opi.core.request_user"):
            get_current_user(_request({"email": "user@example.com"}))
        assert all("@" not in record.getMessage() for record in caplog.records)

    def test_no_user_logs_without_an_email(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.DEBUG, logger="opi.core.request_user"):
            get_current_user(_request(None))
        assert caplog.records
        assert all("@" not in record.getMessage() for record in caplog.records)
