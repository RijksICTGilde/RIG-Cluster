"""The platform side of a service is installed at startup, with no project (RC-556).

Measured on a sandbox without a vault project: OpenBao answered a 503 because the Secret
of its authorization wall did not exist, and the only thing that created that Secret was
the project path. The vault therefore stood half installed until somebody happened to
process a project that used it.

These tests hold what replaced that: ``ActionEvent.PLATFORM_STARTUP`` fires once per boot
for the cluster this OPI manages, the vault installs its human side from there, a cluster
without an OpenBao gets nothing, a dependency that is not up yet is retried instead of
read as "nothing to do", and the generic runner names no service.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from opi.runtime.startup import startup
from opi.services import platform_startup
from opi.services.catalog.base import PlatformStartupContext
from opi.services.platform_startup import run_platform_startup_hooks
from opi.services.registry import listeners
from opi.services.services_enums import ActionEvent, HookLevel, ServiceType

CLUSTER = "sandboxed-local"  # the only test cluster with an openbao block configured
CLUSTER_WITHOUT_OPENBAO = "local"
DISCOVERY_URL = "https://keycloak.test/realms/operations-manager/.well-known/openid-configuration"


def _keycloak() -> AsyncMock:
    keycloak = AsyncMock()
    keycloak.create_oidc_client = AsyncMock(return_value={"clientId": "c", "secret": "s"})
    return keycloak


class TestTheEventIsWiredUp:
    def test_the_vault_listens_to_the_startup_event(self) -> None:
        assert ServiceType.VAULT in {service.service_type for service in listeners(ActionEvent.PLATFORM_STARTUP)}

    def test_the_event_fires_for_a_cluster_and_not_for_a_project(self) -> None:
        assert ActionEvent.PLATFORM_STARTUP.level is HookLevel.CLUSTER

    def test_the_startup_fires_the_hook_for_the_cluster_it_manages(self) -> None:
        """The boot calls the generic runner; the hook is not something a developer has to
        remember to call from a service's own code."""
        source = inspect.getsource(startup.run_startup_tasks)
        assert "run_platform_startup_hooks(settings.CLUSTER_MANAGER)" in source

    def test_the_generic_side_names_no_service(self) -> None:
        """The grep from the main plan: the generic runner and the boot never name the
        vault, OpenBao or a realm, so the next service that needs a platform side costs no
        line there. Measured on the code with the docstrings removed, since the docstrings
        are allowed to tell which report this came from."""
        tree = ast.parse(Path(platform_startup.__file__).read_text())
        for node in ast.walk(tree):
            if isinstance(
                node, ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
            ) and ast.get_docstring(node):
                node.body = node.body[1:]
        runner_code = ast.unparse(tree).lower()
        boot = Path(startup.__file__).read_text().lower()
        for name in ("vault", "openbao", "realm"):
            assert name not in runner_code, f"the runner names {name}"
        for name in ("vault", "openbao"):
            assert name not in boot, f"the boot names {name}"


class TestTheVaultInstallsItsHumanSide:
    async def test_without_any_project_the_clients_and_the_wall_secret_are_created(self) -> None:
        keycloak = _keycloak()
        connector = AsyncMock()
        write_wall_secret = AsyncMock()

        with (
            patch("opi.manager.vault_manager.settings.CLUSTER_MANAGER", CLUSTER),
            patch("opi.manager.vault_manager.settings.OIDC_DISCOVERY_URL", DISCOVERY_URL),
            patch("opi.manager.vault_manager.create_keycloak_connector", AsyncMock(return_value=keycloak)),
            patch("opi.manager.vault_manager.vault_connector", lambda: connector),
            patch("opi.manager.vault_manager._write_wall_secret", write_wall_secret),
            patch("opi.manager.vault_manager._write_wall_signin_configmap", AsyncMock()) as write_signin_configmap,
            patch("opi.manager.vault_manager._remove_clients_from_platform_realm", AsyncMock()),
        ):
            notices = await run_platform_startup_hooks(CLUSTER)

        created = {call.kwargs["client_id"] for call in keycloak.create_oidc_client.await_args_list}
        assert created == {"openbao", "openbao-wall"}
        write_wall_secret.assert_awaited_once()
        write_signin_configmap.assert_awaited_once()
        connector.ensure_auth_mount.assert_awaited()
        assert notices

    async def test_a_cluster_without_an_openbao_gets_nothing(self) -> None:
        keycloak = _keycloak()

        with (
            patch("opi.manager.vault_manager.settings.CLUSTER_MANAGER", CLUSTER_WITHOUT_OPENBAO),
            patch("opi.manager.vault_manager.create_keycloak_connector", AsyncMock(return_value=keycloak)),
        ):
            notices = await run_platform_startup_hooks(CLUSTER_WITHOUT_OPENBAO)

        keycloak.create_oidc_client.assert_not_awaited()
        assert notices == []


