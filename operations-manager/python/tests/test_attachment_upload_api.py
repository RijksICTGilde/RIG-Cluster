"""The attachment upload endpoints, end to end through the router (RC-38).

What is measured here is the behaviour the plan promised and the API did not have:

* an API client can put a file in the project's catalog at all -- before this it could
  reference an attachment it had no way to create;
* it can do that and couple it to a component in one request;
* the verbs mean what the table says: POST refuses a taken id (409), PUT refuses an
  absent one (404), and only an explicit upsert replaces;
* every road in honours the 64 KB ceiling, this one included;
* the id is validated by the *shared* editable, so the API and the wizard cannot drift.

The save is mocked at the write boundary: what belongs to this layer is the verb, the
validation, the status code and what the write offers to the save. The encryption itself is
exercised in tests/test_attachment_upsert_manager.py.

Since RC-119 a successful write answers 202 with a task id instead of 200/201: the write
and its validation still happen in the request, and the processing that puts the change
on the cluster is the task. Refusals stay synchronous, which is why every 409/422/404
below is unchanged.
"""

from __future__ import annotations

import copy
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opi.api.v2.router import v2_router
from opi.services.catalog.attachments.catalog_model import MAX_ATTACHMENT_BYTES
from opi.services.project_file_handler import extract_attachment_catalog
from opi.services.services import service_entry_config, service_entry_name

PROJECT_URL = "/api/v2/projects/demo/services/attachments/attachment"
COMPONENT_URL = "/api/v2/projects/demo/services/attachments/component/backend/attachment"
HEADERS = {"X-API-Key": "test-key"}


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(v2_router)
    return TestClient(app)


@pytest.fixture(autouse=True)
def _authorised_project():
    """A project whose API key the endpoints accept."""
    project = MagicMock()
    project.name = "demo"
    project.api_key = "test-key"
    store = MagicMock()
    store.get.return_value = project
    with patch("opi.http.auth.endpoint_util.get_project_store", return_value=store):
        yield store


@pytest.fixture(autouse=True)
def created_task():
    """The rollout enqueue boundary: a written change becomes a task to follow."""
    with patch("opi.api.v2.router.create_async_task", new=AsyncMock(return_value={"task_id": "t-1"})) as mock:
        yield mock


#: The AGE block the encryption is replaced by: the key material belongs to
#: tests/test_attachment_upsert_manager.py, the catalog shape belongs here.
AGE_BLOCK = "-----BEGIN AGE ENCRYPTED FILE-----\nY2lwaGVy\n-----END AGE ENCRYPTED FILE-----"


def _project_data(catalog: list[dict], uses: list[dict]) -> dict:
    """The stored project: a component to couple to, a public key to encrypt with, the
    attachments already in the catalog, and the uses already on that component."""
    # The catalog lives in the name-as-key shape the readers address it by
    # (``find_attachment_data_list``), not in the uniform ``{name, config}`` record.
    services: list = [{"attachments": {"data": list(catalog)}}] if catalog else ["attachments"]
    component_services: list = [{"attachments": {"config": list(uses)}}] if uses else ["attachments"]
    return {
        "name": "demo",
        "config": {"age-public-key": "age1publickey"},
        "services": services,
        "components": [{"name": "backend", "type": "single", "services": component_services}],
        "deployments": [{"name": "main", "cluster": "local", "components": [{"reference": "backend"}]}],
    }


@pytest.fixture
def stored() -> list[dict]:
    """The attachments the project already holds; a test seeds it before its request."""
    return []


@pytest.fixture
def coupled_to_backend() -> list[dict]:
    """The attachment uses the component already has; a test seeds it before its request."""
    return []


@pytest.fixture
def manager(stored: list[dict], coupled_to_backend: list[dict]):
    """The write boundary: the handler writes in the request and this records the result."""
    writes: list[dict] = []

    async def _save(data: dict, _message: str, **_kw: object) -> None:
        writes.append(copy.deepcopy(data))

    instance = MagicMock()
    instance.get_contents = AsyncMock(side_effect=lambda **_kw: _project_data(stored, coupled_to_backend))
    instance.save_and_commit_project = AsyncMock(side_effect=_save)
    instance.close = AsyncMock()
    with (
        patch("opi.http.project_edit.ProjectManager", return_value=instance),
        patch("opi.http.project_edit.require_api_action"),
        patch("opi.manager.project.attachment_mutations.encrypt_file_to_age_block_sync", return_value=AGE_BLOCK),
    ):
        yield writes


