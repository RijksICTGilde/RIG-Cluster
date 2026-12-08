"""VaultManager: access is server-side state, and it has to stay replay-safe.

OPI reads no values (besluit 2 of the plan), so everything here is measured on the calls
it makes to a fake OpenBaoConnector: the right policy per role, groups replaced rather
than merged so a member who left disappears, the pod role bound on exactly the project's
own service accounts, and an export that precedes a wipe and stops it on failure.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from opi.connectors.openbao import OpenBaoNotConfiguredError
from opi.core.config import settings
from opi.manager.backup.base import get_backup_bucket_name
from opi.manager.vault_manager import (
    FOLDER_MARKER_KEY,
    OIDC_CLIENT_ID,
    PLACEHOLDER_FIELD,
    WALL_CLIENT_ID,
    VaultManager,
    _entity_name,
    _members_by_role,
    _pod_subjects,
    _remove_clients_from_platform_realm,
    _write_wall_secret,
)
from opi.services.catalog.vault.policies import (
    JWT_MOUNT,
    OIDC_MOUNT,
    OPERATIONS_MANAGER_ROLE,
    group_name,
    pod_policy_name,
    pod_role_name,
    policy_name,
)
from opi.services.services_enums import ServiceType

if TYPE_CHECKING:
    from collections.abc import Iterator

CLUSTER = "sandboxed-local"  # the only test cluster with an openbao block configured
DISCOVERY_URL = "https://keycloak.test/realms/operations-manager/.well-known/openid-configuration"


def _project(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "name": "sample",
        "services": [ServiceType.VAULT.value],
        "users": [],
        "deployments": [],
    }
    base.update(overrides)
    return base


class FakeConnector:
    """Records every call a real OpenBaoConnector would translate to an HTTP request."""

    def __init__(self) -> None:
        self.policies: dict[str, str] = {}
        self.groups: dict[str, tuple[list[str], list[str]]] = {}
        self.deleted_groups: list[str] = []
        self.deleted_policies: list[str] = []
        self.jwt_roles: dict[str, dict[str, Any]] = {}
        self.deleted_jwt_roles: list[str] = []
        self.deleted_project_keys: list[str] = []
        self.entities: dict[str, str] = {}
        self.aliases: list[tuple[str, str, str]] = []
        self.keys: dict[str, dict[str, Any]] = {}
        self.calls: list[str] = []
        self.auth_mounts_enabled: list[str] = []
        self.auth_configs: dict[str, dict[str, Any]] = {}
        self.auth_tunings: dict[str, dict[str, Any]] = {}
        #: Keys a cas=0 write laid down, plus the ones it found already there.
        self.created_keys: dict[str, dict[str, str]] = {}

    async def mount_accessor(self, mount: str) -> str:
        return f"accessor-{mount}"

    async def ensure_auth_mount(self, mount: str, method: str) -> None:
        self.calls.append("ensure_auth_mount")
        self.auth_mounts_enabled.append(mount)

    async def tune_auth_mount(self, mount: str, tuning: dict[str, Any]) -> None:
        self.calls.append("tune_auth_mount")
        self.auth_tunings[mount] = tuning

    async def create_key_if_absent(self, project: str, key: str, data: dict[str, str]) -> bool:
        self.calls.append("create_key_if_absent")
        if key in self.keys:
            return False
        self.keys[key] = dict(data)
        self.created_keys[key] = dict(data)
        return True

    async def write_auth_config(self, mount: str, config: dict[str, Any]) -> None:
        self.calls.append("write_auth_config")
        self.auth_configs[mount] = config

    async def write_policy(self, name: str, policy: str) -> None:
        self.calls.append("write_policy")
        self.policies[name] = policy

    async def delete_policy(self, name: str) -> None:
        self.deleted_policies.append(name)

    async def ensure_entity(self, name: str) -> str:
        self.entities.setdefault(name, f"id-{len(self.entities)}")
        return self.entities[name]

    async def ensure_entity_alias(self, entity_id: str, accessor: str, alias: str) -> None:
        self.aliases.append((entity_id, accessor, alias))

    async def put_group(self, name: str, policies: list[str], member_entity_ids: list[str]) -> None:
        self.calls.append("put_group")
        self.groups[name] = (policies, member_entity_ids)

    async def delete_group(self, name: str) -> None:
        self.deleted_groups.append(name)

    async def put_jwt_role(self, mount: str, name: str, role: dict[str, Any]) -> None:
        self.calls.append("put_jwt_role")
        self.jwt_roles[name] = role

    async def delete_jwt_role(self, mount: str, name: str) -> None:
        self.calls.append("delete_jwt_role")
        self.deleted_jwt_roles.append(name)

    async def list_keys(self, project: str) -> list[str]:
        return sorted(self.keys.keys())

    async def read_key(self, project: str, key: str) -> dict[str, Any]:
        return self.keys[key]

    async def delete_project_keys(self, project: str) -> None:
        self.calls.append("delete_project_keys")
        self.deleted_project_keys.append(project)


@pytest.fixture
def connector() -> FakeConnector:
    return FakeConnector()


@pytest.fixture
def manager(connector: FakeConnector) -> VaultManager:
    vm = VaultManager(project_manager=None)
    vm._connector = lambda: connector  # type: ignore[method-assign]
    return vm


class TestConnector:
    """OPI no longer holds a static token (RC-542): ``_connector`` wires a connector that
    logs in on its own, with the role and token file that belong to its own service
    account, and still refuses a cluster that has no OpenBao at all."""

    def test_a_cluster_without_openbao_raises_not_configured(self) -> None:
        manager = VaultManager(project_manager=None)
        with (
            patch("opi.manager.vault_manager.settings.CLUSTER_MANAGER", "local"),
            pytest.raises(OpenBaoNotConfiguredError),
        ):
            manager._connector()

    def test_the_connector_logs_in_as_opi_s_own_service_account(self) -> None:
        manager = VaultManager(project_manager=None)
        with patch("opi.manager.vault_manager.settings.CLUSTER_MANAGER", CLUSTER):
            connector = manager._connector()

        login = connector._login_with
        assert login.mount == JWT_MOUNT
        assert login.role == OPERATIONS_MANAGER_ROLE
        assert login.token_file == settings.OPENBAO_TOKEN_FILE


class TestEnsurePlatformSetup:
    """The platform setup is the people's OIDC login only (RC-542): the kv mount and the
    pods' JWT login come from OpenBao's own self-initialization now, so OPI must not try
    to lay them down a second time."""

    async def test_it_enables_only_the_oidc_mount_and_not_a_jwt_mount(self, connector: FakeConnector) -> None:
        manager = VaultManager(project_manager=None)
        keycloak = AsyncMock()
        keycloak.create_oidc_client = AsyncMock(return_value={"clientId": "c", "secret": "s"})

        with (
            patch("opi.manager.vault_manager.settings.CLUSTER_MANAGER", CLUSTER),
            patch("opi.manager.vault_manager.settings.OIDC_DISCOVERY_URL", DISCOVERY_URL),
            patch("opi.manager.vault_manager.create_keycloak_connector", AsyncMock(return_value=keycloak)),
            patch("opi.manager.vault_manager._write_wall_secret", AsyncMock()),
        ):
            await manager._ensure_platform_setup(connector)

        assert connector.auth_mounts_enabled == [OIDC_MOUNT]
        assert JWT_MOUNT not in connector.auth_configs
        assert manager._platform_ready is True

    async def test_a_second_call_does_nothing_more(self, connector: FakeConnector) -> None:
        manager = VaultManager(project_manager=None)
        keycloak = AsyncMock()
        keycloak.create_oidc_client = AsyncMock(return_value={"clientId": "c", "secret": "s"})

        with (
            patch("opi.manager.vault_manager.settings.CLUSTER_MANAGER", CLUSTER),
            patch("opi.manager.vault_manager.settings.OIDC_DISCOVERY_URL", DISCOVERY_URL),
            patch("opi.manager.vault_manager.create_keycloak_connector", AsyncMock(return_value=keycloak)),
            patch("opi.manager.vault_manager._write_wall_secret", AsyncMock()),
        ):
            await manager._ensure_platform_setup(connector)
            await manager._ensure_platform_setup(connector)

        assert connector.auth_mounts_enabled == [OIDC_MOUNT]

    async def test_without_a_discovery_url_it_refuses_and_sets_up_nothing(self, connector: FakeConnector) -> None:
        """RC-545: a missing OIDC_DISCOVERY_URL used to fall back to KEYCLOAK_DEFAULT_REALM
        silently. It must now refuse, because that realm is no longer where ZAD logs in."""
        manager = VaultManager(project_manager=None)
        keycloak = AsyncMock()

        with (
            patch("opi.manager.vault_manager.settings.CLUSTER_MANAGER", CLUSTER),
            patch("opi.manager.vault_manager.settings.OIDC_DISCOVERY_URL", None),
            patch("opi.manager.vault_manager.create_keycloak_connector", AsyncMock(return_value=keycloak)),
            pytest.raises(OpenBaoNotConfiguredError),
        ):
            await manager._ensure_platform_setup(connector)

        keycloak.create_oidc_client.assert_not_awaited()
        assert connector.auth_mounts_enabled == []
        assert manager._platform_ready is False

    async def test_the_clients_land_in_the_realm_from_the_discovery_url(self, connector: FakeConnector) -> None:
        """Not the platform realm: the realm ZAD itself logs in on, picked up from
        OIDC_DISCOVERY_URL rather than from KEYCLOAK_DEFAULT_REALM."""
        manager = VaultManager(project_manager=None)
        keycloak = AsyncMock()
        keycloak.create_oidc_client = AsyncMock(return_value={"clientId": "c", "secret": "s"})
        other_discovery_url = "https://keycloak.test/realms/custom-realm/.well-known/openid-configuration"

        with (
            patch("opi.manager.vault_manager.settings.CLUSTER_MANAGER", CLUSTER),
            patch("opi.manager.vault_manager.settings.OIDC_DISCOVERY_URL", other_discovery_url),
            patch("opi.manager.vault_manager.create_keycloak_connector", AsyncMock(return_value=keycloak)),
            patch("opi.manager.vault_manager._write_wall_secret", AsyncMock()),
            patch("opi.manager.vault_manager._remove_clients_from_platform_realm", AsyncMock()),
        ):
            await manager._ensure_platform_setup(connector)

        realms_used = {call.kwargs["realm_name"] for call in keycloak.create_oidc_client.await_args_list}
        assert realms_used == {"custom-realm"}
        assert (
            connector.auth_configs[OIDC_MOUNT]["oidc_discovery_url"] == f"{settings.KEYCLOAK_URL}/realms/custom-realm"
        )

    async def test_the_wall_secret_carries_the_issuer_url(self, connector: FakeConnector) -> None:
        manager = VaultManager(project_manager=None)
        keycloak = AsyncMock()
        keycloak.create_oidc_client = AsyncMock(return_value={"clientId": "c", "secret": "s"})
        write_wall_secret = AsyncMock()

        with (
            patch("opi.manager.vault_manager.settings.CLUSTER_MANAGER", CLUSTER),
            patch("opi.manager.vault_manager.settings.OIDC_DISCOVERY_URL", DISCOVERY_URL),
            patch("opi.manager.vault_manager.create_keycloak_connector", AsyncMock(return_value=keycloak)),
            patch("opi.manager.vault_manager._write_wall_secret", write_wall_secret),
            patch("opi.manager.vault_manager._remove_clients_from_platform_realm", AsyncMock()),
        ):
            await manager._ensure_platform_setup(connector)

        args = write_wall_secret.await_args.args
        assert args[0] == "c"
        assert args[1] == "s"
        assert args[2] == f"{settings.KEYCLOAK_URL}/realms/operations-manager"


class TestWriteWallSecret:
    async def test_the_rendered_secret_contains_the_issuer_url(self) -> None:
        captured: dict[str, str] = {}

        async def _capture(file_path: str, **_: Any) -> None:
            captured["content"] = Path(file_path).read_text()

        with patch("opi.manager.vault_manager.KubectlConnector") as kubectl_cls:
            kubectl_cls.return_value.apply_manifest = AsyncMock(side_effect=_capture)
            await _write_wall_secret(
                "wall-client", "wall-secret", "https://keycloak.test/realms/operations-manager", "rig-system"
            )

        assert "OIDC_ISSUER_URL" in captured["content"]
        assert "https://keycloak.test/realms/operations-manager" in captured["content"]


class TestRemoveClientsFromPlatformRealm:
    async def test_it_removes_both_clients_from_the_platform_realm(self) -> None:
        keycloak = AsyncMock()

        with patch("opi.manager.vault_manager.settings.KEYCLOAK_DEFAULT_REALM", "rig-platform"):
            await _remove_clients_from_platform_realm(keycloak, "operations-manager")

        removed = {call.args[1] for call in keycloak.delete_client_by_client_id.await_args_list}
        assert removed == {OIDC_CLIENT_ID, WALL_CLIENT_ID}
        for call in keycloak.delete_client_by_client_id.await_args_list:
            assert call.args[0] == "rig-platform"

    async def test_it_does_nothing_when_zad_itself_logs_in_on_the_platform_realm(self) -> None:
        """The platform realm would otherwise delete the very clients it just created."""
        keycloak = AsyncMock()

        with patch("opi.manager.vault_manager.settings.KEYCLOAK_DEFAULT_REALM", "rig-platform"):
            await _remove_clients_from_platform_realm(keycloak, "rig-platform")

        keycloak.delete_client_by_client_id.assert_not_awaited()


class TestMembersByRole:
    def test_a_member_with_a_single_role_is_found_under_it(self) -> None:
        data = {"users": [{"email": "a@example.com", "role": "developer"}]}
        assert _members_by_role(data) == {"developer": {"a@example.com"}}

    def test_a_member_with_a_list_of_roles_is_found_under_each(self) -> None:
        data = {"users": [{"email": "a@example.com", "roles": ["viewer", "developer"]}]}
        assert _members_by_role(data) == {"viewer": {"a@example.com"}, "developer": {"a@example.com"}}

    def test_two_members_of_the_same_role_both_land_in_the_set(self) -> None:
        data = {"users": [{"email": "a@example.com", "role": "viewer"}, {"email": "B@example.com", "role": "viewer"}]}
        assert _members_by_role(data)["viewer"] == {"a@example.com", "b@example.com"}

    def test_a_member_without_an_email_is_skipped(self) -> None:
        data = {"users": [{"role": "viewer"}]}
        assert _members_by_role(data) == {}

    def test_a_member_without_any_role_contributes_nothing(self) -> None:
        data = {"users": [{"email": "a@example.com"}]}
        assert _members_by_role(data) == {}

    def test_a_service_account_user_is_not_a_member(self) -> None:
        """Vault entities are per human: a service account has no account in the realm."""
        data = {"users": [{"email": "sa@example.com", "role": "developer", "type": "service-account"}]}
        assert _members_by_role(data) == {}


class TestPodSubjects:
    def test_a_deployment_on_this_cluster_contributes_its_subject(self) -> None:
        data = {
            "name": "sample",
            "deployments": [{"cluster": "sandboxed-local", "namespace": "sample"}],
        }
        with patch("opi.manager.vault_manager.settings.CLUSTER_MANAGER", "sandboxed-local"):
            subjects = _pod_subjects(data)
        assert subjects == {"system:serviceaccount:rig-sample:sample-sa"}

    def test_a_deployment_on_another_cluster_is_not_this_clusters_problem(self) -> None:
        data = {"name": "sample", "deployments": [{"cluster": "odcn-production", "namespace": "sample"}]}
        with patch("opi.manager.vault_manager.settings.CLUSTER_MANAGER", "sandboxed-local"):
            assert _pod_subjects(data) == set()

    def test_a_deployment_without_a_namespace_contributes_nothing(self) -> None:
        data = {"name": "sample", "deployments": [{"cluster": "sandboxed-local"}]}
        with patch("opi.manager.vault_manager.settings.CLUSTER_MANAGER", "sandboxed-local"):
            assert _pod_subjects(data) == set()

    def test_two_deployments_on_this_cluster_give_one_subject_each(self) -> None:
        """One project, two deployments on the manager's cluster: one subject per namespace,
        both carrying the one project service account."""
        data = {
            "name": "sample",
            "deployments": [
                {"cluster": "sandboxed-local", "namespace": "one"},
                {"cluster": "sandboxed-local", "namespace": "two"},
            ],
        }
        with patch("opi.manager.vault_manager.settings.CLUSTER_MANAGER", "sandboxed-local"):
            subjects = _pod_subjects(data)
        assert subjects == {
            "system:serviceaccount:rig-one:sample-sa",
            "system:serviceaccount:rig-two:sample-sa",
        }


class TestTheLoginScreenOffersOneMethod:
    """RC-557: the UI of OpenBao 2.7.2 cannot start an OIDC login by itself (its
    ``startOIDCAuth`` hangs off the form's submit, nothing else calls it), so the least a
    member should get is a screen without a choice to make: OIDC as the only visible
    method, which is then also the preselected one."""

    async def test_the_oidc_mount_is_the_only_one_the_login_screen_lists(self, connector: FakeConnector) -> None:
        manager = VaultManager(project_manager=None)
        keycloak = AsyncMock()
        keycloak.create_oidc_client = AsyncMock(return_value={"clientId": "c", "secret": "s"})

        with (
            patch("opi.manager.vault_manager.settings.CLUSTER_MANAGER", CLUSTER),
            patch("opi.manager.vault_manager.settings.OIDC_DISCOVERY_URL", DISCOVERY_URL),
            patch("opi.manager.vault_manager.create_keycloak_connector", AsyncMock(return_value=keycloak)),
            patch("opi.manager.vault_manager._write_wall_secret", AsyncMock()),
        ):
            await manager._ensure_platform_setup(connector)

        assert connector.auth_tunings == {OIDC_MOUNT: {"listing_visibility": "unauth"}}


class TestTheKeysOfAProjectAreLaidDown:
    """RC-557: OpenBao knows no prefix that holds nothing, so a project whose keys have no
    value yet would land on a 404 and a member would have to type a path. Each key is laid
    down with a placeholder, and a value that is already there is never touched.
    """

    @pytest.fixture(autouse=True)
    def _this_cluster(self) -> Iterator[None]:
        with patch("opi.manager.vault_manager.settings.CLUSTER_MANAGER", CLUSTER):
            yield

    def _with_keys(self, *keys: str) -> dict[str, Any]:
        return _project(
            deployments=[
                {
                    "name": "dep",
                    "cluster": CLUSTER,
                    "namespace": "sample",
                    "services": [{"name": ServiceType.VAULT.value, "config": {"keys": list(keys)}}],
                }
            ]
        )

    async def test_every_key_of_the_project_is_laid_down(self, manager: VaultManager, connector: FakeConnector) -> None:
        results: dict[str, Any] = {"operations": []}

        await manager._ensure_keys_exist(connector, self._with_keys("STRIPE_KEY", "TLS_CERT"), "sample", results)

        assert sorted(connector.created_keys) == ["STRIPE_KEY", "TLS_CERT"]

    async def test_the_placeholder_carries_no_value_field(
        self, manager: VaultManager, connector: FakeConnector
    ) -> None:
        """``value`` is the field the init container reads, so a placeholder must not have
        one: the pod then reports the key as not yet filled instead of starting on a value
        that means nothing."""
        results: dict[str, Any] = {"operations": []}

        await manager._ensure_keys_exist(connector, self._with_keys("STRIPE_KEY"), "sample", results)

        assert "value" not in connector.created_keys["STRIPE_KEY"]
        assert PLACEHOLDER_FIELD in connector.created_keys["STRIPE_KEY"]

    async def test_a_deployment_on_another_cluster_is_not_laid_down_here(
        self, manager: VaultManager, connector: FakeConnector
    ) -> None:
        """Every cluster has its own OpenBao, so its keys are laid down by its own OPI."""
        project = self._with_keys("STRIPE_KEY")
        project["deployments"][0]["cluster"] = "odcn-production"
        results: dict[str, Any] = {"operations": []}

        await manager._ensure_keys_exist(connector, project, "sample", results)

        assert "STRIPE_KEY" not in connector.created_keys

    async def test_a_key_that_already_has_a_value_is_left_alone(
        self, manager: VaultManager, connector: FakeConnector
    ) -> None:
        connector.keys["STRIPE_KEY"] = {"value": "the-team-put-this-here"}
        results: dict[str, Any] = {"operations": []}

        await manager._ensure_keys_exist(connector, self._with_keys("STRIPE_KEY"), "sample", results)

        assert connector.created_keys == {}
        assert connector.keys["STRIPE_KEY"] == {"value": "the-team-put-this-here"}

    async def test_a_project_without_keys_still_gets_its_folder(
        self, manager: VaultManager, connector: FakeConnector
    ) -> None:
        """Without the marker the folder does not exist: the project page link is a 404 and
        "Create secret" has no folder to start in (measured 08-12-2026 on the sandbox)."""
        results: dict[str, Any] = {"operations": []}

        await manager._ensure_keys_exist(connector, _project(), "sample", results)

        assert list(connector.created_keys) == [FOLDER_MARKER_KEY]
        assert "value" not in connector.created_keys[FOLDER_MARKER_KEY]

    async def test_a_folder_that_holds_anything_gets_no_marker(
        self, manager: VaultManager, connector: FakeConnector
    ) -> None:
        connector.keys["MADE_IN_THE_UI"] = {"value": "the-team-put-this-here"}
        results: dict[str, Any] = {"operations": []}

        await manager._ensure_keys_exist(connector, _project(), "sample", results)

        assert connector.created_keys == {}

    async def test_a_key_that_is_already_there_is_not_written_at_all(
        self, manager: VaultManager, connector: FakeConnector
    ) -> None:
        """The names that are there are read first, so an existing key costs no write: with a
        ``create``-only policy that write would be refused anyway."""
        connector.keys["STRIPE_KEY"] = {"value": "the-team-put-this-here"}
        results: dict[str, Any] = {"operations": []}

        await manager._ensure_keys_exist(connector, self._with_keys("STRIPE_KEY", "TLS_CERT"), "sample", results)

        assert connector.calls.count("create_key_if_absent") == 1
        assert sorted(connector.created_keys) == ["TLS_CERT"]


class TestEntityName:
    def test_the_entity_is_one_per_person_and_carries_no_project(self) -> None:
        """An alias name is unique per auth mount: a second entity with an alias on the same
        address takes that alias over and leaves the first with none (measured on OpenBao
        2.7.2), so a member of two projects would silently see nothing in one of them. What
        is per project is the group."""
        assert _entity_name("a@example.com") == "zad-a@example.com"
        assert _entity_name("a@example.com") != _entity_name("b@example.com")


class TestCreateResourcesSkipsProjectsWithoutTheService:
    async def test_a_project_without_vault_in_services_touches_nothing(
        self, manager: VaultManager, connector: FakeConnector
    ) -> None:
        result = await manager.create_resources_for_project(_project(services=[]))

        assert result["success"] is True
        assert result["operations"] == []
        assert connector.calls == []

    async def test_a_project_without_a_name_touches_nothing(
        self, manager: VaultManager, connector: FakeConnector
    ) -> None:
        result = await manager.create_resources_for_project(_project(name=""))

        assert connector.calls == []
        assert result["project"] == ""


class TestEnsureHumanAccess:
    async def test_members_land_in_the_group_of_their_own_role(
        self, manager: VaultManager, connector: FakeConnector
    ) -> None:
        data = _project(users=[{"email": "a@example.com", "role": "viewer"}])
        results: dict[str, Any] = {"operations": []}

        await manager._ensure_human_access(connector, data, "sample", results)

        viewer_group = group_name("sample", _role("viewer"))
        policies, members = connector.groups[viewer_group]
        assert policies == [policy_name("sample", _role("viewer"))]
        assert len(members) == 1

    async def test_a_second_run_without_changes_replaces_the_group_with_the_same_members(
        self, manager: VaultManager, connector: FakeConnector
    ) -> None:
        """Idempotent: calling twice must not double an entity or a member."""
        data = _project(users=[{"email": "a@example.com", "role": "viewer"}])
        results: dict[str, Any] = {"operations": []}

        await manager._ensure_human_access(connector, data, "sample", results)
        await manager._ensure_human_access(connector, data, "sample", results)

        viewer_group = group_name("sample", _role("viewer"))
        _, members = connector.groups[viewer_group]
        assert len(members) == 1
        assert len(connector.entities) == 1

    async def test_two_projects_share_one_entity_for_the_same_person(
        self, manager: VaultManager, connector: FakeConnector
    ) -> None:
        """One person is one entity, in the group of both projects. A second entity on the
        same address would take the alias over and leave the first project without access."""
        member = [{"email": "a@example.com", "role": "developer"}]
        results: dict[str, Any] = {"operations": []}

        await manager._ensure_human_access(connector, _project(name="one", users=member), "one", results)
        await manager._ensure_human_access(connector, _project(name="two", users=member), "two", results)

        assert list(connector.entities) == ["zad-a@example.com"]
        entity_id = connector.entities["zad-a@example.com"]
        for project in ("one", "two"):
            _, members = connector.groups[group_name(project, _role("developer"))]
            assert members == [entity_id]

    async def test_a_member_with_two_roles_is_asked_for_once(
        self, manager: VaultManager, connector: FakeConnector
    ) -> None:
        data = _project(users=[{"email": "a@example.com", "roles": ["viewer", "developer"]}])
        results: dict[str, Any] = {"operations": []}

        await manager._ensure_human_access(connector, data, "sample", results)

        assert len(connector.aliases) == 1
        entity_id = connector.entities["zad-a@example.com"]
        for role in ("viewer", "developer"):
            _, members = connector.groups[group_name("sample", _role(role))]
            assert members == [entity_id]

    async def test_a_member_who_left_is_no_longer_in_the_group(
        self, manager: VaultManager, connector: FakeConnector
    ) -> None:
        """The project file is the truth about who is a member, so the group is REPLACED,
        not merged: a leaver must disappear on the very next run."""
        with_member = _project(users=[{"email": "a@example.com", "role": "viewer"}])
        without_member = _project(users=[])
        results: dict[str, Any] = {"operations": []}

        await manager._ensure_human_access(connector, with_member, "sample", results)
        await manager._ensure_human_access(connector, without_member, "sample", results)

        viewer_group = group_name("sample", _role("viewer"))
        _, members = connector.groups[viewer_group]
        assert members == []

    async def test_a_role_change_moves_the_member_to_the_new_groups_members(
        self, manager: VaultManager, connector: FakeConnector
    ) -> None:
        as_viewer = _project(users=[{"email": "a@example.com", "role": "viewer"}])
        as_developer = _project(users=[{"email": "a@example.com", "role": "developer"}])
        results: dict[str, Any] = {"operations": []}

        await manager._ensure_human_access(connector, as_viewer, "sample", results)
        await manager._ensure_human_access(connector, as_developer, "sample", results)

        _, viewer_members = connector.groups[group_name("sample", _role("viewer"))]
        _, developer_members = connector.groups[group_name("sample", _role("developer"))]
        assert viewer_members == []
        assert len(developer_members) == 1


class TestEnsurePodAccess:
    async def test_a_project_with_a_deployment_gets_a_jwt_role_bound_on_its_subject(
        self, manager: VaultManager, connector: FakeConnector
    ) -> None:
        data = _project(deployments=[{"cluster": "sandboxed-local", "namespace": "sample"}])
        results: dict[str, Any] = {"operations": []}

        with patch("opi.manager.vault_manager.settings.CLUSTER_MANAGER", "sandboxed-local"):
            await manager._ensure_pod_access(connector, data, "sample", results)

        role = connector.jwt_roles[pod_role_name("sample")]
        assert role["bound_claims"] == {"sub": ["system:serviceaccount:rig-sample:sample-sa"]}
        assert pod_policy_name("sample") in connector.policies

    async def test_a_project_with_no_deployments_on_this_cluster_has_its_role_removed(
        self, manager: VaultManager, connector: FakeConnector
    ) -> None:
        """Removing the last deployment must take the login away, not leave a stale role."""
        data = _project(deployments=[])
        results: dict[str, Any] = {"operations": []}

        with patch("opi.manager.vault_manager.settings.CLUSTER_MANAGER", "sandboxed-local"):
            await manager._ensure_pod_access(connector, data, "sample", results)

        assert pod_role_name("sample") in connector.deleted_jwt_roles
        assert "put_jwt_role" not in connector.calls

    async def test_no_cluster_configured_raises_not_configured(
        self, manager: VaultManager, connector: FakeConnector
    ) -> None:
        data = _project(deployments=[])
        with (
            patch("opi.manager.vault_manager.settings.CLUSTER_MANAGER", "local"),
            pytest.raises(OpenBaoNotConfiguredError),
        ):
            await manager._ensure_pod_access(connector, data, "sample", {"operations": []})


class TestDeleteResourcesForProject:
    async def test_without_a_project_name_nothing_happens(
        self, manager: VaultManager, connector: FakeConnector
    ) -> None:
        result = await manager.delete_resources_for_project(_project(name=""))
        assert connector.calls == []
        assert result["operations"] == []

    async def test_a_cluster_without_openbao_configured_is_reported_but_does_not_raise(self) -> None:
        manager = VaultManager(project_manager=None)
        manager._connector = lambda: (_ for _ in ()).throw(OpenBaoNotConfiguredError("geen vault"))  # type: ignore[method-assign]

        result = await manager.delete_resources_for_project(_project())

        assert result["success"] is True
        assert "geen vault" in result["operations"][0]

    async def test_the_export_happens_before_the_wipe(self, manager: VaultManager, connector: FakeConnector) -> None:
        connector.keys["stripe-key"] = {"value": "s"}
        events: list[str] = []

        async def _export(conn: Any, project: str) -> int:
            events.append("export")
            return 1

        async def _delete(project: str) -> None:
            events.append("delete")

        connector.delete_project_keys = _delete  # type: ignore[method-assign]
        with patch.object(manager, "_export_keys", AsyncMock(side_effect=_export)):
            await manager.delete_resources_for_project(_project())

        assert events == ["export", "delete"]

    async def test_a_failing_export_stops_the_wipe(self, manager: VaultManager, connector: FakeConnector) -> None:
        """The alternative is data gone with no copy of it, which nobody can repair."""
        with (
            patch.object(manager, "_export_keys", AsyncMock(side_effect=RuntimeError("minio unreachable"))),
            pytest.raises(RuntimeError, match="minio unreachable"),
        ):
            await manager.delete_resources_for_project(_project())

        assert connector.calls == []

    async def test_every_human_role_and_the_pod_role_are_removed(
        self, manager: VaultManager, connector: FakeConnector
    ) -> None:
        with patch.object(manager, "_export_keys", AsyncMock(return_value=0)):
            await manager.delete_resources_for_project(_project())

        assert pod_role_name("sample") in connector.deleted_jwt_roles
        assert pod_policy_name("sample") in connector.deleted_policies
        assert group_name("sample", _role("viewer")) in connector.deleted_groups
        assert policy_name("sample", _role("viewer")) in connector.deleted_policies


class TestExportKeys:
    async def test_an_empty_vault_exports_nothing(self, connector: FakeConnector) -> None:
        manager = VaultManager(project_manager=None)
        count = await manager._export_keys(connector, "sample")
        assert count == 0

    async def test_the_bucket_is_created_when_it_does_not_exist_yet(self, connector: FakeConnector) -> None:
        """A project with only the vault service has no backup bucket, and mc pipe makes none."""
        connector.keys["stripe-key"] = {"value": "s1"}
        manager = VaultManager(project_manager=None)
        made: list[tuple[str, str]] = []

        class _FakeMinio:
            async def configure_alias(self, *args: Any, **kwargs: Any) -> None:
                return None

            async def create_bucket(self, alias: str, bucket: str) -> dict[str, str]:
                made.append((alias, bucket))
                return {"status": "created"}

            async def put_object(self, alias: str, bucket: str, key: str, body: str) -> None:
                assert made, "de bucket hoort te bestaan voordat de export erin schrijft"

        with patch("opi.manager.vault_manager.MinioConnector", return_value=_FakeMinio()):
            await manager._export_keys(connector, "sample")

        assert len(made) == 1
        assert made[0][1] == get_backup_bucket_name("sample")

    async def test_every_key_is_written_as_one_document(self, connector: FakeConnector) -> None:
        connector.keys["stripe-key"] = {"value": "s1"}
        connector.keys["mollie-key"] = {"value": "s2"}
        manager = VaultManager(project_manager=None)
        put_calls: list[tuple[str, str, str]] = []

        class _FakeMinio:
            async def configure_alias(self, *args: Any, **kwargs: Any) -> None:
                return None

            async def create_bucket(self, alias: str, bucket: str) -> dict[str, str]:
                return {"status": "exists"}

            async def put_object(self, alias: str, bucket: str, key: str, body: str) -> None:
                put_calls.append((alias, bucket, key))
                self.body = body

        fake_minio = _FakeMinio()
        with patch("opi.manager.vault_manager.MinioConnector", return_value=fake_minio):
            count = await manager._export_keys(connector, "sample")

        assert count == 2
        assert len(put_calls) == 1
        assert "vault-export/sample/" in put_calls[0][2]
        assert '"stripe-key"' in fake_minio.body
        assert '"mollie-key"' in fake_minio.body


def _role(name: str) -> Any:
    from opi.core.authz.engine import Role

    return Role(name)
