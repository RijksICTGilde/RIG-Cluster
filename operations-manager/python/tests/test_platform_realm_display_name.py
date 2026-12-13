"""The platform realm takes its display name from the configuration on every start.

The bootstrap YAML only reaches a realm that does not exist yet, so an existing
rig-platform kept the name it was created with (RC-578).
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from keycloak.exceptions import KeycloakError
from opi.manager.bootstrap.keycloak_setup import KeycloakSetup
from opi.manager.bootstrap.keycloak_yaml_handler import KeycloakYamlHandler

PROJECT_BLUEPRINT = "sso-support.yaml"


def _setup_with_realm(realm: dict | None) -> tuple[KeycloakSetup, MagicMock]:
    keycloak = MagicMock()
    keycloak.get_realm = AsyncMock(return_value=realm)
    keycloak.update_realm_settings = AsyncMock()
    setup = KeycloakSetup()
    setup.keycloak = keycloak
    return setup, keycloak


def _settings_patch():
    return patch.multiple(
        "opi.manager.bootstrap.keycloak_setup.settings",
        KEYCLOAK_DEFAULT_REALM="rig-platform",
        KEYCLOAK_DEFAULT_REALM_DISPLAY_NAME="ZAD",
    )


async def test_an_existing_platform_realm_is_renamed() -> None:
    setup, keycloak = _setup_with_realm({"realm": "rig-platform", "displayName": "RIG Platform"})

    with _settings_patch():
        await setup.ensure_platform_realm_display_name()

    keycloak.update_realm_settings.assert_awaited_once_with("rig-platform", {"displayName": "ZAD"})


async def test_a_realm_that_already_carries_the_name_is_not_rewritten() -> None:
    """A write that changes nothing still lands in the admin event log on every start."""
    setup, keycloak = _setup_with_realm({"realm": "rig-platform", "displayName": "ZAD"})

    with _settings_patch():
        await setup.ensure_platform_realm_display_name()

    _, payload = keycloak.update_realm_settings.await_args.args
    assert payload == {}


async def test_a_missing_realm_is_not_written_to() -> None:
    setup, keycloak = _setup_with_realm(None)

    with _settings_patch():
        await setup.ensure_platform_realm_display_name()

    keycloak.update_realm_settings.assert_not_awaited()


@pytest.mark.parametrize("failing_call", ["get_realm", "update_realm_settings"])
async def test_a_keycloak_error_does_not_stop_the_bootstrap(failing_call: str) -> None:
    setup, keycloak = _setup_with_realm({"realm": "rig-platform", "displayName": "RIG Platform"})
    getattr(keycloak, failing_call).side_effect = KeycloakError("boom")

    with _settings_patch():
        await setup.ensure_platform_realm_display_name()


async def test_a_project_realm_keeps_its_own_display_name() -> None:
    """displayName is not a blueprint field, so a project realm is never renamed."""
    keycloak = MagicMock()
    keycloak.get_realm = AsyncMock(return_value={"realm": "demo", "displayName": "Chosen by the project"})
    keycloak.update_realm_settings = AsyncMock()
    keycloak.set_required_action_enabled = AsyncMock()
    keycloak.set_required_action_default = AsyncMock()
    keycloak.remove_default_role = AsyncMock()
    handler = KeycloakYamlHandler(keycloak)
    blueprint = f"opi/configs/keycloak/{PROJECT_BLUEPRINT}"

    await handler.ensure_realm_self_service(blueprint, {"project_realm_name": "demo", "project_display_name": "Demo"})

    for call in keycloak.update_realm_settings.await_args_list:
        assert "displayName" not in call.args[1]


async def test_the_bootstrap_runs_the_step_after_the_yaml() -> None:
    """The step belongs in setup_all, after the bootstrap YAML, or it never runs."""
    setup = KeycloakSetup()
    order: list[str] = []

    with (
        patch.object(KeycloakSetup, "ensure_master_admin_service_account", new=AsyncMock()),
        patch.object(KeycloakSetup, "ensure_otp_master_admin", new=AsyncMock()),
        patch.object(KeycloakSetup, "ensure_master_realm_hardening", new=AsyncMock()),
        patch.object(KeycloakSetup, "ensure_master_otp", new=AsyncMock()),
        patch.object(
            KeycloakSetup,
            "ensure_platform_realm_display_name",
            new=AsyncMock(side_effect=lambda: order.append("display-name")),
        ),
        patch.object(KeycloakSetup, "setup_operations_realm", new=AsyncMock()),
        patch.object(KeycloakSetup, "setup_operations_client", new=AsyncMock(return_value=True)),
        patch("opi.manager.bootstrap.keycloak_setup.create_keycloak_connector", new=AsyncMock()),
        patch("opi.manager.bootstrap.keycloak_setup.KubectlConnector", MagicMock()),
        patch.object(
            KeycloakYamlHandler, "execute_config", new=AsyncMock(side_effect=lambda *_: order.append("bootstrap-yaml"))
        ),
    ):
        assert await setup.setup_all() is True

    assert order == ["bootstrap-yaml", "display-name"]
