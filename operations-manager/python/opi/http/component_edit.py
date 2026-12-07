"""A component change as an entrance of the editables engine.

Adding, updating and removing a component, and referencing one in a deployment, are four
changes to the same two lists. The data logic stays in
``opi.manager.project.component_mutations``, as pure ``apply_*`` functions; what lives here
is which paths each of the four may write.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from opi.forms.editables.editable import Editable
from opi.forms.editables.engine import EditFlow, PostMerge
from opi.http.project_edit import ApiEntrance
from opi.manager.project.component_mutations import (
    ComponentSpec,
    ComponentWritten,
    apply_add_component,
    apply_add_component_to_deployment,
    apply_delete_component,
    apply_update_component,
    record_component_resource_intent,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from opi.manager.project.errors import ProjectChangeError

#: Which status code a component refusal is. A name that already exists, or a component
#: still in use, is a conflict in the project's state and not a malformed request; a
#: deployment or component the request names and the project does not have is a 404.
COMPONENT_REFUSAL_STATUS: dict[str, int] = {
    "duplicate_component": 409,
    "duplicate_component_in_deployment": 409,
    "in_use": 409,
    "not_found": 404,
    "component_not_found": 404,
    "deployment_not_found": 404,
    "invalid_deployments": 422,
    "invalid_services": 422,
    "validation_error": 422,
    "invalid_root_component": 422,
}


def component_refusal(refusal: ProjectChangeError) -> HTTPException:
    """The answer a route gives when the engine refuses a component change.

    Built outside the ``except`` that catches the refusal, so the message of a narrow,
    own exception travels to a 4xx without a broad catch ever reaching it
    (``tests/test_geen_uitzondering_in_foutmelding.py``).
    """
    status = COMPONENT_REFUSAL_STATUS.get(refusal.error_type, 422)
    detail: Any = str(refusal)
    if refusal.details:
        detail = {"detail": detail, **refusal.details}
    return HTTPException(status_code=status, detail=detail)


#: The project-level services list. A component change may select a service there, because
#: binding one to a component asks for the project-level decision that goes with it
#: (``ServiceAdapter.ensure_project_selection``).
_PROJECT_SERVICES = "services"


@dataclass(frozen=True)
class ComponentChange:
    """One component change as its route states it."""

    project_name: str
    component_name: str = ""
    spec: ComponentSpec = field(default_factory=ComponentSpec)
    deployment_name: str = ""
    image: str = ""
    confirm_in_use: bool = False
    #: The body fields this route accepts, mapped onto the editables that judge them.
    fields: dict[str, Editable] = field(default_factory=dict)


@dataclass
class ComponentOutcome:
    """What the change produced, read out after the merge ran."""

    written: ComponentWritten = field(default_factory=ComponentWritten)


def _flow(write_paths: list[str], post_merge: tuple[PostMerge, ...] = ()) -> EditFlow:
    return EditFlow(editables=[Editable(yaml_path=path) for path in write_paths], post_merge=post_merge)


def _entrance(
    change: ComponentChange, flow: EditFlow, commit_message: str, submission: Callable[..., Any]
) -> ApiEntrance:
    return ApiEntrance(fields=change.fields, flow=flow, commit_message=commit_message, submission=submission)


def add_component_entrance(change: ComponentChange, *, outcome: ComponentOutcome) -> ApiEntrance:
    """Add a component definition, and reference it in the deployments the body names."""

    async def submission(stored: dict[str, Any], _values: dict[str, Any]) -> dict[str, Any]:
        data = copy.deepcopy(stored)
        outcome.written = await apply_add_component(data, change.project_name, change.spec)
        return data

    return _entrance(
        change,
        _flow(["components", "deployments", _PROJECT_SERVICES]),
        f"Add component '{change.spec.name}' to project '{change.project_name}'",
        submission,
    )


def update_component_entrance(change: ComponentChange, *, outcome: ComponentOutcome) -> ApiEntrance:
    """Change the fields of one component, and nothing about any other."""

    def submission(stored: dict[str, Any], _values: dict[str, Any]) -> dict[str, Any]:
        data = copy.deepcopy(stored)
        outcome.written = apply_update_component(data, change.component_name, change.spec)
        return data

    def record_intent(merged: dict[str, Any], _submitted: dict[str, Any]) -> None:
        record_component_resource_intent(merged, change.component_name, change.spec)

    return _entrance(
        change,
        _flow([f"components{{name={change.component_name}}}", _PROJECT_SERVICES], (record_intent,)),
        f"Update component '{change.component_name}' in project '{change.project_name}'",
        submission,
    )


def delete_component_entrance(change: ComponentChange, *, outcome: ComponentOutcome) -> ApiEntrance:
    """Remove a component definition, with the references that point at it."""

    def submission(stored: dict[str, Any], _values: dict[str, Any]) -> dict[str, Any]:
        data = copy.deepcopy(stored)
        outcome.written = apply_delete_component(data, change.component_name, confirm_in_use=change.confirm_in_use)
        return data

    return _entrance(
        change,
        _flow(["components", "deployments"]),
        f"Remove component '{change.component_name}' from project '{change.project_name}'",
        submission,
    )


def link_component_entrance(change: ComponentChange, *, outcome: ComponentOutcome) -> ApiEntrance:
    """Reference an existing component in one deployment."""

    def submission(stored: dict[str, Any], _values: dict[str, Any]) -> dict[str, Any]:
        data = copy.deepcopy(stored)
        outcome.written = apply_add_component_to_deployment(
            data, change.project_name, change.deployment_name, change.component_name, change.image
        )
        return data

    return _entrance(
        change,
        _flow([f"deployments{{name={change.deployment_name}}}/components"]),
        (
            f"Add component '{change.component_name}' to deployment '{change.deployment_name}' "
            f"in project '{change.project_name}'"
        ),
        submission,
    )
