"""Live sandbox: the platform realm carries the display name from the configuration (RC-578).

The bootstrap YAML only reaches a realm that does not exist yet, so a rig-platform made
before the name changed kept its old one until OPI started setting it on every start.
"""

from __future__ import annotations

from typing import Any

import pytest
from opi.core.config import settings
from tests.e2e.helpers import keycloak

pytestmark = [pytest.mark.e2e, pytest.mark.sandbox]


def test_the_platform_realm_shows_the_configured_display_name(sandbox_url: str) -> None:
    assert sandbox_url, "no sandbox to measure against"
    stored = keycloak.realm(keycloak.base_url(), settings.KEYCLOAK_DEFAULT_REALM)

    assert stored["displayName"] == settings.KEYCLOAK_DEFAULT_REALM_DISPLAY_NAME
    # The write is partial, so the outage flow and the themes stay where the bootstrap put them.
    assert stored["browserFlow"]
    assert stored["loginTheme"]


def test_a_keycloak_page_of_the_platform_realm_shows_the_name(sandbox_page: Any) -> None:
    """The realm name is on screen: the outage screen, the magic-link mail and these pages.

    The realm's own error page is the one that renders without a redirect to SSO Rijk: a
    reset-credentials link without a session lands there, in the realm's theme.
    """
    page = sandbox_page
    page.goto(f"{keycloak.base_url()}/realms/{settings.KEYCLOAK_DEFAULT_REALM}/login-actions/reset-credentials")

    assert settings.KEYCLOAK_DEFAULT_REALM_DISPLAY_NAME in page.title()
