"""When each project's backup repository was last copied to the offsite bucket.

A failing copy leaves the local backup intact, so the task of the run still succeeds: the
only signal that the offsite copy stopped happening is this table and the ERROR the sync
logs. Same shape as ``backup_schedule_report``: a process-local observation, no decision.

The table is process-local and starts empty, so after an OPI restart a project only
reappears once its next backup has copied.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from prometheus_client.core import GaugeMetricFamily

from opi.core.metrics import register_metric_source

if TYPE_CHECKING:
    from datetime import datetime

    from prometheus_client.core import Metric


_last_success: dict[str, datetime] = {}


def record_offsite_sync(project: str, at: datetime) -> None:
    """Record a successful offsite copy of this project's repository."""
    _last_success[project] = at


def offsite_sync_moments() -> dict[str, datetime]:
    """The last successful copy per project."""
    return dict(_last_success)


def forget_offsite_sync(project: str) -> None:
    """Drop a project, so a deleted project stops exporting a series."""
    _last_success.pop(project, None)


def offsite_sync_metrics() -> list[Metric]:
    """The last successful offsite copy per project, for the Prometheus scrape."""
    last_success = GaugeMetricFamily(
        "opi_backup_last_offsite_sync_timestamp_seconds",
        "Unix timestamp of the last successful offsite copy of a project's backup repository",
        labels=["project"],
    )
    for project, moment in offsite_sync_moments().items():
        last_success.add_metric([project], moment.timestamp())
    return [last_success]


register_metric_source(offsite_sync_metrics)
