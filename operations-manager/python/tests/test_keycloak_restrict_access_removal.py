"""Switching restrict-access off has to leave the realm as if the gate never ran.

THE FINDING (24 November 2026, #198)

``_apply_access_restriction`` only ever ran under ``enabled: true``. Setting the flag to
false, or dropping the ``restrict-access`` block, therefore did nothing at all: the run
reported success and the gate stayed where it was. Measured on funda-xeq, where the browser
overrides were already empty but the IdP ``rig-platform-oidc`` still pointed at
``post-broker-restricted-funda-xeq-dev``, so every SSO user without the role was refused.

The role itself is deliberately left behind; see ``_remove_access_restriction``.
"""

from contextlib import ExitStack
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.connectors.keycloak import (
    POST_BROKER_RESTRICTED_PREFIX,
    KeycloakConnector,
    post_broker_restricted_flow_alias,
    role_gate_flow_alias,
)
from opi.manager.keycloak_manager import KeycloakManager
from opi.services.secrets import KeycloakSecret
from tests.test_credential_rotation import _patch_sso, _sso_manager

CLIENT = "proj-app"
GATE = role_gate_flow_alias(CLIENT)
POST_BROKER = post_broker_restricted_flow_alias(CLIENT)


def _connector(*, bound_alias: str | None = None, idp_flow: str | None = None) -> tuple[KeycloakConnector, MagicMock]:
    """A connector over a mocked admin API, with one client and one identity provider."""
    admin = MagicMock()
    flows = [{"id": "gate-id", "alias": GATE}, {"id": "other-id", "alias": "browser"}]
    admin.get_authentication_flows.return_value = flows
    admin.get_client_id.return_value = "client-uuid"
    bound = next((f["id"] for f in flows if f["alias"] == bound_alias), None) if bound_alias else None
    admin.get_client.return_value = {"id": "client-uuid", "authenticationFlowBindingOverrides": {"browser": bound}}
    admin.get_idp.return_value = {"alias": "rig-platform-oidc", "postBrokerLoginFlowAlias": idp_flow}

    connector = KeycloakConnector.__new__(KeycloakConnector)
    connector.admin = admin  # type: ignore[assignment]
    return connector, admin


@pytest.mark.asyncio
async def test_the_override_is_sent_as_an_empty_value() -> None:
    """Keycloak keeps an override when the key is missing; an empty value removes it."""
    connector, admin = _connector(bound_alias=GATE)

    assert await connector.clear_client_browser_flow_override(
        realm_name="realm-a", client_id=CLIENT, only_if_alias=GATE
    )

    payload = admin.update_client.call_args.kwargs["payload"]
    assert payload == {"authenticationFlowBindingOverrides": {"browser": ""}}


@pytest.mark.asyncio
async def test_an_override_naming_another_flow_stays() -> None:
    """Someone else put it there, so clearing it would destroy a state we never made."""
    connector, admin = _connector(bound_alias="browser")

    assert not await connector.clear_client_browser_flow_override(
        realm_name="realm-a", client_id=CLIENT, only_if_alias=GATE
    )

    admin.update_client.assert_not_called()


@pytest.mark.asyncio
async def test_nothing_is_written_without_an_override() -> None:
    connector, admin = _connector()

    assert not await connector.clear_client_browser_flow_override(
        realm_name="realm-a", client_id=CLIENT, only_if_alias=GATE
    )

    admin.update_client.assert_not_called()


@pytest.mark.asyncio
async def test_a_missing_client_is_not_a_fault() -> None:
    connector, admin = _connector(bound_alias=GATE)
    admin.get_client_id.return_value = None

    assert not await connector.clear_client_browser_flow_override(
        realm_name="realm-a", client_id=f"{CLIENT}-public", only_if_alias=GATE
    )

    admin.update_client.assert_not_called()


@pytest.mark.asyncio
async def test_the_idp_binding_is_emptied() -> None:
    """This is the state that locked funda-xeq out."""
    connector, admin = _connector(idp_flow=POST_BROKER)

    assert await connector.clear_identity_provider_post_broker_login_flow(
        realm_name="realm-a", provider_alias="rig-platform-oidc", only_if_prefix=POST_BROKER_RESTRICTED_PREFIX
    )

    assert admin.update_idp.call_args.kwargs["payload"]["postBrokerLoginFlowAlias"] == ""


@pytest.mark.asyncio
async def test_an_idp_binding_to_another_flow_stays() -> None:
    connector, admin = _connector(idp_flow="first broker login")

    assert not await connector.clear_identity_provider_post_broker_login_flow(
        realm_name="realm-a", provider_alias="rig-platform-oidc", only_if_prefix=POST_BROKER_RESTRICTED_PREFIX
    )

    admin.update_idp.assert_not_called()


