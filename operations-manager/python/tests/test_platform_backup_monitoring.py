"""A nightly platform database backup that failed or never fired becomes an ERROR.

The CronJob ``rig-db-platform-backup`` runs outside OPI. On the sandbox it failed a week
long in October 2026 without anything reporting it. These tests measure the chain that
closes: the scheduler tick reads the CronJob, the judgment names the rule that was broken,
the collector exports two gauges, and the ERROR goes out at most once per interval.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.core.config import settings
from opi.runtime.backup.backup_scheduler import BackupScheduler
from opi.services.platform_backup_report import (
    PLATFORM_BACKUP_CRONJOB,
    forget_platform_backup,
    platform_backup_overdue_reason,
    platform_backup_state,
    record_platform_backup_check,
)

_NOW = datetime(2026, 5, 20, 8, 0, tzinfo=UTC)

#: The margin the scheduler allows on top of the daily period, as the settings give it.
_GRACE = timedelta(seconds=settings.BACKUP_SCHEDULE_CATCH_UP_SECONDS)


@pytest.fixture(autouse=True)
def _empty_state():
    """The reading is process-local, so every test starts and ends on "never looked"."""
    forget_platform_backup()
    yield
    forget_platform_backup()


def _cronjob(
    *,
    created: datetime,
    last_success: datetime | None = None,
    last_schedule: datetime | None = None,
    active: bool = False,
) -> dict[str, Any]:
    status: dict[str, Any] = {}
    if last_success is not None:
        status["lastSuccessfulTime"] = last_success.isoformat().replace("+00:00", "Z")
    if last_schedule is not None:
        status["lastScheduleTime"] = last_schedule.isoformat().replace("+00:00", "Z")
    if active:
        status["active"] = [{"name": "rig-db-platform-backup-29000000"}]
    return {
        "metadata": {"name": PLATFORM_BACKUP_CRONJOB, "creationTimestamp": created.isoformat().replace("+00:00", "Z")},
        "status": status,
    }


def _reason(cronjob: dict[str, Any] | None, *, ticks: int = 1) -> str | None:
    for _ in range(ticks):
        record_platform_backup_check(cronjob)
    return platform_backup_overdue_reason(platform_backup_state(), _NOW, _GRACE)


class TestTheJudgment:
    def test_a_recent_successful_run_is_on_time(self) -> None:
        cronjob = _cronjob(
            created=_NOW - timedelta(days=30),
            last_success=_NOW - timedelta(hours=6),
            last_schedule=_NOW - timedelta(hours=6),
        )

        assert _reason(cronjob) is None

    def test_a_successful_run_past_the_margin_is_overdue(self) -> None:
        cronjob = _cronjob(
            created=_NOW - timedelta(days=30),
            last_success=_NOW - timedelta(days=3),
            last_schedule=_NOW - timedelta(days=3),
        )

        reason = _reason(cronjob)
        assert reason is not None
        assert reason == "last successful run was 72 hours ago"

    def test_a_freshly_created_cronjob_gets_its_first_period(self) -> None:
        assert _reason(_cronjob(created=_NOW - timedelta(hours=2))) is None

    def test_a_cronjob_that_never_succeeded_is_overdue_after_the_margin(self) -> None:
        reason = _reason(_cronjob(created=_NOW - timedelta(days=3)))
        assert reason is not None
        assert "no successful run yet" in reason

    def test_a_finished_run_that_did_not_succeed_is_reported_the_same_morning(self) -> None:
        """Within the margin, so only the started-and-not-succeeded rule can catch this."""
        cronjob = _cronjob(
            created=_NOW - timedelta(days=30),
            last_success=_NOW - timedelta(hours=20),
            last_schedule=_NOW - timedelta(hours=2),
        )

        assert _reason(cronjob) == "the last scheduled run did not succeed"

    def test_a_run_that_is_still_going_is_not_a_failure(self) -> None:
        cronjob = _cronjob(
            created=_NOW - timedelta(days=30),
            last_success=_NOW - timedelta(hours=24),
            last_schedule=_NOW - timedelta(minutes=5),
            active=True,
        )

        assert _reason(cronjob) is None

    def test_one_unreadable_tick_is_not_a_report(self) -> None:
        """A single kubectl call that hiccups must not notify anyone."""
        assert _reason(None) is None

    def test_two_unreadable_ticks_in_a_row_are(self) -> None:
        reason = _reason(None, ticks=2)
        assert reason is not None
        assert "could not be read for 2 consecutive ticks" in reason

    def test_an_unreadable_tick_keeps_the_last_known_timestamp(self) -> None:
        success = _NOW - timedelta(hours=6)
        record_platform_backup_check(_cronjob(created=_NOW - timedelta(days=30), last_success=success))
        record_platform_backup_check(None)

        state = platform_backup_state()
        assert state is not None
        assert state.last_success == success
        assert state.unknown_streak == 1

    def test_an_unparsable_timestamp_is_treated_as_missing(self) -> None:
        """A malformed status field must not crash the tick: it is dropped, not raised."""
        cronjob = _cronjob(created=_NOW - timedelta(days=30))
        cronjob["status"]["lastSuccessfulTime"] = "not-a-timestamp"

        record_platform_backup_check(cronjob)

        state = platform_backup_state()
        assert state is not None
        assert state.last_success is None
        assert state.unknown_streak == 0


class TestTheTwoGauges:
    def _families(self) -> dict:
        from opi.core.metrics import OPICollector

        return {family.name: family for family in OPICollector().collect()}

    def test_the_timestamp_of_the_last_successful_run_is_exported(self) -> None:
        success = _NOW - timedelta(hours=6)
        record_platform_backup_check(_cronjob(created=_NOW - timedelta(days=30), last_success=success))

        families = self._families()
        (last,) = families["opi_platform_backup_last_success_timestamp_seconds"].samples
        assert last.value == success.timestamp()
        (unknown,) = families["opi_platform_backup_unknown"].samples
        assert unknown.value == 0

    def test_an_unreadable_cronjob_shows_as_unknown(self) -> None:
        record_platform_backup_check(None)

        families = self._families()
        (last,) = families["opi_platform_backup_last_success_timestamp_seconds"].samples
        assert last.value == 0.0
        (unknown,) = families["opi_platform_backup_unknown"].samples
        assert unknown.value == 1

    def test_both_gauges_exist_before_the_first_tick(self) -> None:
        """A missing series cannot be told apart from a backup nobody is watching."""
        families = self._families()

        (last,) = families["opi_platform_backup_last_success_timestamp_seconds"].samples
        assert last.value == 0.0
        (unknown,) = families["opi_platform_backup_unknown"].samples
        assert unknown.value == 0


def _tick(scheduler: BackupScheduler, cronjob: dict[str, Any] | None, *, record: bool = True) -> MagicMock:
    """One scheduler tick without projects, so only the platform check runs."""
    kubectl = MagicMock()
    kubectl.get_namespaced_resource = AsyncMock(return_value=cronjob)
    with (
        patch("opi.runtime.backup.backup_scheduler.get_project_store") as store,
        patch("opi.runtime.backup.backup_scheduler.create_kubectl_connector", return_value=kubectl),
    ):
        store.return_value.get_all.return_value = []
        asyncio.run(scheduler._check_and_schedule(record=record))
    return kubectl


class TestTheSchedulerTick:
    def test_the_tick_reads_the_cronjob_in_the_platform_namespace(self) -> None:
        kubectl = _tick(BackupScheduler(task_service=AsyncMock(), cluster="local"), _cronjob(created=_NOW))

        kubectl.get_namespaced_resource.assert_awaited_once_with("cronjob", PLATFORM_BACKUP_CRONJOB, "rig-system")

    def test_the_namespace_follows_cluster_manager_not_the_scheduler_cluster(self) -> None:
        """The scheduler's own cluster filters deployments, but the platform CronJob is
        always read from settings.CLUSTER_MANAGER: a deployment-cluster filter unrelated to
        this platform namespace must not break the check.
        """
        kubectl = _tick(
            BackupScheduler(task_service=AsyncMock(), cluster="some-other-cluster-not-in-config"),
            _cronjob(created=_NOW),
        )

        kubectl.get_namespaced_resource.assert_awaited_once_with("cronjob", PLATFORM_BACKUP_CRONJOB, "rig-system")

    def test_a_tick_without_recording_does_not_read_the_cronjob(self) -> None:
        kubectl = _tick(
            BackupScheduler(task_service=AsyncMock(), cluster="local"), _cronjob(created=_NOW), record=False
        )

        kubectl.get_namespaced_resource.assert_not_awaited()

    def test_an_overdue_backup_logs_one_error_per_interval(self, caplog: pytest.LogCaptureFixture) -> None:
        scheduler = BackupScheduler(task_service=AsyncMock(), cluster="local")
        overdue = _cronjob(
            created=datetime.now(UTC) - timedelta(days=30),
            last_success=datetime.now(UTC) - timedelta(hours=20),
            last_schedule=datetime.now(UTC) - timedelta(hours=2),
        )

        with caplog.at_level(logging.ERROR, logger="opi.runtime.backup.backup_scheduler"):
            _tick(scheduler, overdue)
            first = [r for r in caplog.records if "Platform database backup overdue" in r.getMessage()]
            _tick(scheduler, overdue)
            again = [r for r in caplog.records if "Platform database backup overdue" in r.getMessage()]

        assert len(first) == 1
        assert "the last scheduled run did not succeed" in first[0].getMessage()
        assert len(again) == 1, "a second tick within the interval must stay silent"
