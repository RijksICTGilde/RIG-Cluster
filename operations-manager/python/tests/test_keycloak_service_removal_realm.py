"""Removing Keycloak from a project takes the realm and its master-realm admin with it.

THE FINDING (24 November 2026, #473)

On funda-xeq a user removed Keycloak in the portal. The whole ``services[keycloak]`` block
left the project file, credentials included, while the realm ``funda-xeq-odcn-production``
and the master user ``funda_xeq_odcn_production_admin`` stayed in Keycloak. Adding Keycloak
back an hour later hit the refusal that guards against re-creating a realm whose admin
password is gone, and recovery needed a hand: the realm entry put back from git history.

The realm is one per project per cluster, so it only goes once no deployment on this
cluster uses Keycloak any more.
"""

from __future__ import annotations

import copy
from contextlib import ExitStack
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.core.config import settings
from opi.manager.delete_project_manager import DeleteProjectManager
from opi.manager.keycloak_manager import KeycloakManager, find_realm_entry_for_cluster
from opi.services.project_file_handler import ProjectFileHandler
from opi.services.services_enums import ManagerKey
from opi.utils.naming import (
    generate_project_admin_username,
    generate_project_platform_client_id,
    generate_project_realm_name,
)

CLUSTER = "odcn-production"
PROJECT = "funda-xeq"
REALM = generate_project_realm_name(PROJECT, CLUSTER)
ADMIN = generate_project_admin_username(PROJECT, CLUSTER)
PLATFORM_CLIENT = generate_project_platform_client_id(PROJECT, CLUSTER)


def _project_file(*, deployments: list[str], keycloak_components: list[str]) -> dict[str, Any]:
    """A project in the shape the wizard writes: one component per deployment."""
    services: list[Any] = ["publish-on-web"]
    if keycloak_components:
        services.append(
            {
                "name": "keycloak",
                "config": {
                    "template": "sso-support",
                    "realms": [
                        {"host": "https://keycloak.example", "realm": REALM, "username": ADMIN, "password": "secret"}
                    ],
                },
            }
        )
    return {
        "name": PROJECT,
        "clusters": [CLUSTER],
        "services": services,
        "components": [
            {
                "name": f"app-{name}",
                "type": "single",
                "services": ["publish-on-web"] + (["keycloak"] if f"app-{name}" in keycloak_components else []),
            }
            for name in deployments
        ],
        "deployments": [
            {
                "name": name,
                "cluster": CLUSTER,
                "namespace": PROJECT,
                "components": [{"reference": f"app-{name}"}],
            }
            for name in deployments
        ],
        "config": {"age-public-key": "age1example"},
    }


class FakeProjectManager:
    """The slice of ``ProjectManager`` that both managers use, over a file in memory."""

    def __init__(self, project_data: dict[str, Any]) -> None:
        self.project_data = project_data
        self.commits: list[str] = []
        self._project_file_handler = ProjectFileHandler()
        self._keycloak_manager = KeycloakManager(self)  # type: ignore[arg-type]
        # _get_manager_for_service builds its whole mapping on every lookup, so every
        # manager attribute has to be there even when only Keycloak is resolved.
        for other in ("_minio_manager", "_seaweedfs_manager", "_redis_manager", "_pvc_manager", "_mail_manager"):
            setattr(self, other, MagicMock())

    async def get_manager(self, manager_key: ManagerKey) -> Any:
        return {
            ManagerKey.MINIO: self._minio_manager,
            ManagerKey.SEAWEEDFS: self._seaweedfs_manager,
            ManagerKey.REDIS: self._redis_manager,
            ManagerKey.KEYCLOAK: self._keycloak_manager,
            ManagerKey.PVC: self._pvc_manager,
            ManagerKey.MAIL: self._mail_manager,
        }[manager_key]

    async def get_name(self) -> str:
        return str(self.project_data["name"])

    async def get_contents(self, *, record_base: bool = True) -> dict[str, Any]:
        return self.project_data

    async def save_and_commit_project(
        self, project_data: dict[str, Any], message: str, enforce_validation: bool = True
    ) -> None:
        self.project_data = project_data
        self.commits.append(message)

    def get_progress_manager(self) -> None:
        return None


