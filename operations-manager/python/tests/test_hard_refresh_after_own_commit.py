"""A refresh that follows a commit of our own is a hard refresh.

A normal refresh resolves HEAD from the revision cache of the repo-server. Commit several
tasks within a few seconds, and the refresh of the first fills that cache while the others
get that cached HEAD back, without their own commit (RC-577, issue #566). Only a hard
refresh resolves HEAD again. A refresh without a preceding commit stays normal: it costs a
render and yields nothing new.
"""

from __future__ import annotations

import ast
import logging
import pathlib
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.manager.argo_manager import ArgoManager
from opi.manager.project.rollout import DeploymentRollout, RolloutRound

if TYPE_CHECKING:
    from collections.abc import Iterator

OPI = pathlib.Path(__file__).resolve().parents[1] / "opi"

#: Every refresh of an Application in ``opi/``, by module and the function holding it, with
#: the reason a normal one is normal. Absent from this map means hard. A new call lands on
#: this test, which is where the choice belongs.
NORMAL_REFRESHES: dict[tuple[str, str], str] = {
    ("connectors/argo.py", "login_and_sync"): "the plain alias of the connector itself, no caller in opi/",
    (
        "manager/argo_manager.py",
        "wait_for_application_synced",
    ): "re-evaluates the health of a render that already happened, no commit of ours in between",
}


def _is_refresh(node: ast.AST) -> bool:
    called = getattr(node, "func", None)
    return isinstance(called, ast.Attribute) and called.attr in ("refresh_application", "hard_refresh_application")


def _scan(node: ast.AST, function: str, found: list[tuple[str, bool]]) -> None:
    """Collect every refresh call under ``node``, named after the function holding it."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
            _scan(child, child.name, found)
            continue
        if isinstance(child, ast.Call) and _is_refresh(child):
            called = child.func
            assert isinstance(called, ast.Attribute)
            # Only a literal True counts: hard_refresh=False, or a value this sweep cannot
            # judge, has to land on the test instead of passing for hard.
            hard = called.attr == "hard_refresh_application" or any(
                keyword.arg == "hard_refresh"
                and isinstance(keyword.value, ast.Constant)
                and keyword.value.value is True
                for keyword in child.keywords
            )
            found.append((function, hard))
        _scan(child, function, found)


def _refresh_calls() -> Iterator[tuple[str, str, bool]]:
    """Every refresh call in ``opi/``: module, the function holding it, and whether it is hard."""
    for path in sorted(OPI.rglob("*.py")):
        found: list[tuple[str, bool]] = []
        _scan(ast.parse(path.read_text()), "<module>", found)
        for function, hard in found:
            yield path.relative_to(OPI).as_posix(), function, hard


def test_every_refresh_in_opi_is_hard_unless_it_is_listed_as_normal() -> None:
    normal = {(module, function) for module, function, hard in _refresh_calls() if not hard}
    assert normal == set(NORMAL_REFRESHES), (
        "een refresh die op een eigen commit volgt hoort hard te zijn; is deze dat niet, "
        f"zet hem met zijn reden in NORMAL_REFRESHES: {normal.symmetric_difference(NORMAL_REFRESHES)}"
    )


@pytest.mark.asyncio
async def test_the_rollout_refreshes_the_deployment_application_hard() -> None:
    """The manifests of the deployment were just committed, so HEAD has to be resolved again."""
    host = MagicMock()
    host._render_already_proven = AsyncMock(return_value=True)
    host._argo_manager.wait_for_application_synced = AsyncMock(return_value=True)
    argo = MagicMock()
    argo.refresh_application = AsyncMock(return_value="2026-12-11T10:00:00Z")
    argo.get_application_status = AsyncMock(return_value={})
    round_ = RolloutRound(
        argo_connector=argo,
        argo_task=None,
        progress_manager=None,
        project_name="proj",
        project_data={},
        wait_for_healthy=False,
    )

    await DeploymentRollout(host=host)._refresh_and_wait(round_, "my-app", {"name": "dep-1"})

    argo.refresh_application.assert_awaited_once_with("my-app", hard_refresh=True)


@pytest.mark.asyncio
async def test_the_health_wait_keeps_asking_for_a_normal_refresh() -> None:
    """Nothing was committed here: the render stands, only the health is still unknown."""
    status: dict[str, Any] = {
        "status": {
            "sync": {"status": "Synced"},
            "health": {"status": "Progressing"},
            "reconciledAt": "2026-12-11T10:00:00Z",
        }
    }
    connector = MagicMock()
    connector.login = AsyncMock(return_value=True)
    connector.get_application_status = AsyncMock(return_value=status)
    connector.refresh_application = AsyncMock(return_value="2026-12-11T10:00:00Z")

    with (
        patch("opi.connectors.argo.create_argo_connector", return_value=connector),
        patch("opi.manager.argo_manager.REFRESH_EVERY_SECONDS", 0.01),
        pytest.raises(TimeoutError),
    ):
        await ArgoManager(logging.getLogger(__name__)).wait_for_application_synced(
            "my-app", timeout=0.2, poll_interval=0.001, refreshed_after="2026-12-11T09:00:00Z"
        )

    assert connector.refresh_application.await_count >= 1
    for call in connector.refresh_application.await_args_list:
        assert call == (("my-app",), {}), f"de gezondheidswacht vroeg een hard refresh: {call}"
