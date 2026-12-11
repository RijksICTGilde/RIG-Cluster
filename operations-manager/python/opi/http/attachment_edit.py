"""Removing an attachment as an entrance of the editables engine.

The API action and the portal's confirmation dialog remove the same thing, so they share
one entrance: the paths it may write and the pure change in
``opi.manager.project.attachment_mutations``, with each entrance keeping only its own
answer.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from opi.forms.editables.editable import Editable
from opi.forms.editables.engine import EditFlow
from opi.http.project_edit import ApiEntrance
from opi.manager.project.attachment_mutations import AttachmentWritten, apply_remove_attachment

if TYPE_CHECKING:
    from opi.manager.project.errors import ProjectChangeError

#: Which status code a refusal of the removal is. An attachment that is still coupled is a
#: conflict in the project's state; an id the project does not have is a 404.
REMOVE_ATTACHMENT_REFUSAL_STATUS: dict[str, int] = {"in_use": 409, "not_found": 404}


def remove_attachment_refusal(refusal: ProjectChangeError) -> HTTPException:
    """The answer a route gives when the engine refuses the removal.

    Built outside the ``except`` that catches the refusal, so the message of a narrow,
    own exception travels to a 4xx without a broad catch ever reaching it
    (``tests/test_geen_uitzondering_in_foutmelding.py``).
    """
    return HTTPException(status_code=REMOVE_ATTACHMENT_REFUSAL_STATUS.get(refusal.error_type, 422), detail=str(refusal))


@dataclass
class AttachmentOutcome:
    """What the change produced, read out after the merge ran."""

    written: AttachmentWritten = field(default_factory=AttachmentWritten)


def remove_attachment_entrance(
    project_name: str, attachment_id: str, *, confirm_in_use: bool, outcome: AttachmentOutcome
) -> ApiEntrance:
    """Take one attachment out of the catalog, with the couplings that point at it."""

    def submission(stored: dict[str, Any], _values: dict[str, Any]) -> dict[str, Any]:
        data = copy.deepcopy(stored)
        outcome.written = apply_remove_attachment(data, project_name, attachment_id, confirm_in_use=confirm_in_use)
        return data

    return ApiEntrance(
        fields={},
        flow=EditFlow(
            editables=[
                Editable(yaml_path="components"),
                Editable(yaml_path="deployments"),
                Editable(yaml_path="services"),
            ]
        ),
        commit_message=f"Remove attachment '{attachment_id}' from project '{project_name}'",
        submission=submission,
    )
