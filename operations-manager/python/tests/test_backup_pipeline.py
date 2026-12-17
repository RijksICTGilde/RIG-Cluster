"""Tests for the backup pipeline: YAML schedule → scheduler → task → handler.

Covers the full path from an RRULE backup definition in project YAML through
the scheduler picking it up, creating a task, and the handler executing the
backup for each resource type (PVC, database, MinIO).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from freezegun import freeze_time
from opi.manager.backup import BackupResult, BucketBackupResult, DatabaseBackupResult
from opi.runtime.backup.backup_scheduler import BackupScheduler, parse_rrule
from opi.services.catalog.publish_on_web.domain_config import DomainSetting, get_domain_setting
from opi.services.tasks.async_task_service import TaskType

# 2026-05-20 is a Wednesday during CEST (UTC+2). 00:30 UTC = 02:30 Amsterdam,
# which is just past today's 02:00 daily target — within the catch-up window
# so backups should be due.
_FROZEN_TIME = datetime(2026, 5, 20, 0, 30, 0, tzinfo=UTC)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_scheduler(cluster: str = "local") -> BackupScheduler:
    task_service = AsyncMock()
    return BackupScheduler(task_service=task_service, cluster=cluster)


def _make_project(
    name: str = "test-project",
    deployments: list[dict] | None = None,
) -> MagicMock:
    data: dict[str, Any] = {"name": name}
    if deployments is not None:
        data["deployments"] = deployments
    project = MagicMock()
    project.data = data
    project.model_dump = MagicMock(return_value=data)
    return project


def _make_progress() -> MagicMock:
    """Create a mock PersistentTaskProgressManager."""
    progress = MagicMock()
    progress.add_task = MagicMock(return_value="task-1")
    progress.add_subtask = MagicMock(side_effect=lambda parent, name, subject=None: f"subtask-{name}")
    progress.complete_task = MagicMock()
    progress.fail_task = MagicMock()
    progress.complete_subtask = MagicMock()
    progress.fail_subtask = MagicMock()
    progress.complete_project = MagicMock()
    progress.fail_project = MagicMock()
    return progress


def _run(coro):
    """Run an async coroutine synchronously."""
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# RRULE parsing
# ---------------------------------------------------------------------------


class TestParseRrule:
    """Verify parse_rrule handles the RRULE strings stored in project YAML."""

    def test_daily_with_time(self) -> None:
        result = parse_rrule("FREQ=DAILY;BYHOUR=2;BYMINUTE=0")
        assert result == {"FREQ": "DAILY", "BYHOUR": "2", "BYMINUTE": "0"}

    def test_weekly_with_day(self) -> None:
        result = parse_rrule("FREQ=WEEKLY;BYHOUR=3;BYMINUTE=0;BYDAY=MO")
        assert result == {"FREQ": "WEEKLY", "BYHOUR": "3", "BYMINUTE": "0", "BYDAY": "MO"}

    def test_monthly_with_monthday(self) -> None:
        result = parse_rrule("FREQ=MONTHLY;BYHOUR=4;BYMINUTE=0;BYMONTHDAY=15")
        assert result == {"FREQ": "MONTHLY", "BYHOUR": "4", "BYMINUTE": "0", "BYMONTHDAY": "15"}

    def test_empty_string(self) -> None:
        assert parse_rrule("") == {}

    def test_strips_whitespace(self) -> None:
        result = parse_rrule(" FREQ = DAILY ; BYHOUR = 14 ")
        assert result["FREQ"] == "DAILY"
        assert result["BYHOUR"] == "14"

    def test_case_normalized_to_upper(self) -> None:
        result = parse_rrule("freq=daily;byhour=2")
        assert result["FREQ"] == "daily"  # Values are NOT uppercased, only keys

    def test_invalid_segment_without_equals_ignored(self) -> None:
        result = parse_rrule("FREQ=DAILY;GARBAGE;BYHOUR=2")
        assert result == {"FREQ": "DAILY", "BYHOUR": "2"}


# ---------------------------------------------------------------------------
# Scheduler picks up YAML definitions
# ---------------------------------------------------------------------------


@freeze_time(_FROZEN_TIME)
class TestSchedulerPicksUpYamlSchedule:
    """Scheduler reads RRULE from project YAML and creates backup tasks.

    Time is frozen at 07:30 Amsterdam on a Wednesday so that DAILY (target
    02:00), WEEKLY (BYDAY=WE/SU explicit per-test), and MONTHLY targets land
    appropriately.
    """

    def _run_scheduler(self, scheduler: BackupScheduler, projects: list, snapshots: list | None = None) -> None:
        projects_dict = {p.data["name"]: p for p in projects if p.data and p.data.get("name")}
        # Stub the Kopia snapshot listing — by default empty (no prior backups → due).
        snaps = snapshots if snapshots is not None else []

        async def fake_get(self_, project_name, cluster, namespace, cache):
            return snaps

        scheduler._get_namespace_snapshots = fake_get.__get__(scheduler, BackupScheduler)  # type: ignore[method-assign]
        with patch("opi.runtime.backup.backup_scheduler.get_project_store") as mock_get:
            mock_get.return_value.get_all.return_value = list(projects_dict.values())
            asyncio.run(scheduler._check_and_schedule())

    def test_rrule_daily_creates_task(self) -> None:
        """A DAILY RRULE schedule with no prior backup creates a task."""
        scheduler = _make_scheduler()
        scheduler._task_service.get_last_completed_task = AsyncMock(return_value=None)
        project = _make_project(
            deployments=[
                {
                    "name": "prod",
                    "cluster": "local",
                    "namespace": "test",
                    "backup": {"schedule": "FREQ=DAILY;BYHOUR=2;BYMINUTE=0"},
                }
            ]
        )
        self._run_scheduler(scheduler, [project])
        scheduler._task_service.create_task.assert_called_once()
        call_kwargs = scheduler._task_service.create_task.call_args.kwargs
        assert call_kwargs["task_type"] == TaskType.BACKUP
        assert call_kwargs["project_name"] == "test-project"
        assert call_kwargs["deployment_name"] == "prod"
        assert call_kwargs["payload"]["resource_types"] == ["pvc", "database", "minio"]
        assert call_kwargs["payload"]["trigger"] == "scheduled"

    def test_rrule_weekly_creates_task(self) -> None:
        """A WEEKLY RRULE schedule creates a task when due.

        Frozen at 02:30 Amsterdam Wednesday, so BYDAY=WE BYHOUR=2 is within catch-up window.
        """
        scheduler = _make_scheduler()
        scheduler._task_service.get_last_completed_task = AsyncMock(return_value=None)
        project = _make_project(
            deployments=[
                {
                    "name": "staging",
                    "cluster": "local",
                    "namespace": "test",
                    "backup": {"schedule": "FREQ=WEEKLY;BYHOUR=2;BYMINUTE=0;BYDAY=WE"},
                }
            ]
        )
        self._run_scheduler(scheduler, [project])
        scheduler._task_service.create_task.assert_called_once()

    def test_rrule_monthly_creates_task(self) -> None:
        """A MONTHLY RRULE schedule creates a task when due.

        Frozen at 02:30 Amsterdam on the 20th, so BYMONTHDAY=20 BYHOUR=2 is within window.
        """
        scheduler = _make_scheduler()
        scheduler._task_service.get_last_completed_task = AsyncMock(return_value=None)
        project = _make_project(
            deployments=[
                {
                    "name": "prod",
                    "cluster": "local",
                    "namespace": "test",
                    "backup": {"schedule": "FREQ=MONTHLY;BYHOUR=2;BYMINUTE=0;BYMONTHDAY=20"},
                }
            ]
        )
        self._run_scheduler(scheduler, [project])
        scheduler._task_service.create_task.assert_called_once()

    def test_no_schedule_key_skips_deployment(self) -> None:
        """Deployment without backup.schedule is skipped."""
        scheduler = _make_scheduler()
        project = _make_project(
            deployments=[
                {
                    "name": "prod",
                    "cluster": "local",
                    "namespace": "test",
                    "backup": {"enabled": True},
                }
            ]
        )
        self._run_scheduler(scheduler, [project])
        scheduler._task_service.create_task.assert_not_called()

    def test_empty_schedule_string_skips(self) -> None:
        """Empty string schedule is treated as no schedule."""
        scheduler = _make_scheduler()
        project = _make_project(
            deployments=[
                {
                    "name": "prod",
                    "cluster": "local",
                    "namespace": "test",
                    "backup": {"schedule": ""},
                }
            ]
        )
        self._run_scheduler(scheduler, [project])
        scheduler._task_service.create_task.assert_not_called()

    def test_invalid_freq_in_rrule_skips(self) -> None:
        """RRULE with unsupported FREQ (e.g. YEARLY) is skipped."""
        scheduler = _make_scheduler()
        project = _make_project(
            deployments=[
                {
                    "name": "prod",
                    "cluster": "local",
                    "namespace": "test",
                    "backup": {"schedule": "FREQ=YEARLY;BYHOUR=2;BYMINUTE=0"},
                }
            ]
        )
        self._run_scheduler(scheduler, [project])
        scheduler._task_service.create_task.assert_not_called()

    def test_recent_backup_prevents_new_task(self) -> None:
        """If a scheduled snapshot exists past today's target, skip."""
        from opi.manager.backup.base import SnapshotInfo

        scheduler = _make_scheduler()
        # Today at 02:05 Amsterdam CEST = 00:05 UTC — past today's 02:00 target.
        snap_today = SnapshotInfo(
            snapshot_id="abc",
            pvc_name="data",
            timestamp=datetime(2026, 5, 20, 0, 5, 0, tzinfo=UTC).isoformat(),
            deployment_name="prod",
            trigger="scheduled",
        )
        project = _make_project(
            deployments=[
                {
                    "name": "prod",
                    "cluster": "local",
                    "namespace": "test",
                    "backup": {"schedule": "FREQ=DAILY;BYHOUR=2;BYMINUTE=0"},
                }
            ]
        )
        self._run_scheduler(scheduler, [project], snapshots=[snap_today])
        scheduler._task_service.create_task.assert_not_called()

    def test_multiple_deployments_independent_schedules(self) -> None:
        """Each deployment's schedule is evaluated independently."""
        scheduler = _make_scheduler()
        scheduler._task_service.get_last_completed_task = AsyncMock(return_value=None)
        project = _make_project(
            deployments=[
                {
                    "name": "prod",
                    "cluster": "local",
                    "namespace": "test",
                    "backup": {"schedule": "FREQ=DAILY;BYHOUR=2;BYMINUTE=0"},
                },
                {
                    "name": "staging",
                    "cluster": "local",
                    "namespace": "test",
                    "backup": {"schedule": "FREQ=WEEKLY;BYHOUR=2;BYMINUTE=0;BYDAY=WE"},
                },
                {"name": "dev", "cluster": "local"},  # No schedule
            ]
        )
        self._run_scheduler(scheduler, [project])
        assert scheduler._task_service.create_task.call_count == 2

    def test_wrong_cluster_skipped(self) -> None:
        """Deployments on a different cluster are ignored."""
        scheduler = _make_scheduler(cluster="production")
        scheduler._task_service.get_last_completed_task = AsyncMock(return_value=None)
        project = _make_project(
            deployments=[
                {
                    "name": "prod",
                    "cluster": "local",
                    "namespace": "test",
                    "backup": {"schedule": "FREQ=DAILY;BYHOUR=2;BYMINUTE=0"},
                }
            ]
        )
        self._run_scheduler(scheduler, [project])
        scheduler._task_service.create_task.assert_not_called()

    def test_task_payload_structure(self) -> None:
        """Verify the exact payload structure passed to create_task."""
        scheduler = _make_scheduler()
        scheduler._task_service.get_last_completed_task = AsyncMock(return_value=None)
        project = _make_project(
            deployments=[
                {
                    "name": "prod",
                    "cluster": "local",
                    "namespace": "test",
                    "backup": {"schedule": "FREQ=DAILY;BYHOUR=2;BYMINUTE=0"},
                }
            ]
        )
        self._run_scheduler(scheduler, [project])
        scheduler._task_service.create_task.assert_called_once_with(
            task_type=TaskType.BACKUP,
            project_name="test-project",
            deployment_name="prod",
            cluster="local",
            payload={
                "project_name": "test-project",
                "deployment_name": "prod",
                "resource_types": ["pvc", "database", "minio"],
                "trigger": "scheduled",
            },
            created_by="backup-scheduler",
        )

    def test_custom_resource_types_from_yaml(self) -> None:
        """Scheduler passes resource_types from YAML instead of hardcoded defaults."""
        scheduler = _make_scheduler()
        scheduler._task_service.get_last_completed_task = AsyncMock(return_value=None)
        project = _make_project(
            deployments=[
                {
                    "name": "prod",
                    "cluster": "local",
                    "namespace": "test",
                    "backup": {
                        "schedule": "FREQ=DAILY;BYHOUR=2;BYMINUTE=0",
                        "resource_types": ["pvc", "database"],
                    },
                }
            ]
        )
        self._run_scheduler(scheduler, [project])
        call_kwargs = scheduler._task_service.create_task.call_args.kwargs
        assert call_kwargs["payload"]["resource_types"] == ["pvc", "database"]

    def test_missing_resource_types_defaults_to_all(self) -> None:
        """Without resource_types in YAML, defaults to all three types."""
        scheduler = _make_scheduler()
        scheduler._task_service.get_last_completed_task = AsyncMock(return_value=None)
        project = _make_project(
            deployments=[
                {
                    "name": "prod",
                    "cluster": "local",
                    "namespace": "test",
                    "backup": {"schedule": "FREQ=DAILY;BYHOUR=2;BYMINUTE=0"},
                }
            ]
        )
        self._run_scheduler(scheduler, [project])
        call_kwargs = scheduler._task_service.create_task.call_args.kwargs
        assert call_kwargs["payload"]["resource_types"] == ["pvc", "database", "minio"]

    def test_single_resource_type_from_yaml(self) -> None:
        """A single resource type in YAML is passed correctly."""
        scheduler = _make_scheduler()
        scheduler._task_service.get_last_completed_task = AsyncMock(return_value=None)
        project = _make_project(
            deployments=[
                {
                    "name": "prod",
                    "cluster": "local",
                    "namespace": "test",
                    "backup": {
                        "schedule": "FREQ=DAILY;BYHOUR=2;BYMINUTE=0",
                        "resource_types": ["minio"],
                    },
                }
            ]
        )
        self._run_scheduler(scheduler, [project])
        call_kwargs = scheduler._task_service.create_task.call_args.kwargs
        assert call_kwargs["payload"]["resource_types"] == ["minio"]


