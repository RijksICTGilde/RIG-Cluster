"""Tests for marked-for-deletion service and reconciliation logic.

Covers:
- MarkedForDeletionService CRUD operations (via mocked DB pool)
- build_expected_resources resource inventory builder
- reconcile() flow: unmark restored, purge expired
- cleanup_project() with SQL-level project filtering
- _purge_backup_data mark retention on incomplete metadata
- Deletion ordering in _purge_marks
"""

import uuid
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock, Mock, patch

import pytest
from opi.jobs.reconciliation import _purge_backup_data, cleanup_project, reconcile
from opi.services.expected_resources import build_expected_resources
from opi.services.marked_for_deletion_service import MarkedForDeletionService
from opi.utils.naming import generate_deployment_manifests_resource_name, generate_project_realm_name
from opi.utils.yaml_util import load_yaml_from_string
from tests.jsonpath_counter import count_jsonpath_compiles

# --- _row_to_dict tests ---


# --- build_expected_resources tests ---


class TestBuildExpectedResources:
    def test_empty_input(self) -> None:
        result = build_expected_resources([])
        for resource_set in result.values():
            assert len(resource_set) == 0

    def test_database_service(self) -> None:
        yamls = [
            {
                "name": "myproject",
                "deployments": [
                    {
                        "name": "staging",
                        "cluster": "local",
                        "namespace": "myproject",
                        "services": [{"reference": "database"}],
                    }
                ],
            }
        ]
        result = build_expected_resources(yamls)
        # A database, its user and the read-only companion role of that user
        assert len(result["postgresql_database"]) == 1
        assert result["postgresql_user"] == {("myproject_staging", "local"), ("myproject_staging_ro", "local")}
        # Each entry is a (name, cluster) tuple
        db_entry = next(iter(result["postgresql_database"]))
        assert db_entry[1] == "local"

    def test_minio_service(self) -> None:
        yamls = [
            {
                "name": "myproject",
                "deployments": [
                    {
                        "name": "staging",
                        "cluster": "local",
                        "namespace": "myproject",
                        "services": [{"reference": "minio"}],
                    }
                ],
            }
        ]
        result = build_expected_resources(yamls)
        assert len(result["minio_bucket"]) == 1
        assert len(result["minio_user"]) == 1
        assert len(result["minio_policy"]) == 1

    def test_seaweedfs_service(self) -> None:
        yamls = [
            {
                "name": "myproject",
                "schema-version": 2,
                "components": [],
                "deployments": [
                    {
                        "name": "staging",
                        "cluster": "local",
                        "namespace": "myproject",
                        "services": ["seaweedfs-storage"],
                    }
                ],
            }
        ]
        result = build_expected_resources(yamls)
        assert len(result["seaweedfs_bucket"]) == 1
        assert len(result["seaweedfs_user"]) == 1
        assert len(result["seaweedfs_policy"]) == 1
        # Eigen resourcetypes naast minio: beide diensten mogen tegelijk bestaan zonder
        # dat de ene de verwachte set van de andere vult.
        assert len(result["minio_bucket"]) == 0

    def test_cluster_dimension_prevents_cross_cluster_match(self) -> None:
        """Two clusters with same project/deployment should produce distinct entries."""
        yamls = [
            {
                "name": "myproject",
                "deployments": [
                    {
                        "name": "main",
                        "cluster": "cluster-a",
                        "namespace": "myproject",
                        "services": [{"reference": "database"}],
                    },
                    {
                        "name": "main",
                        "cluster": "cluster-b",
                        "namespace": "myproject",
                        "services": [{"reference": "database"}],
                    },
                ],
            }
        ]
        with (
            patch("opi.services.expected_resources.get_prefixed_namespace", side_effect=lambda c, ns: f"{c}-{ns}"),
            patch("opi.services.expected_resources.get_backup_bucket_name", return_value="backup-bucket"),
        ):
            result = build_expected_resources(yamls)
        # Same name, different clusters -> 2 entries
        assert len(result["postgresql_database"]) == 2
        clusters = {entry[1] for entry in result["postgresql_database"]}
        assert clusters == {"cluster-a", "cluster-b"}

    def test_non_list_services_skipped(self) -> None:
        yamls = [
            {
                "name": "myproject",
                "deployments": [
                    {
                        "name": "staging",
                        "cluster": "local",
                        "namespace": "myproject",
                        "services": "not-a-list",
                    }
                ],
            }
        ]
        result = build_expected_resources(yamls)
        assert len(result["postgresql_database"]) == 0

    def test_multiple_service_references(self) -> None:
        """All valid reference aliases should be recognized."""
        yamls = [
            {
                "name": "myproject",
                "deployments": [
                    {
                        "name": "staging",
                        "cluster": "local",
                        "namespace": "myproject",
                        "services": [
                            {"reference": "postgresql"},
                            {"reference": "minio-storage"},
                        ],
                    }
                ],
            }
        ]
        result = build_expected_resources(yamls)
        assert len(result["postgresql_database"]) == 1
        assert len(result["minio_bucket"]) == 1

    def test_central_postgres_generation_in_expected_db_name(self) -> None:
        """A cloned central-postgres deployment's _vN database name is expected."""
        yamls = [
            {
                "name": "myproject",
                "deployments": [
                    {
                        "name": "staging",
                        "cluster": "local",
                        "namespace": "myproject",
                        "services": [
                            {"reference": "postgresql-database", "config": {"generation": 2}},
                        ],
                    }
                ],
            }
        ]
        result = build_expected_resources(yamls)
        assert ("myproject_staging_v2", "local") in result["postgresql_database"]
        # The user never carries the generation suffix.
        assert ("myproject_staging", "local") in result["postgresql_user"]

    def test_namespace_postgres_generation_in_expected_db_name(self) -> None:
        """Regression: a cloned namespace-postgres deployment stores its generation
        under the namespace-postgresql-database service, not the central one.

        The expected-set builder must resolve generation against both DB service
        types; otherwise the live _vN database falls out of the expected set and
        the purge-time unmark safety can no longer protect it (waggl-9et class).
        """
        yamls = [
            {
                "name": "myproject",
                "deployments": [
                    {
                        "name": "staging",
                        "cluster": "local",
                        "namespace": "myproject",
                        "services": [
                            {"reference": "namespace-postgresql-database", "config": {"generation": 3}},
                        ],
                    }
                ],
            }
        ]
        result = build_expected_resources(yamls)
        assert ("myproject_staging_v3", "local") in result["postgresql_database"]
        assert ("myproject_staging", "local") in result["postgresql_user"]


# --- MarkedForDeletionService tests (mocked DB) ---


def _make_mark_row(
    resource_type: str = "postgresql_database",
    resource_name: str = "mydb",
    project_name: str = "myproject",
    deployment_name: str = "staging",
    cluster: str = "local",
    mark_id: str | None = None,
    marked_at: datetime | None = None,
) -> dict:
    """Create a mark dict matching what _row_to_dict would produce."""
    return {
        "id": mark_id or str(uuid.uuid4()),
        "resource_type": resource_type,
        "resource_name": resource_name,
        "project_name": project_name,
        "deployment_name": deployment_name,
        "cluster": cluster,
        "marked_at": (marked_at or datetime.now(tz=UTC)).isoformat(),
        "metadata": {},
    }


# --- reconcile() tests ---