def _keycloak(*, realm_exists: bool = True) -> MagicMock:
    keycloak = MagicMock()
    keycloak.realm_exists = AsyncMock(return_value=realm_exists)
    keycloak.delete_realm = AsyncMock(return_value=True)
    keycloak.delete_user_by_username = AsyncMock(return_value=True)
    keycloak.delete_client_by_client_id = AsyncMock(return_value=True)
    keycloak.delete_deployment_client = AsyncMock(return_value=True)
    return keycloak


def _fake_keycloak(keycloak: MagicMock) -> ExitStack:
    """Both connector factories: the manager imported it, the realm cleanup imports it late."""
    stack = ExitStack()
    for target in (
        "opi.manager.keycloak_manager.create_keycloak_connector",
        "opi.manager.keycloak_manager.create_keycloak_connector",
    ):
        stack.enter_context(patch(target, AsyncMock(return_value=keycloak)))
    return stack


@pytest.fixture
def on_this_cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    """OPI manages one cluster, and only its own realm is ever touched."""
    monkeypatch.setattr(settings, "CLUSTER_MANAGER", CLUSTER)


async def _run_removal(
    previous: dict[str, Any], current: dict[str, Any], keycloak: MagicMock
) -> tuple[dict[str, Any], FakeProjectManager]:
    """One processing run of the project file change, through the service-removal path."""
    project_manager = FakeProjectManager(current)
    manager = DeleteProjectManager(project_manager)  # type: ignore[arg-type]
    with _fake_keycloak(keycloak):
        result = await manager.cleanup_removed_services_from_yaml_change(
            project_name=PROJECT, previous_yaml=previous, current_yaml=current
        )
    return result, project_manager


class TestRemovedFromTheWholeProject:
    async def test_realm_admin_and_platform_client_are_deleted(self, on_this_cluster: None) -> None:
        previous = _project_file(deployments=["one"], keycloak_components=["app-one"])
        current = _project_file(deployments=["one"], keycloak_components=[])
        keycloak = _keycloak()

        result, _ = await _run_removal(previous, current, keycloak)

        assert result["errors"] == []
        keycloak.delete_realm.assert_awaited_once_with(REALM)
        keycloak.delete_user_by_username.assert_awaited_once_with("master", ADMIN)
        assert keycloak.delete_client_by_client_id.await_args.args[1] == PLATFORM_CLIENT

    async def test_the_realm_entry_comes_from_the_previous_yaml(self, on_this_cluster: None) -> None:
        """The new file no longer has the keycloak block, so the entry is read from the old one.

        The host of that entry is what the cleanup connects to; without it only the cluster
        configuration is left to guess from.
        """
        previous = _project_file(deployments=["one"], keycloak_components=["app-one"])
        current = _project_file(deployments=["one"], keycloak_components=[])
        factory = AsyncMock(return_value=_keycloak())

        project_manager = FakeProjectManager(current)
        manager = DeleteProjectManager(project_manager)  # type: ignore[arg-type]
        with patch("opi.manager.keycloak_manager.create_keycloak_connector", factory):
            await manager._cleanup_project_realm_if_keycloak_unused(
                PROJECT, previous, current, {"service_results": [], "errors": []}
            )

        assert find_realm_entry_for_cluster(current, PROJECT, CLUSTER) is None
        assert factory.await_args.kwargs["keycloak_url"] == "https://keycloak.example"


class TestRemovedFromOneDeployment:
    async def test_only_the_clients_of_that_deployment_go(self, on_this_cluster: None) -> None:
        """Another deployment still uses the realm, so the realm stays."""
        previous = _project_file(deployments=["one", "two"], keycloak_components=["app-one", "app-two"])
        current = _project_file(deployments=["one", "two"], keycloak_components=["app-one"])
        keycloak = _keycloak()

        result, _ = await _run_removal(previous, current, keycloak)

        assert result["errors"] == []
        keycloak.delete_deployment_client.assert_awaited_once()
        assert keycloak.delete_deployment_client.await_args.kwargs["deployment_name"] == "two"
        keycloak.delete_realm.assert_not_awaited()
        keycloak.delete_user_by_username.assert_not_awaited()