# ---------------------------------------------------------------------------
# Past-target gating: backup fires only at or after today's BYHOUR:BYMINUTE
# in Amsterdam time (no ±window — cron-anchored ticks land close enough).
# ---------------------------------------------------------------------------


class TestPastTargetGating:
    """Backup is due iff `now_amsterdam >= today's BYHOUR:BYMINUTE`, within
    the catch-up window, and no scheduled snapshot exists past today's target.

    All datetimes here are UTC; CEST = UTC+2.
    """

    def _stub_snapshots(self, scheduler: BackupScheduler, snapshots: list) -> None:
        async def fake_get(self_, project_name, cluster, namespace, cache):
            return snapshots

        scheduler._get_namespace_snapshots = fake_get.__get__(scheduler, BackupScheduler)  # type: ignore[method-assign]

    def _due(self, scheduler: BackupScheduler, rrule: dict) -> bool:
        return _run(
            scheduler._is_backup_due(
                project_name="proj",
                deployment_name="prod",
                rrule=rrule,
                cluster="local",
                namespace="rig-test",
                snapshot_cache={},
            )
        )

    def _is_due_at_utc(self, ams_date_utc: datetime, byhour: str = "2", byminute: str = "0") -> bool:
        scheduler = _make_scheduler()
        self._stub_snapshots(scheduler, [])
        rrule = {"FREQ": "DAILY", "BYHOUR": byhour, "BYMINUTE": byminute}
        with freeze_time(ams_date_utc):
            return self._due(scheduler, rrule)

    def test_exactly_at_target_is_due(self) -> None:
        # 02:00 Amsterdam CEST = 00:00 UTC on 2026-05-20.
        at_target = datetime(2026, 5, 20, 0, 0, tzinfo=UTC)
        assert self._is_due_at_utc(at_target) is True

    def test_one_minute_before_target_not_due(self) -> None:
        # 01:59 Amsterdam = 23:59 UTC the day before.
        just_before = datetime(2026, 5, 19, 23, 59, tzinfo=UTC)
        assert self._is_due_at_utc(just_before) is False

    def test_hours_after_target_within_window_still_due(self) -> None:
        # 04:30 Amsterdam = 02:30 UTC. 2.5h past target, still within 4h catch-up.
        within_window = datetime(2026, 5, 20, 2, 30, tzinfo=UTC)
        assert self._is_due_at_utc(within_window) is True

    def test_late_in_day_outside_window_not_due(self) -> None:
        """Regression: 22:10 Amsterdam with no prior snapshot must NOT fire 02:00 schedule."""
        # 22:10 Amsterdam = 20:10 UTC. 20:10 hours past 02:00 target, far past 4h window.
        well_past_window = datetime(2026, 5, 20, 20, 10, tzinfo=UTC)
        assert self._is_due_at_utc(well_past_window) is False

    def test_completed_already_today_not_due(self) -> None:
        """A scheduled snapshot already exists today, past target — don't re-fire."""
        from opi.manager.backup.base import SnapshotInfo

        scheduler = _make_scheduler()
        snap_today = SnapshotInfo(
            snapshot_id="abc",
            pvc_name="data",
            timestamp=datetime(2026, 5, 20, 0, 5, 0, tzinfo=UTC).isoformat(),
            deployment_name="prod",
            trigger="scheduled",
        )
        self._stub_snapshots(scheduler, [snap_today])
        rrule = {"FREQ": "DAILY", "BYHOUR": "2", "BYMINUTE": "0"}
        # 02:30 Amsterdam — within catch-up window, would have been due.
        with freeze_time(datetime(2026, 5, 20, 0, 30, tzinfo=UTC)):
            assert self._due(scheduler, rrule) is False

    def test_custom_preferred_time(self) -> None:
        # 14:30 Amsterdam CEST = 12:30 UTC target. Frozen at 13:00 UTC = 15:00 Amsterdam,
        # 30 min past target, within 4h catch-up.
        within_custom_window = datetime(2026, 5, 20, 13, 0, tzinfo=UTC)
        assert self._is_due_at_utc(within_custom_window, byhour="14", byminute="30") is True

    def test_byhour_interpreted_in_amsterdam_not_utc(self) -> None:
        """Regression: BYHOUR=2 must mean 02:00 Amsterdam, not 02:00 UTC."""
        scheduler = _make_scheduler()
        self._stub_snapshots(scheduler, [])
        rrule = {"FREQ": "DAILY", "BYHOUR": "2", "BYMINUTE": "0"}
        # 00:30 UTC = 02:30 Amsterdam — past today's 02:00 Amsterdam target.
        with freeze_time(datetime(2026, 5, 20, 0, 30, tzinfo=UTC)):
            assert self._due(scheduler, rrule) is True
        # 23:30 UTC the day before = 01:30 Amsterdam today — before 02:00 target.
        with freeze_time(datetime(2026, 5, 19, 23, 30, tzinfo=UTC)):
            assert self._due(scheduler, rrule) is False