class TestReconcile:
    @pytest.mark.asyncio
    async def test_unmarks_restored_resources(self) -> None:
        """Resources that reappear in project YAMLs should be unmarked."""
        mark_id = str(uuid.uuid4())

        mock_service = AsyncMock(spec=MarkedForDeletionService)
        mock_service.get_all_marks = AsyncMock(
            return_value=[
                _make_mark_row(
                    resource_type="postgresql_database",
                    resource_name="myproject_staging",
                    cluster="local",
                    mark_id=mark_id,
                ),
            ]
        )
        mock_service.get_expired_marks = AsyncMock(return_value=[])

        yamls = [
            {
                "name": "myproject",
                "deployments": [
                    {
                        "name": "staging",
                        "cluster": "local",
                        "namespace": "myproject",
                        "services": [{"reference": "database"}],
                    }
                ],
            }
        ]

        with patch("opi.jobs.reconciliation.MarkedForDeletionService", return_value=mock_service):
            results = await reconcile(yamls, grace_period_days=7, dry_run=False)

        assert len(results["unmarked"]) == 1
        assert results["unmarked"][0]["type"] == "postgresql_database"
        mock_service.unmark_resource.assert_called_once_with("postgresql_database", "myproject_staging", "local")

    @pytest.mark.asyncio
    async def test_dry_run_does_not_unmark(self) -> None:
        mock_service = AsyncMock(spec=MarkedForDeletionService)
        mock_service.get_all_marks = AsyncMock(
            return_value=[
                _make_mark_row(
                    resource_type="postgresql_database",
                    resource_name="myproject_staging",
                    cluster="local",
                ),
            ]
        )
        mock_service.get_expired_marks = AsyncMock(return_value=[])

        yamls = [
            {
                "name": "myproject",
                "deployments": [
                    {
                        "name": "staging",
                        "cluster": "local",
                        "namespace": "myproject",
                        "services": [{"reference": "database"}],
                    }
                ],
            }
        ]

        with patch("opi.jobs.reconciliation.MarkedForDeletionService", return_value=mock_service):
            results = await reconcile(yamls, grace_period_days=7, dry_run=True)

        assert len(results["unmarked"]) == 1
        mock_service.unmark_resource.assert_not_called()

    @pytest.mark.asyncio
    async def test_does_not_unmark_orphaned_resources(self) -> None:
        """Marks for resources NOT in expected set should remain."""
        mock_service = AsyncMock(spec=MarkedForDeletionService)
        mock_service.get_all_marks = AsyncMock(
            return_value=[
                _make_mark_row(
                    resource_type="postgresql_database",
                    resource_name="deleted_project_db",
                    cluster="local",
                ),
            ]
        )
        mock_service.get_expired_marks = AsyncMock(return_value=[])

        with patch("opi.jobs.reconciliation.MarkedForDeletionService", return_value=mock_service):
            results = await reconcile([], grace_period_days=7, dry_run=False)

        assert len(results["unmarked"]) == 0
        mock_service.unmark_resource.assert_not_called()


class TestReconcileNamespaceGapScenario:
    """RC-552: the exact gap the task fixes. X's database, user, backup and namespace are
    marked for deletion; X comes back under the same name; ``reconcile`` must drop every
    mark without ever deleting the live namespace, even in the worst case where a mark still
    reaches the purge stage (the safety net is the expected-set check inside ``_purge_marks``,
    not just the earlier unmark loop)."""

    def _yamls(self) -> list[dict]:
        return [
            {
                "name": "myproject",
                "deployments": [
                    {
                        "name": "staging",
                        "cluster": "local",
                        "namespace": "myproject",
                        "services": [{"reference": "database"}],
                    }
                ],
            }
        ]

    @staticmethod
    def _namespace_patches() -> ExitStack:
        stack = ExitStack()
        stack.enter_context(
            patch("opi.services.expected_resources.get_prefixed_namespace", side_effect=lambda c, ns: f"local-{ns}")
        )
        stack.enter_context(
            patch("opi.services.expected_resources.get_backup_bucket_name", return_value="backup-bucket")
        )
        return stack

    def _marks_from_expected(self) -> list[dict]:
        with self._namespace_patches():
            expected = build_expected_resources(self._yamls())
        marks = []
        for rtype in ("postgresql_database", "postgresql_user", "backup_data", "namespace"):
            (name, cluster) = next(iter(expected[rtype]))
            marks.append(_make_mark_row(resource_type=rtype, resource_name=name, cluster=cluster))
        return marks

    @pytest.mark.asyncio
    async def test_namespace_is_never_deleted_and_every_mark_is_dropped(self) -> None:
        marks = self._marks_from_expected()
        mock_service = AsyncMock(spec=MarkedForDeletionService)
        mock_service.get_all_marks = AsyncMock(return_value=marks)
        # Worst case: the marks still come back as expired, as if the expiry query ran
        # before the earlier unmark loop's deletes had landed.
        mock_service.get_expired_marks = AsyncMock(return_value=marks)
        mock_kubectl = AsyncMock()

        with (
            patch("opi.jobs.reconciliation.MarkedForDeletionService", return_value=mock_service),
            self._namespace_patches(),
            patch("opi.connectors.kubectl.KubectlConnector", return_value=mock_kubectl),
        ):
            results = await reconcile(self._yamls(), grace_period_days=0, dry_run=False)

        mock_kubectl.delete_namespace.assert_not_called()
        # Each of the 4 marks is unmarked twice: once by the earlier restored-resource
        # loop, once more by _purge_marks's own expected-set check on the (stale) expired
        # list. Both protections fire; the namespace is purged by neither.
        assert len(results["unmarked"]) == 8
        assert results["purged"] == []

    @pytest.mark.asyncio
    async def test_cleanup_project_also_never_deletes_the_namespace(self) -> None:
        marks = self._marks_from_expected()
        mock_service = AsyncMock(spec=MarkedForDeletionService)
        mock_service.get_expired_marks = AsyncMock(return_value=marks)
        mock_kubectl = AsyncMock()
        store_project = Mock(data=self._yamls()[0])
        store_mock = Mock()
        store_mock.get_all.return_value = [store_project]

        with (
            patch("opi.jobs.reconciliation.MarkedForDeletionService", return_value=mock_service),
            patch("opi.jobs.reconciliation.get_project_store", return_value=store_mock),
            self._namespace_patches(),
            patch("opi.connectors.kubectl.KubectlConnector", return_value=mock_kubectl),
        ):
            results = await cleanup_project("myproject", grace_period_days=0, dry_run=False)

        mock_kubectl.delete_namespace.assert_not_called()
        assert len(results["unmarked"]) == 4
        assert results["purged"] == []


# --- cleanup_project() tests ---


class TestCleanupProject:
    @pytest.mark.asyncio
    async def test_uses_sql_level_project_filter(self) -> None:
        """cleanup_project should pass project_name to get_expired_marks."""
        mock_service = AsyncMock(spec=MarkedForDeletionService)
        mock_service.get_expired_marks = AsyncMock(return_value=[])

        with patch("opi.jobs.reconciliation.MarkedForDeletionService", return_value=mock_service):
            results = await cleanup_project("myproject", grace_period_days=7)

        mock_service.get_expired_marks.assert_called_once_with(7, project_name="myproject")
        assert results["project_name"] == "myproject"
        assert results["purged"] == []

    @pytest.mark.asyncio
    async def test_returns_empty_when_no_expired_marks(self) -> None:
        mock_service = AsyncMock(spec=MarkedForDeletionService)
        mock_service.get_expired_marks = AsyncMock(return_value=[])

        with patch("opi.jobs.reconciliation.MarkedForDeletionService", return_value=mock_service):
            results = await cleanup_project("myproject", grace_period_days=7)

        assert results["purged"] == []
        assert results["errors"] == []

    @pytest.mark.asyncio
    async def test_uses_default_grace_period_from_settings(self) -> None:
        mock_service = AsyncMock(spec=MarkedForDeletionService)
        mock_service.get_expired_marks = AsyncMock(return_value=[])

        with (
            patch("opi.jobs.reconciliation.MarkedForDeletionService", return_value=mock_service),
            patch("opi.jobs.reconciliation.settings") as mock_settings,
        ):
            mock_settings.DELETION_GRACE_PERIOD_DAYS = 14
            results = await cleanup_project("myproject")

        mock_service.get_expired_marks.assert_called_once_with(14, project_name="myproject")


# --- _purge_backup_data tests ---


