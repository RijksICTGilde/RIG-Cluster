"""Per API operation the editable validators it runs, so an endpoint enforces the form rules.

Every profile below points at the *shared* editable for the field, the same object the wizard
section renders. A hand-written copy next to the shared one would let the same field validate
differently per entrance.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from opi.forms.editables.engine import convert_fields, enforce_rules, validate_fields
from opi.forms.editables.fields.components import (
    COMPONENT_DESCRIPTION_EDITABLE,
    COMPONENT_IMAGE_EDITABLE,
    COMPONENT_NAME_EDITABLE,
    COMPONENT_PATH_MATCH_EDITABLE,
    COMPONENT_PATH_REWRITE_EDITABLE,
    COMPONENT_RESOURCES_CPU_LIMIT_EDITABLE,
    COMPONENT_RESOURCES_MEMORY_LIMIT_EDITABLE,
)
from opi.forms.editables.fields.domains import (
    DOMAIN_BASE_DOMAIN_EDITABLE,
    DOMAIN_FORMAT_EDITABLE,
    DOMAIN_SUBDOMAIN_EDITABLE,
    WIZARD_DEPLOYMENT_NAME_EDITABLE,
)
from opi.services.catalog.user_env_vars.editables import COMPONENT_USER_ENV_VARS_EDITABLE

if TYPE_CHECKING:
    from opi.forms.editables.editable import Editable, EditableEnforcer

logger = logging.getLogger(__name__)


def _required(editable: Editable) -> Editable:
    """The same field, but the API insists on it.

    Only ``required`` is overridden: whether a field may be left out is the endpoint's
    business, what the value must look like stays the field's.
    """
    return replace(editable, required=True)


def _optional(editable: Editable) -> Editable:
    """The same field, but the API accepts leaving it out."""
    return replace(editable, required=False)


def _validate_only(editable: Editable) -> Editable:
    """The same field, but without its converter.

    For a field the component routes hand to ``ComponentSpec``: ``apply_add_component``
    encrypts it against the project it merges into, so converting it a second time in the
    field map reaches ``encode_with_key`` without a project and raises.
    """
    return replace(editable, converter=None)


ADD_COMPONENT_VALIDATORS: dict[str, Editable] = {
    "name": COMPONENT_NAME_EDITABLE,
    "description": COMPONENT_DESCRIPTION_EDITABLE,
    "image": COMPONENT_IMAGE_EDITABLE,
    "path": _optional(COMPONENT_PATH_MATCH_EDITABLE),
    "rewrite": COMPONENT_PATH_REWRITE_EDITABLE,
    "cpu_limit": COMPONENT_RESOURCES_CPU_LIMIT_EDITABLE,
    "memory_limit": COMPONENT_RESOURCES_MEMORY_LIMIT_EDITABLE,
    "env_vars": _validate_only(COMPONENT_USER_ENV_VARS_EDITABLE),
}

#: The partial update of a component. The SAME editables as the add side, so a field is
#: judged by one rule no matter which endpoint writes it; all optional here because a
#: PATCH only carries the fields it changes (an absent value validates clean).
#:
#: The two resource limits have to stay in this profile: a hand-set value is pinned, so the
#: auto-tuner no longer clamps anything too generous back, and the platform ceiling
#: (``max_memory_limit_mi`` / ``max_cpu_limit_m``) is checked here and nowhere else on this
#: route.
UPDATE_COMPONENT_VALIDATORS: dict[str, Editable] = {
    "description": COMPONENT_DESCRIPTION_EDITABLE,
    "path": _optional(COMPONENT_PATH_MATCH_EDITABLE),
    "rewrite": COMPONENT_PATH_REWRITE_EDITABLE,
    "cpu_limit": COMPONENT_RESOURCES_CPU_LIMIT_EDITABLE,
    "memory_limit": COMPONENT_RESOURCES_MEMORY_LIMIT_EDITABLE,
}

ADD_COMPONENT_TO_DEPLOYMENT_VALIDATORS: dict[str, Editable] = {
    "component_name": _required(COMPONENT_NAME_EDITABLE),
    "image": COMPONENT_IMAGE_EDITABLE,
}

UPDATE_IMAGE_VALIDATORS: dict[str, Editable] = {
    "newImageUrl": _required(COMPONENT_IMAGE_EDITABLE),
}

UPSERT_DEPLOYMENT_VALIDATORS: dict[str, Editable] = {
    "deploymentName": _required(WIZARD_DEPLOYMENT_NAME_EDITABLE),
}

CREATE_PROJECT_DOMAIN_VALIDATORS: dict[str, Editable] = {
    "domain_format": DOMAIN_FORMAT_EDITABLE,
    "subdomain": DOMAIN_SUBDOMAIN_EDITABLE,
    "base_domain": DOMAIN_BASE_DOMAIN_EDITABLE,
    "deployment_name": WIZARD_DEPLOYMENT_NAME_EDITABLE,
}


async def validate_api_payload(
    payload: dict[str, Any],
    validators: dict[str, Editable],
    enforcers: list[EditableEnforcer] | None = None,
    context: dict[str, Any] | None = None,
    convert: bool = False,
) -> dict[str, Any]:
    """Validate a payload against a profile; field validation first, then the enforcers.

    Raises ``HTTPException(422)`` with ``{"detail": {"field_errors": ..., "errors": ...}}`` when
    either refuses. With ``convert`` the returned payload holds the converted values instead of
    the ones that came in.
    """
    field_errors = validate_fields(payload, validators)

    global_errors: list[str] = []
    if enforcers:
        global_errors = await enforce_rules(payload, enforcers, context)

    if field_errors or global_errors:
        detail: dict[str, Any] = {}
        if field_errors:
            detail["field_errors"] = field_errors
        if global_errors:
            detail["errors"] = global_errors
        logger.info("API validation failed: %s", detail)
        raise HTTPException(status_code=422, detail=detail)

    if convert:
        return convert_fields(payload, validators, context_data=context)

    return payload