# ---------------------------------------------------------------------------
# Backup handler execution
# ---------------------------------------------------------------------------


class TestHandleBackupExecution:
    """Handler receives a task payload and calls the correct backup managers."""

    @pytest.fixture
    def backup_mocks(self):
        """Patch all external dependencies of handle_backup.

        The resolve and the run id are bound in the handler; the steps themselves live in
        the use case (opi/manager/backup/run.py), so their connectors are patched there.
        """
        _thb = "opi.runtime.backup.task_handlers_backup"
        _run = "opi.manager.backup.run"
        with (
            patch(f"{_thb}.resolve_deployment_target") as mock_resolve,
            patch(f"{_run}.create_backup_manager") as mock_bm,
            patch(f"{_run}.create_database_backup_manager") as mock_dbm,
            patch(f"{_run}.create_bucket_backup_manager") as mock_bbm,
            patch(f"{_run}.create_kubectl_connector") as mock_kubectl,
            patch(f"{_run}.create_project_file_handler") as mock_pfh,
            patch(f"{_run}.DatabaseSecret") as mock_db_secret,
            patch(f"{_run}.get_object_storage_secret", new_callable=AsyncMock) as mock_get_object_storage_secret,
            patch(f"{_thb}.generate_backup_run_id", return_value="20260325020000"),
        ):
            # Set up resolve to return a valid project/deployment
            mock_project = MagicMock()
            mock_project.model_dump.return_value = {"name": "test-project", "services": []}
            mock_resolve.return_value = (
                mock_project,
                {"name": "test-project", "deployments": [{"name": "prod"}]},
                "rig-test-project",
                "local",
            )

            # PVC backup returns success
            pvc_result = BackupResult(namespace="rig-test-project", pvc_name="prod-web-data-v1", success=True)
            mock_bm.return_value.backup_project_deployment = AsyncMock(return_value=[pvc_result])

            # Database: deployment uses database service
            mock_pfh.return_value.deployment_uses_service.return_value = True
            mock_pfh.return_value.get_components_using_service.return_value = [
                {"component_name": "web-app", "reference_name": "postgres"}
            ]
            mock_pfh.return_value.get_database_generation.return_value = 1
            mock_pfh.return_value.extract_deployment_namespace.return_value = "test-project"

            db_secret = MagicMock(host="db", port="5432", database="app", username="u", password="p")
            mock_db_secret.get_data = AsyncMock(return_value=db_secret)
            db_result = DatabaseBackupResult(
                namespace="rig-test-project", pvc_name="postgres", success=True, reference_name="postgres"
            )
            mock_dbm.return_value.backup_database = AsyncMock(return_value=db_result)

            # MinIO
            minio_secret = MagicMock(endpoint_url="http://minio", bucket_name="b", access_key="a", secret_key="s")
            mock_get_object_storage_secret.return_value = minio_secret
            mock_pfh.return_value.get_bucket_generation.return_value = 1
            mock_pfh.return_value.get_components_using_service.return_value = [
                {"component_name": "web-app", "reference_name": "minio-storage"}
            ]
            bucket_result = BucketBackupResult(
                namespace="rig-test-project", pvc_name="minio-storage", success=True, reference_name="minio-storage"
            )
            mock_bbm.return_value.backup_bucket = AsyncMock(return_value=bucket_result)

            yield {
                "resolve": mock_resolve,
                "backup_manager": mock_bm,
                "database_backup_manager": mock_dbm,
                "bucket_backup_manager": mock_bbm,
                "project_file_handler": mock_pfh,
                "db_secret": mock_db_secret,
                "minio_secret": mock_get_object_storage_secret,
            }

    def test_all_resource_types_backed_up(self, backup_mocks) -> None:
        """With all resource_types, PVC + database + MinIO are all called."""
        from opi.runtime.backup.task_handlers_backup import handle_backup

        payload = {
            "project_name": "test-project",
            "deployment_name": "prod",
            "resource_types": ["pvc", "database", "minio"],
        }
        result = _run(handle_backup(payload, _make_progress()))
        assert result["success"] is True
        backup_mocks["backup_manager"].return_value.backup_project_deployment.assert_awaited_once()
        backup_mocks["database_backup_manager"].return_value.backup_database.assert_awaited_once()
        backup_mocks["bucket_backup_manager"].return_value.backup_bucket.assert_awaited_once()

    def test_pvc_only_backup(self, backup_mocks) -> None:
        """With only pvc resource type, only PVC backup is called."""
        from opi.runtime.backup.task_handlers_backup import handle_backup

        payload = {
            "project_name": "test-project",
            "deployment_name": "prod",
            "resource_types": ["pvc"],
        }
        result = _run(handle_backup(payload, _make_progress()))
        assert result["success"] is True
        backup_mocks["backup_manager"].return_value.backup_project_deployment.assert_awaited_once()
        backup_mocks["database_backup_manager"].return_value.backup_database.assert_not_awaited()
        backup_mocks["bucket_backup_manager"].return_value.backup_bucket.assert_not_awaited()

    def test_database_only_backup(self, backup_mocks) -> None:
        """With only database resource type, only database backup is called."""
        from opi.runtime.backup.task_handlers_backup import handle_backup

        payload = {
            "project_name": "test-project",
            "deployment_name": "prod",
            "resource_types": ["database"],
        }
        result = _run(handle_backup(payload, _make_progress()))
        assert result["success"] is True
        backup_mocks["backup_manager"].return_value.backup_project_deployment.assert_not_awaited()
        backup_mocks["database_backup_manager"].return_value.backup_database.assert_awaited_once()

    def test_resolve_failure_returns_error(self, backup_mocks) -> None:
        """If deployment resolution fails, handler returns error without running backups."""
        from opi.runtime.backup.task_handlers_backup import handle_backup

        backup_mocks["resolve"].side_effect = ValueError("Project niet gevonden")
        payload = {
            "project_name": "nonexistent",
            "deployment_name": "prod",
            "resource_types": ["pvc", "database", "minio"],
        }
        result = _run(handle_backup(payload, _make_progress()))
        assert result["success"] is False
        assert "niet gevonden" in result["error"]
        backup_mocks["backup_manager"].return_value.backup_project_deployment.assert_not_awaited()

    def test_pvc_failure_marks_partial(self, backup_mocks) -> None:
        """If PVC backup fails, result is partial failure but other types still run."""
        from opi.runtime.backup.task_handlers_backup import handle_backup

        failed_pvc = BackupResult(
            namespace="rig-test-project", pvc_name="prod-web-data-v1", success=False, error="pod mislukt"
        )
        backup_mocks["backup_manager"].return_value.backup_project_deployment = AsyncMock(return_value=[failed_pvc])
        payload = {
            "project_name": "test-project",
            "deployment_name": "prod",
            "resource_types": ["pvc", "database", "minio"],
        }
        result = _run(handle_backup(payload, _make_progress()))
        assert result["success"] is False
        # Database and MinIO should still have been called
        backup_mocks["database_backup_manager"].return_value.backup_database.assert_awaited_once()
        backup_mocks["bucket_backup_manager"].return_value.backup_bucket.assert_awaited_once()

    def test_database_exception_marks_partial(self, backup_mocks) -> None:
        """If database backup throws, it's caught and marked as partial failure."""
        from opi.runtime.backup.task_handlers_backup import handle_backup

        backup_mocks["database_backup_manager"].return_value.backup_database = AsyncMock(
            side_effect=RuntimeError("Connection refused")
        )
        payload = {
            "project_name": "test-project",
            "deployment_name": "prod",
            "resource_types": ["pvc", "database", "minio"],
        }
        result = _run(handle_backup(payload, _make_progress()))
        assert result["success"] is False
        # PVC and MinIO should still have run
        backup_mocks["backup_manager"].return_value.backup_project_deployment.assert_awaited_once()
        backup_mocks["bucket_backup_manager"].return_value.backup_bucket.assert_awaited_once()

    def test_database_result_failure_marks_partial(self, backup_mocks) -> None:
        """A database step that answers success=False (no exception) also fails the run."""
        from opi.runtime.backup.task_handlers_backup import handle_backup

        failed_db = DatabaseBackupResult(
            namespace="rig-test-project",
            pvc_name="postgres",
            success=False,
            error="pg_dump mislukt",
            reference_name="postgres",
        )
        backup_mocks["database_backup_manager"].return_value.backup_database = AsyncMock(return_value=failed_db)
        payload = {
            "project_name": "test-project",
            "deployment_name": "prod",
            "resource_types": ["pvc", "database", "minio"],
        }
        result = _run(handle_backup(payload, _make_progress()))
        assert result["success"] is False
        backup_mocks["bucket_backup_manager"].return_value.backup_bucket.assert_awaited_once()

    def test_bucket_exception_marks_partial(self, backup_mocks) -> None:
        """If the object-storage backup throws, it's caught and marked as partial failure."""
        from opi.runtime.backup.task_handlers_backup import handle_backup

        backup_mocks["bucket_backup_manager"].return_value.backup_bucket = AsyncMock(
            side_effect=RuntimeError("mirror mislukt")
        )
        payload = {
            "project_name": "test-project",
            "deployment_name": "prod",
            "resource_types": ["pvc", "database", "minio"],
        }
        result = _run(handle_backup(payload, _make_progress()))
        assert result["success"] is False
        # PVC and database should still have run
        backup_mocks["backup_manager"].return_value.backup_project_deployment.assert_awaited_once()
        backup_mocks["database_backup_manager"].return_value.backup_database.assert_awaited_once()

    def test_bucket_result_failure_marks_partial(self, backup_mocks) -> None:
        """A bucket step that answers success=False (no exception) also fails the run."""
        from opi.runtime.backup.task_handlers_backup import handle_backup

        failed_bucket = BucketBackupResult(
            namespace="rig-test-project",
            pvc_name="minio-storage",
            success=False,
            error="mirror mislukt",
            reference_name="minio-storage",
        )
        backup_mocks["bucket_backup_manager"].return_value.backup_bucket = AsyncMock(return_value=failed_bucket)
        payload = {
            "project_name": "test-project",
            "deployment_name": "prod",
            "resource_types": ["pvc", "database", "minio"],
        }
        result = _run(handle_backup(payload, _make_progress()))
        assert result["success"] is False

    def test_no_db_secret_skips_database_and_says_so(self, backup_mocks) -> None:
        """Without a database secret the step is skipped, with the reason in the result (B3).

        This used to record silent success: the subtask went green and the answer said
        nothing about the database it passed over.
        """
        from opi.runtime.backup.task_handlers_backup import handle_backup

        backup_mocks["db_secret"].get_data = AsyncMock(return_value=None)
        payload = {
            "project_name": "test-project",
            "deployment_name": "prod",
            "resource_types": ["pvc", "database", "minio"],
        }
        result = _run(handle_backup(payload, _make_progress()))
        assert result["success"] is True
        assert result["skipped"] == [
            {"resource_type": "database", "reason": "Overgeslagen: het secret van deze deployment is er niet"}
        ]
        backup_mocks["database_backup_manager"].return_value.backup_database.assert_not_awaited()

    def test_no_object_storage_secret_skips_the_bucket_and_says_so(self, backup_mocks) -> None:
        """The same for the object storage (B3)."""
        from opi.runtime.backup.task_handlers_backup import handle_backup

        backup_mocks["minio_secret"].return_value = None
        payload = {
            "project_name": "test-project",
            "deployment_name": "prod",
            "resource_types": ["minio"],
        }
        result = _run(handle_backup(payload, _make_progress()))
        assert result["success"] is True
        assert [skip["resource_type"] for skip in result["skipped"]] == ["minio"]
        backup_mocks["bucket_backup_manager"].return_value.backup_bucket.assert_not_awaited()

    def test_a_database_without_a_component_is_backed_up_under_the_default_reference(self, backup_mocks) -> None:
        """A deployment of helm-charts only still gets a database backup (B4).

        It used to be skipped with a green subtask while the wizard did offer "database",
        so the backup silently was not there.
        """
        from opi.runtime.backup.task_handlers_backup import handle_backup

        backup_mocks["project_file_handler"].return_value.get_components_using_service.return_value = []
        backup_mocks["project_file_handler"].return_value.deployment_service_types.return_value = [
            "postgresql-database"
        ]
        payload = {
            "project_name": "test-project",
            "deployment_name": "prod",
            "resource_types": ["database"],
        }
        result = _run(handle_backup(payload, _make_progress()))
        assert result["success"] is True
        call = backup_mocks["database_backup_manager"].return_value.backup_database.await_args
        assert call.kwargs["reference_name"] == "prod-postgresql"
        assert call.kwargs["component_name"] is None
        assert call.kwargs["generation"] == 1

    def test_a_bucket_without_a_component_is_backed_up_under_the_default_reference(self, backup_mocks) -> None:
        """The same for the object storage (B4)."""
        from opi.runtime.backup.task_handlers_backup import handle_backup

        backup_mocks["project_file_handler"].return_value.get_components_using_service.return_value = []
        backup_mocks["project_file_handler"].return_value.deployment_service_types.return_value = ["minio-storage"]
        payload = {
            "project_name": "test-project",
            "deployment_name": "prod",
            "resource_types": ["minio"],
        }
        result = _run(handle_backup(payload, _make_progress()))
        assert result["success"] is True
        call = backup_mocks["bucket_backup_manager"].return_value.backup_bucket.await_args
        assert call.kwargs["reference_name"] == "prod-minio"
        assert call.kwargs["component_name"] is None

    def test_progress_tracking(self, backup_mocks) -> None:
        """Handler reports progress through the progress manager."""
        from opi.runtime.backup.task_handlers_backup import handle_backup

        progress = _make_progress()
        payload = {
            "project_name": "test-project",
            "deployment_name": "prod",
            "resource_types": ["pvc", "database", "minio"],
        }
        result = _run(handle_backup(payload, progress))
        assert result["success"] is True
        # Should have added tasks and subtasks
        assert progress.add_task.call_count >= 2  # resolve + backup
        assert progress.add_subtask.call_count >= 1  # at least PVC subtask
        progress.complete_project.assert_called_once()

    def test_default_resource_types(self, backup_mocks) -> None:
        """If resource_types is not in payload, defaults to all three."""
        from opi.runtime.backup.task_handlers_backup import handle_backup

        payload = {
            "project_name": "test-project",
            "deployment_name": "prod",
            # No resource_types key
        }
        result = _run(handle_backup(payload, _make_progress()))
        assert result["success"] is True
        backup_mocks["backup_manager"].return_value.backup_project_deployment.assert_awaited_once()
        backup_mocks["database_backup_manager"].return_value.backup_database.assert_awaited_once()
        backup_mocks["bucket_backup_manager"].return_value.backup_bucket.assert_awaited_once()

    def test_offsite_disabled_does_not_sync(self, backup_mocks) -> None:
        """Without offsite on, the sync step is never added and never runs."""
        from opi.runtime.backup.task_handlers_backup import handle_backup

        progress = _make_progress()
        payload = {
            "project_name": "test-project",
            "deployment_name": "prod",
            "resource_types": ["pvc"],
        }
        with (
            patch("opi.runtime.backup.task_handlers_backup.offsite_enabled", return_value=False),
            patch("opi.runtime.backup.task_handlers_backup.sync_project_offsite", AsyncMock()) as sync,
        ):
            result = _run(handle_backup(payload, progress))

        assert result["success"] is True
        sync.assert_not_awaited()

    def test_offsite_enabled_syncs_as_its_own_step_after_a_successful_run(self, backup_mocks) -> None:
        """A successful run with offsite on adds and completes the offsite step."""
        from opi.runtime.backup.task_handlers_backup import handle_backup
        from opi.services.tasks import progress_steps as steps

        progress = _make_progress()
        payload = {
            "project_name": "test-project",
            "deployment_name": "prod",
            "resource_types": ["pvc"],
        }
        with (
            patch("opi.runtime.backup.task_handlers_backup.offsite_enabled", return_value=True),
            patch("opi.runtime.backup.task_handlers_backup.sync_project_offsite", AsyncMock(return_value=True)) as sync,
        ):
            result = _run(handle_backup(payload, progress))

        assert result["success"] is True
        sync.assert_awaited_once_with("test-project", "local", "rig-test-project")
        progress.add_task.assert_any_call(steps.BACKUP_OFFSITE_SYNC)
        progress.fail_task.assert_not_called()

    def test_a_failing_offsite_sync_fails_only_its_own_step_and_not_the_run(self, backup_mocks) -> None:
        """The local backup already succeeded, so a failing copy may not flip success."""
        from opi.manager.backup.offsite import OFFSITE_SYNC_FAILED
        from opi.runtime.backup.task_handlers_backup import handle_backup

        progress = _make_progress()
        payload = {
            "project_name": "test-project",
            "deployment_name": "prod",
            "resource_types": ["pvc"],
        }
        with (
            patch("opi.runtime.backup.task_handlers_backup.offsite_enabled", return_value=True),
            patch("opi.runtime.backup.task_handlers_backup.sync_project_offsite", AsyncMock(return_value=False)),
        ):
            result = _run(handle_backup(payload, progress))

        assert result["success"] is True
        progress.fail_task.assert_called_once()
        assert progress.fail_task.call_args.args[1] == OFFSITE_SYNC_FAILED
        progress.complete_project.assert_called_once()

    def test_a_failed_backup_run_never_attempts_the_offsite_sync(self, backup_mocks) -> None:
        """Offsite copies a repository that a successful run just wrote; a failed run has none."""
        from opi.runtime.backup.task_handlers_backup import handle_backup

        failed_pvc = BackupResult(
            namespace="rig-test-project", pvc_name="prod-web-data-v1", success=False, error="pod mislukt"
        )
        backup_mocks["backup_manager"].return_value.backup_project_deployment = AsyncMock(return_value=[failed_pvc])
        payload = {
            "project_name": "test-project",
            "deployment_name": "prod",
            "resource_types": ["pvc"],
        }
        with (
            patch("opi.runtime.backup.task_handlers_backup.offsite_enabled", return_value=True),
            patch("opi.runtime.backup.task_handlers_backup.sync_project_offsite", AsyncMock()) as sync,
        ):
            result = _run(handle_backup(payload, _make_progress()))

        assert result["success"] is False
        sync.assert_not_awaited()


