"""Every API entrance writes on a project that HAS members, and leaves them alone.

A created project carries members: the creator as an admin with the hash of their token, and
the service account an API client calls with. An API entrance sends only the fields it
writes, so the member guard has to read an absent ``users`` as "no member changed". Without
that, a schema or values write on any real project was refused with a 422 saying the step
does not edit the project members. The guard itself is in ``tests/test_rollen_schrijven.py``;
what is measured here is that a normal write passes it, and that the member list comes out
of the save exactly as it went in.
"""

from __future__ import annotations

import copy
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

HEADERS = {"X-API-Key": "test-key"}

#: The member list of a project as a create leaves it: a person with a token hash, and a
#: service account. Neither is editable through the entrances below.
MEMBERS: list[dict[str, Any]] = [
    {
        "email": "maker@example.com",
        "roles": ["admin"],
        "tokens": [{"name": "cli", "hash": "argon2id$dummy", "created": "2026-01-01T00:00:00+00:00"}],
    },
    {"name": "ci", "type": "service-account", "roles": ["developer"]},
]


def _project() -> dict[str, Any]:
    return {
        "name": "demo",
        "clusters": ["local"],
        "users": copy.deepcopy(MEMBERS),
        "services": [{"name": "postgresql-database", "config": {"scope": "shared", "schemas": [{"postfix": "oud"}]}}],
        "components": [{"name": "web", "type": "single", "services": ["postgresql-database"]}],
        "deployments": [
            {
                "name": "acc",
                "cluster": "local",
                "environment": "acceptatie",
                "namespace": "demo",
                "components": [{"reference": "web"}],
            }
        ],
    }


@pytest.fixture
def client() -> TestClient:
    from opi.server import create_app

    return TestClient(create_app())


@pytest.fixture
def project_data() -> dict[str, Any]:
    return _project()


@pytest.fixture(autouse=True)
def write_path(project_data: dict[str, Any]):
    """Everything around the write: the store, the git read, the save and the rollout task."""
    project = MagicMock()
    project.name = "demo"
    project.api_key = "test-key"
    project.data = project_data
    project.users = []
    store = MagicMock()
    store.get.return_value = project

    manager = MagicMock()
    manager.get_contents = AsyncMock(side_effect=lambda **_kw: copy.deepcopy(project_data))
    save = AsyncMock(return_value=None)
    manager.save_and_commit_project = save
    manager.close = AsyncMock(return_value=None)
    with (
        patch("opi.http.auth.endpoint_util.get_project_store", return_value=store),
        patch("opi.api.v2.router.get_project_store", return_value=store),
        patch("opi.http.project_edit.ProjectManager", return_value=manager),
        patch("opi.http.project_edit.require_api_action"),
        patch("opi.http.component_values_edit.encode", side_effect=lambda values, _data: dict(values)),
        patch("opi.http.task_helpers.create_async_task", new=AsyncMock(return_value={"task_id": "t-1"})),
    ):
        yield save


def _saved_members(save: AsyncMock) -> list[dict[str, Any]]:
    assert save.await_args is not None, "the route saved nothing, so this test measures nothing"
    return list(save.await_args.args[0].get("users") or [])


def test_adding_a_schema_leaves_the_members_alone(client: TestClient, write_path: AsyncMock) -> None:
    response = client.post(
        "/api/v2/projects/demo/services/postgresql-database/schemas",
        headers=HEADERS,
        json={"postfix": "rapportage", "description": "Voor de rapportagetool"},
    )

    assert response.status_code == 202, response.text
    assert _saved_members(write_path) == MEMBERS


def test_marking_a_schema_leaves_the_members_alone(client: TestClient, write_path: AsyncMock) -> None:
    response = client.delete("/api/v2/projects/demo/services/postgresql-database/schemas/oud", headers=HEADERS)

    assert response.status_code == 202, response.text
    assert _saved_members(write_path) == MEMBERS


def test_writing_env_vars_leaves_the_members_alone(client: TestClient, write_path: AsyncMock) -> None:
    response = client.post(
        "/api/v2/projects/demo/services/user-env-vars/values/component/web",
        headers=HEADERS,
        json={"values": {"A": "1"}},
    )

    assert response.status_code == 202, response.text
    assert _saved_members(write_path) == MEMBERS


def test_changing_a_component_leaves_the_members_alone(client: TestClient, write_path: AsyncMock) -> None:
    response = client.patch(
        "/api/v2/projects/demo/components/web",
        headers=HEADERS,
        json={"memory_limit": "512Mi"},
    )

    assert response.status_code == 202, response.text
    assert _saved_members(write_path) == MEMBERS


def test_adding_a_service_leaves_the_members_alone(client: TestClient, write_path: AsyncMock) -> None:
    response = client.post("/api/v2/projects/demo/services", headers=HEADERS, json={"service": "publish-on-web"})

    assert response.status_code == 202, response.text
    assert _saved_members(write_path) == MEMBERS