class TestADependencyThatIsNotUpYet:
    async def test_a_later_attempt_still_installs_it(self) -> None:
        """A Keycloak that refuses the connection is a dependency that is not up yet, not
        an answer. The boot keeps the vault half installed otherwise, which is RC-556."""
        keycloak = _keycloak()
        attempts: list[int] = []

        async def _connect() -> AsyncMock:
            attempts.append(1)
            if len(attempts) == 1:
                raise ConnectionRefusedError("keycloak is still starting")
            return keycloak

        with (
            patch("opi.manager.vault_manager.settings.CLUSTER_MANAGER", CLUSTER),
            patch("opi.manager.vault_manager.settings.OIDC_DISCOVERY_URL", DISCOVERY_URL),
            patch("opi.manager.vault_manager.create_keycloak_connector", _connect),
            patch("opi.manager.vault_manager.vault_connector", lambda: AsyncMock()),
            patch("opi.manager.vault_manager._write_wall_secret", AsyncMock()),
            patch("opi.manager.vault_manager._write_wall_signin_configmap", AsyncMock()),
            patch("opi.manager.vault_manager._remove_clients_from_platform_realm", AsyncMock()),
            patch("opi.core.connect_retry.asyncio.sleep", AsyncMock()),
        ):
            notices = await run_platform_startup_hooks(CLUSTER)

        assert len(attempts) == 2
        assert notices

    async def test_a_service_that_keeps_failing_does_not_fail_the_boot(self) -> None:
        """The hook runs in a background task, but it must not raise either: the boot has
        to continue with the vault missing rather than crash on it."""
        with (
            patch("opi.manager.vault_manager.settings.CLUSTER_MANAGER", CLUSTER),
            patch("opi.manager.vault_manager.settings.OIDC_DISCOVERY_URL", DISCOVERY_URL),
            patch(
                "opi.manager.vault_manager.create_keycloak_connector",
                AsyncMock(side_effect=ConnectionRefusedError("down")),
            ),
            patch("opi.manager.vault_manager.vault_connector", lambda: AsyncMock()),
            patch("opi.services.platform_startup.RETRY_BUDGET_SECONDS", 0),
        ):
            assert await run_platform_startup_hooks(CLUSTER) == []


class TestEveryListenerStandsOnItsOwn:
    async def test_a_failing_service_does_not_stop_the_next_one(self) -> None:
        class Stub:
            def __init__(self, service_type: ServiceType, notices: list[str] | None) -> None:
                self.service_type = service_type
                self._notices = notices

            def available_on_cluster(self, cluster: str) -> bool:
                return True

            async def handle_action(self, event: ActionEvent, payload: PlatformStartupContext) -> list[str]:
                if self._notices is None:
                    raise RuntimeError("this service cannot be set up")
                return self._notices

        stubs = [Stub(ServiceType.VAULT, None), Stub(ServiceType.SLEEP_MODE, ["done"])]

        with (
            patch("opi.services.platform_startup.listeners", lambda _event: stubs),
            patch("opi.services.platform_startup.RETRY_BUDGET_SECONDS", 0),
        ):
            assert await run_platform_startup_hooks(CLUSTER) == ["done"]


class TestTheContext:
    def test_it_carries_the_cluster_and_nothing_about_a_project(self) -> None:
        ctx = PlatformStartupContext(cluster=CLUSTER)
        assert ctx.cluster == CLUSTER
        assert not hasattr(ctx, "project_data")


if __name__ == "__main__":  # pragma: no cover
    pytest.main([__file__])
