"""The one-time confirmation held in the session (``opi.http.flash``).

The session must only ever carry the enum value, never free text, so a forged value in the
session (or none at all) has to come back as nothing rather than raise.
"""

from __future__ import annotations

from typing import Any

import pytest
from opi.http.flash import Notice, flash, pop_notice


def _request(session: dict[str, Any] | None = None) -> Any:
    class _Request:
        def __init__(self, session: dict[str, Any]) -> None:
            self.session = session

    return _Request(session if session is not None else {})


@pytest.mark.parametrize("notice", list(Notice))
def test_every_notice_has_text(notice: Notice) -> None:
    assert notice.text


def test_flash_puts_the_bare_value_in_the_session() -> None:
    request = _request()

    flash(request, Notice.USER_CREATED)

    assert request.session == {"notice": "user-created"}


def test_pop_notice_returns_the_flashed_notice() -> None:
    request = _request()
    flash(request, Notice.SSO_OUTAGE_ON)

    assert pop_notice(request) == Notice.SSO_OUTAGE_ON


def test_pop_notice_is_one_time() -> None:
    """A refresh of the page may not show the confirmation a second time."""
    request = _request()
    flash(request, Notice.USER_DELETED)

    pop_notice(request)

    assert pop_notice(request) is None
    assert "notice" not in request.session


def test_pop_notice_without_a_flash_is_none() -> None:
    assert pop_notice(_request()) is None


def test_pop_notice_on_an_unknown_value_is_none_and_clears_it() -> None:
    """A forged or stale session value may not surface as text, and may not come back twice."""
    request = _request({"notice": "something-else-entirely"})

    assert pop_notice(request) is None
    assert "notice" not in request.session
