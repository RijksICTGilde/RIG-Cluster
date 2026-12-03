"""Editable definitions for the vault service: the keys one deployment mounts."""

from __future__ import annotations

from opi.forms.editables.converters import NonEmptyListConverter
from opi.forms.editables.editable import SERVICE_VIRTUALIZE, Editable
from opi.forms.editables.validators import EnvNameValidator
from opi.services.catalog.base import ConfigLayer, config_path
from opi.services.catalog.vault.config_model import MAX_KEY_LENGTH, MAX_KEYS
from opi.services.services_enums import ServiceType


def _cp(*segments: str) -> str:
    return config_path(ConfigLayer.DEPLOYMENT, ServiceType.VAULT, "config", *segments)


#: One key name. Free text and not a select: the vault is the team's, so ZAD does not know
#: which keys are in it, and a list of options would need OPI to read the vault.
VAULT_KEY_ITEM_EDITABLE = Editable(
    yaml_path=_cp("keys[*]"),
    validator=EnvNameValidator(uppercase=True, max_length=MAX_KEY_LENGTH),
    virtualize=SERVICE_VIRTUALIZE,
)

VAULT_KEYS_EDITABLE = Editable(
    yaml_path=_cp("keys"),
    max_items=MAX_KEYS,
    children=[VAULT_KEY_ITEM_EDITABLE],
    converter=NonEmptyListConverter(),
    remove_when_none=True,
    virtualize=SERVICE_VIRTUALIZE,
)

#: Only the list: the item is reachable through its ``children``, like invite's roles.
VAULT_DEPLOYMENT_EDITABLES = [VAULT_KEYS_EDITABLE]
