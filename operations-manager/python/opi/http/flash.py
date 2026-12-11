"""One-time confirmations for the next page, held in the server-side session.

A message on a page is always text from the code, never from the URL: querystring text can be
forged by anyone (content spoofing) and stays in the address bar and logs. The session holds
only the code; the Dutch text belongs to the enum member here.
"""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fastapi import Request

_SESSION_KEY = "notice"


class Notice(StrEnum):
    """The confirmations a route can leave behind for the page that follows."""

    USER_CREATED = "user-created"
    USER_UPDATED = "user-updated"
    USER_SESSIONS_REVOKED = "user-sessions-revoked"
    USER_DELETED = "user-deleted"
    USER_OTP_RESET = "user-otp-reset"
    SSO_OUTAGE_ON = "sso-outage-on"
    SSO_OUTAGE_OFF = "sso-outage-off"

    @property
    def text(self) -> str:
        return _TEXTS[self]


_TEXTS: dict[Notice, str] = {
    Notice.USER_CREATED: "Gebruiker aangemaakt",
    Notice.USER_UPDATED: "Gebruiker bijgewerkt",
    Notice.USER_SESSIONS_REVOKED: "Sessies beëindigd",
    Notice.USER_DELETED: "Gebruiker verwijderd",
    Notice.USER_OTP_RESET: "Tweede factor gereset",
    Notice.SSO_OUTAGE_ON: "Storingsstand aan: inloggen via e-mail kan nu",
    Notice.SSO_OUTAGE_OFF: "Storingsstand uit",
}


def flash(request: Request, notice: Notice) -> None:
    """Leave a confirmation for the next page this session asks for."""
    request.session[_SESSION_KEY] = notice.value


def pop_notice(request: Request) -> Notice | None:
    """Take the confirmation out of the session; an absent or unknown value shows nothing."""
    try:
        return Notice(request.session.pop(_SESSION_KEY, None))
    except ValueError:
        return None
