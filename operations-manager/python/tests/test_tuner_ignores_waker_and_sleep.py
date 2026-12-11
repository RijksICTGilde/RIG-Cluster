"""The tuner measures only the component's own pods, and leaves a sleeping deployment alone.

jh-vkd/staging on 24-11-2026: the hub slept, the query ``pod=~"staging-hub.*"`` caught only
the waker (8Mi), and the tuner set the hub to 25Mi/89Mi. JupyterHub could no longer start.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from opi.services.project_file_handler import ProjectFileHandler
from opi.services.resource_tuning_service import (
    _component_pod_regex,
    apply_resource_tuning,
    observe_recent_oom_kills,
    tune_deployment_resources,
)

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.mark.parametrize(
    ("pod", "matches"),
    [
        ("staging-hub-7bc7f47fd-lt9dc", True),
        ("staging-hub-waker-67896b49d6-xgq2c", False),
        ("staging-hub-api-7bc7f47fd-lt9dc", False),
    ],
)
def test_pod_regex_matches_only_the_components_own_pods(pod: str, matches: bool) -> None:
    # Prometheus anchors =~ at both ends, as fullmatch does.
    assert bool(re.fullmatch(_component_pod_regex("staging-hub"), pod)) is matches


def _project(sleep_state: str | None) -> dict[str, Any]:
    deployment: dict[str, Any] = {
        "name": "staging",
        "namespace": "jh-vkd",
        "cluster": "odcn-staging",
        "components": [{"reference": "hub"}],
    }
    if sleep_state:
        deployment["sleep"] = {"state": sleep_state}
    return {"name": "jh-vkd", "components": [{"name": "hub"}], "deployments": [deployment]}


@contextmanager
def _tune_seams(connector: Any, project: dict[str, Any]) -> Iterator[None]:
    """The seams a standalone tune needs: metrics, the project file, the namespace, the ceiling."""
    with (
        patch("opi.services.resource_tuning_service.get_metrics_connector", AsyncMock(return_value=connector)),
        patch(
            "opi.services.resource_tuning_service.get_project_data_from_git",
            AsyncMock(return_value=(project, "jh-vkd.yaml")),
        ),
        patch("opi.services.resource_tuning_service.get_prefixed_namespace", return_value="rig-staging-jh-vkd"),
        patch("opi.services.resource_tuning_service.get_max_memory_limit_mi", return_value=4096),
    ):
        yield


@pytest.mark.parametrize(("sleep_state", "measured"), [("sleeping", False), ("waking", True), (None, True)])
@pytest.mark.asyncio
async def test_sleeping_deployment_is_not_measured(sleep_state: str | None, measured: bool) -> None:
    connector = AsyncMock()
    connector.query.return_value = []
    with _tune_seams(connector, _project(sleep_state)):
        result = await tune_deployment_resources("jh-vkd")

    assert connector.query.called is measured
    assert result.changes == []
    assert result.unchanged == ["hub"]


@pytest.mark.asyncio
async def test_every_pod_query_of_a_tune_filters_on_the_components_own_pods() -> None:
    """The regex helps only where it is used: the max, the average and the OOM confirmation."""
    connector = AsyncMock()
    connector.query.return_value = []
    with _tune_seams(connector, _project(None)):
        await tune_deployment_resources("jh-vkd")

    queried = [call.args[0] for call in connector.query.call_args_list]
    assert len(queried) == 3
    assert [f'pod=~"{_component_pod_regex("staging-hub")}"' in query for query in queried] == [True] * 3


@pytest.mark.asyncio
async def test_sleeping_deployment_is_not_measured_on_the_oom_path() -> None:
    """The OOM-triggered tune calls ``apply_resource_tuning`` itself, past the entry above."""
    connector = AsyncMock()
    connector.query.return_value = []
    with patch("opi.services.resource_tuning_service.get_metrics_connector", AsyncMock(return_value=connector)):
        changes, unchanged = await apply_resource_tuning(
            _project("sleeping"), ProjectFileHandler(), "staging", oom_components=["hub"]
        )

    assert connector.query.called is False
    assert (changes, unchanged) == ([], ["hub"])


class _OomConnector:
    """Metrics source that reports an OOM for the given pods."""

    is_connected = True

    def __init__(self, pods: list[str]) -> None:
        self.pods = pods

    async def query(self, query: str) -> list[dict[str, Any]]:
        return [{"metric": {"pod": pod}, "value": [0, "1"]} for pod in self.pods]


@pytest.mark.asyncio
async def test_oom_report_names_the_component_only_for_its_own_pod() -> None:
    """A waker's OOM (64Mi limit by design) must not be reported as the component's."""
    connector = _OomConnector(["staging-hub-waker-67896b49d6-xgq2c", "staging-hub-7bc7f47fd-lt9dc"])
    with patch("opi.services.resource_tuning_service.get_metrics_connector", AsyncMock(return_value=connector)):
        observations = await observe_recent_oom_kills(_project(None), "staging")

    assert [(o.component, o.pod) for o in observations] == [("hub", "staging-hub-7bc7f47fd-lt9dc")]


@pytest.mark.asyncio
async def test_oom_report_does_not_conflate_a_component_whose_name_extends_another() -> None:
    """``web`` and ``web-api`` are separate components; each OOM must go to its own, not both."""
    project: dict[str, Any] = {
        "name": "proj",
        "components": [{"name": "web"}, {"name": "web-api"}],
        "deployments": [
            {
                "name": "prod",
                "namespace": "proj",
                "cluster": "odcn-production",
                "components": [{"reference": "web"}, {"reference": "web-api"}],
            }
        ],
    }
    connector = _OomConnector(["prod-web-api-7bc7f47fd-lt9dc", "prod-web-5f6d8c9b7-abcde"])
    with patch("opi.services.resource_tuning_service.get_metrics_connector", AsyncMock(return_value=connector)):
        observations = await observe_recent_oom_kills(project, "prod")

    assert {(o.component, o.pod) for o in observations} == {
        ("web-api", "prod-web-api-7bc7f47fd-lt9dc"),
        ("web", "prod-web-5f6d8c9b7-abcde"),
    }
