"""The restart operation (RC-571): what it restarts, what it leaves alone, and why.

It never commits, so there is nothing to assert about git here; that guarantee is
structural (no git connector is even imported by the service). What matters is which
Deployment gets rolled, that a sleeping component is never woken, and that a cluster
refusal is reported rather than swallowed.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.connectors.kubectl import KubectlConnectionError
from opi.services.deployment_restart import (
    ComponentRestart,
    DeploymentNotFoundError,
    DeploymentOnOtherClusterError,
    RestartOutcome,
    RestartResult,
    restart_deployment,
)

PROJECT = {
    "name": "demo",
    "deployments": [
        {
            "name": "prod",
            "cluster": "odcn-production",
            "namespace": "demo",
            "components": [{"reference": "web"}, {"reference": "worker"}],
        }
    ],
}


@pytest.fixture(autouse=True)
def _this_cluster_manages_the_project():
    """The project's deployment is on the cluster of this instance, as in the portal."""
    with patch("opi.services.deployment_restart.settings.CLUSTER_MANAGER", "odcn-production"):
        yield


def _connector(
    replicas: dict[str, str],
    *,
    restart_result: bool = True,
    exists: bool | None = False,
    exists_error: Exception | None = None,
) -> MagicMock:
    """A kubectl connector whose namespace read answers ``replicas``.

    ``exists`` and ``exists_error`` are the answer of the per-deployment existence check,
    which only runs for a component the namespace read did not mention.
    """
    connector = MagicMock()
    connector.get_deployment_status = AsyncMock(
        return_value=[{"name": name, "replicas": value} for name, value in replicas.items()]
    )
    connector.resource_exists = AsyncMock(return_value=exists, side_effect=exists_error)
    connector.restart_deployment = AsyncMock(return_value=restart_result)
    return connector


@pytest.mark.asyncio
async def test_a_namespace_that_is_not_the_project_s_own_is_refused() -> None:
    """The declared namespace is tenant input, so it is pinned to the project name."""
    foreign = {
        "name": "demo",
        "deployments": [
            {
                "name": "prod",
                "cluster": "odcn-production",
                "namespace": "ander-project",
                "components": [{"reference": "web"}],
            }
        ],
    }
    connector = _connector({"prod-web": "2"})
    with (
        patch("opi.services.deployment_restart.create_kubectl_connector", return_value=connector),
        pytest.raises(ValueError, match="ander-project"),
    ):
        await restart_deployment(foreign, "prod", cause="test")

    connector.restart_deployment.assert_not_awaited()


@pytest.mark.asyncio
async def test_every_component_of_the_deployment_is_restarted_without_a_filter() -> None:
    connector = _connector({"prod-web": "2", "prod-worker": "1"})
    with patch("opi.services.deployment_restart.create_kubectl_connector", return_value=connector):
        result = await restart_deployment(PROJECT, "prod", cause="test")

    assert result.named(RestartOutcome.RESTARTED) == ["web", "worker"]
    assert connector.restart_deployment.await_args_list == [
        (("prod-web", "rig-prd-demo"), {}),
        (("prod-worker", "rig-prd-demo"), {}),
    ]


@pytest.mark.asyncio
async def test_a_components_filter_narrows_which_deployments_are_touched() -> None:
    connector = _connector({"prod-web": "2", "prod-worker": "1"})
    with patch("opi.services.deployment_restart.create_kubectl_connector", return_value=connector):
        result = await restart_deployment(PROJECT, "prod", ["web"], cause="test")

    assert result.named(RestartOutcome.RESTARTED) == ["web"]
    connector.restart_deployment.assert_awaited_once_with("prod-web", "rig-prd-demo")


@pytest.mark.asyncio
async def test_an_unknown_component_in_the_filter_is_a_value_error() -> None:
    connector = _connector({"prod-web": "2", "prod-worker": "1"})
    with (
        patch("opi.services.deployment_restart.create_kubectl_connector", return_value=connector),
        pytest.raises(ValueError, match="nope"),
    ):
        await restart_deployment(PROJECT, "prod", ["nope"], cause="test")

    connector.restart_deployment.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unknown_deployment_raises_deployment_not_found() -> None:
    connector = _connector({})
    with (
        patch("opi.services.deployment_restart.create_kubectl_connector", return_value=connector),
        pytest.raises(DeploymentNotFoundError),
    ):
        await restart_deployment(PROJECT, "no-such-deployment", cause="test")