class TestPurgeBackupData:
    @pytest.mark.asyncio
    async def test_incomplete_metadata_keeps_mark(self) -> None:
        """When backup metadata is incomplete, the mark should be retained."""
        mock_service = AsyncMock(spec=MarkedForDeletionService)
        mark = _make_mark_row(
            resource_type="backup_data",
            resource_name="backup-bucket/prefix",
            mark_id="keep-this-mark",
        )
        mark["metadata"] = {"s3_bucket": "bucket", "s3_prefix": "prefix"}
        # Missing kopia_password

        results: dict[str, list] = {"purged": [], "errors": []}

        with patch("opi.jobs.reconciliation.settings") as mock_settings:
            mock_settings.BACKUP_S3_ENDPOINT = "s3.example.com"
            mock_settings.BACKUP_S3_ACCESS_KEY = "key"
            mock_settings.BACKUP_S3_SECRET_KEY = "secret"
            mock_settings.BACKUP_S3_USE_TLS = True
            await _purge_backup_data(mark, mock_service, results, dry_run=False)

        # Mark should NOT be deleted
        mock_service.delete_mark.assert_not_called()
        # Error should be recorded
        assert len(results["errors"]) == 1
        assert "Incomplete backup metadata" in results["errors"][0]
        assert "retained" in results["errors"][0]

    @pytest.mark.asyncio
    async def test_no_snapshots_purges_mark(self) -> None:
        """When Kopia has no snapshots, the mark should be deleted."""
        mock_service = AsyncMock(spec=MarkedForDeletionService)
        mark = _make_mark_row(
            resource_type="backup_data",
            resource_name="backup-bucket/prefix",
        )
        mark["metadata"] = {
            "s3_bucket": "bucket",
            "s3_prefix": "prefix",
            "kopia_password": "pass123",
        }

        results: dict[str, list] = {"purged": [], "errors": []}

        mock_kopia_instance = AsyncMock()
        mock_kopia_instance.list_snapshots = AsyncMock(return_value=[])

        mock_kopia_cls = MagicMock()
        mock_kopia_cls.is_kopia_available = True
        mock_kopia_cls.return_value = mock_kopia_instance
        mock_repo_config_cls = MagicMock()

        with (
            patch("opi.jobs.reconciliation.settings") as mock_settings,
            patch.dict(
                "sys.modules",
                {
                    "opi.connectors.kopia": MagicMock(
                        KopiaConnector=mock_kopia_cls,
                        KopiaRepositoryConfig=mock_repo_config_cls,
                    )
                },
            ),
        ):
            mock_settings.BACKUP_S3_ENDPOINT = "s3.example.com"
            mock_settings.BACKUP_S3_ACCESS_KEY = "key"
            mock_settings.BACKUP_S3_SECRET_KEY = "secret"
            mock_settings.BACKUP_S3_USE_TLS = True
            await _purge_backup_data(mark, mock_service, results, dry_run=False)

        mock_service.delete_mark.assert_called_once_with(mark["id"])
        assert len(results["purged"]) == 1

    @pytest.mark.asyncio
    async def test_partial_snapshot_deletion_keeps_mark(self) -> None:
        """When only some snapshots are deleted, mark should be retained for retry."""
        mock_service = AsyncMock(spec=MarkedForDeletionService)
        mark = _make_mark_row(
            resource_type="backup_data",
            resource_name="backup-bucket/prefix",
        )
        mark["metadata"] = {
            "s3_bucket": "bucket",
            "s3_prefix": "prefix",
            "kopia_password": "pass123",
        }

        results: dict[str, list] = {"purged": [], "errors": []}

        snapshot_1 = MagicMock(snapshot_id="snap-1")
        snapshot_2 = MagicMock(snapshot_id="snap-2")

        mock_kopia_instance = AsyncMock()
        mock_kopia_instance.list_snapshots = AsyncMock(return_value=[snapshot_1, snapshot_2])
        # First snapshot succeeds, second fails
        mock_kopia_instance.delete_snapshot = AsyncMock(side_effect=[True, False])

        mock_kopia_cls = MagicMock()
        mock_kopia_cls.is_kopia_available = True
        mock_kopia_cls.return_value = mock_kopia_instance
        mock_repo_config_cls = MagicMock()

        with (
            patch("opi.jobs.reconciliation.settings") as mock_settings,
            patch.dict(
                "sys.modules",
                {
                    "opi.connectors.kopia": MagicMock(
                        KopiaConnector=mock_kopia_cls,
                        KopiaRepositoryConfig=mock_repo_config_cls,
                    )
                },
            ),
        ):
            mock_settings.BACKUP_S3_ENDPOINT = "s3.example.com"
            mock_settings.BACKUP_S3_ACCESS_KEY = "key"
            mock_settings.BACKUP_S3_SECRET_KEY = "secret"
            mock_settings.BACKUP_S3_USE_TLS = True
            await _purge_backup_data(mark, mock_service, results, dry_run=False)

        # Mark should NOT be deleted (partial success)
        mock_service.delete_mark.assert_not_called()
        assert results["purged"][0]["snapshots_deleted"] == 1

    @pytest.mark.asyncio
    async def test_the_offsite_prefix_is_removed_before_the_local_snapshots(self) -> None:
        """Project deletion also drops the offsite copy, via the same mark."""
        mock_service = AsyncMock(spec=MarkedForDeletionService)
        mark = _make_mark_row(resource_type="backup_data", resource_name="backup-bucket/prefix")
        mark["metadata"] = {"s3_bucket": "bucket", "s3_prefix": "prefix", "kopia_password": "pass123"}
        results: dict[str, list] = {"purged": [], "errors": []}

        mock_kopia_instance = AsyncMock()
        mock_kopia_instance.list_snapshots = AsyncMock(return_value=[])
        mock_kopia_cls = MagicMock(is_kopia_available=True, return_value=mock_kopia_instance)

        with (
            patch("opi.jobs.reconciliation.settings") as mock_settings,
            patch("opi.jobs.reconciliation.remove_offsite_prefix", AsyncMock(return_value=True)) as remove_offsite,
            patch.dict(
                "sys.modules",
                {"opi.connectors.kopia": MagicMock(KopiaConnector=mock_kopia_cls, KopiaRepositoryConfig=MagicMock())},
            ),
        ):
            mock_settings.BACKUP_S3_ENDPOINT = "s3.example.com"
            mock_settings.BACKUP_S3_ACCESS_KEY = "key"
            mock_settings.BACKUP_S3_SECRET_KEY = "secret"
            mock_settings.BACKUP_S3_USE_TLS = True
            await _purge_backup_data(mark, mock_service, results, dry_run=False)

        remove_offsite.assert_awaited_once_with("prefix")
        mock_service.delete_mark.assert_called_once_with(mark["id"])

    @pytest.mark.asyncio
    async def test_a_failing_offsite_removal_keeps_the_mark_and_skips_the_local_purge(self) -> None:
        """A retry on the next reconciliation tick needs the mark to still be there."""
        mock_service = AsyncMock(spec=MarkedForDeletionService)
        mark = _make_mark_row(resource_type="backup_data", resource_name="backup-bucket/prefix")
        mark["metadata"] = {"s3_bucket": "bucket", "s3_prefix": "prefix", "kopia_password": "pass123"}
        results: dict[str, list] = {"purged": [], "errors": []}

        with (
            patch("opi.jobs.reconciliation.settings") as mock_settings,
            patch("opi.jobs.reconciliation.remove_offsite_prefix", AsyncMock(return_value=False)),
            patch("opi.connectors.kopia.KopiaConnector") as mock_kopia_cls,
        ):
            mock_settings.BACKUP_S3_ENDPOINT = "s3.example.com"
            mock_settings.BACKUP_S3_ACCESS_KEY = "key"
            mock_settings.BACKUP_S3_SECRET_KEY = "secret"
            mock_settings.BACKUP_S3_USE_TLS = True
            await _purge_backup_data(mark, mock_service, results, dry_run=False)

        mock_service.delete_mark.assert_not_called()
        mock_kopia_cls.assert_not_called()
        assert any("offsite" in error for error in results["errors"])

    @pytest.mark.asyncio
    async def test_a_dry_run_does_not_touch_the_offsite_prefix(self) -> None:
        mock_service = AsyncMock(spec=MarkedForDeletionService)
        mark = _make_mark_row(resource_type="backup_data", resource_name="backup-bucket/prefix")
        mark["metadata"] = {"s3_bucket": "bucket", "s3_prefix": "prefix", "kopia_password": "pass123"}
        results: dict[str, list] = {"purged": [], "errors": []}

        mock_kopia_instance = AsyncMock()
        mock_kopia_instance.list_snapshots = AsyncMock(return_value=[])
        mock_kopia_cls = MagicMock(is_kopia_available=True, return_value=mock_kopia_instance)

        with (
            patch("opi.jobs.reconciliation.settings") as mock_settings,
            patch("opi.jobs.reconciliation.remove_offsite_prefix", AsyncMock()) as remove_offsite,
            patch.dict(
                "sys.modules",
                {"opi.connectors.kopia": MagicMock(KopiaConnector=mock_kopia_cls, KopiaRepositoryConfig=MagicMock())},
            ),
        ):
            mock_settings.BACKUP_S3_ENDPOINT = "s3.example.com"
            mock_settings.BACKUP_S3_ACCESS_KEY = "key"
            mock_settings.BACKUP_S3_SECRET_KEY = "secret"
            mock_settings.BACKUP_S3_USE_TLS = True
            await _purge_backup_data(mark, mock_service, results, dry_run=True)

        remove_offsite.assert_not_awaited()