def _manager_connector(*, gated: bool = True) -> AsyncMock:
    """A manager-level connector mock: every clearing step reports what it found."""
    keycloak = AsyncMock()
    keycloak.get_identity_providers.return_value = [{"alias": "rig-platform-oidc"}]
    keycloak.clear_client_browser_flow_override.return_value = gated
    keycloak.clear_identity_provider_post_broker_login_flow.return_value = gated
    keycloak.delete_authentication_flow_by_alias.return_value = gated
    return keycloak


async def _remove(keycloak: AsyncMock) -> None:
    await KeycloakManager(project_manager=AsyncMock())._remove_access_restriction(
        keycloak=keycloak, realm_name="realm-a", client_id=CLIENT
    )


@pytest.mark.asyncio
async def test_removal_covers_both_clients_the_idp_and_both_flows() -> None:
    keycloak = _manager_connector()

    await _remove(keycloak)

    clients = [c.kwargs["client_id"] for c in keycloak.clear_client_browser_flow_override.call_args_list]
    assert clients == [CLIENT, f"{CLIENT}-public"]
    for call in keycloak.clear_client_browser_flow_override.call_args_list:
        assert call.kwargs["only_if_alias"] == GATE
    keycloak.clear_identity_provider_post_broker_login_flow.assert_awaited_once_with(
        realm_name="realm-a", provider_alias="rig-platform-oidc", only_if_prefix=POST_BROKER_RESTRICTED_PREFIX
    )
    flows = [c.kwargs["flow_alias"] for c in keycloak.delete_authentication_flow_by_alias.call_args_list]
    assert flows == [GATE, POST_BROKER]


@pytest.mark.asyncio
async def test_removal_leaves_the_role_in_place() -> None:
    """It can be assigned to users, and switching back on should find those assignments."""
    keycloak = _manager_connector()

    await _remove(keycloak)

    keycloak.delete_realm_role.assert_not_called()
    keycloak.delete_client_role.assert_not_called()


@pytest.mark.asyncio
async def test_a_second_round_writes_nothing() -> None:
    """Idempotent: after the first round there is nothing left to find, so nothing to do."""
    keycloak = _manager_connector(gated=False)

    await _remove(keycloak)

    keycloak.clear_client_browser_flow_override.assert_awaited()
    assert keycloak.mock_calls, "without any call this test measures nothing"


def _config(restrict_access: dict[str, Any] | None) -> dict[str, Any]:
    config: dict[str, Any] = {"template": "sso-support"}
    if restrict_access is not None:
        config["restrict_access"] = restrict_access
    return config


async def _run_sso_branch(*, existing_secret: Any, restrict_access: dict[str, Any] | None) -> tuple[Any, Any]:
    """Run the client branch of the SSO setup and report which of the two steps ran."""
    manager = _sso_manager(existing_secret)
    keycloak = SimpleNamespace(
        create_deployment_client=AsyncMock(
            return_value={"client_id": CLIENT, "client_secret": "secret", "public_client_id": f"{CLIENT}-public"}
        ),
    )

    with ExitStack() as stack:
        _patch_sso(stack, keycloak, support_http=True)
        apply_step = stack.enter_context(patch.object(KeycloakManager, "_apply_access_restriction", AsyncMock()))
        remove_step = stack.enter_context(patch.object(KeycloakManager, "_remove_access_restriction", AsyncMock()))
        await manager._setup_sso_rijk_integration(
            project_name="proj",
            deployment_name="app",
            ingress_hosts=["web.example.org"],
            cluster="local",
            config=_config(restrict_access),
            rotate_client_secret=False,
        )

    return apply_step, remove_step


_EXISTING = KeycloakSecret(
    client_id=CLIENT,
    client_secret="secret",
    public_client_id=f"{CLIENT}-public",
    discovery_url="https://kc/realms/proj-realm/.well-known/openid-configuration",
    base_url="https://kc",
    realm="proj-realm",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_secret", [None, _EXISTING], ids=["new client", "existing credentials"])
@pytest.mark.parametrize(
    "restrict_access",
    [{"enabled": False, "realm_role": "allowed-user"}, None],
    ids=["disabled", "no block at all"],
)
async def test_switching_off_removes_the_gate(existing_secret: Any, restrict_access: dict[str, Any] | None) -> None:
    """Both branches of the SSO setup, and both ways of saying the gate should be gone."""
    apply_step, remove_step = await _run_sso_branch(existing_secret=existing_secret, restrict_access=restrict_access)

    apply_step.assert_not_awaited()
    assert remove_step.await_args.kwargs["client_id"] == CLIENT


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_secret", [None, _EXISTING], ids=["new client", "existing credentials"])
async def test_switching_on_leaves_the_removal_alone(existing_secret: Any) -> None:
    apply_step, remove_step = await _run_sso_branch(
        existing_secret=existing_secret, restrict_access={"enabled": True, "realm_role": "allowed-user"}
    )

    assert apply_step.await_args.kwargs["client_id"] == CLIENT
    remove_step.assert_not_awaited()