# ---------------------------------------------------------------------------
# Full pipeline: YAML → scheduler → handler
# ---------------------------------------------------------------------------


class TestSchedulerToHandlerPipeline:
    """Integration: RRULE in project YAML → scheduler creates task → handler can process it."""

    def test_scheduler_payload_matches_handler_expectations(self) -> None:
        """The payload created by the scheduler contains all fields the handler needs."""
        scheduler = _make_scheduler()
        scheduler._task_service.create_task = AsyncMock()
        _run(scheduler._create_backup_task("my-project", "production"))

        call_kwargs = scheduler._task_service.create_task.call_args.kwargs
        payload = call_kwargs["payload"]

        # Handler reads these keys
        assert "project_name" in payload
        assert "deployment_name" in payload
        assert "resource_types" in payload
        assert isinstance(payload["resource_types"], list)
        assert set(payload["resource_types"]) == {"pvc", "database", "minio"}

    @pytest.mark.requires_infra
    def test_full_flow_yaml_to_task_creation(self) -> None:
        """Realistic YAML → scheduler check → task created with correct payload.

        Marked requires_infra: the scheduler path calls
        ``_get_namespace_snapshots`` which needs a real kubectl connection to
        read the AGE secret for the Kopia password. Without a cluster the
        snapshot lookup raises and the scheduler skips this tick, so the
        assertions about task creation never get hit. TODO: mock the kopia /
        kubectl dependency so this can run as a true unit test.
        """
        scheduler = _make_scheduler()
        scheduler._task_service.get_last_completed_task = AsyncMock(return_value=None)
        scheduler._task_service.create_task = AsyncMock()

        project = _make_project(
            name="webshop",
            deployments=[
                {
                    "name": "production",
                    "cluster": "local",
                    "namespace": "test",
                    "backup": {
                        "schedule": "FREQ=DAILY;BYHOUR=2;BYMINUTE=0",
                    },
                }
            ],
        )

        projects_dict = {"webshop": project}
        with (
            patch("opi.runtime.backup.backup_scheduler.get_project_store") as mock_get,
            freeze_time(_FROZEN_TIME),
        ):
            mock_get.return_value.get_all.return_value = list(projects_dict.values())
            _run(scheduler._check_and_schedule())

        # Verify task was created
        scheduler._task_service.create_task.assert_called_once()
        call_kwargs = scheduler._task_service.create_task.call_args.kwargs

        assert call_kwargs["task_type"] == TaskType.BACKUP
        assert call_kwargs["project_name"] == "webshop"
        assert call_kwargs["deployment_name"] == "production"
        assert call_kwargs["cluster"] == "local"
        assert call_kwargs["created_by"] == "backup-scheduler"

        # The payload should be processable by handle_backup
        payload = call_kwargs["payload"]
        assert payload["project_name"] == "webshop"
        assert payload["deployment_name"] == "production"
        assert payload["resource_types"] == ["pvc", "database", "minio"]
        assert payload["trigger"] == "scheduled"

    def test_schedule_removed_no_more_tasks(self) -> None:
        """After removing backup.schedule from YAML, no tasks are created."""
        scheduler = _make_scheduler()
        scheduler._task_service.create_task = AsyncMock()

        # Deployment without schedule (user removed it via UI)
        project = _make_project(
            deployments=[
                {
                    "name": "prod",
                    "cluster": "local",
                    "namespace": "test",
                    # No backup key at all
                }
            ]
        )

        projects_dict = {"test-project": project}
        with freeze_time(_FROZEN_TIME), patch("opi.runtime.backup.backup_scheduler.get_project_store") as mock_get:
            mock_get.return_value.get_all.return_value = list(projects_dict.values())
            _run(scheduler._check_and_schedule())

        scheduler._task_service.create_task.assert_not_called()

    def test_schedule_changed_uses_new_frequency(self) -> None:
        """After changing schedule from DAILY to WEEKLY, the new interval applies.

        Time is frozen on a WEDNESDAY, and that is the whole point of this test. The
        scheduler decides on the DAY OF THE WEEK: a WEEKLY rule without BYDAY falls back
        to Sunday. Zonder een vast moment slaagde deze test dus zes dagen per week omdat
        het toevallig geen zondag was, en faalde hij op zondag - een test die zijn
        uitkomst uit de kalender haalt in plaats van uit de code.

        Dat maakte hem bovendien misleidend: de naam suggereert dat "twee dagen geleden"
        te recent is voor een weekschema, maar zo rekent de scheduler niet. Wat hij hier
        echt bewijst is dat de gewijzigde frequentie aanslaat - woensdag is een dag voor
        DAILY en niet voor WEEKLY, dus er hoort niets te gebeuren.
        """
        scheduler = _make_scheduler()
        # Last backup was 2 days ago — due for daily, not for weekly
        two_days_ago = datetime.now(tz=UTC) - timedelta(days=2)
        scheduler._task_service.get_last_completed_task = AsyncMock(return_value={"completed_at": two_days_ago})
        scheduler._task_service.create_task = AsyncMock()

        # Schedule changed to WEEKLY — 2 days ago is too recent
        project = _make_project(
            deployments=[
                {
                    "name": "prod",
                    "cluster": "local",
                    "namespace": "test",
                    "backup": {"schedule": "FREQ=WEEKLY;BYHOUR=2;BYMINUTE=0"},
                }
            ]
        )

        projects_dict = {"test-project": project}
        with freeze_time(_FROZEN_TIME), patch("opi.runtime.backup.backup_scheduler.get_project_store") as mock_get:
            mock_get.return_value.get_all.return_value = list(projects_dict.values())
            _run(scheduler._check_and_schedule())

        scheduler._task_service.create_task.assert_not_called()