class TestBuildExpectedResourcesV2:
    """Schema-v2 shapes as they exist in production project files.

    Regression: the builder only read deployment-level ``services`` with
    legacy names (``database``/``minio``), so the expected set was empty for
    v2 projects and the restored->unmark safety never fired (waggl-9et).
    """

    def _waggl_shape(self) -> dict:
        """Mirrors waggl-9et.yaml: service on the catalog component, none on deployment."""
        return {
            "name": "waggl-9et",
            "schema-version": 2.2,
            "components": [
                {
                    "name": "backend",
                    "services": [
                        "publish-on-web",
                        "keycloak",
                        {"persistent-storage": {"config": [{"name": "data", "size": "100Mi"}]}},
                        "postgresql-database",
                    ],
                },
                {"name": "frontend", "services": ["publish-on-web"]},
            ],
            "deployments": [
                {
                    "name": "productie",
                    "cluster": "odcn-production",
                    "namespace": "waggl-9et",
                    "components": [{"reference": "frontend"}, {"reference": "backend"}],
                }
            ],
        }

    def test_component_catalog_service_is_seen(self) -> None:
        with (
            patch("opi.services.expected_resources.get_prefixed_namespace", side_effect=lambda c, ns: f"rig-prd-{ns}"),
            patch("opi.services.expected_resources.get_backup_bucket_name", return_value="backup-bucket"),
        ):
            result = build_expected_resources([self._waggl_shape()])
        assert ("waggl_9et_productie", "odcn-production") in result["postgresql_database"]
        assert ("waggl_9et_productie", "odcn-production") in result["postgresql_user"]

    def test_deployment_level_plain_string_is_seen(self) -> None:
        """regel-k4c style: schema 2.2 with plain-string deployment-level services."""
        yamls = [
            {
                "name": "regel-k4c",
                "schema-version": 2.2,
                "components": [],
                "deployments": [
                    {
                        "name": "regelrecht",
                        "cluster": "odcn-production",
                        "namespace": "regel-k4c",
                        "services": ["postgresql-database"],
                    }
                ],
            }
        ]
        with (
            patch("opi.services.expected_resources.get_prefixed_namespace", side_effect=lambda c, ns: f"rig-prd-{ns}"),
            patch("opi.services.expected_resources.get_backup_bucket_name", return_value="backup-bucket"),
        ):
            result = build_expected_resources(yamls)
        assert ("regel_k4c_regelrecht", "odcn-production") in result["postgresql_database"]

    def test_generation_suffix_on_database_not_user(self) -> None:
        """Clone/restore generation versions the database name, never the username."""
        yamls = [
            {
                "name": "regel-k4c",
                "schema-version": 2.2,
                "components": [],
                "deployments": [
                    {
                        "name": "pr748",
                        "cluster": "odcn-production",
                        "namespace": "regel-k4c",
                        "services": [{"reference": "postgresql-database", "config": {"generation": 1}}],
                    }
                ],
            }
        ]
        with (
            patch("opi.services.expected_resources.get_prefixed_namespace", side_effect=lambda c, ns: f"rig-prd-{ns}"),
            patch("opi.services.expected_resources.get_backup_bucket_name", return_value="backup-bucket"),
        ):
            result = build_expected_resources(yamls)
        assert ("regel_k4c_pr748_v1", "odcn-production") in result["postgresql_database"]
        assert ("regel_k4c_pr748", "odcn-production") in result["postgresql_user"]

    def test_minio_storage_v2_name(self) -> None:
        yamls = [
            {
                "name": "amt-odc-prd",
                "schema-version": 2,
                "components": [],
                "deployments": [
                    {
                        "name": "productie",
                        "cluster": "odcn-production",
                        "namespace": "amt-odc-prd",
                        "services": ["minio-storage"],
                    }
                ],
            }
        ]
        with (
            patch("opi.services.expected_resources.get_prefixed_namespace", side_effect=lambda c, ns: f"rig-prd-{ns}"),
            patch("opi.services.expected_resources.get_backup_bucket_name", return_value="backup-bucket"),
        ):
            result = build_expected_resources(yamls)
        assert len(result["minio_bucket"]) == 1
        assert len(result["minio_user"]) == 1


class TestExpectedResourcesNamespaceManifestsAndRealm:
    """RC-552 A1-A3: namespace, deployment_manifests and keycloak_realm in the expected set,
    so the purge can never take down a deployment that is back under the same name."""

    def _yaml(
        self,
        project: str = "myproject",
        deployment: str = "main",
        cluster: str = "local",
        namespace: str = "myproject",
    ) -> dict:
        return {
            "name": project,
            "deployments": [
                {
                    "name": deployment,
                    "cluster": cluster,
                    "namespace": namespace,
                    "services": [],
                }
            ],
        }

    def test_namespace_is_expected(self) -> None:
        with (
            patch("opi.services.expected_resources.get_prefixed_namespace", side_effect=lambda c, ns: f"{c}-{ns}"),
            patch("opi.services.expected_resources.get_backup_bucket_name", return_value="backup-bucket"),
        ):
            result = build_expected_resources([self._yaml()])
        assert ("local-myproject", "local") in result["namespace"]

    def test_deployment_manifests_is_expected(self) -> None:
        result = build_expected_resources([self._yaml()])
        assert (generate_deployment_manifests_resource_name("local", "myproject", "main"), "local") in result[
            "deployment_manifests"
        ]

    def test_keycloak_realm_is_expected(self) -> None:
        result = build_expected_resources([self._yaml()])
        assert (generate_project_realm_name("myproject", "local"), "local") in result["keycloak_realm"]

    def test_without_cluster_nothing_is_added(self) -> None:
        result = build_expected_resources([self._yaml(cluster="")])
        assert result["namespace"] == set()
        assert result["deployment_manifests"] == set()
        assert result["keycloak_realm"] == set()

    def test_without_declared_namespace_only_namespace_is_absent(self) -> None:
        """deployment_manifests and keycloak_realm need only a cluster; namespace needs
        the deployment to declare one (it is only ever marked when it does)."""
        result = build_expected_resources([self._yaml(namespace="")])
        assert result["namespace"] == set()
        assert (generate_deployment_manifests_resource_name("local", "myproject", "main"), "local") in result[
            "deployment_manifests"
        ]
        assert (generate_project_realm_name("myproject", "local"), "local") in result["keycloak_realm"]

    def test_namespace_shared_by_two_deployments_is_one_entry(self) -> None:
        """A namespace two deployments declare stays expected once either is live, and each
        deployment still gets its own deployment_manifests entry."""
        yamls = [
            {
                "name": "myproject",
                "deployments": [
                    {"name": "main", "cluster": "local", "namespace": "shared", "services": []},
                    {"name": "second", "cluster": "local", "namespace": "shared", "services": []},
                ],
            }
        ]
        with (
            patch("opi.services.expected_resources.get_prefixed_namespace", side_effect=lambda c, ns: f"{c}-{ns}"),
            patch("opi.services.expected_resources.get_backup_bucket_name", return_value="backup-bucket"),
        ):
            result = build_expected_resources(yamls)
        assert result["namespace"] == {("local-shared", "local")}
        assert len(result["deployment_manifests"]) == 2


# --- purge safety gate tests ---


