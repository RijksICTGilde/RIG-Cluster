"""Whether the nightly backup of the platform's own databases is still happening.

The CronJob ``rig-db-platform-backup`` runs outside OPI, so nothing reported a run that
failed or never fired: see ``features/platformdatabase-back-up.md``. Every backup scheduler
tick reads the CronJob and lands its status here, which feeds two gauges on ``/metrics`` and
the ERROR the scheduler logs. Same shape as ``backup_schedule_report``: a process-local
observation plus the judgment over it, no decision.

Not kube-state-metrics: it runs with ``replicas: 0`` on both ODCN clusters, and nothing
there evaluates a PrometheusRule.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from prometheus_client.core import GaugeMetricFamily

from opi.core.metrics import register_metric_source

if TYPE_CHECKING:
    from prometheus_client.core import Metric

logger = logging.getLogger(__name__)

#: The CronJob OPI watches, in the namespace of the platform itself.
PLATFORM_BACKUP_CRONJOB = "rig-db-platform-backup"

#: The period of its schedule (``30 2 * * *``). Fixed here rather than parsed from the
#: cron expression; tests/test_rig_db_platform_backup.py holds the manifest to it.
PLATFORM_BACKUP_PERIOD = timedelta(days=1)


@dataclass(frozen=True)
class PlatformBackupState:
    """What the last tick saw on the platform backup CronJob."""

    #: ``status.lastSuccessfulTime``, or None while no run has ever succeeded.
    last_success: datetime | None
    #: ``metadata.creationTimestamp``: the reference age as long as last_success is None,
    #: and one that survives an OPI restart.
    created: datetime | None
    #: ``status.lastScheduleTime``: when a run was last started.
    last_schedule: datetime | None
    #: ``status.active`` is not empty, so the last run is still going.
    active: bool
    #: Consecutive ticks that could not read the CronJob (0: the last tick read it).
    unknown_streak: int


_state: PlatformBackupState | None = None


def _moment(value: object) -> datetime | None:
    """One RFC3339 timestamp from the CronJob status, as an aware datetime."""
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        logger.warning("Unreadable timestamp on CronJob %s: %r", PLATFORM_BACKUP_CRONJOB, value)
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def record_platform_backup_check(cronjob: dict[str, Any] | None) -> None:
    """Record this tick's reading. ``None``: the CronJob is gone or could not be read."""
    global _state

    if cronjob is None:
        previous = _state
        _state = PlatformBackupState(
            last_success=previous.last_success if previous else None,
            created=previous.created if previous else None,
            last_schedule=previous.last_schedule if previous else None,
            active=previous.active if previous else False,
            unknown_streak=(previous.unknown_streak if previous else 0) + 1,
        )
        return

    status = cronjob.get("status") or {}
    _state = PlatformBackupState(
        last_success=_moment(status.get("lastSuccessfulTime")),
        created=_moment((cronjob.get("metadata") or {}).get("creationTimestamp")),
        last_schedule=_moment(status.get("lastScheduleTime")),
        active=bool(status.get("active")),
        unknown_streak=0,
    )


def platform_backup_state() -> PlatformBackupState | None:
    """The last reading, or None while no tick has looked yet."""
    return _state


def forget_platform_backup() -> None:
    """Drop the reading, so a process starts over from "never looked"."""
    global _state
    _state = None


def platform_backup_overdue_reason(state: PlatformBackupState | None, now: datetime, grace: timedelta) -> str | None:
    """Why the platform backup is overdue, or None while it is on time.

    Three rules: the CronJob could not be read twice in a row, no successful run within a
    period plus ``grace``, or a finished run that did not succeed. A run that is still
    going is not a failure.
    """
    if state is None:
        return None

    if state.unknown_streak >= 2:
        return f"the CronJob could not be read for {state.unknown_streak} consecutive ticks"

    reference = state.last_success or state.created
    if reference is not None and now - reference > PLATFORM_BACKUP_PERIOD + grace:
        hours = (now - reference).total_seconds() / 3600
        if state.last_success is None:
            return f"no successful run yet, {hours:.0f} hours after the CronJob was created"
        return f"last successful run was {hours:.0f} hours ago"

    if state.last_schedule is None or state.active:
        return None
    if state.last_success is None or state.last_schedule > state.last_success:
        return "the last scheduled run did not succeed"
    return None


def platform_backup_metrics() -> list[Metric]:
    """The two unlabelled gauges for the Prometheus scrape.

    Both carry a value before the first tick as well: a gauge that is simply absent cannot
    be told apart from a backup nobody is watching.
    """
    state = platform_backup_state()
    last_success = GaugeMetricFamily(
        "opi_platform_backup_last_success_timestamp_seconds",
        "Unix timestamp of the last successful platform database backup (0: never seen one)",
    )
    last_success.add_metric([], state.last_success.timestamp() if state and state.last_success else 0.0)
    unknown = GaugeMetricFamily(
        "opi_platform_backup_unknown",
        "1 when the last scheduler tick could not read the platform backup CronJob",
    )
    unknown.add_metric([], 1 if state and state.unknown_streak else 0)
    return [last_success, unknown]


register_metric_source(platform_backup_metrics)