@pytest.mark.asyncio
async def test_a_component_at_zero_replicas_is_reported_sleeping_and_never_restarted() -> None:
    """A sleeping component is deliberately left alone: a restart would wake it."""
    connector = _connector({"prod-web": "0", "prod-worker": "1"})
    with patch("opi.services.deployment_restart.create_kubectl_connector", return_value=connector):
        result = await restart_deployment(PROJECT, "prod", cause="test")

    assert result.named(RestartOutcome.SLEEPING) == ["web"]
    assert result.named(RestartOutcome.RESTARTED) == ["worker"]
    assert connector.restart_deployment.await_args_list == [(("prod-worker", "rig-prd-demo"), {})]


@pytest.mark.asyncio
async def test_a_component_without_a_deployment_in_the_cluster_is_reported_missing() -> None:
    connector = _connector({"prod-worker": "1"})
    with patch("opi.services.deployment_restart.create_kubectl_connector", return_value=connector):
        result = await restart_deployment(PROJECT, "prod", cause="test")

    assert result.named(RestartOutcome.MISSING) == ["web"]
    connector.resource_exists.assert_awaited_once_with("deployment", "prod-web", "rig-prd-demo")
    connector.restart_deployment.assert_awaited_once_with("prod-worker", "rig-prd-demo")


@pytest.mark.asyncio
async def test_a_failed_existence_check_is_failed_and_never_reads_as_not_rolled_out() -> None:
    """A namespace read answers with an empty list on any failure, so absence proves nothing."""
    connector = _connector({}, exists=None)
    with patch("opi.services.deployment_restart.create_kubectl_connector", return_value=connector):
        result = await restart_deployment(PROJECT, "prod", cause="test")

    assert result.named(RestartOutcome.FAILED) == ["web", "worker"]
    assert result.named(RestartOutcome.MISSING) == []
    assert result.nothing_restarted is True


@pytest.mark.asyncio
async def test_an_unreachable_cluster_is_failed_not_missing() -> None:
    connector = _connector({}, exists_error=KubectlConnectionError("connection is not available"))
    with patch("opi.services.deployment_restart.create_kubectl_connector", return_value=connector):
        result = await restart_deployment(PROJECT, "prod", cause="test")

    assert result.named(RestartOutcome.FAILED) == ["web", "worker"]
    assert result.named(RestartOutcome.MISSING) == []


@pytest.mark.asyncio
async def test_a_status_without_a_replicas_field_does_not_read_as_sleeping() -> None:
    connector = _connector({})
    connector.get_deployment_status = AsyncMock(return_value=[{"name": "prod-web"}, {"name": "prod-worker"}])
    with patch("opi.services.deployment_restart.create_kubectl_connector", return_value=connector):
        result = await restart_deployment(PROJECT, "prod", cause="test")

    assert result.named(RestartOutcome.RESTARTED) == ["web", "worker"]
    assert result.named(RestartOutcome.SLEEPING) == []


@pytest.mark.asyncio
async def test_a_deployment_of_another_cluster_is_refused_and_nothing_is_restarted() -> None:
    connector = _connector({"prod-web": "2", "prod-worker": "1"})
    with (
        patch("opi.services.deployment_restart.settings.CLUSTER_MANAGER", "odcn-staging"),
        patch("opi.services.deployment_restart.create_kubectl_connector", return_value=connector),
        pytest.raises(DeploymentOnOtherClusterError),
    ):
        await restart_deployment(PROJECT, "prod", cause="test")

    connector.restart_deployment.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_cluster_refusal_is_reported_failed_not_restarted() -> None:
    connector = _connector({"prod-web": "2", "prod-worker": "1"}, restart_result=False)
    with patch("opi.services.deployment_restart.create_kubectl_connector", return_value=connector):
        result = await restart_deployment(PROJECT, "prod", cause="test")

    assert result.named(RestartOutcome.FAILED) == ["web", "worker"]
    assert result.named(RestartOutcome.RESTARTED) == []


def test_nothing_restarted_is_true_only_when_every_attempt_failed() -> None:
    all_failed = RestartResult("prod", [ComponentRestart("web", RestartOutcome.FAILED)])
    assert all_failed.nothing_restarted is True

    mixed = RestartResult(
        "prod",
        [ComponentRestart("web", RestartOutcome.FAILED), ComponentRestart("worker", RestartOutcome.RESTARTED)],
    )
    assert mixed.nothing_restarted is False

    none_attempted = RestartResult("prod", [ComponentRestart("web", RestartOutcome.SLEEPING)])
    assert none_attempted.nothing_restarted is False