class TestRemovedWithTheWholeDeployment:
    async def test_deleting_the_last_deployment_also_removes_the_realm(self, on_this_cluster: None) -> None:
        """The plan's own caveat: the deployment using Keycloak can disappear entirely,
        not just drop the service, and the realm must go then too.

        ``cleanup_removed_services_from_yaml_change`` only scans deployments present in
        both YAMLs, so a deployment gone from the current one never sets ``keycloak_removed``.
        """
        previous = _project_file(deployments=["one"], keycloak_components=["app-one"])
        current = _project_file(deployments=[], keycloak_components=[])
        keycloak = _keycloak()

        result, _ = await _run_removal(previous, current, keycloak)

        assert result["errors"] == []
        keycloak.delete_realm.assert_awaited_once_with(REALM)
        keycloak.delete_user_by_username.assert_awaited_once_with("master", ADMIN)


class TestProcessedTwice:
    async def test_a_second_run_on_the_same_commit_reports_no_failure(self, on_this_cluster: None) -> None:
        """previous_yaml comes from the last file-touching commit, so every refresh of the
        project replays this change as long as nobody commits again.

        A realm that is already gone has to read as "not found", not as an error: a critical
        failure here skips the ArgoCD sync and leaves the project unrefreshable.
        """
        previous = _project_file(deployments=["one"], keycloak_components=["app-one"])
        current = _project_file(deployments=["one"], keycloak_components=[])

        first = _keycloak()
        result, _ = await _run_removal(previous, copy.deepcopy(current), first)
        assert result["errors"] == []

        # Keycloak now answers the way it does after the first run: realm gone, user gone,
        # client gone.
        second = _keycloak(realm_exists=False)
        second.delete_user_by_username = AsyncMock(return_value=False)
        second.delete_client_by_client_id = AsyncMock(return_value=False)

        result, _ = await _run_removal(previous, copy.deepcopy(current), second)

        assert result["errors"] == []
        assert result["success"] is True
        second.delete_realm.assert_not_awaited()
        realm_ops = [
            operation
            for service_result in result["service_results"]
            for operation in service_result.get("operations", [])
            if operation["type"] == "keycloak_realm_deletion"
        ]
        assert [operation["status"] for operation in realm_ops] == ["not_found"]


class TestNothingToDo:
    async def test_an_unchanged_project_touches_nothing(self, on_this_cluster: None) -> None:
        previous = _project_file(deployments=["one"], keycloak_components=["app-one"])
        keycloak = _keycloak()

        result, _ = await _run_removal(previous, copy.deepcopy(previous), keycloak)

        assert result["services_removed"] == 0
        keycloak.delete_realm.assert_not_awaited()

    async def test_a_previous_yaml_without_keycloak_touches_nothing(self, on_this_cluster: None) -> None:
        """A project that never had the service has no realm of its own to clean up."""
        previous = _project_file(deployments=["one"], keycloak_components=[])
        current = _project_file(deployments=["one"], keycloak_components=[])
        keycloak = _keycloak()

        result, _ = await _run_removal(previous, current, keycloak)

        assert result["errors"] == []
        keycloak.delete_realm.assert_not_awaited()

    async def test_an_unreadable_previous_yaml_never_reaches_the_cleanup(self) -> None:
        """A read failure leaves previous_yaml None, and the caller stops before the scan.

        The comparison of the two files is the only trigger; not being able to read the old
        one is a temporary fault, never a reason to delete a realm.
        """
        from opi.manager.project_manager import ProjectManager

        project_manager = object.__new__(ProjectManager)
        delete_manager = MagicMock()
        delete_manager.cleanup_removed_services_from_yaml_change = AsyncMock()
        project_manager._delete_project_manager = delete_manager

        failures = await ProjectManager._cleanup_removed(
            project_manager,
            PROJECT,
            {"previous_yaml": None, "current_yaml": _project_file(deployments=["one"], keycloak_components=[])},
            {"deleted": {}},
        )

        assert failures == []
        delete_manager.cleanup_removed_services_from_yaml_change.assert_not_awaited()