class TestPurgeSafetyGates:
    """Nothing that is actively used may ever be purged.

    Two independent gates, both re-checked at purge time:
    1. Expected-set membership: a mark whose resource is back in the project
       YAMLs is unmarked, not purged (the waggl-9et scenario).
    2. Active connections: a marked database with live connections is refused
       and reported, never dropped.
    """

    def _db_mark(self, name: str = "waggl_9et_productie") -> dict:
        return {
            "id": "mark-1",
            "resource_type": "postgresql_database",
            "resource_name": name,
            "project_name": "waggl-9et",
            "deployment_name": "productie",
            "cluster": "odcn-production",
        }

    @pytest.mark.asyncio
    async def test_mark_in_expected_set_is_unmarked_not_purged(self) -> None:
        from opi.jobs.reconciliation import _purge_marks

        mock_service = AsyncMock(spec=MarkedForDeletionService)
        results: dict = {"purged": [], "errors": []}
        expected = {"postgresql_database": {("waggl_9et_productie", "odcn-production")}}

        with patch("opi.jobs.reconciliation.shared_postgres_servers") as mock_servers:
            await _purge_marks([self._db_mark()], mock_service, results, dry_run=False, expected=expected)

        mock_servers.assert_not_called()
        mock_service.delete_mark.assert_awaited_once_with("mark-1")
        assert results["unmarked"] == [
            {"type": "postgresql_database", "name": "waggl_9et_productie", "cluster": "odcn-production"}
        ]
        assert results["purged"] == []

    @pytest.mark.asyncio
    async def test_database_with_active_connections_is_refused(self) -> None:
        from opi.jobs.reconciliation import _purge_postgres_database

        mock_connector = AsyncMock()
        mock_connector.count_active_connections = AsyncMock(return_value=5)
        mock_service = AsyncMock(spec=MarkedForDeletionService)
        results: dict = {"purged": [], "errors": []}

        await _purge_postgres_database(mock_connector, self._db_mark(), mock_service, results, dry_run=False)

        mock_connector.delete_database.assert_not_called()
        mock_service.delete_mark.assert_not_called()
        assert results["purged"] == []
        assert len(results["refused"]) == 1
        assert "5 active connection(s)" in results["refused"][0]["reason"]

    @pytest.mark.asyncio
    async def test_database_without_connections_is_purged(self) -> None:
        from opi.jobs.reconciliation import _purge_postgres_database

        mock_connector = AsyncMock()
        mock_connector.count_active_connections = AsyncMock(return_value=0)
        mock_service = AsyncMock(spec=MarkedForDeletionService)
        results: dict = {"purged": [], "errors": []}

        mark = self._db_mark(name="regel_k4c_pr375")
        await _purge_postgres_database(mock_connector, mark, mock_service, results, dry_run=False)

        mock_connector.delete_database.assert_awaited_once_with("regel_k4c_pr375")
        mock_service.delete_mark.assert_awaited_once()
        assert results["purged"] == [{"type": "postgresql_database", "name": "regel_k4c_pr375"}]

    def _server(self, version: str, host: str, *, names: list[str] = (), fails: bool = False) -> Any:  # type: ignore[assignment]
        from opi.jobs.shared_postgres import SharedPostgresServer

        connector = AsyncMock()
        if fails:
            connector.list_databases = AsyncMock(side_effect=ConnectionError("geen antwoord"))
            connector.list_users = AsyncMock(side_effect=ConnectionError("geen antwoord"))
        else:
            connector.list_databases = AsyncMock(return_value=[{"name": n} for n in names])
            connector.list_users = AsyncMock(return_value=[{"username": n} for n in names])
            connector.count_active_connections = AsyncMock(return_value=0)
        # ``databases``/``roles`` set directly too, so a test may use this server without
        # going through ``load_inventory()`` first.
        return SharedPostgresServer(
            version=version,
            host=host,
            connector=connector,
            databases=None if fails else set(names),
            roles=None if fails else set(names),
        )

    @pytest.mark.asyncio
    async def test_the_mark_is_purged_against_the_server_that_actually_holds_it(self) -> None:
        """RC-515: one of two shared servers, picked by which one has the database."""
        from opi.jobs.reconciliation import _purge_marks
        from opi.jobs.shared_postgres import SharedPostgresServers

        server_17 = self._server("17", "h17")
        server_18 = self._server("18", "h18", names=["waggl_9et_productie"])
        servers = SharedPostgresServers(servers=[server_17, server_18])
        mock_service = AsyncMock(spec=MarkedForDeletionService)
        results: dict = {"purged": [], "errors": []}

        with patch("opi.jobs.reconciliation.shared_postgres_servers", return_value=servers):
            await _purge_marks([self._db_mark()], mock_service, results, dry_run=False, expected={})

        server_18.connector.delete_database.assert_awaited_once_with("waggl_9et_productie")
        server_17.connector.delete_database.assert_not_called()
        assert results["purged"] == [{"type": "postgresql_database", "name": "waggl_9et_productie"}]

    @pytest.mark.asyncio
    async def test_a_mark_is_left_when_no_server_is_known_to_hold_it(self) -> None:
        """A server that did not answer makes the holder unknown; purging elsewhere would
        delete the administration of a live database, so the mark is left for the next run."""
        from opi.jobs.reconciliation import _purge_marks
        from opi.jobs.shared_postgres import SharedPostgresServers

        server_17 = self._server("17", "h17", fails=True)
        server_18 = self._server("18", "h18")
        servers = SharedPostgresServers(servers=[server_17, server_18])
        mock_service = AsyncMock(spec=MarkedForDeletionService)
        results: dict = {"purged": [], "errors": []}

        with patch("opi.jobs.reconciliation.shared_postgres_servers", return_value=servers):
            await _purge_marks([self._db_mark()], mock_service, results, dry_run=False, expected={})

        server_17.connector.delete_database.assert_not_called()
        server_18.connector.delete_database.assert_not_called()
        mock_service.delete_mark.assert_not_called()
        assert results["purged"] == []
        assert "geen antwoord" in results["errors"][0]

    @pytest.mark.asyncio
    async def test_purge_on_holder_skips_when_the_holder_is_unknown(self) -> None:
        """Isolates the skip from ``_purge_marks``'s own exception handling."""
        from opi.jobs.reconciliation import _purge_on_holder, _purge_postgres_database
        from opi.jobs.shared_postgres import SharedPostgresServers

        servers = SharedPostgresServers(servers=[self._server("17", "h17", fails=True)])
        mock_service = AsyncMock(spec=MarkedForDeletionService)
        results: dict = {"purged": [], "errors": []}

        await _purge_on_holder(servers, self._db_mark(), _purge_postgres_database, mock_service, results, dry_run=False)

        servers.servers[0].connector.count_active_connections.assert_not_called()
        servers.servers[0].connector.delete_database.assert_not_called()
        mock_service.delete_mark.assert_not_called()
        assert results["purged"] == []

    @pytest.mark.asyncio
    async def test_purge_on_holder_purges_against_the_server_that_has_it(self) -> None:
        from opi.jobs.reconciliation import _purge_on_holder, _purge_postgres_database
        from opi.jobs.shared_postgres import SharedPostgresServers

        server = self._server("18", "h18", names=["waggl_9et_productie"])
        servers = SharedPostgresServers(servers=[server])
        mock_service = AsyncMock(spec=MarkedForDeletionService)
        results: dict = {"purged": [], "errors": []}

        await _purge_on_holder(servers, self._db_mark(), _purge_postgres_database, mock_service, results, dry_run=False)

        server.connector.delete_database.assert_awaited_once_with("waggl_9et_productie")
        assert results["purged"] == [{"type": "postgresql_database", "name": "waggl_9et_productie"}]


