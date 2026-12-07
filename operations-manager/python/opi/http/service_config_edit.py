"""A service-config write as an entrance of the editables engine.

The three shapes of a config write (upsert, clear, patch) are one change to one place in
the project file: the service's entry at a target layer. This module says which paths such
a write may touch and builds the submission for it, so the generated config routes hand
their body to :func:`~opi.http.project_edit.edit_project_file` like every other entrance.

The data manipulation stays where it was, in ``ServiceAdapter``: the submission is the
stored project with that one operation applied, so the resulting file shape is the same as
before and there is no second normalization beside the adapter's.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

from opi.forms.editables.editable import Editable
from opi.forms.editables.engine import EditFlow
from opi.http.project_edit import ApiEntrance
from opi.manager.project.errors import ProjectChangeError
from opi.manager.service.configure import ConfigOperation, ServiceConfigChange
from opi.services import ServiceValidationError
from opi.services.catalog.base import ConfigLayer
from opi.services.registry import generate_missing_values
from opi.services.services import ServiceAdapter


@dataclass(frozen=True)
class ConfigTarget:
    """Which service's config, at which layer, on which component or deployment."""

    service_name: str
    layer: ConfigLayer
    component_name: str | None = None
    deployment_name: str | None = None


def entry_list_path(target: ConfigTarget) -> str:
    """The services list that holds this service's entry at the target layer.

    Addressed by name instead of by index, so the path still points at the same component
    when the fresh read inside ``update_project`` holds the list in another order.
    """
    if target.layer is ConfigLayer.PROJECT:
        return "services"
    if target.layer is ConfigLayer.COMPONENT:
        return f"components{{name={target.component_name}}}/services"
    if target.layer is ConfigLayer.DEPLOYMENT:
        return f"deployments{{name={target.deployment_name}}}/services"
    return f"deployments{{name={target.deployment_name}}}/components{{reference={target.component_name}}}/services"


def config_write_flow(target: ConfigTarget) -> EditFlow:
    """What a config write at this target may write, and nothing else.

    Two paths: the services list of the target layer, and the project-level one. The second
    is there because configuring a service on a component or a deployment selects it on the
    project as well (``ServiceAdapter.ensure_project_selection``); on the project layer the
    two are one path.
    """
    paths = sorted({entry_list_path(target), "services"})
    return EditFlow(editables=[Editable(yaml_path=path) for path in paths])


@dataclass
class ConfigWriteOutcome:
    """What the adapter reported while the submission was being built.

    The operation runs inside the merge, on the state the save lands on, so the entrance
    reads these out afterwards instead of handing them in.
    """

    removed: bool | None = None
    counts: dict[str, int] = field(default_factory=dict)
    generated: dict[str, Any] = field(default_factory=dict)


def config_entrance(
    change: ServiceConfigChange,
    *,
    commit_message: str,
    outcome: ConfigWriteOutcome,
) -> ApiEntrance:
    """The entrance for one config write, reporting what it did into *outcome*."""
    target = ConfigTarget(
        service_name=change.service_name,
        layer=ConfigLayer(change.target),
        component_name=change.component_name,
        deployment_name=change.deployment_name,
    )

    def submission(stored: dict[str, Any], _values: dict[str, Any]) -> dict[str, Any]:
        data = copy.deepcopy(stored)
        if change.operation is ConfigOperation.CLEAR:
            outcome.removed = ServiceAdapter.remove_service_config(
                data,
                target.service_name,
                target.layer,
                component_name=target.component_name,
                deployment_name=target.deployment_name,
            )
        elif change.operation is ConfigOperation.PATCH:
            outcome.counts = ServiceAdapter.patch_service_config_list(
                data,
                target.service_name,
                target.layer,
                add=change.add,
                remove=change.remove,
                list_field=change.list_field,
                component_name=target.component_name,
                deployment_name=target.deployment_name,
            )
        else:
            if change.config is None:
                raise ValueError(f"Upsert van service '{target.service_name}' zonder config")
            ServiceAdapter.set_service_config(
                data,
                target.service_name,
                target.layer,
                change.config,
                component_name=target.component_name,
                deployment_name=target.deployment_name,
            )
        # What the caller left empty and the service fills in itself, today an invite key.
        outcome.generated = generate_missing_values(data)
        return data

    return ApiEntrance(
        fields={},
        flow=config_write_flow(target),
        commit_message=commit_message,
        submission=submission,
    )


@dataclass
class ServiceAddOutcome:
    """What selecting a service produced: what was added, skipped and bound."""

    result: dict[str, Any] = field(default_factory=dict)


def add_service_entrance(
    project_name: str, service_name: str, component_names: list[str] | None, *, outcome: ServiceAddOutcome
) -> ApiEntrance:
    """Select a service on the project, and bind it to the components the body names."""

    def submission(stored: dict[str, Any], _values: dict[str, Any]) -> dict[str, Any]:
        data = copy.deepcopy(stored)
        try:
            outcome.result = ServiceAdapter.add_services_to_project(data, [service_name], component_names)
        except ServiceValidationError as error:
            raise ProjectChangeError(str(error), "invalid_service") from error
        return data

    return ApiEntrance(
        fields={},
        flow=EditFlow(editables=[Editable(yaml_path="components"), Editable(yaml_path="services")]),
        commit_message=f"Add service '{service_name}' to project '{project_name}'",
        submission=submission,
    )