# ---------------------------------------------------------------------------
# Restore handler execution: existing deployment
# ---------------------------------------------------------------------------


def _restore_project_manager() -> MagicMock:
    """A ProjectManager whose read and commit of the generation do nothing."""
    manager = MagicMock()
    manager.get_contents = AsyncMock(return_value={"name": "test-project", "deployments": [{"name": "prod"}]})
    manager.save_and_commit_project = AsyncMock()
    manager.close = AsyncMock()
    return manager


@pytest.fixture
def restore_mocks():
    """Patch external dependencies of handle_restore for existing deployment path."""
    _thb = "opi.runtime.backup.task_handlers_backup"
    _bt = "opi.runtime.backup.backup_tasks"
    _rr = "opi.manager.backup.restore_run"
    with (
        patch(f"{_thb}.resolve_deployment_target") as mock_resolve,
        patch(f"{_rr}.restore_pvc_with_versioning") as mock_pvc,
        patch(f"{_rr}.restore_database_with_versioning") as mock_database,
        patch(f"{_rr}.restore_bucket_with_versioning") as mock_bucket,
        patch(f"{_rr}.ProjectManager") as mock_project_manager,
        patch(f"{_bt}._provision_deployment_infrastructure") as mock_provision,
    ):
        mock_project = MagicMock()
        mock_project.model_dump.return_value = {"name": "test-project"}
        mock_project.filename = "test-project.yaml"
        mock_resolve.return_value = (
            mock_project,
            {"name": "test-project", "deployments": [{"name": "prod"}]},
            "rig-test-project",
            "local",
        )
        restored = {
            "success": True,
            "error": None,
            "old_generation": 0,
            "new_generation": 1,
            "old_resource_name": "resource-v0",
            "new_resource_name": "resource-v1",
        }
        for primitive in (mock_pvc, mock_database, mock_bucket):
            primitive.return_value = restored
        mock_project_manager.return_value = _restore_project_manager()
        mock_provision.return_value = None

        yield {
            "resolve": mock_resolve,
            "pvc": mock_pvc,
            "database": mock_database,
            "bucket": mock_bucket,
            "project_manager": mock_project_manager,
            "provision": mock_provision,
        }


