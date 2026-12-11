"""The portal's way into the one engine behind every project-file change.

A wizard flow holds its editables inside visualizers and its request facts inside a
``WizardState``. This module turns those two into the :class:`EditFlow` and
:class:`EditContext` the engine takes, and translates the engine's refusals into the answers
the portal gives. Everything the merge itself does lives in
:mod:`opi.forms.editables.engine`.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from opi.forms.editables.engine import (
    IMMUTABLE_PROJECT_FIELDS,
    EditContext,
    EditFlow,
    ImmutableFlowError,
    apply_edit,
    apply_list_item_merge,
    guard_immutable_paths,
    guard_target_still_points_at_the_same_item,
)
from opi.forms.wizard.members import MemberListRefusedError

if TYPE_CHECKING:
    from opi.forms.editables.tree import EditableNode
    from opi.forms.visualizers.flows import FormFlow
    from opi.forms.visualizers.sections import FormSection
    from opi.forms.wizard.state import WizardState

logger = logging.getLogger(__name__)

__all__ = [
    "IMMUTABLE_PROJECT_FIELDS",
    "apply_list_item_merge",
    "apply_modal_edit",
    "edit_flow_of",
    "guard_immutable_paths",
    "guard_target_still_points_at_the_same_item",
    "section_editables",
]


def section_editables(sections: list[FormSection]) -> list[EditableNode]:
    """The editables of these sections, in order, as the engine takes them."""
    return [visualizer for section in sections for visualizer in section.editables]


def edit_flow_of(flow: FormFlow, active_sections: list[FormSection]) -> EditFlow:
    """The flow of a wizard form, as the engine's data-only declaration."""
    return EditFlow(
        editables=section_editables(active_sections),
        declared=section_editables(list(flow.sections)),
        target=flow.target,
        selectable=flow.selectable,
        post_merge=tuple(section.post_merge for section in active_sections if section.post_merge),
    )


async def apply_modal_edit(
    existing_data: dict[str, Any],
    merged_data: dict[str, Any],
    *,
    flow: FormFlow,
    active_sections: list[FormSection],
    state: WizardState,
    project_name: str,
    original_attachment_content: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge one modal-wizard edit into *existing_data* and return the result.

    *merged_data* is the wizard's merged view built with ``strip_cleared=False`` so cleared
    fields still carry their tombstone into the merge.
    """
    try:
        return await apply_edit(
            existing_data,
            merged_data,
            flow=edit_flow_of(flow, active_sections),
            context=EditContext(
                project_name=project_name,
                selection=list(state.selection or []),
                shown_lists=state.base_data,
                staged_attachments=state.staged_attachments or {},
                original_attachment_content=original_attachment_content or {},
            ),
        )
    except MemberListRefusedError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ImmutableFlowError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