class TestMarkOutcomeIsRecorded:
    """RC-554: each purge function records the outcome in the audit log, except the
    'try again next night' cases, which change nothing and would write the same row
    every night otherwise."""

    def _db_mark(self, name: str = "regel_k4c_pr375") -> dict:
        return {
            "id": "mark-1",
            "resource_type": "postgresql_database",
            "resource_name": name,
            "project_name": "regel-k4c",
            "deployment_name": "pr375",
            "cluster": "odcn-production",
        }

    @pytest.mark.asyncio
    async def test_a_successful_purge_records_the_purged_outcome(self) -> None:
        from opi.jobs.reconciliation import _purge_postgres_database

        mock_connector = AsyncMock()
        mock_connector.count_active_connections = AsyncMock(return_value=0)
        mock_service = AsyncMock(spec=MarkedForDeletionService)
        results: dict = {"purged": [], "errors": []}
        mark = self._db_mark()

        with patch("opi.jobs.reconciliation.record_mark_outcome", AsyncMock()) as record_mock:
            await _purge_postgres_database(mock_connector, mark, mock_service, results, dry_run=False)

        record_mock.assert_awaited_once_with(mark, "purged")

    @pytest.mark.asyncio
    async def test_active_connections_record_a_refused_outcome_with_its_cause(self) -> None:
        from opi.jobs.reconciliation import _purge_postgres_database

        mock_connector = AsyncMock()
        mock_connector.count_active_connections = AsyncMock(return_value=3)
        mock_service = AsyncMock(spec=MarkedForDeletionService)
        results: dict = {"purged": [], "errors": []}
        mark = self._db_mark()

        with patch("opi.jobs.reconciliation.record_mark_outcome", AsyncMock()) as record_mock:
            await _purge_postgres_database(mock_connector, mark, mock_service, results, dry_run=False)

        record_mock.assert_awaited_once_with(mark, "refused", cause="active-connections")

    @pytest.mark.asyncio
    async def test_a_failed_purge_records_a_refused_outcome_with_cause_error(self) -> None:
        from opi.jobs.reconciliation import _purge_postgres_database

        mock_connector = AsyncMock()
        mock_connector.count_active_connections = AsyncMock(return_value=0)
        mock_connector.delete_database = AsyncMock(side_effect=RuntimeError("boom"))
        mock_service = AsyncMock(spec=MarkedForDeletionService)
        results: dict = {"purged": [], "errors": []}
        mark = self._db_mark()

        with patch("opi.jobs.reconciliation.record_mark_outcome", AsyncMock()) as record_mock:
            await _purge_postgres_database(mock_connector, mark, mock_service, results, dry_run=False)

        record_mock.assert_awaited_once_with(mark, "refused", cause="error")

    @pytest.mark.asyncio
    async def test_an_unanswering_shared_server_records_no_outcome(self) -> None:
        """Will be retried next night without anything having changed: no row."""
        from opi.jobs.reconciliation import _purge_on_holder, _purge_postgres_database
        from opi.jobs.shared_postgres import SharedPostgresServers

        servers = SharedPostgresServers(servers=[self._server_that_fails_to_answer()])
        mock_service = AsyncMock(spec=MarkedForDeletionService)
        results: dict = {"purged": [], "errors": []}

        with patch("opi.jobs.reconciliation.record_mark_outcome", AsyncMock()) as record_mock:
            await _purge_on_holder(
                servers, self._db_mark(), _purge_postgres_database, mock_service, results, dry_run=False
            )

        record_mock.assert_not_called()

    def _server_that_fails_to_answer(self) -> Any:
        from opi.jobs.shared_postgres import SharedPostgresServer

        connector = AsyncMock()
        connector.list_databases = AsyncMock(side_effect=ConnectionError("geen antwoord"))
        connector.list_users = AsyncMock(side_effect=ConnectionError("geen antwoord"))
        return SharedPostgresServer(version="17", host="h17", connector=connector, databases=None, roles=None)

    @pytest.mark.asyncio
    async def test_a_namespace_still_holding_other_marks_records_no_outcome(self) -> None:
        """Will be retried next night once the other marks have been cleared: no row."""
        from opi.jobs.reconciliation import _purge_namespace

        mock_service = AsyncMock(spec=MarkedForDeletionService)
        mock_service.get_marks_in_namespace = AsyncMock(
            return_value=[{"id": "mark-1"}, {"id": "mark-2", "resource_type": "pvc"}]
        )
        results: dict = {"purged": [], "errors": []}
        mark = {"id": "mark-1", "resource_type": "namespace", "resource_name": "regel-k4c-pr375", "cluster": "local"}

        with patch("opi.jobs.reconciliation.record_mark_outcome", AsyncMock()) as record_mock:
            await _purge_namespace(mark, mock_service, results, dry_run=False)

        record_mock.assert_not_called()
        assert results["purged"] == []

    @pytest.mark.asyncio
    async def test_a_namespace_purge_records_the_purged_outcome(self) -> None:
        from opi.jobs.reconciliation import _purge_namespace

        mock_service = AsyncMock(spec=MarkedForDeletionService)
        mock_service.get_marks_in_namespace = AsyncMock(return_value=[])
        results: dict = {"purged": [], "errors": []}
        mark = {"id": "mark-1", "resource_type": "namespace", "resource_name": "regel-k4c-pr375", "cluster": "local"}

        with (
            patch("opi.connectors.kubectl.KubectlConnector.delete_namespace", AsyncMock(return_value=True)),
            patch("opi.jobs.reconciliation.record_mark_outcome", AsyncMock()) as record_mock,
        ):
            await _purge_namespace(mark, mock_service, results, dry_run=False)

        record_mock.assert_awaited_once_with(mark, "purged")

    @pytest.mark.asyncio
    async def test_an_argocd_app_still_present_records_no_outcome(self) -> None:
        """Will be retried next night once the app is actually gone: no row."""
        from opi.jobs.reconciliation import _purge_deployment_manifests

        mock_service = AsyncMock(spec=MarkedForDeletionService)
        results: dict = {"purged": [], "errors": []}
        mark = {
            "id": "mark-1",
            "resource_type": "deployment_manifests",
            "resource_name": "regel-k4c-pr375",
            "project_name": "regel-k4c",
            "deployment_name": "pr375",
            "cluster": "local",
            "metadata": {"argocd_app_name": "regel-k4c-pr375", "repository_name": "main"},
        }
        mock_argo = AsyncMock()
        mock_argo.application_exists = AsyncMock(return_value=True)

        with (
            patch("opi.connectors.create_argo_connector", return_value=mock_argo),
            patch("opi.jobs.reconciliation.record_mark_outcome", AsyncMock()) as record_mock,
        ):
            await _purge_deployment_manifests(mark, mock_service, results, dry_run=False)

        record_mock.assert_not_called()
        assert results["purged"] == []

    @pytest.mark.asyncio
    async def test_cleanup_project_sets_the_run_before_purging(self) -> None:
        from opi.jobs.reconciliation import cleanup_project

        with (
            patch("opi.jobs.reconciliation.set_run") as set_run_mock,
            patch("opi.jobs.reconciliation.MarkedForDeletionService") as mock_service_cls,
        ):
            mock_service_cls.return_value.get_expired_marks = AsyncMock(return_value=[])
            await cleanup_project("regel-k4c", grace_period_days=3, dry_run=True)

        set_run_mock.assert_called_once_with(3, True)

    @pytest.mark.asyncio
    async def test_reconcile_sets_the_run_before_purging(self) -> None:
        with (
            patch("opi.jobs.reconciliation.MarkedForDeletionService") as mock_service_cls,
            patch("opi.jobs.reconciliation.set_run") as set_run_mock,
        ):
            mock_service_cls.return_value.get_expired_marks = AsyncMock(return_value=[])
            mock_service_cls.return_value.get_all_marks = AsyncMock(return_value=[])
            await reconcile([], grace_period_days=5, dry_run=False)

        set_run_mock.assert_called_once_with(5, False)


