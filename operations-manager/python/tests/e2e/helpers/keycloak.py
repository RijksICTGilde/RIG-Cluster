"""Admin access to the sandbox Keycloak, for tests that assert realm state."""

from __future__ import annotations

import os

import httpx
import pytest

#: Where the sandbox Keycloak runs; the certificate is self-signed, so verification is off.
DEFAULT_URL = "https://keycloak.sandbox.rijksapp.dev"
TIMEOUT = 60.0


def base_url() -> str:
    return os.environ.get("E2E_KEYCLOAK_URL", DEFAULT_URL)


def admin_token(keycloak_url: str) -> str:
    """A master-realm admin token, or a skip when the credentials are not in the environment."""
    admin = os.environ.get("KEYCLOAK_ADMIN", "")
    password = os.environ.get("KEYCLOAK_ADMIN_PASSWORD", "")
    if not admin or not password:
        pytest.skip('KEYCLOAK_ADMIN/KEYCLOAK_ADMIN_PASSWORD not set; run `eval "$(sandbox-gegevens --env)"`')
    with httpx.Client(verify=False, timeout=TIMEOUT) as client:  # noqa: S501 - sandbox certificate
        answer = client.post(
            f"{keycloak_url}/realms/master/protocol/openid-connect/token",
            data={"client_id": "admin-cli", "username": admin, "password": password, "grant_type": "password"},
        )
    answer.raise_for_status()
    return str(answer.json()["access_token"])


def realm(keycloak_url: str, realm_name: str) -> dict:
    """The realm representation as the admin API returns it."""
    headers = {"Authorization": f"Bearer {admin_token(keycloak_url)}"}
    with httpx.Client(verify=False, timeout=TIMEOUT) as client:  # noqa: S501 - sandbox certificate
        answer = client.get(f"{keycloak_url}/admin/realms/{realm_name}", headers=headers)
    answer.raise_for_status()
    return dict(answer.json())
