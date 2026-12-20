"""Which container a namespace event is about.

The kubelet writes the container in ``involvedObject.fieldPath``, and without reading it a
pod with a sidecar says nothing about which of its containers failed: that was the whole
complaint about ``etvs-jds/productie-mono`` on 15 December 2026, where the WAF sidecar could
not pull its image and the card only said "container creating".
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from opi.connectors.kubectl import KubectlConnector


def _connector() -> KubectlConnector:
    """A connector without the retry loop ``__init__`` starts when kubectl is missing."""
    connector = KubectlConnector()
    if connector._retry_task:
        connector._retry_task.cancel()
        connector._retry_task = None
    return connector


def _event(reason: str, *, kind: str, name: str, field_path: str | None = None) -> dict[str, Any]:
    involved: dict[str, Any] = {"kind": kind, "name": name}
    if field_path is not None:
        involved["fieldPath"] = field_path
    return {
        "type": "Warning",
        "reason": reason,
        "message": f"{reason} happened",
        "involvedObject": involved,
        "lastTimestamp": "2026-12-15T11:23:00Z",
    }


async def _events(items: list[dict[str, Any]]) -> list[dict[str, str]]:
    connector = _connector()
    with (
        patch.object(KubectlConnector, "is_connected", True),
        patch.object(connector, "_run_kubectl_command", AsyncMock(return_value=(json.dumps({"items": items}), "", 0))),
    ):
        return await connector.get_namespace_events("rig-prd-etvs-jds", max_age_hours=0)


@pytest.mark.asyncio
async def test_the_container_comes_out_of_the_field_path() -> None:
    events = await _events(
        [
            _event(
                "Failed",
                kind="Pod",
                name="productie-mono-7d9f8-abcde",
                field_path="spec.containers{web-application-firewall}",
            )
        ]
    )

    assert events[0]["container"] == "web-application-firewall"


@pytest.mark.asyncio
async def test_an_event_without_a_field_path_names_no_container() -> None:
    """An event on the Deployment is about the whole thing, not about one container."""
    events = await _events([_event("ScalingReplicaSet", kind="Deployment", name="productie-mono")])

    assert events[0]["container"] == ""


@pytest.mark.asyncio
async def test_an_init_container_is_named_as_well() -> None:
    events = await _events(
        [_event("Failed", kind="Pod", name="productie-mono-7d9f8-abcde", field_path="spec.initContainers{wait-for-db}")]
    )

    assert events[0]["container"] == "wait-for-db"


@pytest.mark.asyncio
async def test_a_field_path_that_is_not_a_container_is_not_read_as_one() -> None:
    """``spec.containers{x}`` is the only shape; anything else names no container."""
    events = await _events(
        [_event("Unhealthy", kind="Pod", name="productie-mono-7d9f8-abcde", field_path="spec.nodeName")]
    )

    assert events[0]["container"] == ""