class TestRealmPurgeSummary:
    """RC-554: the summary of a realm purge that only had leftovers to remove."""

    def _mark(self) -> dict:
        return {"id": "mark-1", "resource_type": "keycloak_realm", "resource_name": "x", "project_name": "regel-k4c"}

    def test_a_realm_already_gone_with_leftovers_gets_a_summary(self) -> None:
        from opi.jobs.reconciliation import _realm_purge_summary
        from opi.manager.keycloak_manager import RealmCleanupResult

        result = RealmCleanupResult(
            ran=True,
            operations=[
                {"type": "keycloak_realm_deletion", "target": "x", "status": "not_found"},
                {"type": "keycloak_user_deletion", "target": "y", "status": "success"},
                {"type": "keycloak_platform_client_deletion", "target": "z", "status": "success"},
            ],
        )

        summary = _realm_purge_summary(self._mark(), "x", result)
        assert summary == "regel-k4c: realm x was al weg, achtergebleven admin en platform-client verwijderd"

    def test_a_realm_already_gone_without_leftovers_gets_no_summary(self) -> None:
        """Nothing extra happened, so the default generated summary stands."""
        from opi.jobs.reconciliation import _realm_purge_summary
        from opi.manager.keycloak_manager import RealmCleanupResult

        result = RealmCleanupResult(
            ran=True,
            operations=[{"type": "keycloak_realm_deletion", "target": "x", "status": "not_found"}],
        )

        assert _realm_purge_summary(self._mark(), "x", result) is None

    def test_a_present_realm_gets_no_leftover_summary_even_with_other_successes(self) -> None:
        """Only an absent realm justifies this summary; a normal purge uses the generic one."""
        from opi.jobs.reconciliation import _realm_purge_summary
        from opi.manager.keycloak_manager import RealmCleanupResult

        result = RealmCleanupResult(
            ran=True,
            operations=[
                {"type": "keycloak_realm_deletion", "target": "x", "status": "success"},
                {"type": "keycloak_user_deletion", "target": "y", "status": "success"},
                {"type": "keycloak_platform_client_deletion", "target": "z", "status": "success"},
            ],
        )

        assert _realm_purge_summary(self._mark(), "x", result) is None


