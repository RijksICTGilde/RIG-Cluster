"""The tuner gives the same advice for two instances as for the busiest one alone (RC-587).

High availability makes a component run two pods on the same limits. The memory queries
return one series per pod, and the tuner folds them with ``max`` in Python, so the busier
pod decides. These tests hold that: the advice for two pods equals the advice for the
highest of the two, and never their sum.

The tuner writes per component, not per pod, so both pods get the same values.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from opi.connectors.kubectl import KubectlConnector
from opi.services.project_file_handler import ProjectFileHandler
from opi.services.resource_tuning_service import apply_resource_tuning

if TYPE_CHECKING:
    from collections.abc import Iterator

MIB = 1024 * 1024


def _project() -> dict[str, Any]:
    return {
        "name": "proj",
        "components": [{"name": "web", "resources": {"requests": {"memory": "512Mi"}, "limits": {"memory": "512Mi"}}}],
        "deployments": [
            {
                "name": "productie",
                "namespace": "proj",
                "cluster": "odcn-production",
                "components": [{"reference": "web"}],
            }
        ],
    }


class _MemoryConnector:
    """Metrics source that reports one series per pod, as Prometheus does."""

    is_connected = True

    def __init__(self, observed_mb: list[float]) -> None:
        self.observed_mb = observed_mb

    async def query(self, query: str) -> list[dict[str, Any]]:
        if "kube_pod_container_status_last_terminated_reason" in query:
            return []
        return [
            {"metric": {"pod": f"productie-web-abc{index}"}, "value": [0, str(value * MIB)]}
            for index, value in enumerate(self.observed_mb)
        ]


@contextmanager
def _seams(connector: Any) -> Iterator[None]:
    with (
        patch("opi.services.resource_tuning_service.get_metrics_connector", AsyncMock(return_value=connector)),
        patch("opi.services.resource_tuning_service.get_prefixed_namespace", return_value="rig-prd-proj"),
        patch("opi.services.resource_tuning_service.get_max_memory_limit_mi", return_value=4096),
        # No VPA on this path, so the Prometheus measurement is what the advice uses.
        patch("opi.services.resource_tuning_service.supports_vpa", return_value=False),
        # Without this the availability guard asks a cluster this test has nothing in, and
        # a kubectl that happens to reach one then answers "not available" and skips the
        # whole analysis. Unknown is what a unit test can honestly claim.
        patch.object(KubectlConnector, "is_connected", False),
    ):
        yield


async def _advice(observed_mb: list[float]) -> Any:
    project_data = _project()
    with _seams(_MemoryConnector(observed_mb)):
        # No ``oom_components``: an empty list there means "only these components", so
        # every component is skipped and the comparison is between two empty lists.
        changes, _ = await apply_resource_tuning(project_data, ProjectFileHandler(), "productie")
    return changes


@pytest.mark.asyncio
async def test_two_pods_advise_the_same_as_the_busiest_one_alone() -> None:
    assert await _advice([900.0, 1500.0]) == await _advice([1500.0])


@pytest.mark.asyncio
async def test_two_pods_are_not_added_up() -> None:
    """Their sum would be a real advice too, and a different one. Both sides have to carry
    a change, otherwise this compares two empty lists and proves nothing."""
    folded = await _advice([900.0, 1500.0])
    summed = await _advice([2400.0])
    assert folded, "the busiest of the two did not move the component at all"
    assert summed, "their sum did not move the component at all"
    assert folded != summed
