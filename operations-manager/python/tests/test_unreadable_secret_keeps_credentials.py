"""A failed Secret read rotates no password (RC-583).

On production on 12-11-2026 a ``kubectl get secret`` ran into the 60 second timeout.
``get_secret`` answered ``None``, the run read that as "this secret does not exist" and
generated a new superuser password; after that every run of that project failed on
``password authentication failed``. Since RC-583 the connector raises on such a read, and
these tests record per caller that nothing new is created then.
"""

from __future__ import annotations

from contextlib import ExitStack
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.connectors.kubectl import KubectlExecutionError
from opi.manager.database_manager import DatabaseManager
from opi.manager.minio_manager import MinioManager
from opi.manager.project.infrastructure import Infrastructure
from opi.manager.redis_manager import RedisManager
from opi.manager.seaweedfs_manager import SeaweedfsManager
from opi.services.project_file_handler import ProjectFileHandler

CLUSTER = "sandboxed-local"


def _failing_kubectl() -> SimpleNamespace:
    """A kubectl whose Secret read fails the way the API server failed on production."""
    return SimpleNamespace(get_secret=AsyncMock(side_effect=KubectlExecutionError("Command timed out after 60s")))


def _project(*services: str) -> dict[str, Any]:
    return {
        "name": "proj",
        "services": list(services),
        "components": [{"name": "web", "services": list(services)}],
        "deployments": [
            {"name": "test", "cluster": CLUSTER, "namespace": "proj", "components": [{"reference": "web"}]}
        ],
    }


class TestTheInfrastructureSuperuser:
    """The incident itself: the superuser password of a project-owned database cluster."""

    @pytest.mark.asyncio
    async def test_an_unreadable_superuser_secret_generates_nothing(self) -> None:
        db_manager = SimpleNamespace(
            _get_database_cluster_config=MagicMock(return_value={"database_config": {}}),
        )
        host = SimpleNamespace(
            _ensure_database_manager=AsyncMock(return_value=db_manager),
            _kubectl_connector=_failing_kubectl(),
            get_progress_manager=lambda: None,
        )
        with (
            patch("opi.manager.project.infrastructure.generate_secure_password") as generated,
            pytest.raises(RuntimeError, match="timed out"),
        ):
            await Infrastructure(host).create_infrastructure_resources(
                _project("namespace-postgresql-database"), CLUSTER
            )

        generated.assert_not_called()


class TestTheDeploymentDatabase:
    """Both roles of a deployment: the application role and the read-only role."""

    @staticmethod
    def _manager(postgres: SimpleNamespace) -> DatabaseManager:
        project_manager = SimpleNamespace(
            _kubectl_connector=_failing_kubectl(),
            _project_file_handler=ProjectFileHandler(),
            get_progress_manager=lambda: None,
            _add_secret_to_create=lambda *args: None,
        )
        manager = DatabaseManager(project_manager=project_manager, db_host="h", admin_username="a", admin_password="p")
        manager._postgres_connector = postgres  # type: ignore[assignment]
        return manager

    @pytest.mark.asyncio
    async def test_an_unreadable_secret_sets_no_new_application_password(self) -> None:
        postgres = SimpleNamespace(
            create_user=AsyncMock(return_value={"status": "exists"}),
            update_user_password=AsyncMock(),
        )
        with pytest.raises(KubectlExecutionError):
            await self._manager(postgres)._resolve_database_credentials(
                "proj",
                "test",
                {"name": "test", "namespace": "proj"},
                "proj_test",
                "proj_test",
                "proj_test",
                db_host="h",
                admin_username="a",
                admin_password="p",
                connection_limit=20,
            )

        postgres.update_user_password.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_unreadable_secret_sets_no_new_readonly_password(self) -> None:
        postgres = SimpleNamespace(
            create_user=AsyncMock(return_value={"status": "exists"}),
            update_user_password=AsyncMock(),
        )
        with pytest.raises(KubectlExecutionError):
            await self._manager(postgres)._ensure_readonly_user(
                "test", {"name": "test", "namespace": "proj"}, "proj_test", "proj_test", ["proj_test"], 20, db_host="h"
            )

        postgres.create_user.assert_not_awaited()
        postgres.update_user_password.assert_not_awaited()


class TestTheObjectStorageAndRedisIdentities:
    @pytest.mark.asyncio
    async def test_minio_creates_no_user_on_an_unreadable_secret(self) -> None:
        minio = AsyncMock()
        minio.configure_alias.return_value = True
        project_manager = SimpleNamespace(
            _kubectl_connector=_failing_kubectl(),
            _project_file_handler=ProjectFileHandler(),
            get_name=AsyncMock(return_value="proj"),
            get_progress_manager=lambda: None,
            _add_secret_to_create=lambda *args: None,
        )
        with ExitStack() as stack:
            stack.enter_context(patch("opi.manager.minio_manager.create_minio_connector", lambda: minio))
            stack.enter_context(patch.object(MinioManager, "_deployment_uses_minio", AsyncMock(return_value=True)))
            stack.enter_context(patch("opi.manager.minio_manager.get_minio_host", lambda cluster: "minio"))
            stack.enter_context(patch("opi.manager.minio_manager.get_minio_port", lambda cluster: 9000))
            with pytest.raises(KubectlExecutionError):
                await MinioManager(project_manager=project_manager).create_resources_for_deployment(
                    _project("minio-storage"), {"name": "test", "cluster": CLUSTER, "namespace": "proj"}
                )

        minio.create_user.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_seaweedfs_creates_no_user_on_an_unreadable_secret(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from opi.core.config import settings

        monkeypatch.setattr(settings, "CLUSTER_MANAGER", CLUSTER)
        monkeypatch.setattr(settings, "SEAWEEDFS_FILER_ADDRESS", "seaweedfs:8888")
        monkeypatch.setattr(settings, "SEAWEEDFS_MASTER_ADDRESS", "seaweedfs:9333")
        connector = AsyncMock()
        connector.anonymous_access_allowed.return_value = False
        monkeypatch.setattr("opi.manager.seaweedfs_manager.create_seaweedfs_connector", lambda: connector)
        project_manager = SimpleNamespace(
            _kubectl_connector=_failing_kubectl(),
            _project_file_handler=ProjectFileHandler(),
            get_name=AsyncMock(return_value="proj"),
            _add_secret_to_create=lambda *args: None,
        )
        project = _project("seaweedfs-storage")

        with pytest.raises(KubectlExecutionError):
            await SeaweedfsManager(project_manager).create_resources_for_deployment(project, project["deployments"][0])

        connector.create_user.assert_not_awaited()
        connector.delete_user.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_redis_sets_no_new_acl_password_on_an_unreadable_secret(self, monkeypatch) -> None:
        project_manager = SimpleNamespace(
            _kubectl_connector=_failing_kubectl(),
            _project_file_handler=ProjectFileHandler(),
            get_name=AsyncMock(return_value="proj"),
            get_progress_manager=lambda: None,
            _add_secret_to_create=lambda *args: None,
        )
        acl = AsyncMock()
        monkeypatch.setattr(RedisManager, "_create_acl_user", acl)
        monkeypatch.setattr(RedisManager, "_test_redis_connection", AsyncMock(return_value=True))
        manager = RedisManager(project_manager=project_manager)

        with pytest.raises(KubectlExecutionError):
            await manager.create_resources_for_deployment(
                _project("redis"), {"name": "test", "cluster": CLUSTER, "namespace": "proj"}
            )

        acl.assert_not_awaited()
