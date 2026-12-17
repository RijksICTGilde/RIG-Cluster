"""The edit modal saves against the version it was opened with, not against a fresh read.

Same gap as the edit wizard's (card #401), through the other entrance: ``apply_modal_edit``
merged the form over whatever git held at save time, and that fresh read was also the
compare-and-swap base of the store, so a change that landed in between was reverted without
anyone seeing a conflict.

The modal now hands ``state.opened_version`` to the use case, which reads that version as the
base. The fake save below reconciles with the store's own merge (``_apply_our_change_to``), so
what these tests measure is the base the save hands over.
"""

from __future__ import annotations

import copy
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.services.project_store import ConflictError, _apply_our_change_to
from opi.web.router_detail_edit import _process_and_save_modal_edit

PROJECT = "demo"
OPENED_VERSION = "a" * 40
REFUSAL = "botsing op hetzelfde onderdeel"


def _stored(image: str = "nginx:1.25", display_name: str = "Demo") -> dict[str, Any]:
    return {
        "name": PROJECT,
        "display-name": display_name,
        "components": [{"name": "web", "type": "single"}],
        "deployments": [{"name": "live", "cluster": "local", "components": [{"reference": "web", "image": image}]}],
    }


async def _save(
    in_git: dict[str, Any], form_result: dict[str, Any], *, opened: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[str]]:
    """Run the modal save of ``form_result``; returns (files written, messages shown)."""
    saved: list[dict[str, Any]] = []
    shown: list[str] = []

    async def _save_and_commit(
        project_data: dict[str, Any], _message: str, base: dict[str, Any] | None = None, **_kwargs: Any
    ) -> None:
        result = project_data
        if base is not None and base != in_git:
            merged = _apply_our_change_to(base=base, ours=project_data, theirs=in_git)
            if merged is None:
                raise ConflictError(REFUSAL)
            result = merged
        saved.append(copy.deepcopy(result))

    manager = MagicMock()
    manager.get_contents = AsyncMock(side_effect=lambda **_kw: copy.deepcopy(in_git))
    manager.save_and_commit_project = AsyncMock(side_effect=_save_and_commit)

    store = MagicMock()
    store.read_version = AsyncMock(return_value=copy.deepcopy(opened))

    flow = MagicMock()
    flow.flow_id = "modal-edit-identity"

    state = MagicMock()
    state.opened_version = OPENED_VERSION

    authority = MagicMock()
    authority.step_up_is_fresh.return_value = True

    def _review(*_args: Any, **kwargs: Any) -> str:
        shown.extend(kwargs.get("global_errors") or [])
        return "review"

    with (
        patch("opi.web.router_detail_edit.apply_modal_edit", new=AsyncMock(return_value=form_result)),
        patch("opi.web.router_detail_edit.extract_attachment_catalog", return_value={}),
        patch("opi.web.router_detail_edit.RequestAuthority", return_value=authority),
        patch("opi.manager.project.update.get_project_store", return_value=store),
        patch("opi.web.router_detail_edit._render_modal_review", side_effect=_review),
    ):
        await _process_and_save_modal_edit(
            request=MagicMock(),
            project_manager=manager,
            project_name=PROJECT,
            flow=flow,
            wizard_token="token",
            merged_data={},
            active_sections=[],
            state=state,
        )
    return saved, shown


@pytest.mark.asyncio
async def test_an_image_set_since_the_modal_opened_survives_the_save() -> None:
    """The modal changes the display name; a pipeline changed an image. Both stand."""
    opened = _stored()
    in_git = _stored(image="nginx:1.26")

    saved, shown = await _save(in_git, _stored(display_name="Andere naam"), opened=opened)

    assert shown == []
    assert len(saved) == 1
    assert saved[0]["deployments"][0]["components"][0]["image"] == "nginx:1.26"
    assert saved[0]["display-name"] == "Andere naam"


@pytest.mark.asyncio
async def test_a_collision_on_the_same_image_is_refused() -> None:
    """Both sides moved the same image, so the save is refused instead of picking one."""
    opened = _stored()
    in_git = _stored(image="nginx:1.26")

    saved, shown = await _save(in_git, _stored(image="nginx:1.27"), opened=opened)

    assert saved == [], "a collision must leave the file untouched"
    assert shown == [REFUSAL], "the refusal has to reach the user as a message"