class TestOnlyThisProjectsRealm:
    """The names of the realm and the admin are derived from project and cluster."""

    async def test_an_entry_naming_another_realm_is_not_followed(self, on_this_cluster: None) -> None:
        previous = _project_file(deployments=["one"], keycloak_components=["app-one"])
        previous["services"][1]["config"]["realms"][0]["realm"] = "someone-else-odcn-production"
        current = _project_file(deployments=["one"], keycloak_components=[])
        keycloak = _keycloak()

        await _run_removal(previous, current, keycloak)

        deleted = [call.args[0] for call in keycloak.delete_realm.await_args_list]
        assert "someone-else-odcn-production" not in deleted

    async def test_without_an_entry_the_derived_names_are_used(self, on_this_cluster: None) -> None:
        """An entry can be gone while realm and admin are not; both are named deterministically."""
        previous = _project_file(deployments=["one"], keycloak_components=["app-one"])
        previous["services"][1]["config"].pop("realms")
        current = _project_file(deployments=["one"], keycloak_components=[])
        keycloak = _keycloak()

        result, _ = await _run_removal(previous, current, keycloak)

        assert result["errors"] == []
        keycloak.delete_realm.assert_awaited_once_with(REALM)
        keycloak.delete_user_by_username.assert_awaited_once_with("master", ADMIN)

    async def test_a_foreign_name_is_refused_at_the_deletion_itself(self) -> None:
        """The guard sits on the function that deletes, not only on the lookup before it."""
        manager = DeleteProjectManager(FakeProjectManager(_project_file(deployments=["one"], keycloak_components=[])))  # type: ignore[arg-type]
        keycloak = _keycloak()
        results: dict[str, Any] = {"operations": [], "errors": [], "success": True}

        with _fake_keycloak(keycloak):
            await manager._cleanup_project_keycloak_realm(
                project_name=PROJECT,
                cluster=CLUSTER,
                kc_config={"realm": "other-project-odcn-production", "username": ADMIN, "host": "https://kc"},
                deletion_results=results,
            )

        keycloak.delete_realm.assert_not_awaited()
        assert results["operations"] == []
        assert any("Refusing to clean up" in error for error in results["errors"])


class TestTurningItBackOn:
    async def test_the_project_file_keeps_no_realm_entry_behind(self, on_this_cluster: None) -> None:
        """The two things the re-creation refusal reads are both gone after the cleanup.

        ``_setup_project_keycloak_realm`` refuses when the master admin user exists while no
        realm entry in the file carries his password. Switching Keycloak back on therefore
        only works without a hand if the cleanup removed the user as well as the entry.
        """
        previous = _project_file(deployments=["one"], keycloak_components=["app-one"])
        current = _project_file(deployments=["one"], keycloak_components=[])
        keycloak = _keycloak()

        _, project_manager = await _run_removal(previous, current, keycloak)

        keycloak.delete_user_by_username.assert_awaited_once_with("master", ADMIN)
        assert find_realm_entry_for_cluster(project_manager.project_data, PROJECT, CLUSTER) is None


class TestTheReviewScreenWarning:
    """The user confirming the change has to know the realm goes, not gets marked."""

    @staticmethod
    def _warnings(locked: list[str], kept: list[str]) -> list[str]:
        from opi.forms.visualizers.flows import MODAL_EDIT_SERVICES_FLOW
        from opi.web import router_detail_edit

        state = MagicMock()
        state.get_merged_data.return_value = {"name": PROJECT, "services": kept}
        state.get_steps.return_value = []
        state.locked_services = locked

        with patch.object(router_detail_edit, "render_fragment", return_value="<div></div>") as render:
            router_detail_edit._render_modal_review(
                MagicMock(),
                "token",
                PROJECT,
                MODAL_EDIT_SERVICES_FLOW.flow_id,
                [MODAL_EDIT_SERVICES_FLOW.sections[0]],
                state,
            )

        return render.call_args.kwargs["context"]["warnings"]

    def test_removing_keycloak_says_the_realm_goes_at_once(self) -> None:
        warnings = self._warnings(["keycloak", "publish-on-web"], ["publish-on-web"])

        assert any("Keycloak wordt meteen verwijderd" in warning for warning in warnings)
        assert any("niet terug te halen" in warning for warning in warnings)

    def test_another_service_keeps_the_existing_sentence_only(self) -> None:
        warnings = self._warnings(["redis", "publish-on-web"], ["publish-on-web"])

        assert any("De volgende services worden verwijderd: redis" in warning for warning in warnings)
        assert not any("Keycloak" in warning for warning in warnings)
