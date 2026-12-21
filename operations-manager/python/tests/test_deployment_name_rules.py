"""Deployment name acceptance: one rule, read by every entrance (issue #384).

``invalid_deployment_name`` compared the sanitized name with ``name.lower()``, so ``Prod``
passed the upsert while every lookup on a deployment is case sensitive.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from opi.manager.project.deployment_upsert import (
    DeploymentUpsert,
    invalid_deployment_name,
    upsert_deployment,
)
from opi.manager.project.errors import ProjectChangeError

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    ("name", "suggestion"),
    [("Prod", "prod"), ("PROD", "prod"), ("main-A", "main-a"), ("has spaces", "has-spaces")],
)
async def test_a_refused_name_names_its_suggestion(name: str, suggestion: str) -> None:
    refusal = invalid_deployment_name(name)
    assert refusal is not None
    assert f"Suggested: {suggestion}" in refusal


@pytest.mark.parametrize("name", ["prod", "main", "a-1", "deployment-2"])
async def test_an_accepted_name(name: str) -> None:
    assert invalid_deployment_name(name) is None


async def test_the_use_case_refuses_before_it_writes() -> None:
    """The task path runs the same guard, so nothing is committed on a refused name."""
    manager = MagicMock()
    manager.upsert_deployment = AsyncMock(return_value={"success": True})
    progress = MagicMock()
    progress.add_task.side_effect = lambda name, subject=None: f"task-{name}"
    change: Any = DeploymentUpsert(project_name="demo", deployment_name="Prod")

    with pytest.raises(ProjectChangeError) as refusal:
        await upsert_deployment(change, manager, progress)

    assert "Suggested: prod" in str(refusal.value)
    manager.upsert_deployment.assert_not_awaited()
