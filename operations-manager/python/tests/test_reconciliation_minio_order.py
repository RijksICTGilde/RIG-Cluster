"""MinIO refuses to remove a policy that is still attached to a user.

The nightly purge removed policies before users, so every removed deployment with storage
reported a failed policy purge for one night.
"""

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.services.marked_for_deletion_service import MarkedForDeletionService


def _mark(resource_type: str, name: str) -> dict:
    return {
        "id": f"mark-{resource_type}",
        "resource_type": resource_type,
        "resource_name": name,
        "project_name": "wies",
        "deployment_name": "pr-853",
        "cluster": "odcn-production",
    }


async def _purge(marks: list[dict], connector: Any) -> dict[str, Any]:
    from opi.jobs.reconciliation import _purge_marks

    results: dict[str, Any] = {"purged": [], "errors": []}
    with (
        patch("opi.jobs.reconciliation.create_minio_connector", return_value=connector),
        patch("opi.core.cluster_config.get_minio_host", return_value="minio"),
        patch("opi.core.cluster_config.get_minio_port", return_value=9000),
        patch("opi.jobs.reconciliation.record_mark_outcome", AsyncMock()),
    ):
        await _purge_marks(marks, AsyncMock(spec=MarkedForDeletionService), results, dry_run=False)
    return results


@pytest.mark.asyncio
async def test_the_user_goes_before_its_policy() -> None:
    calls = MagicMock()
    connector = AsyncMock()
    connector.delete_user = AsyncMock(side_effect=lambda *_: calls("delete_user"))
    connector.remove_policy = AsyncMock(side_effect=lambda *_: calls("remove_policy"))

    # The marks arrive policy first, so the order has to come from the purge itself.
    results = await _purge(
        [
            _mark("minio_policy", "wies_pr_853-wies-pr-853-policy"),
            _mark("minio_user", "wies_pr_853"),
        ],
        connector,
    )

    order = [call.args[0] for call in calls.call_args_list]
    assert order.index("delete_user") < order.index("remove_policy")
    assert results["errors"] == []