class TestHandleRestoreExistingDeployment:
    """Handler restores backup items to an existing deployment."""

    def test_restore_existing_all_items(self, restore_mocks) -> None:
        """Restore to existing deployment runs the versioning restore per item."""
        from opi.runtime.backup.task_handlers_backup import handle_restore

        payload = {
            "project_name": "test-project",
            "backup_run_id": "20260325020000",
            "target_deployment": "prod",
            "create_new_deployment": False,
            "backup_items": [
                {"resource_type": "pvc", "component_name": "web-app", "snapshot_id": "snap-1", "storage_name": "data"},
                {
                    "resource_type": "database",
                    "component_name": "web-app",
                    "snapshot_id": "snap-2",
                    "reference_name": "postgres",
                },
            ],
        }
        result = _run(handle_restore(payload, _make_progress()))
        assert result["success"] is True
        restore_mocks["pvc"].assert_awaited_once()
        restore_mocks["database"].assert_awaited_once()

    def test_restore_existing_resolve_failure(self, restore_mocks) -> None:
        """If deployment resolution fails, handler returns error."""
        from opi.runtime.backup.task_handlers_backup import handle_restore

        restore_mocks["resolve"].side_effect = ValueError("Niet gevonden")
        payload = {
            "project_name": "nonexistent",
            "backup_run_id": "20260325020000",
            "target_deployment": "prod",
            "create_new_deployment": False,
            "backup_items": [
                {"resource_type": "pvc", "component_name": "web-app", "snapshot_id": "snap-1", "storage_name": "data"},
            ],
        }
        result = _run(handle_restore(payload, _make_progress()))
        assert result["success"] is False
        assert "Niet gevonden" in result["error"]
        restore_mocks["pvc"].assert_not_awaited()

    def test_restore_existing_partial_failure(self, restore_mocks) -> None:
        """If one restore item fails, result marks partial failure."""
        from opi.runtime.backup.task_handlers_backup import handle_restore

        # The PVC lands, the database raises
        restore_mocks["database"].side_effect = RuntimeError("DB restore failed")
        payload = {
            "project_name": "test-project",
            "backup_run_id": "20260325020000",
            "target_deployment": "prod",
            "create_new_deployment": False,
            "backup_items": [
                {"resource_type": "pvc", "component_name": "web-app", "snapshot_id": "snap-1", "storage_name": "data"},
                {
                    "resource_type": "database",
                    "component_name": "web-app",
                    "snapshot_id": "snap-2",
                    "reference_name": "postgres",
                },
            ],
        }
        progress = _make_progress()
        result = _run(handle_restore(payload, progress))
        progress.fail_project.assert_called()

    def test_restore_existing_reprovision_failure_keeps_restore_result_and_fails_project(self, restore_mocks) -> None:
        """Re-provisioning after a successful restore has no container step to fail.

        Removing "Manifesten bijwerken" must not swallow the failure: the reason still
        reaches fail_project, with the wording that replaced "manifesten bijwerken".
        """
        from opi.runtime.backup.task_handlers_backup import handle_restore

        restore_mocks["provision"].side_effect = RuntimeError("secret rotation mislukt")
        payload = {
            "project_name": "test-project",
            "backup_run_id": "20260325020000",
            "target_deployment": "prod",
            "create_new_deployment": False,
            "backup_items": [
                {"resource_type": "pvc", "component_name": "web-app", "snapshot_id": "snap-1", "storage_name": "data"},
            ],
        }
        progress = _make_progress()
        result = _run(handle_restore(payload, progress))

        assert result["success"] is False
        assert "secret rotation mislukt" in result["error"]
        progress.fail_project.assert_called_once()
        (fail_message,) = progress.fail_project.call_args.args
        assert "configuratie bijwerken mislukt" in fail_message
        # No container step was added for the re-provisioning, so none can fail either.
        progress.fail_task.assert_not_called()

    def test_restore_existing_progress_tracking(self, restore_mocks) -> None:
        """Handler reports progress through the progress manager."""
        from opi.runtime.backup.task_handlers_backup import handle_restore

        progress = _make_progress()
        payload = {
            "project_name": "test-project",
            "backup_run_id": "20260325020000",
            "target_deployment": "prod",
            "create_new_deployment": False,
            "backup_items": [
                {"resource_type": "pvc", "component_name": "web-app", "snapshot_id": "snap-1", "storage_name": "data"},
            ],
        }
        result = _run(handle_restore(payload, progress))
        assert result["success"] is True
        # Should have resolve task + restore task
        assert progress.add_task.call_count >= 2
        assert progress.add_subtask.call_count >= 1
        progress.complete_project.assert_called_once()

    def test_restore_empty_items_succeeds(self, restore_mocks) -> None:
        """Restore with no backup items still resolves and succeeds."""
        from opi.runtime.backup.task_handlers_backup import handle_restore

        payload = {
            "project_name": "test-project",
            "backup_run_id": "20260325020000",
            "target_deployment": "prod",
            "create_new_deployment": False,
            "backup_items": [],
        }
        progress = _make_progress()
        result = _run(handle_restore(payload, progress))
        assert result["success"] is True
        restore_mocks["pvc"].assert_not_awaited()


class TestTheItemsAreReadWhenTheTaskStarts:
    """A payload that names only the run leaves the items to the task (RC-482, decision R11).

    The wizard and the backup-run route choose a run, and the task can start minutes later:
    a run that the retention sweep removed in between would otherwise be restored from a
    list that no longer exists.
    """

    def test_a_payload_without_items_reads_the_run(self, restore_mocks) -> None:
        from opi.runtime.backup.task_handlers_backup import handle_restore

        items = [{"resource_type": "pvc", "component_name": "web-app", "snapshot_id": "snap-1", "storage_name": "data"}]
        payload = {
            "project_name": "test-project",
            "backup_run_id": "20260325020000",
            "target_deployment": "prod",
            "source_deployment": "prod",
            "create_new_deployment": False,
        }
        with patch(
            "opi.runtime.backup.task_handlers_backup.backup_run_items", AsyncMock(return_value=items)
        ) as fetched:
            result = _run(handle_restore(payload, _make_progress()))

        assert result["success"] is True
        restore_mocks["pvc"].assert_awaited_once()
        assert fetched.await_args.args == ("test-project", "local", "rig-test-project", "prod", "20260325020000")

    def test_a_run_that_is_gone_fails_the_task(self, restore_mocks) -> None:
        from opi.runtime.backup.task_handlers_backup import handle_restore

        payload = {
            "project_name": "test-project",
            "backup_run_id": "20260325020000",
            "target_deployment": "prod",
            "source_deployment": "prod",
            "create_new_deployment": False,
        }
        gone = ValueError("backup-run '20260325020000' bestaat niet (meer)")
        progress = _make_progress()
        with patch("opi.runtime.backup.task_handlers_backup.backup_run_items", AsyncMock(side_effect=gone)):
            result = _run(handle_restore(payload, progress))

        assert result["success"] is False
        assert "bestaat niet" in result["error"]
        restore_mocks["pvc"].assert_not_awaited()
        progress.fail_project.assert_called_once()

    def test_a_payload_without_a_source_deployment_reads_the_run_on_its_id(self, restore_mocks) -> None:
        """The backup-run route names the target it restores INTO, not the one that made the run."""
        from opi.runtime.backup.task_handlers_backup import handle_restore

        items = [{"resource_type": "pvc", "component_name": "web-app", "snapshot_id": "snap-1", "storage_name": "data"}]
        payload = {
            "project_name": "test-project",
            "backup_run_id": "20260325020000",
            "target_deployment": "prod",
            "create_new_deployment": False,
        }
        with patch(
            "opi.runtime.backup.task_handlers_backup.backup_run_items_for_restore", AsyncMock(return_value=items)
        ) as fetched:
            result = _run(handle_restore(payload, _make_progress()))

        assert result["success"] is True
        assert fetched.await_args.args == ("test-project", "local", "rig-test-project", "20260325020000")