class TestPurgeSeaweedfs:
    """De SeaweedFS-tak van ``_purge_marks``: volgorde, en het cluster dat de dienst niet levert."""

    def _marks(self) -> list[dict]:
        # Met opzet in de verkeerde volgorde: de purge moet zelf policy, user, bucket zetten.
        return [
            {"id": "m-bucket", "resource_type": "seaweedfs_bucket", "resource_name": "proj-dep"},
            {"id": "m-policy", "resource_type": "seaweedfs_policy", "resource_name": "proj_dep-proj-dep-policy"},
            {"id": "m-user", "resource_type": "seaweedfs_user", "resource_name": "proj_dep"},
        ]

    @pytest.mark.asyncio
    async def test_policy_user_bucket_in_die_volgorde(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from opi.jobs.reconciliation import _purge_marks

        connector = AsyncMock()
        monkeypatch.setattr("opi.jobs.reconciliation.SeaweedfsConnector.is_configured", lambda: True)
        monkeypatch.setattr("opi.jobs.reconciliation.create_seaweedfs_connector", lambda: connector)
        service = AsyncMock(spec=MarkedForDeletionService)
        results: dict = {"purged": [], "errors": []}

        await _purge_marks(self._marks(), service, results, dry_run=False)

        volgorde = [aanroep[0] for aanroep in connector.method_calls]
        assert volgorde == ["delete_policy", "delete_user", "delete_bucket"]
        assert [item["name"] for item in results["purged"]] == [
            "proj_dep-proj-dep-policy",
            "proj_dep",
            "proj-dep",
        ]

    @pytest.mark.asyncio
    async def test_een_cluster_zonder_seaweedfs_raakt_geen_connector_aan(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from opi.jobs.reconciliation import _purge_marks

        monkeypatch.setattr("opi.jobs.reconciliation.SeaweedfsConnector.is_configured", lambda: False)
        aangemaakt = AsyncMock()
        monkeypatch.setattr("opi.jobs.reconciliation.create_seaweedfs_connector", lambda: aangemaakt)
        service = AsyncMock(spec=MarkedForDeletionService)
        results: dict = {"purged": [], "errors": []}

        await _purge_marks(self._marks(), service, results, dry_run=False)

        assert results["purged"] == []
        assert aangemaakt.method_calls == []

    @pytest.mark.asyncio
    async def test_dry_run_verwijdert_de_markering_niet(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from opi.jobs.reconciliation import _purge_marks

        connector = AsyncMock()
        monkeypatch.setattr("opi.jobs.reconciliation.SeaweedfsConnector.is_configured", lambda: True)
        monkeypatch.setattr("opi.jobs.reconciliation.create_seaweedfs_connector", lambda: connector)
        service = AsyncMock(spec=MarkedForDeletionService)
        results: dict = {"purged": [], "errors": []}

        await _purge_marks(self._marks(), service, results, dry_run=True)

        connector.delete_bucket.assert_not_awaited()
        service.delete_mark.assert_not_awaited()
        assert [item["name"] for item in results["purged"]] == [
            "proj_dep-proj-dep-policy",
            "proj_dep",
            "proj-dep",
        ]

    @pytest.mark.asyncio
    async def test_een_mislukte_purge_komt_in_errors_en_stopt_de_rest_niet(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from opi.jobs.reconciliation import _purge_marks

        connector = AsyncMock()
        connector.delete_policy.side_effect = RuntimeError("boem")
        monkeypatch.setattr("opi.jobs.reconciliation.SeaweedfsConnector.is_configured", lambda: True)
        monkeypatch.setattr("opi.jobs.reconciliation.create_seaweedfs_connector", lambda: connector)
        service = AsyncMock(spec=MarkedForDeletionService)
        results: dict = {"purged": [], "errors": []}

        await _purge_marks(self._marks(), service, results, dry_run=False)

        assert "boem" in results["errors"][0]
        connector.delete_user.assert_awaited_once()
        connector.delete_bucket.assert_awaited_once()


# ---------------------------------------------------------------------------
# Real-Postgres tests for the ORM-backed MarkedForDeletionService
# ---------------------------------------------------------------------------


class TestMarkedForDeletionServiceRealDB:
    async def test_mark_upsert_refreshes_metadata_keeps_marked_at(self, orm_db):
        svc = MarkedForDeletionService()
        first = await svc.mark_resource("minio_bucket", "b1", "p1", "d1", "c1", {"namespace": "ns1"})
        assert first["metadata"] == {"namespace": "ns1"}
        again = await svc.mark_resource("minio_bucket", "b1", "p1-new", "d1", "c1", {"namespace": "ns2"})
        assert again["project_name"] == "p1-new"
        assert again["metadata"] == {"namespace": "ns2"}
        assert again["marked_at"] == first["marked_at"]  # grace-period start preserved
        assert len(await svc.get_all_marks()) == 1

    async def test_unmark_resource(self, orm_db):
        svc = MarkedForDeletionService()
        await svc.mark_resource("pvc", "v1", "p1", "d1", "c1")
        assert await svc.unmark_resource("pvc", "v1", "c1") is True
        assert await svc.unmark_resource("pvc", "v1", "c1") is False

    async def test_get_expired_marks_grace_and_project_filter(self, orm_db):
        svc = MarkedForDeletionService()
        await svc.mark_resource("db", "x", "p1", "d1", "c1")
        await svc.mark_resource("db", "y", "p2", "d1", "c1")
        assert len(await svc.get_expired_marks(0)) == 2  # grace 0 -> all past cutoff
        assert await svc.get_expired_marks(1) == []  # fresh marks are within grace
        assert len(await svc.get_expired_marks(0, project_name="p1")) == 1

    async def test_get_marks_for_project_and_delete(self, orm_db):
        svc = MarkedForDeletionService()
        m = await svc.mark_resource("db", "x", "p1", "d1", "c1")
        assert len(await svc.get_marks_for_project("p1")) == 1
        assert await svc.delete_mark(m["id"]) is True
        assert await svc.delete_mark(m["id"]) is False
        assert await svc.get_marks_for_project("p1") == []

    async def test_get_marks_in_namespace(self, orm_db):
        svc = MarkedForDeletionService()
        await svc.mark_resource("namespace", "ns1", "p1", "d1", "c1")
        await svc.mark_resource("pvc", "v1", "p1", "d1", "c1", {"namespace": "ns1"})
        await svc.mark_resource("pvc", "v2", "p1", "d1", "c1", {"namespace": "other"})
        names = sorted(m["resource_name"] for m in await svc.get_marks_in_namespace("ns1", "c1"))
        assert names == ["ns1", "v1"]
        assert await svc.get_marks_in_namespace("ns1", "other-cluster") == []


# --- build_expected_resources houdt de event loop niet vast ---


class TestBuildExpectedResourcesHoudtDeLoopNietVast:
    """De nachtelijke reconciliatie en de admin-endpoints draaien dit op de hele vloot.

    Zonder de gedeelde jsonpath-compiler en de directe deployment-lookup kostte een
    enkel project met 25 deployments ongeveer 1 s, met een jsonpath per deployment.
    """

    @pytest.mark.asyncio
    async def test_een_project_met_25_deployments_blokkeert_de_loop_niet(self) -> None:
        project_data = load_yaml_from_string(
            (Path(__file__).parent / "fixtures" / "projects" / "groot-project-25-deployments.yaml").read_text()
        )
        assert project_data is not None

        with count_jsonpath_compiles() as compiles:
            expected = build_expected_resources([project_data])

        assert expected
        # Counted rather than timed: a time limit measures the machine, a compile per
        # deployment is the cause itself.
        assert compiles.count < 25, f"{compiles.count} jsonpath compiles for 25 deployments: one per deployment again?"


class TestPurgeArgocdApplication:
    """#600: a confirmed orphan Application is purged by taking its file out of git, the
    same way the deployment removal does it. ArgoCD prunes the Application itself."""

    @staticmethod
    def _mark() -> dict:
        return {
            "id": "mark-1",
            "resource_type": "argocd_application",
            "resource_name": "kalis-orb-project",
            "project_name": "kalis-orb",
            "deployment_name": "",
            "cluster": "local",
            "metadata": {"path": "local/kalis-orb/kalis-orb-project-argocd-application.yaml"},
        }

    @staticmethod
    def _folder(tmp_path: Path, applications: dict[str, str]) -> Path:
        """An argo project folder: ``{application name: AppProject it names}`` plus that AppProject."""
        project_dir = tmp_path / "local" / "kalis-orb"
        project_dir.mkdir(parents=True)
        for name, appproject in applications.items():
            (project_dir / f"{name}-argocd-application.yaml").write_text(
                f"kind: Application\nmetadata:\n  name: {name}\nspec:\n  project: {appproject}\n"
            )
        (project_dir / "kalis-orb-kalis-orb-argocd-appproject.yaml").write_text(
            "kind: AppProject\nmetadata:\n  name: kalis-orb-kalis-orb\n"
        )
        return project_dir

    @staticmethod
    def _patches(tmp_path: Path, stack: ExitStack) -> tuple[AsyncMock, AsyncMock]:
        """The project manager, the workspace on the argo repo and the ArgoCD connector."""
        workspace = AsyncMock()
        workspace.get_working_dir = AsyncMock(return_value=str(tmp_path))

        async def _mutate_and_push(_message: str, mutate: Any) -> Any:
            return await mutate()

        workspace.mutate_and_push = AsyncMock(side_effect=_mutate_and_push)
        project_manager = AsyncMock()
        project_manager.get_argo_workspace = AsyncMock(return_value=workspace)
        project_manager._manifest_generator = MagicMock()
        manager_cls = MagicMock()
        manager_cls.return_value.__aenter__ = AsyncMock(return_value=project_manager)
        manager_cls.return_value.__aexit__ = AsyncMock(return_value=False)
        argo = AsyncMock()

        stack.enter_context(patch("opi.manager.project_manager.ProjectManager", manager_cls))
        stack.enter_context(patch("opi.connectors.create_argo_connector", return_value=argo))
        stack.enter_context(patch("opi.core.cluster_config.get_argo_namespace", return_value="argocd"))
        stack.enter_context(
            patch(
                "opi.jobs.reconciliation.get_project_store",
                return_value=MagicMock(get=MagicMock(return_value=MagicMock(filename="kalis-orb.yaml"))),
            )
        )
        stack.enter_context(patch("opi.jobs.reconciliation.record_mark_outcome", AsyncMock()))
        return workspace, argo

    @pytest.mark.asyncio
    async def test_the_file_and_its_appproject_go_in_one_commit(self, tmp_path: Path) -> None:
        from opi.jobs.reconciliation import _purge_argocd_application

        project_dir = self._folder(tmp_path, {"kalis-orb-project": "kalis-orb-kalis-orb"})
        service = AsyncMock(spec=MarkedForDeletionService)
        results: dict = {"purged": [], "errors": []}

        with ExitStack() as stack:
            workspace, argo = self._patches(tmp_path, stack)
            await _purge_argocd_application(self._mark(), service, results, dry_run=False)

        assert sorted(p.name for p in project_dir.glob("*.yaml")) == []
        assert workspace.mutate_and_push.await_count == 1
        argo.refresh_application.assert_awaited_once_with("user-applications", hard_refresh=True)
        assert results["purged"] == [{"type": "argocd_application", "name": "kalis-orb-project"}]
        service.delete_mark.assert_awaited_once_with("mark-1")

    @pytest.mark.asyncio
    async def test_the_appproject_stays_while_another_application_names_it(self, tmp_path: Path) -> None:
        from opi.jobs.reconciliation import _purge_argocd_application

        project_dir = self._folder(
            tmp_path, {"kalis-orb-project": "kalis-orb-kalis-orb", "kalis-orb-test": "kalis-orb-kalis-orb"}
        )
        results: dict = {"purged": [], "errors": []}

        with ExitStack() as stack:
            self._patches(tmp_path, stack)
            await _purge_argocd_application(self._mark(), AsyncMock(spec=MarkedForDeletionService), results, False)

        assert sorted(p.name for p in project_dir.glob("*.yaml")) == [
            "kalis-orb-kalis-orb-argocd-appproject.yaml",
            "kalis-orb-test-argocd-application.yaml",
        ]

    @pytest.mark.asyncio
    async def test_a_dry_run_writes_nothing(self, tmp_path: Path) -> None:
        from opi.jobs.reconciliation import _purge_argocd_application

        project_dir = self._folder(tmp_path, {"kalis-orb-project": "kalis-orb-kalis-orb"})
        service = AsyncMock(spec=MarkedForDeletionService)
        results: dict = {"purged": [], "errors": []}

        with ExitStack() as stack:
            workspace, _argo = self._patches(tmp_path, stack)
            await _purge_argocd_application(self._mark(), service, results, dry_run=True)

        assert len(list(project_dir.glob("*.yaml"))) == 2
        workspace.mutate_and_push.assert_not_awaited()
        service.delete_mark.assert_not_awaited()
        assert results["purged"] == [{"type": "argocd_application", "name": "kalis-orb-project"}]

    @pytest.mark.asyncio
    async def test_an_unknown_project_refuses_and_keeps_the_mark(self, tmp_path: Path) -> None:
        from opi.jobs.reconciliation import _purge_argocd_application

        service = AsyncMock(spec=MarkedForDeletionService)
        results: dict = {"purged": [], "errors": []}

        with (
            patch(
                "opi.jobs.reconciliation.get_project_store", return_value=MagicMock(get=MagicMock(return_value=None))
            ),
            patch("opi.jobs.reconciliation.record_mark_outcome", AsyncMock()) as record,
        ):
            await _purge_argocd_application(self._mark(), service, results, dry_run=False)

        service.delete_mark.assert_not_awaited()
        assert results["purged"] == []
        assert results["errors"], results
        record.assert_awaited_once_with(self._mark() | {"metadata": ANY}, "refused", cause="error")

    @pytest.mark.asyncio
    async def test_an_application_that_is_expected_again_is_unmarked(self) -> None:
        """The purge-time re-check: a project that got a deployment back on this cluster
        claims both Applications again, so the mark goes instead of the file."""
        from opi.jobs.reconciliation import _purge_marks

        service = AsyncMock(spec=MarkedForDeletionService)
        results: dict = {"purged": [], "errors": []}
        expected = build_expected_resources(
            [{"name": "kalis-orb", "deployments": [{"name": "test", "cluster": "local", "services": []}]}]
        )

        with patch("opi.jobs.reconciliation.record_mark_outcome", AsyncMock()):
            await _purge_marks([self._mark()], service, results, dry_run=False, expected=expected)

        assert results["unmarked"] == [{"type": "argocd_application", "name": "kalis-orb-project", "cluster": "local"}]
        assert results["purged"] == []