def _catalog(writes: list[dict]) -> dict[str, dict]:
    """The attachment catalog as the last save left it, by id."""
    assert writes, "the route saved nothing, so this test measures nothing"
    return extract_attachment_catalog(writes[-1])


def _use_on_backend(writes: list[dict]) -> dict | None:
    """The attachments config on the component, as the last save left it."""
    assert writes, "the route saved nothing, so this test measures nothing"
    component = next(c for c in writes[-1]["components"] if c["name"] == "backend")
    entry = next((e for e in component.get("services") or [] if service_entry_name(e) == "attachments"), None)
    return service_entry_config(entry) if entry else None


def _file(content: bytes = b"cert-bytes", name: str = "server.pem"):
    return {"file": (name, content, "application/x-pem-file")}


class TestDefiningAnAttachment:
    def test_upload_creates_it(self, client, manager) -> None:
        response = client.post(PROJECT_URL, headers=HEADERS, data={"attachment_id": "server-cert"}, files=_file())
        assert response.status_code == 202, response.text
        assert response.json()["attachment"] == "server-cert"
        entry = _catalog(manager)["server-cert"]
        assert entry["filename"] == "server.pem"
        assert entry["content"] == AGE_BLOCK
        # No component named: defining only, nothing is coupled.
        assert _use_on_backend(manager) is None

    def test_create_refuses_an_id_that_is_taken(self, client, manager, stored) -> None:
        stored.append({"id": "server-cert", "filename": "old.pem", "content": AGE_BLOCK})

        response = client.post(PROJECT_URL, headers=HEADERS, data={"attachment_id": "server-cert"}, files=_file())

        assert response.status_code == 409
        assert not manager, "a refused create may not save"

    def test_update_addresses_an_existing_one(self, client, manager, stored) -> None:
        stored.append({"id": "server-cert", "filename": "old.pem", "content": "oud"})

        response = client.put(f"{PROJECT_URL}/server-cert", headers=HEADERS, files=_file())

        assert response.status_code == 202, response.text
        assert response.json()["replaced"] is True
        assert _catalog(manager)["server-cert"]["filename"] == "server.pem"

    def test_update_of_something_absent_is_a_404(self, client, manager) -> None:
        assert client.put(f"{PROJECT_URL}/nope", headers=HEADERS, files=_file()).status_code == 404
        assert not manager, "a refused update may not save"

    def test_upsert_has_to_be_asked_for(self, client, manager) -> None:
        # The whole point of the verb table: replacing on an id that may not exist is a
        # thing the caller states, not something a PUT does quietly.
        response = client.put(f"{PROJECT_URL}/server-cert?upsert=true", headers=HEADERS, files=_file())

        assert response.status_code == 202, response.text
        assert "server-cert" in _catalog(manager)


