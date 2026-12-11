"""The ``/privacy`` page: PRIVACY.md as HTML, reachable without signing in."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fastapi.testclient import TestClient


def test_privacy_is_reachable_without_session(test_client: TestClient) -> None:
    response = test_client.get("/privacy")

    assert response.status_code == 200, response.text
    assert "Wat we vastleggen" in response.text


def test_route_has_no_sso_requirement() -> None:
    from opi.web.router import privacy_statement

    assert getattr(privacy_statement, "_requires_sso", False) is False


def test_menu_links_to_privacy(test_client: TestClient) -> None:
    response = test_client.get("/introductie")

    assert 'href="/privacy"' in response.text
