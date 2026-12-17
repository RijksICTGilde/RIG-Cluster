"""The notice after an admin action comes from ``opi.http.flash``, not the querystring (RC-529).

``/admin/users`` and ``/admin/platform`` read the notice with ``pop_notice``: it is there
once, and a refresh of the page does not show it again.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from opi.http.flash import Notice, flash
from opi.web import router_user_admin
from opi.web.router_platform_admin import PATH as PLATFORM_PATH

ADMIN = "beheerder@rijksoverheid.nl"


def _request(*, notice: Notice | None, path: str, endpoint: Any) -> Any:
    request = SimpleNamespace(
        state=SimpleNamespace(user={"email": ADMIN}, csrf_token="t"),
        session={},
        headers={},
        method="GET",
        scope={"endpoint": endpoint},
        url=SimpleNamespace(path=path, query=""),
    )
    if notice is not None:
        flash(request, notice)
    return request


def _user_service() -> Any:
    service = MagicMock()
    service.is_platform_admin.side_effect = lambda email: email == ADMIN
    return service


async def test_the_list_shows_the_notice_once() -> None:
    request = _request(notice=Notice.USER_DELETED, path="/admin/users", endpoint=router_user_admin.list_users)
    admin_service = MagicMock(list_users=AsyncMock(return_value=[]))

    with (
        patch("opi.services.user_service.get_user_service", return_value=_user_service()),
        patch.object(router_user_admin, "_get_service", return_value=admin_service),
        patch("opi.http.render.lotc_switch.render", return_value="rendered") as render,
        patch("opi.http.render.lotc_switch.build_lotc_admin", return_value={}),
    ):
        first = await router_user_admin.list_users(request)
        second = await router_user_admin.list_users(request)

    assert first == "rendered"
    assert render.call_args_list[0].kwargs["context"]["success_message"] == "Gebruiker verwijderd"
    assert second == "rendered"
    assert render.call_args_list[1].kwargs["context"]["success_message"] is None


async def test_the_list_without_a_notice_shows_nothing() -> None:
    request = _request(notice=None, path="/admin/users", endpoint=router_user_admin.list_users)
    admin_service = MagicMock(list_users=AsyncMock(return_value=[]))

    with (
        patch("opi.services.user_service.get_user_service", return_value=_user_service()),
        patch.object(router_user_admin, "_get_service", return_value=admin_service),
        patch("opi.http.render.lotc_switch.render", return_value="rendered") as render,
        patch("opi.http.render.lotc_switch.build_lotc_admin", return_value={}),
    ):
        await router_user_admin.list_users(request)

    assert render.call_args.kwargs["context"]["success_message"] is None


async def test_the_outage_page_shows_the_notice_once() -> None:
    from opi.web import router_platform_admin

    request = _request(notice=Notice.SSO_OUTAGE_ON, path=PLATFORM_PATH, endpoint=router_platform_admin.platform_actions)
    status = SimpleNamespace(browser_flow="iets", outage_active=True, recognised=True)
    keycloak = MagicMock(get_realm=AsyncMock(return_value={"browserFlow": "iets"}))

    with (
        patch("opi.services.user_service.get_user_service", return_value=_user_service()),
        patch("opi.services.sso_outage.create_keycloak_connector", AsyncMock(return_value=keycloak)),
        patch("opi.services.sso_outage.read_status", AsyncMock(return_value=status)),
        patch("opi.http.render.lotc_switch.render", return_value="rendered") as render,
        patch("opi.http.render.lotc_switch.build_lotc_admin", return_value={}),
    ):
        first = await router_platform_admin.platform_actions(request)
        second = await router_platform_admin.platform_actions(request)

    assert first == "rendered"
    assert (
        render.call_args_list[0].kwargs["context"]["success_message"] == "Storingsstand aan: inloggen via e-mail kan nu"
    )
    assert second == "rendered"
    assert render.call_args_list[1].kwargs["context"]["success_message"] is None
