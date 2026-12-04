"""The reachability check in the redirect flow of the platform realm.

The check only helps when it runs before the redirector, and an existing flow has the
redirector right after the cookie. The authenticator itself is covered by the Java tests of
``images/keycloak-zad/extensions/custom-mapper/``.
"""

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml
from opi.connectors.keycloak import IDP_REACHABILITY_AUTHENTICATOR, SSO_REDIRECT_BROWSER_FLOW, KeycloakConnector
from opi.manager.bootstrap import keycloak_yaml_handler as handler_module
from opi.manager.bootstrap.keycloak_yaml_handler import KeycloakYamlHandler
from tests.test_keycloak_auto_link_flow import FakeAdmin

FLOW = SSO_REDIRECT_BROWSER_FLOW
BLUEPRINTS = Path(handler_module.__file__).parent.parent.parent / "configs" / "keycloak"


class _Admin(FakeAdmin):
    def __init__(self, providers: list[str]) -> None:
        super().__init__()
        self.providers = providers
        self.updates = 0

    def get_authenticator_providers(self) -> list[dict[str, Any]]:
        return [{"id": provider} for provider in self.providers]

    def update_authentication_flow_executions(self, payload: dict[str, Any], flow_alias: str) -> None:
        self.updates += 1
        super().update_authentication_flow_executions(payload, flow_alias)


def _existing_flow(admin: _Admin) -> None:
    """The flow as it stands in production: Keycloak gave the redirector the cookie's priority plus one."""
    admin.create_authentication_flow({"alias": FLOW})
    for provider in ("auth-cookie", "identity-provider-redirector"):
        admin.create_authentication_flow_execution({"provider": provider}, FLOW)
        step = admin.flows[FLOW][-1]
        step["requirement"] = "ALTERNATIVE"


def _connector(providers: list[str]) -> tuple[KeycloakConnector, _Admin]:
    connector = KeycloakConnector.__new__(KeycloakConnector)
    admin = _Admin(providers)
    connector.admin = admin  # type: ignore[assignment]
    _existing_flow(admin)
    return connector, admin


def _order(admin: _Admin) -> list[tuple[str | None, str]]:
    return [(e["providerId"], e["requirement"]) for e in admin.get_authentication_flow_executions(FLOW)]


@pytest.mark.asyncio
async def test_the_check_lands_between_the_cookie_and_the_redirector() -> None:
    connector, admin = _connector(["auth-cookie", "identity-provider-redirector", IDP_REACHABILITY_AUTHENTICATOR])

    assert await connector.ensure_idp_reachability_check("rig-platform", FLOW) is True

    assert _order(admin) == [
        ("auth-cookie", "ALTERNATIVE"),
        (IDP_REACHABILITY_AUTHENTICATOR, "ALTERNATIVE"),
        ("identity-provider-redirector", "ALTERNATIVE"),
    ]


@pytest.mark.asyncio
async def test_a_second_run_changes_nothing() -> None:
    connector, admin = _connector([IDP_REACHABILITY_AUTHENTICATOR])
    await connector.ensure_idp_reachability_check("rig-platform", FLOW)
    before, updates = _order(admin), admin.updates

    await connector.ensure_idp_reachability_check("rig-platform", FLOW)

    assert _order(admin) == before
    assert admin.updates == updates


@pytest.mark.asyncio
async def test_a_keycloak_without_the_authenticator_keeps_its_flow() -> None:
    connector, admin = _connector(["auth-cookie", "identity-provider-redirector"])
    before = _order(admin)

    assert await connector.ensure_idp_reachability_check("rig-platform", FLOW) is False

    assert _order(admin) == before


@pytest.mark.parametrize("blueprint", ["bootstrap.yaml", "bootstrap-sandbox.yaml", "bootstrap-local.yaml"])
def test_every_platform_blueprint_asks_for_the_check(blueprint: str) -> None:
    flows = yaml.safe_load((BLUEPRINTS / blueprint).read_text())["authenticationFlows"]

    redirect = next(flow for flow in flows if flow["alias"] == FLOW)

    assert redirect["idpReachabilityCheck"] is True


@pytest.mark.asyncio
async def test_a_project_realm_blueprint_gets_no_check() -> None:
    """Its identity provider is our own rig-platform; checking that adds nothing."""
    keycloak = MagicMock()
    keycloak.get_realm = AsyncMock(return_value={"browserFlow": "browser"})
    keycloak.configure_sso_redirect_flow = AsyncMock()
    keycloak.ensure_idp_reachability_check = AsyncMock()

    await KeycloakYamlHandler(keycloak).ensure_authentication_flows(
        BLUEPRINTS / "sso-only.yaml", {"realm_name": "rig-demo", "project_realm_name": "rig-demo"}
    )

    keycloak.configure_sso_redirect_flow.assert_awaited()
    keycloak.ensure_idp_reachability_check.assert_not_awaited()
