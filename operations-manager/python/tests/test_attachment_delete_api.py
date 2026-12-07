"""The attachment delete endpoint, end to end through the router (RC-52).

The catalog could be written and rewritten but never emptied: attachments piled up in the
project file with no way back. This is the verb that was missing, on the resource that was
already there -- ``DELETE`` next to the ``PUT`` on the same path.

What belongs to this layer, and is therefore what is measured here:

* the route exists on the item path and is reachable with the project's API key;
* the three answers map onto the three status codes a client can act on -- 202 gone and
  being rolled out (RC-119; it was 200 while the removal reached git and no further),
  404 never there, 409 in use;
* the 409 carries ``used_by``, because "no" without "where" makes the caller go hunting;
* the confirmation is a flag the caller sets, off by default, and it reaches the write
  layer as such -- a delete that quietly cleaned up couplings would be the exact
  half-deletion the design refuses.

The save is mocked at the write boundary; the removal itself is exercised in
tests/test_attachment_remove_manager.py.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opi.api.v2.router import v2_router
from opi.services.project_file_handler import extract_attachment_catalog

ITEM_URL = "/api/v2/projects/demo/services/attachments/attachment/server-cert"
HEADERS = {"X-API-Key": "test-key"}


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(v2_router)
    return TestClient(app)


@pytest.fixture(autouse=True)
def _authorised_project():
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
#: tests/test_attachment_upsert_manager.py.
AGE_BLOCK = "-----BEGIN AGE ENCRYPTED FILE-----\nY2lwaGVy\n-----END AGE ENCRYPTED FILE-----"


def _project_data(*, catalog: bool = True, used_by: tuple[str, ...] = (), certificate: bool = False) -> dict:
    """The stored project: the attachment in the catalog, and the components using it.

    The catalog lives in the name-as-key shape its readers address it by
    (``find_attachment_data_list``), not in the uniform ``{name, config}`` record.
    """
    services: list = (
        [{"attachments": {"data": [{"id": "server-cert", "filename": "server.pem", "content": AGE_BLOCK}]}}]
        if catalog
        else ["attachments"]
    )
    components: list = []
    for name in ("backend", "frontend"):
        component: dict = {"name": name, "type": "single", "services": ["attachments"]}
        if name in used_by:
            use = {"reference": "server-cert", "provide-as": "file", "path": f"/etc/{name}.pem"}
            component["services"] = [{"attachments": {"config": [use]}}]
        components.append(component)
    if certificate:
        services.append({"publish-on-web": {"config": {"tls": {"mode": "own-certificate", "secret": "server-cert"}}}})
    return {
        "name": "demo",
        "config": {"age-public-key": "age1publickey"},
        "services": services,
        "components": components,
        "deployments": [
            {"name": "main", "cluster": "local", "components": [{"reference": c["name"]} for c in components]}
        ],
    }


@pytest.fixture
def project() -> dict:
    """The project the write lands on; a test replaces it before its request."""
    return _project_data()


@pytest.fixture
def manager(project: dict):
    """The write boundary: the handler writes in the request and this records the result."""
    import copy

    writes: list[dict] = []

    async def _save(data: dict, _message: str, **_kw: object) -> None:
        writes.append(copy.deepcopy(data))

    instance = MagicMock()
    instance.get_contents = AsyncMock(side_effect=lambda **_kw: copy.deepcopy(project))
    instance.save_and_commit_project = AsyncMock(side_effect=_save)
    instance.close = AsyncMock()
    with (
        patch("opi.http.project_edit.ProjectManager", return_value=instance),
        patch("opi.http.project_edit.require_api_action"),
        patch("opi.manager.project.attachment_mutations.encrypt_file_to_age_block_sync", return_value=AGE_BLOCK),
    ):
        yield writes


def _catalog_ids(writes: list[dict]) -> list[str]:
    """The attachment ids the last save left in the catalog."""
    assert writes, "the route saved nothing, so this test measures nothing"
    return sorted(extract_attachment_catalog(writes[-1]))


class TestTheRouteExists:
    def test_delete_sits_next_to_the_put_on_the_same_path(self, client, manager) -> None:
        # The whole point of the shape: one resource, addressed one way, several verbs.
        assert client.delete(ITEM_URL, headers=HEADERS).status_code == 202
        assert client.put(ITEM_URL, headers=HEADERS, files={"file": ("x.pem", b"x", "text/plain")}).status_code == 202

    def test_the_api_key_is_required(self, client, manager) -> None:
        assert client.delete(ITEM_URL).status_code == 401
        assert not manager, "a refused request may not save"

    def test_a_wrong_api_key_is_refused(self, client, manager) -> None:
        assert client.delete(ITEM_URL, headers={"X-API-Key": "nope"}).status_code == 401
        assert not manager, "a refused request may not save"


class TestTheThreeAnswers:
    def test_an_attachment_nothing_uses_is_deleted(self, client, manager) -> None:
        response = client.delete(ITEM_URL, headers=HEADERS)

        assert response.status_code == 202, response.text
        assert response.json()["attachment"] == "server-cert"
        assert _catalog_ids(manager) == []

    def test_an_id_that_is_not_there_is_a_404(self, client, manager, project) -> None:
        # The catalog is idempotent about this; the route is not. Reporting success for an
        # id the project never had would tell the caller their id was right.
        project.clear()
        project.update(_project_data(catalog=False))

        response = client.delete(ITEM_URL, headers=HEADERS)

        assert response.status_code == 404
        assert "bestaat niet" in response.json()["detail"]

    def test_an_attachment_in_use_is_a_409(self, client, manager, project) -> None:
        # A conflict, not a bad request: the request was fine, the state forbids it.
        project.clear()
        project.update(_project_data(used_by=("backend",)))

        response = client.delete(ITEM_URL, headers=HEADERS)

        assert response.status_code == 409
        assert not manager, "a refused delete may not save"

    def test_the_409_names_every_place_it_is_used(self, client, manager, project) -> None:
        project.clear()
        project.update(_project_data(used_by=("backend", "frontend")))

        body = client.delete(ITEM_URL, headers=HEADERS).json()

        assert [u["component"] for u in body["used_by"]] == ["backend", "frontend"]
        assert "backend" in body["detail"]

    def test_a_project_the_save_refuses_is_reported_as_such(self, client, manager, project) -> None:
        """A removal that leaves the file invalid is a 422, not a 202 with a broken file."""
        from opi.services.project_schema import ProjectIntegrityError

        with patch(
            "opi.http.project_edit.update_project",
            new=AsyncMock(side_effect=ProjectIntegrityError("Onbekende bijlage-referentie 'server-cert'")),
        ):
            response = client.delete(ITEM_URL, headers=HEADERS)

        assert response.status_code == 422


class TestTheConfirmation:
    def test_it_is_off_unless_asked_for(self, client, manager, project) -> None:
        """The default is the refusal. A delete that cleaned up couplings without being
        told to would be exactly the silent breakage this endpoint exists to avoid."""
        project.clear()
        project.update(_project_data(used_by=("backend",)))

        assert client.delete(ITEM_URL, headers=HEADERS).status_code == 409
        assert not manager, "without the confirmation nothing is written"

    def test_setting_it_removes_the_couplings_too(self, client, manager, project) -> None:
        project.clear()
        project.update(_project_data(used_by=("backend",)))

        response = client.delete(f"{ITEM_URL}?confirm_in_use=true", headers=HEADERS)

        assert response.status_code == 202, response.text
        assert _catalog_ids(manager) == []
        backend = next(c for c in manager[-1]["components"] if c["name"] == "backend")
        assert not any("attachments" in str(entry) and "server-cert" in str(entry) for entry in backend["services"])

    def test_the_response_reports_what_was_uncoupled(self, client, manager, project) -> None:
        project.clear()
        project.update(_project_data(used_by=("backend", "frontend")))

        body = client.delete(f"{ITEM_URL}?confirm_in_use=true", headers=HEADERS).json()

        assert sorted(u["component"] for u in body["uncoupled_from"]) == ["backend", "frontend"]


class TestTheRequestCarriesNothingElse:
    def test_the_delete_takes_no_body(self, client, manager) -> None:
        """A delete says which item and nothing more. An optional file on it would be a
        body a caller could fill in and have silently ignored."""
        from opi.server import app

        spec = app.openapi()
        operation = spec["paths"]["/api/v2/projects/{project_name}/services/attachments/attachment/{attachment_id}"][
            "delete"
        ]
        assert "requestBody" not in operation

    def test_the_flag_is_documented_as_a_parameter(self, client, manager) -> None:
        from opi.server import app

        spec = app.openapi()
        operation = spec["paths"]["/api/v2/projects/{project_name}/services/attachments/attachment/{attachment_id}"][
            "delete"
        ]
        parameters = {p["name"]: p for p in operation["parameters"]}
        assert parameters["confirm_in_use"]["schema"]["default"] is False
        assert parameters["confirm_in_use"]["in"] == "query"
        assert parameters["confirm_in_use"]["description"]

    def test_the_description_explains_the_refusal_and_shows_a_delete(self, client, manager) -> None:
        """A client reads the contract off the spec, so the example on a DELETE route has
        to be a DELETE -- not the upload example the other verbs on this action carry."""
        from opi.server import app

        operation = app.openapi()["paths"][
            "/api/v2/projects/{project_name}/services/attachments/attachment/{attachment_id}"
        ]["delete"]
        description = operation["description"]

        assert "409" in description
        assert "used_by" in description
        assert "curl -X DELETE" in description

    def test_the_upload_routes_still_show_the_upload_example(self, client, manager) -> None:
        from opi.server import app

        description = app.openapi()["paths"]["/api/v2/projects/{project_name}/services/attachments/attachment"]["post"][
            "description"
        ]
        assert "curl -X POST" in description


def test_the_component_level_action_has_no_delete() -> None:
    """Deleting is about the catalog entry, and the catalog is a project-level thing.

    Removing a component's *coupling* already has an endpoint (the config DELETE); a second
    delete on the component upload path would be two ways to do one thing, and the more
    dangerous reading of the two.
    """
    from opi.server import app

    path = "/api/v2/projects/{project_name}/services/attachments/component/{component_name}/attachment/{attachment_id}"
    methods: set[str] = set()
    for route in app.routes:
        if getattr(route, "path", "") == path:
            methods |= getattr(route, "methods", set())
    assert "DELETE" not in methods
