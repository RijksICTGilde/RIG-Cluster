"""A platform admin also sees what the platform itself uses on the dashboard.

In production the dashboard showed 59.6 GiB of requested memory while ODCN bills around
84 GiB for ``rig-prd-*``. The difference is the platform: ``rig-prd-operations``,
``rig-prd-backup`` and ``rig-prd-ron`` belong to no project, so nothing counted them. See
RijksICTGilde/RIG-Cluster#624.

The list comes from ``service_namespaces`` in the cluster configuration, and anyone without
elevated platform rights sees exactly what they always saw: no block, no extra namespace in
the queries, the same totals.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from opi.services.step_up import step_up_fresh
from opi.web.router import collect_dashboard_metrics, dashboard_usage_totals, platform_usage_namespaces

if TYPE_CHECKING:
    from collections.abc import Iterator

PLATFORM = ["rig-prd-operations", "rig-prd-backup", "rig-prd-ron"]


class _FakeProm:
    """A Prometheus that answers with fixed series and remembers its queries."""

    def __init__(self, series: dict[tuple[str, ...], dict[str, float]]) -> None:
        self.is_connected = True
        self.queries: list[str] = []
        self._series = series

    async def query(self, query: str) -> list[dict[str, Any]]:
        self.queries.append(query)
        for parts, per_namespace in self._series.items():
            if all(part in query for part in parts) and "by (namespace)" in query:
                return [{"metric": {"namespace": ns}, "value": [0, str(value)]} for ns, value in per_namespace.items()]
        return []

    async def query_range(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return []


@pytest.fixture
def prom(monkeypatch: pytest.MonkeyPatch) -> _FakeProm:
    prom = _FakeProm(
        {
            ("container_cpu_usage_seconds_total",): {"rig-prd-wies": 0.5, "rig-prd-operations": 2.0},
            ("resource_requests", 'resource="cpu"'): {"rig-prd-wies": 1.0, "rig-prd-operations": 3.0},
            ("resource_limits", 'resource="cpu"'): {"rig-prd-wies": 2.0, "rig-prd-operations": 4.0},
            ("container_memory_working_set_bytes",): {
                "rig-prd-wies": 1024 * 1024 * 1024,
                "rig-prd-operations": 8 * 1024 * 1024 * 1024,
            },
            ("resource_requests", 'resource="memory"'): {
                "rig-prd-wies": 2 * 1024 * 1024 * 1024,
                "rig-prd-operations": 19 * 1024 * 1024 * 1024,
            },
            ("resource_limits", 'resource="memory"'): {"rig-prd-operations": 24 * 1024 * 1024 * 1024},
        }
    )

    async def _fake_connector() -> _FakeProm:
        return prom

    monkeypatch.setattr("opi.connectors.prometheus.get_metrics_connector", _fake_connector)
    return prom


def _projects() -> list[dict[str, Any]]:
    return [{"name": "wies", "display_name": "Wies", "namespaces": ["rig-prd-wies"]}]


class _Users:
    def __init__(self, admin: bool) -> None:
        self._admin = admin

    def is_platform_admin(self, email: str) -> bool:
        return self._admin


@pytest.fixture
def elevated_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    """A platform admin with a fresh step-up; ``elevated_by_default`` in conftest sets that state."""
    monkeypatch.setattr("opi.web.router.get_user_service", lambda: _Users(admin=True))
    monkeypatch.setattr("opi.web.router.service_namespaces", lambda: list(PLATFORM))


@pytest.fixture
def without_step_up() -> Iterator[None]:
    token = step_up_fresh.set(False)
    yield
    step_up_fresh.reset(token)


@pytest.mark.asyncio
async def test_a_platform_admin_gets_a_row_per_platform_namespace(prom: _FakeProm) -> None:
    projects = _projects()
    metrics, _, _ = await collect_dashboard_metrics(["rig-prd-wies"], projects, PLATFORM)

    assert [row["namespace"] for row in metrics["platform_usage"]] == PLATFORM
    operations = metrics["platform_usage"][0]
    assert operations["memory_mb"] == 8 * 1024
    assert operations["memory_request_mb"] == 19 * 1024
    assert operations["cpu_cores"] == 2.0


@pytest.mark.asyncio
async def test_a_platform_namespace_without_measurement_stays_visible_at_zero(prom: _FakeProm) -> None:
    """As in fetch_resources: disappearing is the worst form of zero."""
    metrics, _, _ = await collect_dashboard_metrics(["rig-prd-wies"], _projects(), PLATFORM)

    relay = metrics["platform_usage"][2]
    assert relay["namespace"] == "rig-prd-ron"
    assert relay["memory_mb"] == 0.0
    assert relay["cpu_cores"] == 0.0
    assert relay["cpu_limit_cores"] == 0.0


@pytest.mark.asyncio
async def test_the_gauges_measure_the_platform_along(prom: _FakeProm) -> None:
    """The gauges, the storage, the pod count and the network chart share one namespace list."""
    await collect_dashboard_metrics(["rig-prd-wies"], _projects(), PLATFORM)

    totals = [q for q in prom.queries if "by (namespace)" not in q]
    assert totals
    assert all("rig-prd-operations" in q for q in totals), totals


@pytest.mark.asyncio
async def test_an_ordinary_user_gets_no_platform_rows_and_no_platform_namespace(prom: _FakeProm) -> None:
    projects = _projects()
    metrics, _, _ = await collect_dashboard_metrics(["rig-prd-wies"], projects)

    assert metrics["platform_usage"] == []
    assert not [q for q in prom.queries if "rig-prd-operations" in q], prom.queries


@pytest.mark.asyncio
async def test_the_total_of_a_platform_admin_is_projects_plus_platform(prom: _FakeProm) -> None:
    projects = _projects()
    metrics, _, _ = await collect_dashboard_metrics(["rig-prd-wies"], projects, PLATFORM)
    cpu, memory = dashboard_usage_totals(projects, metrics)

    assert cpu == pytest.approx(2.5)
    assert memory == pytest.approx(9 * 1024)


@pytest.mark.asyncio
async def test_the_total_of_an_ordinary_user_is_only_their_projects(prom: _FakeProm) -> None:
    projects = _projects()
    metrics, _, _ = await collect_dashboard_metrics(["rig-prd-wies"], projects)
    cpu, memory = dashboard_usage_totals(projects, metrics)

    assert cpu == pytest.approx(0.5)
    assert memory == pytest.approx(1024)


def test_only_an_elevated_platform_admin_gets_the_platform_namespaces(
    monkeypatch: pytest.MonkeyPatch, elevated_admin: None
) -> None:
    assert platform_usage_namespaces("beheerder@rijksoverheid.nl") == PLATFORM

    monkeypatch.setattr("opi.web.router.get_user_service", lambda: _Users(admin=False))
    assert platform_usage_namespaces("lid@rijksoverheid.nl") == []


def test_a_platform_admin_without_a_step_up_is_an_ordinary_user(elevated_admin: None, without_step_up: None) -> None:
    """``is_platform_admin`` only says who MAY elevate, not who is elevated now."""
    assert platform_usage_namespaces("beheerder@rijksoverheid.nl") == []


def test_a_cluster_without_service_namespaces_gets_no_platform_block(
    monkeypatch: pytest.MonkeyPatch, elevated_admin: None
) -> None:
    monkeypatch.setattr("opi.web.router.service_namespaces", list)

    assert platform_usage_namespaces("beheerder@rijksoverheid.nl") == []


@pytest.fixture
def cluster_roles(monkeypatch: pytest.MonkeyPatch) -> None:
    """The role keys production carries, so the labels are the ones on screen there."""
    monkeypatch.setattr(
        "opi.core.cluster_config.get_cluster_config",
        lambda cluster: {
            "namespace": "rig-prd-operations",
            "backup_namespace": "rig-prd-backup",
            "mail_relay_namespace": "rig-prd-ron",
        },
    )


@pytest.mark.asyncio
async def test_every_platform_row_carries_the_role_name_from_the_cluster_configuration(
    prom: _FakeProm, cluster_roles: None
) -> None:
    metrics, _, _ = await collect_dashboard_metrics(["rig-prd-wies"], _projects(), PLATFORM)

    assert [row["label"] for row in metrics["platform_usage"]] == [
        "ZAD platform (rig-prd-operations)",
        "Backups (rig-prd-backup)",
        "Mailrelay (rig-prd-ron)",
    ]


@pytest.mark.asyncio
async def test_a_namespace_without_a_role_keeps_its_own_name(prom: _FakeProm, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "opi.core.cluster_config.get_cluster_config", lambda cluster: {"namespace": "rig-prd-operations"}
    )
    metrics, _, _ = await collect_dashboard_metrics(["rig-prd-wies"], _projects(), PLATFORM)

    labels = {row["namespace"]: row["label"] for row in metrics["platform_usage"]}
    assert labels["rig-prd-operations"] == "ZAD platform (rig-prd-operations)"
    assert labels["rig-prd-backup"] == "rig-prd-backup"