class TestDefiningAndBindingInOneRequest:
    def test_upload_and_couple_as_a_file(self, client, manager) -> None:
        response = client.post(
            COMPONENT_URL,
            headers=HEADERS,
            data={"attachment_id": "server-cert", "provide-as": "file", "path": "/etc/ssl/server.pem"},
            files=_file(),
        )
        assert response.status_code == 202, response.text
        assert _use_on_backend(manager) == [
            {"reference": "server-cert", "provide-as": "file", "path": "/etc/ssl/server.pem"}
        ]

    def test_upload_and_couple_as_an_env_var(self, client, manager) -> None:
        response = client.post(
            COMPONENT_URL,
            headers=HEADERS,
            data={"attachment_id": "server-cert", "provide-as": "env-var", "env-name": "SERVER_CERT"},
            files=_file(),
        )
        assert response.status_code == 202, response.text
        assert _use_on_backend(manager) == [
            {"reference": "server-cert", "provide-as": "env-var", "env-name": "SERVER_CERT"}
        ]

    def test_a_delivery_without_its_destination_is_refused(self, client, manager) -> None:
        # provide-as=file with no path: the rule lives in AttachmentUse and is run here so
        # the caller hears it now instead of from the save that would follow.
        response = client.post(
            COMPONENT_URL,
            headers=HEADERS,
            data={"attachment_id": "server-cert", "provide-as": "file"},
            files=_file(),
        )
        assert response.status_code == 422
        assert not manager, "a refused request may not save"

    def test_an_env_var_delivery_without_a_name_is_refused(self, client, manager) -> None:
        response = client.post(
            COMPONENT_URL,
            headers=HEADERS,
            data={"attachment_id": "server-cert", "provide-as": "env-var"},
            files=_file(),
        )
        assert response.status_code == 422
        assert not manager, "a refused request may not save"

    def test_a_component_that_does_not_exist_is_a_404(self, client, manager) -> None:
        response = client.post(
            "/api/v2/projects/demo/services/attachments/component/nope/attachment",
            headers=HEADERS,
            data={"attachment_id": "server-cert", "provide-as": "file", "path": "/etc/ssl/server.pem"},
            files=_file(),
        )
        assert response.status_code == 404
        assert not manager, "a refused write may not save"


class TestTheSharedRules:
    def test_a_malformed_id_is_refused_by_the_editable(self, client, manager) -> None:
        response = client.post(PROJECT_URL, headers=HEADERS, data={"attachment_id": "Server_Cert"}, files=_file())
        assert response.status_code == 422
        assert "attachment_id" in response.json()["detail"]["field_errors"]
        assert not manager, "a refused request may not save"

    def test_a_path_that_is_not_absolute_is_refused_by_the_editable(self, client, manager) -> None:
        response = client.post(
            COMPONENT_URL,
            headers=HEADERS,
            data={"attachment_id": "server-cert", "provide-as": "file", "path": "etc/ssl/server.pem"},
            files=_file(),
        )
        assert response.status_code == 422
        assert "path" in response.json()["detail"]["field_errors"]

    def test_an_invalid_env_name_is_refused_by_the_editable(self, client, manager) -> None:
        response = client.post(
            COMPONENT_URL,
            headers=HEADERS,
            data={"attachment_id": "server-cert", "provide-as": "env-var", "env-name": "9-bad name"},
            files=_file(),
        )
        assert response.status_code == 422
        assert "env-name" in response.json()["detail"]["field_errors"]

    def test_a_file_over_the_limit_is_refused(self, client, manager) -> None:
        oversized = b"x" * (MAX_ATTACHMENT_BYTES + 1)
        response = client.post(
            PROJECT_URL, headers=HEADERS, data={"attachment_id": "server-cert"}, files=_file(oversized)
        )
        assert response.status_code == 413
        assert not manager, "a refused request may not save"

    def test_a_file_exactly_at_the_limit_is_accepted(self, client, manager) -> None:
        response = client.post(
            PROJECT_URL,
            headers=HEADERS,
            data={"attachment_id": "server-cert"},
            files=_file(b"x" * MAX_ATTACHMENT_BYTES),
        )
        assert response.status_code == 202

    def test_an_empty_file_is_refused(self, client, manager) -> None:
        response = client.post(PROJECT_URL, headers=HEADERS, data={"attachment_id": "server-cert"}, files=_file(b""))
        assert response.status_code == 422
        assert not manager, "a refused request may not save"

    def test_the_api_key_is_required(self, client, manager) -> None:
        response = client.post(PROJECT_URL, data={"attachment_id": "server-cert"}, files=_file())
        assert response.status_code == 401
        assert not manager, "a refused request may not save"

    def test_a_wrong_api_key_is_refused(self, client, manager) -> None:
        response = client.post(
            PROJECT_URL, headers={"X-API-Key": "nope"}, data={"attachment_id": "server-cert"}, files=_file()
        )
        assert response.status_code == 401
        assert not manager, "a refused request may not save"

    def test_a_project_without_an_age_key_is_refused_rather_than_stored_in_the_clear(
        self, client, manager, stored
    ) -> None:
        with patch(
            "opi.manager.project.attachment_mutations.get_project_public_key",
            return_value=None,
        ):
            response = client.post(PROJECT_URL, headers=HEADERS, data={"attachment_id": "server-cert"}, files=_file())

        assert response.status_code == 409
        assert not manager, "nothing may be stored without a key to encrypt it with"