# ---------------------------------------------------------------------------
# Restore handler execution: new deployment
# ---------------------------------------------------------------------------


class TestHandleRestoreNewDeployment:
    """Handler creates a new deployment and restores backup data into it."""

    @pytest.fixture
    def new_deploy_mocks(self):
        """Patch external dependencies for the new deployment restore path."""
        _thb = "opi.runtime.backup.task_handlers_backup"
        _rr = "opi.manager.backup.restore_run"
        with (
            patch(f"{_thb}.create_deployment_for_restore") as mock_create,
            patch(f"{_thb}.pre_restore_pvcs") as mock_pre_restore,
            patch(f"{_thb}._provision_deployment_infrastructure") as mock_provision,
            patch(f"{_thb}.resolve_deployment_target") as mock_resolve,
            patch(f"{_rr}.restore_pvc_with_versioning") as mock_restore_item,
        ):
            mock_create.return_value = None
            mock_pre_restore.return_value = None
            mock_provision.return_value = None
            mock_restore_item.return_value = None

            mock_project = MagicMock()
            mock_project.model_dump.return_value = {"name": "test-project"}
            mock_resolve.return_value = (
                mock_project,
                {"name": "test-project", "deployments": [{"name": "staging"}]},
                "rig-test-project",
                "local",
            )

            yield {
                "create": mock_create,
                "pre_restore": mock_pre_restore,
                "provision": mock_provision,
                "resolve": mock_resolve,
                "restore_item": mock_restore_item,
            }

    def test_new_deployment_full_flow(self, new_deploy_mocks) -> None:
        """Full new deployment restore: create -> pre-restore PVCs -> provision -> restore non-PVC."""
        from opi.runtime.backup.task_handlers_backup import handle_restore

        payload = {
            "project_name": "test-project",
            "backup_run_id": "20260325020000",
            "target_deployment": "staging",
            "create_new_deployment": True,
            "source_deployment": "prod",
            "deployment_config": {"subdomain": "staging"},
            "config_source": "prod",
            "backup_items": [
                {"resource_type": "pvc", "component_name": "web-app", "snapshot_id": "snap-1", "storage_name": "data"},
                {
                    "resource_type": "database",
                    "component_name": "web-app",
                    "snapshot_id": "snap-2",
                    "reference_name": "postgres",
                },
            ],
        }
        result = _run(handle_restore(payload, _make_progress()))
        assert result["success"] is True

        # Verify call order
        new_deploy_mocks["create"].assert_awaited_once()
        (restore,) = new_deploy_mocks["create"].await_args.args
        assert restore.target_deployment == "staging"
        assert restore.source_deployment == "prod"
        assert restore.backup_run_id == "20260325020000"
        assert restore.deployment_config == {"subdomain": "staging"}
        assert restore.config_source == "prod"
        new_deploy_mocks["pre_restore"].assert_awaited_once()
        new_deploy_mocks["provision"].assert_awaited_once()
        # New deployment path does not resolve or restore items itself:
        # database/minio data is restored during provisioning via clone-from.
        new_deploy_mocks["resolve"].assert_not_awaited()
        new_deploy_mocks["restore_item"].assert_not_awaited()

    def test_new_deployment_pvc_only(self, new_deploy_mocks) -> None:
        """New deployment with only PVC items: no resolve or single-restore needed."""
        from opi.runtime.backup.task_handlers_backup import handle_restore

        payload = {
            "project_name": "test-project",
            "backup_run_id": "20260325020000",
            "target_deployment": "staging",
            "create_new_deployment": True,
            "source_deployment": "prod",
            "backup_items": [
                {"resource_type": "pvc", "component_name": "web-app", "snapshot_id": "snap-1", "storage_name": "data"},
            ],
        }
        result = _run(handle_restore(payload, _make_progress()))
        assert result["success"] is True
        new_deploy_mocks["create"].assert_awaited_once()
        new_deploy_mocks["pre_restore"].assert_awaited_once()
        new_deploy_mocks["provision"].assert_awaited_once()
        new_deploy_mocks["resolve"].assert_not_awaited()
        new_deploy_mocks["restore_item"].assert_not_awaited()

    def test_new_deployment_create_failure(self, new_deploy_mocks) -> None:
        """If deployment creation fails, nothing else runs."""
        from opi.runtime.backup.task_handlers_backup import handle_restore

        new_deploy_mocks["create"].side_effect = ValueError("Bron deployment niet gevonden")
        payload = {
            "project_name": "test-project",
            "backup_run_id": "20260325020000",
            "target_deployment": "staging",
            "create_new_deployment": True,
            "source_deployment": "nonexistent",
            "backup_items": [
                {"resource_type": "pvc", "component_name": "web-app", "snapshot_id": "snap-1", "storage_name": "data"},
            ],
        }
        result = _run(handle_restore(payload, _make_progress()))
        assert result["success"] is False
        assert "niet gevonden" in result["error"]
        new_deploy_mocks["pre_restore"].assert_not_awaited()
        new_deploy_mocks["provision"].assert_not_awaited()

    def test_new_deployment_provision_failure(self, new_deploy_mocks) -> None:
        """If infrastructure provisioning fails, restore doesn't proceed."""
        from opi.runtime.backup.task_handlers_backup import handle_restore

        new_deploy_mocks["provision"].side_effect = RuntimeError("Provisioning mislukt")
        payload = {
            "project_name": "test-project",
            "backup_run_id": "20260325020000",
            "target_deployment": "staging",
            "create_new_deployment": True,
            "source_deployment": "prod",
            "backup_items": [
                {
                    "resource_type": "database",
                    "component_name": "web-app",
                    "snapshot_id": "snap-2",
                    "reference_name": "postgres",
                },
            ],
        }
        result = _run(handle_restore(payload, _make_progress()))
        assert result["success"] is False
        assert "Provisioning mislukt" in result["error"]
        new_deploy_mocks["resolve"].assert_not_awaited()
        new_deploy_mocks["restore_item"].assert_not_awaited()

    def test_new_deployment_db_only_restores_during_provisioning(self, new_deploy_mocks) -> None:
        """Database-only items are restored during provisioning, not item by item."""
        from opi.runtime.backup.task_handlers_backup import handle_restore

        payload = {
            "project_name": "test-project",
            "backup_run_id": "20260325020000",
            "target_deployment": "staging",
            "create_new_deployment": True,
            "source_deployment": "prod",
            "backup_items": [
                {
                    "resource_type": "database",
                    "component_name": "web-app",
                    "snapshot_id": "snap-2",
                    "reference_name": "postgres",
                },
            ],
        }
        result = _run(handle_restore(payload, _make_progress()))
        assert result["success"] is True
        new_deploy_mocks["create"].assert_awaited_once()
        new_deploy_mocks["provision"].assert_awaited_once()
        # Non-PVC items are restored during provisioning
        new_deploy_mocks["restore_item"].assert_not_awaited()


# ---------------------------------------------------------------------------
# Project YAML update after new deployment restore
# ---------------------------------------------------------------------------


def _create_for_restore(**extra: Any):
    """The use case call these tests drive: one restore target, built from "production"."""
    return _create_for_restore_from("production", **extra)


def _create_for_restore_from(source: str, **extra: Any):
    from opi.manager.backup.restore_run import NewDeploymentRestore, create_deployment_for_restore

    return create_deployment_for_restore(
        NewDeploymentRestore(
            project_name="test-project",
            target_deployment="staging",
            source_deployment=source,
            backup_run_id="",
            **extra,
        )
    )


