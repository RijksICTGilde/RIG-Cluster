"""Keycloak cleanup on project deletion must not depend on the project file.

A project's realm and its master-realm admin user are named deterministically from the
project and cluster, so they can be removed even when the file no longer carries a
keycloak config entry. Skipping in that case left both behind, and an orphaned admin
account carrying an OTP credential is not something to leave lying around because a
config block went missing. Observed in the RC-22 run: realms and master-realm admin
users survived a project delete.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.manager.delete_project_manager import DeleteProjectManager


def _manager() -> tuple[DeleteProjectManager, MagicMock]:
    mgr = object.__new__(DeleteProjectManager)
    mgr.project_manager = MagicMock()
    keycloak = MagicMock()
    keycloak.delete_realm = AsyncMock(return_value=True)
    keycloak.delete_user_by_username = AsyncMock(return_value=True)
    keycloak.delete_client_by_client_id = AsyncMock(return_value=True)
    keycloak.realm_exists = AsyncMock(return_value=True)
    return mgr, keycloak


async def _run(
    keycloak: MagicMock,
    realm: str = "demo-odcn-production",
    username: str = "demo_odcn_production_admin",
) -> tuple[dict, AsyncMock]:
    mgr, _ = _manager()
    # The cleanup also rewrites the project file at the end; an AsyncMock keeps that path
    # awaitable without this test caring what it writes.
    mgr.project_manager = AsyncMock()
    results: dict = {"operations": [], "errors": [], "success": True}
    with (
        patch("opi.manager.keycloak_manager.create_keycloak_connector", AsyncMock(return_value=keycloak)),
        patch("opi.manager.delete_project_manager.Project", MagicMock()),
    ):
        await mgr._cleanup_project_keycloak_realm(
            project_name="demo",
            cluster="odcn-production",
            kc_config={"realm": realm, "username": username, "host": "https://kc"},
            deletion_results=results,
        )
    return results, mgr.project_manager


def _operation(results: dict, operation_type: str) -> dict | None:
    return next((op for op in results["operations"] if op["type"] == operation_type), None)


async def test_the_master_realm_admin_user_is_deleted() -> None:
    """The account carries the shared OTP credential, so leaving it behind matters."""
    _, keycloak = _manager()
    results, _ = await _run(keycloak)

    keycloak.delete_user_by_username.assert_awaited_once()
    realm, username = keycloak.delete_user_by_username.await_args.args[:2]
    assert realm == "master"
    assert username == "demo_odcn_production_admin"
    operation = _operation(results, "keycloak_user_deletion")
    assert operation is not None
    assert operation["status"] == "success"


async def test_the_realm_is_deleted() -> None:
    _, keycloak = _manager()
    await _run(keycloak)

    keycloak.delete_realm.assert_awaited_once_with("demo-odcn-production")


async def test_an_absent_realm_still_takes_its_admin_and_platform_client() -> None:
    """A realm that disappeared earlier left both behind, and no report shows them.

    A project that never used Keycloak gets ``not_found`` for all three and no failures, so
    the delete report of such a project still carries nothing that matters.
    """
    _, keycloak = _manager()
    keycloak.realm_exists = AsyncMock(return_value=False)

    results, _ = await _run(keycloak)

    keycloak.delete_realm.assert_not_awaited()
    keycloak.delete_user_by_username.assert_awaited_once()
    keycloak.delete_client_by_client_id.assert_awaited_once()
    assert [op["status"] for op in results["operations"] if op["type"] == "keycloak_realm_deletion"] == ["not_found"]
    assert results["errors"] == []


async def test_an_absent_realm_is_reported_as_not_found() -> None:
    """Also on the config-driven path: a realm that is already gone is no failure.

    Deleting it anyway turned the 404 into a critical failure, and that skips the ArgoCD
    sync of a project whose change is replayed on every refresh (RC-526). The steps beside
    it keep running: the admin account and the platform client can outlive the realm.
    """
    _, keycloak = _manager()
    keycloak.realm_exists = AsyncMock(return_value=False)

    results, _ = await _run(keycloak)

    keycloak.delete_realm.assert_not_awaited()
    operation = _operation(results, "keycloak_realm_deletion")
    assert operation is not None
    assert operation["status"] == "not_found"
    assert results["errors"] == []
    keycloak.delete_user_by_username.assert_awaited_once()


@pytest.mark.parametrize("failing", ["delete_realm", "delete_user_by_username"])
async def test_one_failing_step_does_not_stop_the_others(failing: str) -> None:
    """Each step has its own guard, so a failed realm delete still removes the account."""
    _, keycloak = _manager()
    getattr(keycloak, failing).side_effect = RuntimeError("keycloak down")

    await _run(keycloak)

    keycloak.delete_realm.assert_awaited()
    keycloak.delete_user_by_username.assert_awaited()


async def test_the_platform_client_is_deleted_under_its_real_name() -> None:
    """The client ID uses the correct {project}-{cluster}-platform format in rig-platform."""
    _, keycloak = _manager()
    results, _ = await _run(keycloak)

    keycloak.delete_client_by_client_id.assert_awaited_once_with("rig-platform", "demo-odcn-production-platform")
    assert not keycloak.delete_client_by_client_id.await_args.args[1].startswith("-")
    operation = _operation(results, "keycloak_platform_client_deletion")
    assert operation is not None
    assert operation["status"] == "success"


async def test_an_absent_platform_client_is_reported_as_not_found(caplog: pytest.LogCaptureFixture) -> None:
    _, keycloak = _manager()
    keycloak.delete_client_by_client_id = AsyncMock(return_value=False)

    with caplog.at_level(logging.INFO):
        results, _ = await _run(keycloak)

    operation = _operation(results, "keycloak_platform_client_deletion")
    assert operation is not None
    assert operation["status"] == "not_found"
    assert results["errors"] == []
    assert "Deleted platform client" not in caplog.text


async def test_a_failing_platform_client_deletion_lands_in_errors() -> None:
    _, keycloak = _manager()
    keycloak.delete_client_by_client_id = AsyncMock(side_effect=RuntimeError("keycloak down"))

    results, _ = await _run(keycloak)

    assert any("Platform client deletion" in error for error in results["errors"])
    assert _operation(results, "keycloak_platform_client_deletion") is None


async def test_an_absent_project_admin_is_reported_as_not_found() -> None:
    """Same flaw as the platform client: a False return was logged as a deletion."""
    _, keycloak = _manager()
    keycloak.delete_user_by_username = AsyncMock(return_value=False)

    results, _ = await _run(keycloak)

    operation = _operation(results, "keycloak_user_deletion")
    assert operation is not None
    assert operation["status"] == "not_found"
    assert results["errors"] == []


async def test_an_unreachable_keycloak_keeps_the_realm_entry_in_the_project_file() -> None:
    """The realm-admin password lives nowhere but that entry, so dropping it while realm,
    admin and client are all still there would throw away the only copy."""
    mgr = object.__new__(DeleteProjectManager)
    mgr.project_manager = AsyncMock()
    results: dict = {"operations": [], "errors": [], "success": True}

    with (
        patch(
            "opi.manager.keycloak_manager.create_keycloak_connector",
            AsyncMock(side_effect=RuntimeError("keycloak down")),
        ),
        patch("opi.manager.delete_project_manager.Project", MagicMock()),
    ):
        await mgr._cleanup_project_keycloak_realm(
            project_name="demo",
            cluster="odcn-production",
            kc_config={"realm": "demo-odcn-production", "username": "demo_odcn_production_admin", "host": "https://kc"},
            deletion_results=results,
        )

    mgr.project_manager.save_and_commit_project.assert_not_awaited()
    assert any("Realm cleanup" in error for error in results["errors"])


@pytest.mark.parametrize(
    ("realm", "username"),
    [
        ("andere-odcn-production", "demo_odcn_production_admin"),
        ("demo-odcn-production", "andere_odcn_production_admin"),
    ],
)
async def test_a_name_that_does_not_derive_from_project_and_cluster_deletes_nothing(realm: str, username: str) -> None:
    """The only barrier left now that an absent realm no longer skips the other two steps.

    A config entry or a mark naming someone else's realm or master-realm admin must not
    reach ``delete_user_by_username("master", ...)``, and the realm entry, which carries
    the only copy of the admin password, stays in the project file.
    """
    _, keycloak = _manager()

    results, project_manager = await _run(keycloak, realm=realm, username=username)

    keycloak.delete_realm.assert_not_awaited()
    keycloak.delete_user_by_username.assert_not_awaited()
    keycloak.delete_client_by_client_id.assert_not_awaited()
    assert results["operations"] == []
    assert any("Refusing to clean up Keycloak realm" in error for error in results["errors"])
    project_manager.save_and_commit_project.assert_not_awaited()