class TestContentOrReference:
    """The disjunction: new content, or an attachment that is already there (RC-45).

    Two fields, one choice. Before this the component upload insisted on a file, so
    coupling something that was already in the catalog meant a second endpoint -- and the
    rule that exactly one of the two is given was nowhere a caller could read it.
    """

    def test_a_reference_couples_without_uploading_anything(self, client, manager, stored) -> None:
        stored.append({"id": "server-cert", "filename": "server.pem", "content": AGE_BLOCK})

        response = client.post(
            COMPONENT_URL,
            headers=HEADERS,
            data={"reference": "server-cert", "provide-as": "file", "path": "/etc/ssl/certs/server.pem"},
        )

        assert response.status_code == 202, response.text
        # The catalog entry is untouched: a reference couples, it does not re-upload.
        assert _catalog(manager)["server-cert"]["filename"] == "server.pem"
        assert _use_on_backend(manager) == [
            {"reference": "server-cert", "provide-as": "file", "path": "/etc/ssl/certs/server.pem"}
        ]

    def test_neither_is_refused(self, client, manager) -> None:
        response = client.post(COMPONENT_URL, headers=HEADERS, data={"provide-as": "env-var", "env-name": "CERT"})
        assert response.status_code == 422
        assert not manager, "a refused request may not save"

    def test_both_is_refused(self, client, manager) -> None:
        response = client.post(
            COMPONENT_URL,
            headers=HEADERS,
            data={"reference": "server-cert", "provide-as": "file", "path": "/etc/cert.pem"},
            files=_file(),
        )
        assert response.status_code == 422
        assert not manager, "a refused request may not save"

    def test_content_still_needs_an_id_to_be_stored_under(self, client, manager) -> None:
        response = client.post(
            COMPONENT_URL, headers=HEADERS, data={"provide-as": "file", "path": "/etc/cert.pem"}, files=_file()
        )
        assert response.status_code == 422
        assert not manager, "a refused request may not save"

    def test_content_and_an_id_still_define_and_bind(self, client, manager) -> None:
        response = client.post(
            COMPONENT_URL,
            headers=HEADERS,
            data={"attachment_id": "server-cert", "provide-as": "file", "path": "/etc/cert.pem"},
            files=_file(),
        )
        assert response.status_code == 202, response.text
        assert _catalog(manager)["server-cert"]["content"] == AGE_BLOCK

    def test_on_a_put_the_path_is_the_reference_and_a_file_is_optional(
        self, client, manager, stored, coupled_to_backend
    ) -> None:
        # The route addresses one attachment, so there is no choice left to make: leaving
        # the file out rewrites the coupling and keeps the content.
        stored.append({"id": "server-cert", "filename": "server.pem", "content": AGE_BLOCK})
        coupled_to_backend.append({"reference": "server-cert", "provide-as": "file", "path": "/oud.pem"})

        response = client.put(
            f"{COMPONENT_URL}/server-cert", headers=HEADERS, data={"provide-as": "file", "path": "/etc/cert.pem"}
        )

        assert response.status_code == 202, response.text
        assert _catalog(manager)["server-cert"]["filename"] == "server.pem"
        assert _use_on_backend(manager) == [{"reference": "server-cert", "provide-as": "file", "path": "/etc/cert.pem"}]

    def test_a_reference_runs_the_shared_id_rule(self, client, manager) -> None:
        response = client.post(
            COMPONENT_URL, headers=HEADERS, data={"reference": "Server_Cert!", "provide-as": "env-var", "env-name": "C"}
        )
        assert response.status_code == 422
        assert not manager, "a refused request may not save"
