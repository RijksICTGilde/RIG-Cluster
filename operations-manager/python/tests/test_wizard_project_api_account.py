"""A project created through the portal wizard has the same ``project-api`` account as one created through the API."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from opi.services.schema_migration import LATEST_SCHEMA_VERSION, PROJECT_API_ACCOUNT, PROJECT_API_ROLES
from opi.utils.yaml_util import load_yaml_from_string
from opi.web.router_wizard import _start_project_creation

OWNER_EMAIL = "owner@example.com"
AGE_BLOB = "-----BEGIN AGE ENCRYPTED FILE-----\nfake\n-----END AGE ENCRYPTED FILE-----"


def _wizard_project(users: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "schema-version": str(LATEST_SCHEMA_VERSION),
        "name": "nep-wfo",
        "display-name": "Nep WFO",
        "clusters": ["odcn-production"],
        "users": users,
        "components": [{"name": "frontend", "image": "nginx:latest"}],
        "config": {"age-public-key": "age1publicpublicpublic", "age-private-key": AGE_BLOB},
    }


async def _created_file(data: dict[str, Any]) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    async def _create(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs["payload"])
        return {"task_id": "task-1"}

    request: Any = SimpleNamespace(state=SimpleNamespace(user={"email": OWNER_EMAIL}))
    with (
        patch("opi.http.task_helpers.create_async_task", _create),
        patch("opi.web.router_wizard.clear_wizard_state"),
    ):
        await _start_project_creation(request, data)
    return load_yaml_from_string(captured["yaml_content"])


def _accounts(project: dict[str, Any]) -> list[dict[str, Any]]:
    return [member for member in project["users"] if member.get("name") == PROJECT_API_ACCOUNT]


@pytest.mark.asyncio
async def test_the_wizard_creates_the_project_api_account_without_a_token() -> None:
    project = await _created_file(_wizard_project([{"email": OWNER_EMAIL, "roles": ["admin", "ops"]}]))

    assert _accounts(project) == [
        {"type": "service-account", "name": PROJECT_API_ACCOUNT, "roles": list(PROJECT_API_ROLES), "tokens": []}
    ]
    assert [member.get("email") for member in project["users"] if member.get("email")] == [OWNER_EMAIL]


@pytest.mark.asyncio
async def test_the_wizard_keeps_a_project_api_account_the_form_already_carries() -> None:
    carried = {"type": "service-account", "name": PROJECT_API_ACCOUNT, "roles": ["ops"], "tokens": []}
    project = await _created_file(_wizard_project([{"email": OWNER_EMAIL, "roles": ["admin", "ops"]}, carried]))

    assert _accounts(project) == [carried]
