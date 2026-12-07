"""A write of the values a service owns on a component, as an entrance of the engine.

``user-env-vars`` and ``aliases`` are one encrypted block each, so every change is the same
round trip: decrypt what is stored, apply the operation, re-encrypt. That round trip belongs
inside the merge, on the state the save lands on: a ciphertext computed before the read drops
the entries of a writer who pushed first.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from opi.forms.editables.editable import Editable
from opi.forms.editables.engine import EditFlow
from opi.forms.editables.service_path import smart_set_value
from opi.forms.wizard.state import CLEARED_FIELD
from opi.http.project_edit import ApiEntrance
from opi.services.catalog.base import ConfigLayer
from opi.services.component_values import (
    OWNED_PROPERTY_KEYS,
    ComponentValuesError,
    apply_operation,
    encode,
    locate,
    validate_value_for_storage,
)
from opi.services.component_values import decode as decode_values
from opi.services.registry import get_service
from opi.services.services_enums import ServiceType

if TYPE_CHECKING:
    from opi.manager.service.values import ComponentValuesChange


def values_yaml_path(change: ComponentValuesChange, owned_property: str) -> str:
    """Where this component carries the property, addressed by name instead of by index."""
    if change.layer is ConfigLayer.COMPONENT:
        return f"components{{name={change.component_name}}}/{owned_property}"
    return (
        f"deployments{{name={change.deployment_name}}}/components{{reference={change.component_name}}}/{owned_property}"
    )


def check_values_storable(service_name: str, values: dict[str, str]) -> None:
    """Refuse a value this service or this storage form cannot hand back as written.

    Storage-dependent, so it cannot live on the shared payload model: a value with edge
    whitespace or surrounding quotes comes back different, which would make every write of
    it a fresh commit, and an alias has to point at a platform variable that exists.

    Raises:
        ComponentValuesError: on the first value that does not survive, naming its key.
    """
    service = get_service(ServiceType(service_name))
    for key, value in values.items():
        validate_value_for_storage(key, value)
        service.validate_owned_value(key, value)


@dataclass
class ValuesWriteOutcome:
    """Whether the stored set really changed.

    AGE is not deterministic, so only a comparison after decryption says anything: encrypting
    an unchanged set again gives a different ciphertext, and with it a commit per call.
    """

    changed: bool = False


def values_entrance(change: ComponentValuesChange, *, outcome: ValuesWriteOutcome) -> ApiEntrance:
    """The entrance for one values write, reporting what it did into *outcome*."""
    service = get_service(ServiceType(change.service_name))
    owned_property = service.owned_property
    if not service.owned_values_map or owned_property is None:
        raise ComponentValuesError(f"Service '{change.service_name}' owns no values")
    if owned_property not in OWNED_PROPERTY_KEYS:  # pragma: no cover - guarded by a registry test
        raise ComponentValuesError(f"Property '{owned_property}' is not an owned values property")
    path = values_yaml_path(change, owned_property)

    def submission(stored: dict[str, Any], _values: dict[str, Any]) -> dict[str, Any]:
        node = locate(stored, change.layer, change.component_name, change.deployment_name)
        if node is None:
            raise ComponentValuesError(
                f"Component '{change.component_name}' bestaat niet"
                + (f" in deployment '{change.deployment_name}'" if change.deployment_name else "")
                + "."
            )
        current = decode_values(node.get(owned_property), stored)
        updated = apply_operation(current, change.operation, values=change.values, keys=change.keys)
        outcome.changed = updated != current
        if not outcome.changed:
            return {}
        encoded = encode(updated, stored)
        submitted: dict[str, Any] = copy.deepcopy(stored)
        smart_set_value(submitted, path, CLEARED_FIELD if encoded is None else encoded)
        return submitted

    return ApiEntrance(
        fields={},
        flow=EditFlow(editables=[Editable(yaml_path=path)]),
        commit_message=_commit_message(change),
        submission=submission,
    )


def _commit_message(change: ComponentValuesChange) -> str:
    where = f"component '{change.component_name}'" + (
        f" in deployment '{change.deployment_name}'" if change.deployment_name else ""
    )
    return f"{change.operation.value.capitalize()} {change.service_name} values on {where}"
