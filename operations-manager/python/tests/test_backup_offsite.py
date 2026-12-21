"""The offsite copy of a project's Kopia backup repository.

Covers ``opi/manager/backup/offsite.py`` (whether offsite is configured/enabled, the
destination config, the sync and the prefix removal) and ``opi/services/offsite_backup_report.py``
(the gauge that is the only signal left when a copy stops happening).
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.connectors.kopia import KopiaConnectionError, KopiaExecutionError, KopiaRepositoryConfig
from opi.connectors.minio_mc import MinioConnectionError, MinioExecutionError
from opi.manager.backup.base import BackupConfig, BackupLockBusyError, BaseBackupManager
from opi.manager.backup.offsite import (
    offsite_destination,
    offsite_enabled,
    offsite_is_configured,
    remove_offsite_prefix,
    sync_project_offsite,
)
from opi.services.offsite_backup_report import (
    forget_offsite_sync,
    offsite_sync_metrics,
    offsite_sync_moments,
    record_offsite_sync,
)
from opi.services.project_file_handler import create_project_file_handler


@pytest.fixture(autouse=True)
def _empty_report_table():
    """The table is process-local, so every test starts and ends with it empty."""
    yield
    for project in list(offsite_sync_moments()):
        forget_offsite_sync(project)


def _settings(monkeypatch: pytest.MonkeyPatch, **overrides: object) -> None:
    import opi.manager.backup.offsite as offsite_module

    defaults = {
        "OFFSITE_S3_ENDPOINT": "",
        "OFFSITE_S3_BUCKET": "",
        "OFFSITE_S3_ACCESS_KEY": "",
        "OFFSITE_S3_SECRET_KEY": "",
        "OFFSITE_S3_USE_TLS": True,
    }
    defaults.update(overrides)
    for name, value in defaults.items():
        monkeypatch.setattr(offsite_module.settings, name, value, raising=False)


class TestOffsiteIsConfigured:
    def test_false_without_an_endpoint(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _settings(monkeypatch, OFFSITE_S3_BUCKET="zad-backup")
        assert offsite_is_configured() is False

    def test_false_without_a_bucket(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _settings(monkeypatch, OFFSITE_S3_ENDPOINT="https://offsite.example")
        assert offsite_is_configured() is False

    def test_true_with_both_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _settings(monkeypatch, OFFSITE_S3_ENDPOINT="https://offsite.example", OFFSITE_S3_BUCKET="zad-backup")
        assert offsite_is_configured() is True


class TestOffsiteEnabled:
    def test_off_when_the_cluster_has_no_destination_even_if_the_project_asks(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _settings(monkeypatch)
        assert offsite_enabled({"backup": {"offsite": True}}) is False

    def test_off_when_the_project_did_not_ask(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _settings(monkeypatch, OFFSITE_S3_ENDPOINT="https://offsite.example", OFFSITE_S3_BUCKET="zad-backup")
        assert offsite_enabled({"backup": {"offsite": False}}) is False
        assert offsite_enabled({}) is False

    def test_on_when_both_the_cluster_and_the_project_ask(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _settings(monkeypatch, OFFSITE_S3_ENDPOINT="https://offsite.example", OFFSITE_S3_BUCKET="zad-backup")
        assert offsite_enabled({"backup": {"offsite": True}}) is True


class TestExtractBackupConfigOffsiteKey:
    """``extract_backup_config`` grew the ``offsite`` key; old project files have none."""

    def test_absent_key_defaults_to_false(self) -> None:
        config = create_project_file_handler().extract_backup_config({"backup": {"enabled": True}})
        assert config["offsite"] is False

    def test_an_explicit_true_is_read(self) -> None:
        config = create_project_file_handler().extract_backup_config({"backup": {"offsite": True}})
        assert config["offsite"] is True

    def test_no_backup_key_at_all_defaults_to_false(self) -> None:
        config = create_project_file_handler().extract_backup_config({})
        assert config["offsite"] is False


class TestOffsiteDestination:
    def test_builds_the_destination_config_from_settings(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _settings(
            monkeypatch,
            OFFSITE_S3_ENDPOINT="https://offsite.example",
            OFFSITE_S3_BUCKET="zad-backup",
            OFFSITE_S3_ACCESS_KEY="de-access-key",
            OFFSITE_S3_SECRET_KEY="de-secret-key",
            OFFSITE_S3_USE_TLS=False,
        )

        config = offsite_destination("odcn-production/demo")

        assert config.s3_endpoint == "https://offsite.example"
        assert config.s3_bucket == "zad-backup"
        assert config.s3_access_key == "de-access-key"
        assert config.s3_secret_key == "de-secret-key"
        assert config.s3_prefix == "odcn-production/demo"
        assert config.use_tls is False


class TestRepositoryConfig:
    """The reader that ``sync_project_offsite`` and ``carry_over_backup_password`` share."""

    @pytest.mark.asyncio
    async def test_builds_the_source_config_from_the_backup_settings_and_derived_password(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import opi.manager.backup.base as base_module

        monkeypatch.setattr(base_module.settings, "BACKUP_S3_BUCKET_MODE", "single", raising=False)
        monkeypatch.setattr(base_module.settings, "BACKUP_S3_BUCKET", "backup-bucket", raising=False)
        config = BackupConfig(
            s3_endpoint="https://minio.local",
            s3_bucket="backup-bucket",
            s3_access_key="access",
            s3_secret_key="secret",
            s3_use_tls=True,
        )
        manager = BaseBackupManager(config=config)
        with patch.object(BaseBackupManager, "_derive_backup_key", AsyncMock(return_value="afgeleid-wachtwoord")):
            repo_config = await manager.repository_config("demo", "odcn-production", "rig-demo")

        assert repo_config.s3_endpoint == "https://minio.local"
        assert repo_config.s3_bucket == "backup-bucket"
        assert repo_config.s3_access_key == "access"
        assert repo_config.s3_secret_key == "secret"
        assert repo_config.s3_prefix == "odcn-production/rig-demo"
        assert repo_config.password == "afgeleid-wachtwoord"
        assert repo_config.use_tls is True


class TestSyncProjectOffsite:
    """``sync_project_offsite``: derive the source, take the lock, copy, record."""

    def _manager(self, source: KopiaRepositoryConfig | None = None, lock_busy: bool = False) -> MagicMock:
        manager = MagicMock()
        manager.repository_config = AsyncMock(
            return_value=source
            or KopiaRepositoryConfig(
                s3_endpoint="https://minio.local",
                s3_bucket="backup-bucket",
                s3_access_key="access",
                s3_secret_key="secret",
                s3_prefix="odcn-production/demo",
                password="wachtwoord",
            )
        )
        lock = MagicMock()
        if lock_busy:
            lock.__aenter__ = AsyncMock(side_effect=BackupLockBusyError("bezet"))
        else:
            lock.__aenter__ = AsyncMock(return_value=lock)
        lock.__aexit__ = AsyncMock(return_value=False)
        manager.lock = lock
        return manager

    @pytest.mark.asyncio
    async def test_a_successful_copy_records_the_sync_and_returns_true(self) -> None:
        manager = self._manager()
        with (
            patch("opi.manager.backup.offsite.BaseBackupManager", return_value=manager),
            patch("opi.manager.backup.offsite.create_kopia_connector") as create_kopia,
            patch("opi.manager.backup.offsite.record_offsite_sync") as record,
        ):
            create_kopia.return_value.sync_to_s3 = AsyncMock(return_value=True)
            result = await sync_project_offsite("demo", "odcn-production", "rig-demo")

        assert result is True
        record.assert_called_once()
        assert record.call_args.args[0] == "demo"

    @pytest.mark.asyncio
    async def test_a_copy_takes_the_backup_lock(self) -> None:
        manager = self._manager()
        with (
            patch("opi.manager.backup.offsite.BaseBackupManager", return_value=manager),
            patch("opi.manager.backup.offsite.create_kopia_connector") as create_kopia,
            patch("opi.manager.backup.offsite.record_offsite_sync"),
        ):
            create_kopia.return_value.sync_to_s3 = AsyncMock(return_value=True)
            await sync_project_offsite("demo", "odcn-production", "rig-demo")

        manager.lock.__aenter__.assert_awaited_once()
        manager.lock.__aexit__.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_busy_lock_fails_the_sync_without_recording(self) -> None:
        manager = self._manager(lock_busy=True)
        with (
            patch("opi.manager.backup.offsite.BaseBackupManager", return_value=manager),
            patch("opi.manager.backup.offsite.create_kopia_connector") as create_kopia,
            patch("opi.manager.backup.offsite.record_offsite_sync") as record,
        ):
            create_kopia.return_value.sync_to_s3 = AsyncMock(return_value=True)
            result = await sync_project_offsite("demo", "odcn-production", "rig-demo")

        assert result is False
        create_kopia.return_value.sync_to_s3.assert_not_awaited()
        record.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_kopia_connection_error_fails_the_sync_without_recording(self) -> None:
        manager = self._manager()
        with (
            patch("opi.manager.backup.offsite.BaseBackupManager", return_value=manager),
            patch("opi.manager.backup.offsite.create_kopia_connector") as create_kopia,
            patch("opi.manager.backup.offsite.record_offsite_sync") as record,
        ):
            create_kopia.return_value.sync_to_s3 = AsyncMock(side_effect=KopiaConnectionError("onbereikbaar"))
            result = await sync_project_offsite("demo", "odcn-production", "rig-demo")

        assert result is False
        record.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_kopia_execution_error_fails_the_sync_without_recording(self) -> None:
        manager = self._manager()
        with (
            patch("opi.manager.backup.offsite.BaseBackupManager", return_value=manager),
            patch("opi.manager.backup.offsite.create_kopia_connector") as create_kopia,
            patch("opi.manager.backup.offsite.record_offsite_sync") as record,
        ):
            create_kopia.return_value.sync_to_s3 = AsyncMock(side_effect=KopiaExecutionError("mislukt"))
            result = await sync_project_offsite("demo", "odcn-production", "rig-demo")

        assert result is False
        record.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_repository_yet_fails_the_sync_without_recording(self) -> None:
        """``sync_to_s3`` returning False means there is nothing to copy, not a success."""
        manager = self._manager()
        with (
            patch("opi.manager.backup.offsite.BaseBackupManager", return_value=manager),
            patch("opi.manager.backup.offsite.create_kopia_connector") as create_kopia,
            patch("opi.manager.backup.offsite.record_offsite_sync") as record,
        ):
            create_kopia.return_value.sync_to_s3 = AsyncMock(return_value=False)
            result = await sync_project_offsite("demo", "odcn-production", "rig-demo")

        assert result is False
        record.assert_not_called()

    @pytest.mark.asyncio
    async def test_unable_to_derive_the_password_fails_before_taking_the_lock(self) -> None:
        manager = self._manager()
        manager.repository_config = AsyncMock(side_effect=ValueError("geen sops-age-key"))
        with (
            patch("opi.manager.backup.offsite.BaseBackupManager", return_value=manager),
            patch("opi.manager.backup.offsite.create_kopia_connector") as create_kopia,
        ):
            result = await sync_project_offsite("demo", "odcn-production", "rig-demo")

        assert result is False
        manager.lock.__aenter__.assert_not_called()
        create_kopia.return_value.sync_to_s3.assert_not_called()


class TestRemoveOffsitePrefix:
    @pytest.mark.asyncio
    async def test_true_without_an_offsite_destination_on_this_cluster(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _settings(monkeypatch)
        assert await remove_offsite_prefix("odcn-production/demo") is True

    @pytest.mark.asyncio
    async def test_an_unreachable_destination_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _settings(monkeypatch, OFFSITE_S3_ENDPOINT="https://offsite.example", OFFSITE_S3_BUCKET="zad-backup")
        connector = MagicMock()
        connector.configure_alias = AsyncMock(return_value=False)
        with patch("opi.manager.backup.offsite.create_minio_connector", return_value=connector):
            result = await remove_offsite_prefix("odcn-production/demo")

        assert result is False
        connector.remove_prefix.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["removed", "not_found"])
    async def test_removed_or_not_found_both_count_as_success(
        self, monkeypatch: pytest.MonkeyPatch, status: str
    ) -> None:
        _settings(monkeypatch, OFFSITE_S3_ENDPOINT="https://offsite.example", OFFSITE_S3_BUCKET="zad-backup")
        connector = MagicMock()
        connector.configure_alias = AsyncMock(return_value=True)
        connector.remove_prefix = AsyncMock(return_value={"status": status, "message": "..."})
        with patch("opi.manager.backup.offsite.create_minio_connector", return_value=connector):
            result = await remove_offsite_prefix("odcn-production/demo")

        assert result is True

    @pytest.mark.asyncio
    async def test_a_minio_error_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _settings(monkeypatch, OFFSITE_S3_ENDPOINT="https://offsite.example", OFFSITE_S3_BUCKET="zad-backup")
        connector = MagicMock()
        connector.configure_alias = AsyncMock(return_value=True)
        connector.remove_prefix = AsyncMock(side_effect=MinioExecutionError("disk full"))
        with patch("opi.manager.backup.offsite.create_minio_connector", return_value=connector):
            result = await remove_offsite_prefix("odcn-production/demo")

        assert result is False

    @pytest.mark.asyncio
    async def test_a_minio_connection_error_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _settings(monkeypatch, OFFSITE_S3_ENDPOINT="https://offsite.example", OFFSITE_S3_BUCKET="zad-backup")
        connector = MagicMock()
        connector.configure_alias = AsyncMock(return_value=True)
        connector.remove_prefix = AsyncMock(side_effect=MinioConnectionError("onbereikbaar"))
        with patch("opi.manager.backup.offsite.create_minio_connector", return_value=connector):
            result = await remove_offsite_prefix("odcn-production/demo")

        assert result is False


class TestOffsiteSyncReport:
    """The gauge: the only signal, besides the ERROR, that a copy stopped happening."""

    def _metric(self) -> object:
        return next(m for m in offsite_sync_metrics() if m.name == "opi_backup_last_offsite_sync_timestamp_seconds")

    def test_an_empty_table_has_no_samples(self) -> None:
        assert self._metric().samples == []

    def test_a_recorded_sync_shows_up_with_its_timestamp(self) -> None:
        moment = datetime(2026, 12, 17, 9, 0, 0, tzinfo=UTC)
        record_offsite_sync("demo", moment)

        samples = self._metric().samples
        assert len(samples) == 1
        assert samples[0].labels == {"project": "demo"}
        assert samples[0].value == moment.timestamp()

    def test_forgetting_a_project_drops_its_series(self) -> None:
        record_offsite_sync("demo", datetime.now(UTC))
        forget_offsite_sync("demo")

        assert self._metric().samples == []
