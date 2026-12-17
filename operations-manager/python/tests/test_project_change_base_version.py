"""The base an edit is applied to: the version its entrance opened, or a fresh read.

``update_project`` used to read fresh and apply the form on top of that, which is also what
it handed the store as compare-and-swap base, so the store could never see a concurrent
change (card #401). With a ``base_version`` the edit is applied to that version instead and
the store gets it as the base, which is what turns a change from in between into a merge.

These two pin the edges: a version that is gone must fail closed, and a session from before
the version travelled along must still be able to save.
"""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.manager.project.update import ProjectChange, update_project
from opi.services.project_store import ConflictError

PROJECT = "demo"
OPENED_VERSION = "c" * 40
OPENED = {"name": PROJECT, "display-name": "Zoals geopend"}
IN_GIT = {"name": PROJECT, "display-name": "Zoals git het nu heeft"}


def _change(base_version: str | None, *, from_snapshot: bool = True) -> ProjectChange:
    def apply(stored: dict[str, Any]) -> dict[str, Any]:
        return {**stored, "description": "nieuw"}

    return ProjectChange(
        project_name=PROJECT,
        apply=apply,
        commit_message="test",
        guards=frozenset(),
        base_version=base_version,
        from_snapshot=from_snapshot,
    )


async def _update(
    base_version: str | None, *, version_readable: bool = True, from_snapshot: bool = True
) -> tuple[MagicMock, Any]:
    manager = MagicMock()
    manager.get_contents = AsyncMock(return_value=dict(IN_GIT))
    manager.save_and_commit_project = AsyncMock(return_value=None)

    store = MagicMock()
    store.read_version = AsyncMock(return_value=dict(OPENED) if version_readable else None)

    with patch("opi.manager.project.update.get_project_store", return_value=store):
        result = await update_project(_change(base_version, from_snapshot=from_snapshot), MagicMock(), manager)
    return manager, result


@pytest.mark.asyncio
async def test_the_opened_version_is_the_base_of_the_merge_and_of_the_save() -> None:
    """The edit lands on the version the entrance opened, and the save compares against it."""
    manager, result = await _update(OPENED_VERSION)

    # The fresh read that happens anyway is the one the weighing needs, and it does not become
    # the base: a read that recorded itself as base would revert the concurrent change again.
    manager.get_contents.assert_awaited_once_with(record_base=False)
    assert result.after["display-name"] == OPENED["display-name"]
    assert manager.save_and_commit_project.await_args.kwargs["base"] == OPENED


@pytest.mark.asyncio
async def test_an_unreadable_version_refuses_the_save() -> None:
    """Fails closed: a fresh read instead would revert whatever landed since."""
    with pytest.raises(ConflictError, match="niet meer te vinden"):
        await _update(OPENED_VERSION, version_readable=False)


@pytest.mark.asyncio
async def test_a_session_without_a_version_still_saves_and_says_so(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A session opened before the version travelled along keeps working, with a warning."""
    with caplog.at_level(logging.WARNING, logger="opi.manager.project.update"):
        manager, result = await _update(None)

    manager.get_contents.assert_awaited_once()
    assert result.after["display-name"] == IN_GIT["display-name"]
    assert manager.save_and_commit_project.await_args.kwargs["base"] is None
    assert any("no base version" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_an_entrance_without_a_snapshot_saves_without_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A member edit, a project edit or an approval verdict merges into a fresh read by design."""
    with caplog.at_level(logging.WARNING, logger="opi.manager.project.update"):
        manager, _ = await _update(None, from_snapshot=False)

    manager.get_contents.assert_awaited_once()
    assert caplog.records == []
