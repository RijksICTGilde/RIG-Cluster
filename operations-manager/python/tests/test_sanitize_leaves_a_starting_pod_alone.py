"""A pod with 0/N ready is not broken if still starting: an image arriving or an init waiting.

Switching off then removes the pod that would arrive. Init in CrashLoopBackOff is genuinely
broken. This rule is not vault-specific; the measurement names no service.
"""

from __future__ import annotations

from typing import Any

import pytest
from opi.api.resource_router import _still_starting
from opi.connectors.kubectl import CRASH_LOOP_REASON
from opi.services.project_file_handler import IMAGE_PULL_REASONS


class FakeKubectl:
    """Only the two reads the helper does, so the test says what the cluster answered."""

    def __init__(self, events: list[dict[str, str]] | None = None, pods: list[dict[str, Any]] | None = None) -> None:
        self._events = events or []
        self._pods = pods or []
        self.selectors: list[str] = []

    async def get_namespace_events(
        self, namespace: str, limit: int = 50, max_age_hours: float = 2
    ) -> list[dict[str, str]]:
        return self._events

    async def get_pod_init_states(self, namespace: str, selector: str) -> list[dict[str, Any]]:
        self.selectors.append(selector)
        return self._pods


def _pod(name: str, *, initializing: bool, crash_loop: bool = False) -> dict[str, Any]:
    return {"name": name, "initializing": initializing, "init_crash_loop": crash_loop}


@pytest.mark.asyncio
async def test_a_running_init_container_means_starting() -> None:
    kubectl = FakeKubectl(pods=[_pod("dep-comp-abc", initializing=True)])
    reason = await _still_starting(kubectl, "rig-sample", "dep-comp")  # type: ignore[arg-type]
    assert reason is not None
    assert "dep-comp-abc" in reason


@pytest.mark.asyncio
async def test_an_init_container_in_a_crash_loop_is_not_an_excuse() -> None:
    """That pod is broken, so the reasons the sanitize collected have to stand."""
    kubectl = FakeKubectl(pods=[_pod("dep-comp-abc", initializing=False, crash_loop=True)])
    assert await _still_starting(kubectl, "rig-sample", "dep-comp") is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_a_finished_init_container_is_not_an_excuse() -> None:
    kubectl = FakeKubectl(pods=[_pod("dep-comp-abc", initializing=False)])
    assert await _still_starting(kubectl, "rig-sample", "dep-comp") is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_an_image_that_does_not_arrive_still_means_starting() -> None:
    """The older half of the rule, which moved into this helper and must keep holding."""
    events = [{"reason": next(iter(IMAGE_PULL_REASONS)), "object": "dep-comp-abc", "message": "no such tag"}]
    kubectl = FakeKubectl(events=events)
    reason = await _still_starting(kubectl, "rig-sample", "dep-comp")  # type: ignore[arg-type]
    assert reason is not None
    assert "image" in reason


@pytest.mark.asyncio
async def test_an_event_of_another_component_is_not_ours() -> None:
    """The events are per namespace, and a namespace holds every component of the project."""
    events = [{"reason": next(iter(IMAGE_PULL_REASONS)), "object": "other-comp-abc", "message": "no such tag"}]
    kubectl = FakeKubectl(events=events)
    assert await _still_starting(kubectl, "rig-sample", "dep-comp") is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_the_pods_are_read_with_the_application_selector() -> None:
    """A service's own pod (a sleep-mode waker) carries the component's ``app`` label too, so
    reading on that label alone would answer about the wrong pod."""
    kubectl = FakeKubectl(pods=[_pod("dep-comp-abc", initializing=False)])
    await _still_starting(kubectl, "rig-sample", "dep-comp")  # type: ignore[arg-type]
    assert kubectl.selectors == ["app=dep-comp,!zad-role"]


def test_the_crash_loop_reason_is_the_one_kubernetes_uses() -> None:
    """Spelled wrong, the connector would read a broken pod as a waiting one."""
    assert CRASH_LOOP_REASON == "CrashLoopBackOff"