class TestCreateDeploymentFromSourceYAML:
    """Verify create_deployment_for_restore correctly modifies project data."""

    @pytest.fixture
    def yaml_mocks(self):
        """Patch external dependencies to isolate YAML modification logic."""
        project_data: dict[str, Any] = {
            "name": "test-project",
            "clusters": ["local"],
            "repositories": [{"name": "main"}],
            "components": [
                {"name": "web-app", "type": "deployment", "uses-services": ["persistent-storage"]},
            ],
            "deployments": [
                {
                    "name": "production",
                    "cluster": "local",
                    "namespace": "test-project",
                    "repository": "main",
                    "subdomain": "production",
                    "base-domain": "example.com",
                    "domain-mode": "custom",
                    "issuer": "letsencrypt",
                    "components": [
                        {"reference": "web-app", "image": "nginx:latest"},
                    ],
                    "backup": {"schedule": "FREQ=DAILY;BYHOUR=2;BYMINUTE=0"},
                }
            ],
        }

        mock_project = MagicMock()
        mock_project.data = project_data
        mock_project.filename = "test-project.yaml"

        _rr = "opi.manager.backup.restore_run"
        with (
            patch(f"{_rr}.get_project_store") as mock_ps,
            patch(f"{_rr}.ProjectManager") as mock_pm_cls,
        ):
            mock_ps.return_value.get.return_value = mock_project
            # The mutation now reads fresh via ProjectManager.get_contents() and
            # persists through save_and_commit_project (the single validated path).
            mock_pm = MagicMock()
            mock_pm.get_contents = AsyncMock(return_value=project_data)
            mock_pm.save_and_commit_project = AsyncMock()
            mock_pm.close = AsyncMock()
            mock_pm_cls.return_value = mock_pm

            yield {
                "project_data": project_data,
                "save": mock_pm.save_and_commit_project,
                "project_service": mock_ps,
            }

    def test_new_deployment_added_to_yaml(self, yaml_mocks) -> None:
        """New deployment is appended to project_data['deployments']."""
        _run(_create_for_restore())

        deployments = yaml_mocks["project_data"]["deployments"]
        assert len(deployments) == 2
        new_dep = deployments[1]
        assert new_dep["name"] == "staging"

    def test_new_deployment_has_clone_from_backup(self, yaml_mocks) -> None:
        """New deployment has clone-from type 'backup' referencing source."""
        _run(_create_for_restore())

        new_dep = yaml_mocks["project_data"]["deployments"][1]
        assert new_dep["clone-from"]["type"] == "backup"
        assert new_dep["clone-from"]["reference"] == "production"
        assert new_dep["clone-from"]["mode"] == "once"

    def test_new_deployment_copies_components(self, yaml_mocks) -> None:
        """Components are deep-copied from the deployment the config is inherited from."""
        _run(_create_for_restore(config_source="production"))

        new_dep = yaml_mocks["project_data"]["deployments"][1]
        assert len(new_dep["components"]) == 1
        assert new_dep["components"][0]["reference"] == "web-app"
        # Deep copy: modifying new shouldn't affect source
        new_dep["components"][0]["image"] = "changed"
        source_dep = yaml_mocks["project_data"]["deployments"][0]
        assert source_dep["components"][0]["image"] == "nginx:latest"

    def test_new_deployment_excludes_domain_fields(self, yaml_mocks) -> None:
        """Domain-related fields are excluded from copy (user provides via config)."""
        _run(_create_for_restore())

        new_dep = yaml_mocks["project_data"]["deployments"][1]
        # Asked of the service that owns them (RC-60), so the assertion says "this
        # deployment has no domain configured" rather than "this key is not in that dict".
        assert get_domain_setting(new_dep, DomainSetting.BASE_DOMAIN) is None
        assert "domain-mode" not in new_dep  # retired key; a clone may not resurrect it
        assert get_domain_setting(new_dep, DomainSetting.ISSUER) is None

    def test_new_deployment_auto_subdomain(self, yaml_mocks) -> None:
        """When source subdomain matches source name, new subdomain = target name."""
        _run(_create_for_restore())

        new_dep = yaml_mocks["project_data"]["deployments"][1]
        assert get_domain_setting(new_dep, DomainSetting.SUBDOMAIN) == "staging"

    def test_deployment_config_overrides(self, yaml_mocks) -> None:
        """User-provided deployment_config overrides domain fields."""
        config = {
            "subdomain": "my-staging",
            "base-domain": "custom.dev",
            "domain-format": "subdomain-project",
        }
        _run(_create_for_restore(deployment_config=config))

        new_dep = yaml_mocks["project_data"]["deployments"][1]
        # A caller-supplied deployment_config still lands at the deployment root; the
        # accessor reads it there, which is the read-both guarantee the relocation rests on.
        assert get_domain_setting(new_dep, DomainSetting.SUBDOMAIN) == "my-staging"
        assert get_domain_setting(new_dep, DomainSetting.BASE_DOMAIN) == "custom.dev"
        assert get_domain_setting(new_dep, DomainSetting.DOMAIN_FORMAT) == "subdomain-project"

    def test_an_explicit_empty_subdomain_is_a_choice_and_stays(self, yaml_mocks) -> None:
        """A caller who stores ``subdomain: null`` said something; auto-fill must not undo it.

        The auto-subdomain rule asks whether the field is CONFIGURED, not whether it has a
        value (``has_domain_setting``). Reading it as "is None" would treat the explicit null
        as absent and overwrite it with the target name (RC-60 review, suggestion 3).
        """
        _run(_create_for_restore(deployment_config={"subdomain": None}))

        new_dep = yaml_mocks["project_data"]["deployments"][1]
        assert get_domain_setting(new_dep, DomainSetting.SUBDOMAIN) is None

    def test_preserves_cluster_and_namespace(self, yaml_mocks) -> None:
        """Cluster, namespace, and repository are copied from source."""
        _run(_create_for_restore())

        new_dep = yaml_mocks["project_data"]["deployments"][1]
        assert new_dep["cluster"] == "local"
        assert new_dep["namespace"] == "test-project"
        assert new_dep["repository"] == "main"

    def test_saves_and_commits(self, yaml_mocks) -> None:
        """Project file is persisted through the single validated save path."""
        _run(_create_for_restore())

        yaml_mocks["save"].assert_called_once()
        # save_and_commit_project(project_data, commit_message)
        save_args = yaml_mocks["save"].call_args.args
        assert save_args[0] is yaml_mocks["project_data"]
        commit_msg = save_args[1]
        assert "staging" in commit_msg
        assert "production" in commit_msg

    def test_source_not_found_raises(self, yaml_mocks) -> None:
        """Raises ValueError when source deployment doesn't exist."""
        with pytest.raises(ValueError, match="niet gevonden"):
            _run(_create_for_restore_from("nonexistent"))


class TestAHeldLockIsMarkedOnTheRun:
    """A step that gave up waiting for the backup lock is recognizable by its type.

    The answer carries ``lock_error`` so an entry point can give a 409 for it instead of
    calling the whole run broken, without matching on the message.
    """

    def test_the_run_reports_the_lock_that_stayed_held(self) -> None:
        from opi.manager.backup.base import BackupLockBusyError
        from opi.manager.backup.run import BackupRunRequest, backup_deployment, backup_run_answer

        with patch("opi.manager.backup.run.create_backup_manager") as pvc_manager:
            pvc_manager.return_value.backup_project_deployment = AsyncMock(
                side_effect=BackupLockBusyError("Could not acquire backup lock - another backup is running")
            )
            result = _run(
                backup_deployment(
                    BackupRunRequest(
                        project_name="test-project",
                        deployment_name="prod",
                        project_data={"name": "test-project"},
                        app_namespace="rig-test-project",
                        cluster="local",
                        resource_types=["pvc"],
                        trigger="manual",
                        backup_run_id="20260325020000",
                    ),
                    progress=_make_progress(),
                    parent_task_id="task-1",
                )
            )

        assert result.success is False
        assert result.lock_error == "Could not acquire backup lock - another backup is running"
        assert backup_run_answer(result)["lock_error"] == result.lock_error

    def test_another_runtime_error_is_no_lock(self) -> None:
        from opi.manager.backup.run import BackupRunRequest, backup_deployment

        with patch("opi.manager.backup.run.create_backup_manager") as pvc_manager:
            pvc_manager.return_value.backup_project_deployment = AsyncMock(side_effect=RuntimeError("pod weggevallen"))
            result = _run(
                backup_deployment(
                    BackupRunRequest(
                        project_name="test-project",
                        deployment_name="prod",
                        project_data={"name": "test-project"},
                        app_namespace="rig-test-project",
                        cluster="local",
                        resource_types=["pvc"],
                        trigger="manual",
                        backup_run_id="20260325020000",
                    ),
                    progress=_make_progress(),
                    parent_task_id="task-1",
                )
            )

        assert result.success is False
        assert result.lock_error is None
