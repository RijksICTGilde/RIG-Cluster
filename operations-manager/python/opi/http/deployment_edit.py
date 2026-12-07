"""A deployment change as an entrance of the editables engine.

Two changes: creating or updating a deployment, and replacing the image of one component in
one. What lives here is which paths each may write and how its body becomes a field map. The
data logic stays in ``opi.manager.project.deployment_mutations`` as pure ``apply_*``
functions, so the route that writes in the request and a task that still carries an old
payload apply the same change.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

from opi.forms.editables.editable import Editable
from opi.forms.editables.engine import EditFlow
from opi.http.project_edit import ApiEntrance
from opi.manager.project.deployment_mutations import (
    DeploymentUpsertRequest,
    ImageReplacement,
    ImageWritten,
    UpsertWritten,
    apply_update_image,
    apply_upsert_deployment,
    image_commit_message,
    upsert_commit_message,
)

#: The body fields this entrance accepts, mapped onto the editables that judge them. Handed
#: in by the route, like every other entrance's field map.
type FieldMap = dict[str, Editable]


@dataclass
class ImageOutcome:
    """What the replacement produced, read out after the merge ran."""

    written: ImageWritten = field(default_factory=ImageWritten)


def update_image_entrance(
    project_name: str, replacement: ImageReplacement, *, fields: FieldMap, outcome: ImageOutcome
) -> ApiEntrance:
    """Replace one component's image inside one deployment, and nothing elsewhere.

    The write set is that one deployment: besides the image and its registry, the services
    clear the state they recorded about the old content there (a disable, a sleep deadline)
    and a storage recreate bumps its generation.
    """

    async def submission(stored: dict[str, Any], _values: dict[str, Any]) -> dict[str, Any]:
        data = copy.deepcopy(stored)
        outcome.written = await apply_update_image(data, project_name, replacement)
        return data

    return ApiEntrance(
        fields=fields,
        flow=EditFlow(editables=[Editable(yaml_path=f"deployments{{name={replacement.deployment_name}}}")]),
        commit_message=image_commit_message(replacement),
        submission=submission,
    )


@dataclass
class UpsertOutcome:
    """What the upsert produced, read out after the merge ran."""

    written: UpsertWritten = field(default_factory=UpsertWritten)


def upsert_deployment_entrance(
    project_name: str, request: DeploymentUpsertRequest, *, fields: FieldMap, outcome: UpsertOutcome
) -> ApiEntrance:
    """Create or update one deployment, and nothing outside the deployment list.

    The write set is ``deployments`` as a whole and not one entry: a create appends to that
    list, and a clone-from copies the source's config into the new entry.

    The commit message is asked for after the merge, so it names what was written: whether
    this call created the deployment, and which fields an update moved.
    """

    async def submission(stored: dict[str, Any], _values: dict[str, Any]) -> dict[str, Any]:
        data = copy.deepcopy(stored)
        outcome.written = await apply_upsert_deployment(data, project_name, request)
        return data

    return ApiEntrance(
        fields=fields,
        flow=EditFlow(editables=[Editable(yaml_path="deployments")]),
        commit_message=lambda: upsert_commit_message(request, project_name, outcome.written),
        submission=submission,
    )
