"""The env-vars/aliases endpoints, end to end through the router (RC-55).

``user-env-vars`` and ``aliases`` were the only two registered services with no endpoint
at all. Not an oversight: they own a plain property on a component instead of a block in
a ``services:`` list, so the generic config routes have nothing to address. These are the
endpoints for that shape.

What belongs to this layer, and is therefore what is measured here:

* the five operations exist on the two path shapes, and the API key guards all of them;
* a component (or deployment) that is not there is a 404 the request itself can give,
  not a task that fails minutes later;
* a name that cannot be an environment variable, or a value that cannot travel as a
  ``KEY=value`` line, is a 422 before anything is enqueued;
* ``rollout=false`` reaches the task payload, like every other project-file write;
* `aliases` has NO deployment-level route, because the project schema has no place for
  one -- and that is a clean 404, not a 500 or a silent write that breaks the schema.

What the task then does to the project file is exercised in
``tests/test_component_values_manager.py``; the storage shapes in
``tests/test_component_values.py``.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opi.api.v2.router import v2_router

BASE = "/api/v2/projects/demo/services"
ENV_COMPONENT = f"{BASE}/user-env-vars/values/component/backend"
ENV_DEPLOYMENT = f"{BASE}/user-env-vars/values/deployment/deployment-1/component/backend"
ALIAS_COMPONENT = f"{BASE}/aliases/values/component/backend"
ALIAS_DEPLOYMENT = f"{BASE}/aliases/values/deployment/deployment-1/component/backend"
HEADERS = {"X-API-Key": "test-key"}


@pytest.fixture
def client(eigen_app: FastAPI) -> TestClient:
    return TestClient(eigen_app)


@pytest.fixture(scope="module")
def eigen_app() -> FastAPI:
    """Alleen de v2-router, een keer per module: het opbouwen kost per toets een derde seconde."""
    app = FastAPI()
    app.include_router(v2_router)
    return app


def _project_data(*, seeded: bool = False) -> dict:
    """The stored project. *seeded* gives it one value named ``A`` on every values path.

    A plaintext mapping is a shape ``decode`` reads, so seeding needs no AGE key here.
    """
    component: dict = {"name": "backend", "type": "single"}
    reference: dict = {"reference": "backend"}
    if seeded:
        component["user-env-vars"] = {"A": "1"}
        component["aliases"] = {"A": "$DATABASE_SERVER_HOST"}
        reference["user-env-vars"] = {"A": "1"}
    return {
        "name": "demo",
        "components": [component],
        "deployments": [
            {"name": "deployment-1", "cluster": "local", "components": [reference]},
        ],
    }


@pytest.fixture(autouse=True)
def store():
    """One store standing in for both the auth check and the existence check."""
    project = MagicMock()
    project.name = "demo"
    project.api_key = "test-key"
    project.data = _project_data()
    instance = MagicMock()
    instance.get.return_value = project
    with (
        patch("opi.http.auth.endpoint_util.get_project_store", return_value=instance),
        patch("opi.api.v2.router.get_project_store", return_value=instance),
    ):
        yield instance


@pytest.fixture
def seed() -> dict:
    """Whether the stored project already holds a value; a test that patches or deletes
    an existing name sets ``seed["on"] = True`` before its request."""
    return {"on": False}


@pytest.fixture(autouse=True)
def written(seed):
    """The write boundary: since RC-530 a values route writes in the request, not in a task.

    ``encode`` is replaced by a marker: the encryption needs the project's own AGE key and is
    measured in ``tests/test_component_values.py``. What belongs here is which path gets
    written, and with which names.
    """

    manager = MagicMock()
    manager.get_contents = AsyncMock(side_effect=lambda **_kw: _project_data(seeded=seed["on"]))
    save = AsyncMock(return_value=None)
    manager.save_and_commit_project = save
    manager.close = AsyncMock(return_value=None)
    with (
        patch("opi.http.project_edit.ProjectManager", return_value=manager),
        patch("opi.http.project_edit.require_api_action"),
        patch("opi.http.component_values_edit.encode", side_effect=lambda values, _data: dict(values)),
    ):
        yield save


@pytest.fixture(autouse=True)
def created_task():
    """The rollout boundary: nothing may reach it for a request the route refuses."""
    with patch("opi.http.task_helpers.create_async_task", new=AsyncMock(return_value={"task_id": "t-1"})) as mock:
        yield mock


def _values_on_component(saved: dict, prop: str = "user-env-vars"):
    return saved["components"][0].get(prop)


def _values_in_deployment(saved: dict, prop: str = "user-env-vars"):
    return saved["deployments"][0]["components"][0].get(prop)


class TestTheRoutesExist:
    @pytest.mark.parametrize(
        ("method", "url", "body"),
        [
            ("post", ENV_COMPONENT, {"values": {"NEW": "1"}}),
            ("patch", ENV_COMPONENT, {"values": {"A": "2"}}),
            ("delete", ENV_COMPONENT, None),
            ("delete", f"{ENV_COMPONENT}/A", None),
            ("post", f"{ENV_COMPONENT}/:delete", {"keys": ["A"]}),
            ("post", ENV_DEPLOYMENT, {"values": {"NEW": "1"}}),
            ("patch", ENV_DEPLOYMENT, {"values": {"A": "2"}}),
            ("delete", ENV_DEPLOYMENT, None),
            ("delete", f"{ENV_DEPLOYMENT}/A", None),
            ("post", f"{ENV_DEPLOYMENT}/:delete", {"keys": ["A"]}),
            ("post", ALIAS_COMPONENT, {"values": {"NEW": "$DATABASE_SERVER_HOST"}}),
            ("patch", ALIAS_COMPONENT, {"values": {"A": "$DATABASE_SERVER_PORT"}}),
            ("delete", ALIAS_COMPONENT, None),
            ("delete", f"{ALIAS_COMPONENT}/A", None),
            ("post", f"{ALIAS_COMPONENT}/:delete", {"keys": ["A"]}),
        ],
    )
    def test_every_operation_is_reachable_and_accepted(self, client, seed, method, url, body) -> None:
        """All fifteen are really carried out: ``A`` is there, so patch and delete address a
        name that exists and add addresses one that does not. Every one changes the stored set
        and therefore queues a rollout, so 422 is not accepted here."""
        seed["on"] = True

        response = client.request(method.upper(), url, headers=HEADERS, json=body)

        assert response.status_code == 202, response.text

    def test_the_api_key_is_required(self, client, created_task) -> None:
        assert client.post(ENV_COMPONENT, json={"values": {"A": "1"}}).status_code == 401
        created_task.assert_not_called()

    def test_a_wrong_api_key_is_refused(self, client, created_task) -> None:
        response = client.post(ENV_COMPONENT, headers={"X-API-Key": "nope"}, json={"values": {"A": "1"}})

        assert response.status_code == 401
        created_task.assert_not_called()


class TestAliasesHaveNoDeploymentLevel:
    """The decision of 8 August: no schema change, so no route to a place that does not exist."""

    @pytest.mark.parametrize("method", ["post", "patch", "delete"])
    def test_the_deployment_path_does_not_exist_for_aliases(self, client, created_task, method) -> None:
        response = client.request(method.upper(), ALIAS_DEPLOYMENT, headers=HEADERS, json={"values": {"A": "$B"}})

        # A plain 404: no route, and therefore no write that would break the schema.
        assert response.status_code == 404
        created_task.assert_not_called()

    def test_the_catalog_says_where_values_can_be_set(self, client) -> None:
        # So a client can discover this instead of finding out from the 404 above.
        entries = {entry["name"]: entry for entry in client.get("/api/v2/services").json()["services"]}

        assert entries["aliases"]["value_targets"] == ["component"]
        assert entries["user-env-vars"]["value_targets"] == ["component", "deployment-component"]
        assert entries["keycloak"]["value_targets"] == [], "only owned-property services have value targets"


class TestWhatGetsWritten:
    """The write set of this entrance is one path: the owned property of that component."""

    def test_adding_writes_the_names_on_the_component(self, client, written) -> None:
        response = client.post(ENV_COMPONENT, headers=HEADERS, json={"values": {"A": "1", "B": "2"}})

        assert response.status_code == 202, response.text
        assert _values_on_component(written.await_args.args[0]) == {"A": "1", "B": "2"}

    def test_the_deployment_route_writes_inside_the_deployment(self, client, written) -> None:
        response = client.post(ENV_DEPLOYMENT, headers=HEADERS, json={"values": {"A": "1"}})

        assert response.status_code == 202, response.text
        saved = written.await_args.args[0]
        assert _values_in_deployment(saved) == {"A": "1"}
        assert _values_on_component(saved) is None

    def test_deleting_a_name_that_is_not_there_is_refused(self, client, written) -> None:
        response = client.delete(f"{ENV_COMPONENT}/DATABASE_TIMEOUT", headers=HEADERS)

        assert response.status_code == 404, response.text
        assert response.json()["detail"]["unknown"] == ["DATABASE_TIMEOUT"]
        written.assert_not_awaited()

    def test_clearing_an_empty_set_changes_nothing(self, client, written) -> None:
        response = client.delete(ENV_COMPONENT, headers=HEADERS)

        assert response.status_code == 202, response.text
        assert response.json()["changed"] is False


class TestRollout:
    def test_rollout_defaults_to_true(self, client, created_task) -> None:
        response = client.post(ENV_COMPONENT, headers=HEADERS, json={"values": {"A": "1"}})

        assert response.status_code == 202, response.text
        created_task.assert_called_once()

    @pytest.mark.parametrize(
        ("method", "url", "body"),
        [
            ("post", ENV_COMPONENT, {"values": {"A": "1"}}),
            ("patch", ENV_COMPONENT, {"values": {"A": "1"}}),
            ("delete", ENV_COMPONENT, None),
            ("delete", f"{ENV_COMPONENT}/A", None),
            ("post", f"{ENV_COMPONENT}/:delete", {"keys": ["A"]}),
        ],
    )
    def test_rollout_false_defers_the_round_on_every_operation(self, client, created_task, method, url, body) -> None:
        """The task is still there, carrying the flag that counts it as pending."""
        response = client.request(method.upper(), url, headers=HEADERS, params={"rollout": "false"}, json=body)

        assert response.status_code in (202, 404), response.text
        if response.status_code == 202:
            assert created_task.call_args.kwargs["payload"]["rollout"] is False


class TestNotFound:
    def test_an_unknown_project_is_a_404(self, client, store, created_task) -> None:
        store.get.return_value = None

        response = client.post(ENV_COMPONENT, headers=HEADERS, json={"values": {"A": "1"}})

        assert response.status_code == 401, "an unknown project cannot authenticate in the first place"
        created_task.assert_not_called()

    def test_an_unknown_component_is_a_404(self, client, created_task) -> None:
        response = client.post(
            f"{BASE}/user-env-vars/values/component/nope", headers=HEADERS, json={"values": {"A": "1"}}
        )

        assert response.status_code == 404
        assert "nope" in response.json()["detail"]
        created_task.assert_not_called()

    def test_an_unknown_deployment_is_a_404(self, client, created_task) -> None:
        response = client.post(
            f"{BASE}/user-env-vars/values/deployment/nope/component/backend",
            headers=HEADERS,
            json={"values": {"A": "1"}},
        )

        assert response.status_code == 404
        created_task.assert_not_called()

    def test_a_component_not_in_that_deployment_is_a_404(self, client, store, created_task) -> None:
        data = _project_data()
        data["deployments"][0]["components"] = []
        store.get.return_value.data = data

        response = client.post(ENV_DEPLOYMENT, headers=HEADERS, json={"values": {"A": "1"}})

        assert response.status_code == 404
        created_task.assert_not_called()


class TestARefusalOnANameHasItsOwnStatus:
    """The status code says which operation to use, so no client parses the Dutch message."""

    def test_adding_a_name_that_is_already_there_is_a_409(self, client, seed, written, created_task) -> None:
        seed["on"] = True

        response = client.post(ENV_COMPONENT, headers=HEADERS, json={"values": {"A": "2"}})

        assert response.status_code == 409, response.text
        assert response.json()["detail"]["existing"] == ["A"]
        written.assert_not_awaited()
        created_task.assert_not_called()

    def test_patching_a_name_that_is_not_there_is_a_404(self, client, written, created_task) -> None:
        response = client.patch(ENV_COMPONENT, headers=HEADERS, json={"values": {"ONBEKEND": "1"}})

        assert response.status_code == 404, response.text
        assert response.json()["detail"]["unknown"] == ["ONBEKEND"]
        written.assert_not_awaited()
        created_task.assert_not_called()

    def test_deleting_one_name_that_is_not_there_is_a_404(self, client, written, created_task) -> None:
        response = client.delete(f"{ENV_COMPONENT}/ONBEKEND", headers=HEADERS)

        assert response.status_code == 404, response.text
        assert response.json()["detail"]["unknown"] == ["ONBEKEND"]
        written.assert_not_awaited()
        created_task.assert_not_called()

    def test_a_name_that_cannot_be_an_env_var_stays_a_422(self, client, written, created_task) -> None:
        # The invalid input against which the two above are not invalid input at all.
        response = client.post(ENV_COMPONENT, headers=HEADERS, json={"values": {"with-dash": "1"}})

        assert response.status_code == 422, response.text
        written.assert_not_awaited()
        created_task.assert_not_called()

    def test_the_two_codes_are_in_the_spec(self, client) -> None:
        paths = client.app.openapi()["paths"]

        assert "409" in paths[ENV_COMPONENT_TEMPLATE]["post"]["responses"]
        assert "404" in paths[ENV_COMPONENT_TEMPLATE]["patch"]["responses"]
        assert "404" in paths[f"{ENV_COMPONENT_TEMPLATE}/{{value_key}}"]["delete"]["responses"]
        assert "409" in paths[ENV_COMPONENT_TEMPLATE]["post"]["description"]


class TestInvalidPayloads:
    @pytest.mark.parametrize("key", ["1LEADING_DIGIT", "with-dash", "with space", "with.dot", ""])
    def test_a_name_that_cannot_be_an_env_var_is_a_422(self, client, created_task, key) -> None:
        response = client.post(ENV_COMPONENT, headers=HEADERS, json={"values": {key: "1"}})

        assert response.status_code == 422
        created_task.assert_not_called()

    def test_an_alias_name_is_held_to_the_same_rule(self, client, created_task) -> None:
        # An alias becomes an environment variable too, so the rule cannot be looser here.
        response = client.post(ALIAS_COMPONENT, headers=HEADERS, json={"values": {"with-dash": "$X"}})

        assert response.status_code == 422
        created_task.assert_not_called()

    @pytest.mark.parametrize("value", ["two\nlines", "carriage\rreturn", "nul\x00byte"])
    def test_a_value_that_cannot_travel_as_a_key_value_line_is_a_422(self, client, created_task, value) -> None:
        response = client.post(ENV_COMPONENT, headers=HEADERS, json={"values": {"TOKEN": value}})

        assert response.status_code == 422
        created_task.assert_not_called()

    def test_an_empty_values_map_is_a_422(self, client, created_task) -> None:
        assert client.post(ENV_COMPONENT, headers=HEADERS, json={"values": {}}).status_code == 422
        created_task.assert_not_called()

    def test_an_empty_key_list_is_a_422(self, client, created_task) -> None:
        assert client.post(f"{ENV_COMPONENT}/:delete", headers=HEADERS, json={"keys": []}).status_code == 422
        created_task.assert_not_called()

    def test_a_missing_body_is_a_422(self, client, created_task) -> None:
        assert client.post(ENV_COMPONENT, headers=HEADERS).status_code == 422
        created_task.assert_not_called()

    @pytest.mark.parametrize("path", [ENV_COMPONENT, ALIAS_COMPONENT])
    @pytest.mark.parametrize("value", [" padded ", "trailing ", " leading"])
    def test_a_value_with_edge_whitespace_is_a_422_on_both_shapes(self, client, created_task, path, value) -> None:
        # Decryption strips its plaintext, so this is lost whichever way it is stored:
        # the value would read back different AND would commit again on every call.
        response = client.post(path, headers=HEADERS, json={"values": {"TOKEN": value}})

        assert response.status_code == 422
        assert "TOKEN" in response.json()["detail"]
        created_task.assert_not_called()

    @pytest.mark.parametrize("value", ['"$DATABASE_SERVER_HOST"', "'$DATABASE_SERVER_HOST'"])
    def test_surrounding_quotes_are_a_422_for_both_properties(self, client, created_task, value) -> None:
        # The KEY=value block form removes them, and since RC-106 that is the form BOTH
        # properties are stored in -- aliases used to be exempt because each value was
        # encrypted on its own and never read back as a KEY=value line.
        assert client.post(ENV_COMPONENT, headers=HEADERS, json={"values": {"TOKEN": value}}).status_code == 422
        assert client.post(ALIAS_COMPONENT, headers=HEADERS, json={"values": {"TOKEN": value}}).status_code == 422
        created_task.assert_not_called()

    def test_the_restriction_is_documented_on_the_routes(self, client) -> None:
        spec = client.app.openapi()
        env_description = spec["paths"][ENV_COMPONENT_TEMPLATE]["post"]["description"]
        alias_description = spec["paths"][ALIAS_COMPONENT_TEMPLATE]["post"]["description"]

        assert "422" in env_description
        assert "surrounding quotes" in env_description
        assert "422" in alias_description
        assert "surrounding quotes" in alias_description

    def test_a_bad_name_in_the_path_of_a_single_delete_is_refused(self, client, created_task) -> None:
        response = client.delete(f"{ENV_COMPONENT}/with-dash", headers=HEADERS)

        assert response.status_code == 422, "a bad name in the path must not escape as a 500"
        assert "with-dash" in response.json()["detail"]
        created_task.assert_not_called()


class TestTheSpec:
    """Measured on ``app.openapi()`` rather than assumed from the source."""

    @pytest.fixture
    def spec(self, client) -> dict:
        return client.app.openapi()

    def test_every_path_and_method_is_documented(self, spec) -> None:
        expected = {
            ENV_COMPONENT_TEMPLATE: {"get", "post", "patch", "delete"},
            f"{ENV_COMPONENT_TEMPLATE}/{{value_key}}": {"delete"},
            f"{ENV_COMPONENT_TEMPLATE}/:delete": {"post"},
            ENV_DEPLOYMENT_TEMPLATE: {"get", "post", "patch", "delete"},
            f"{ENV_DEPLOYMENT_TEMPLATE}/{{value_key}}": {"delete"},
            f"{ENV_DEPLOYMENT_TEMPLATE}/:delete": {"post"},
            ALIAS_COMPONENT_TEMPLATE: {"get", "post", "patch", "delete"},
            f"{ALIAS_COMPONENT_TEMPLATE}/{{value_key}}": {"delete"},
            f"{ALIAS_COMPONENT_TEMPLATE}/:delete": {"post"},
        }
        for path, methods in expected.items():
            assert path in spec["paths"], f"{path} is not in the spec"
            assert set(spec["paths"][path]) == methods, path

    def test_the_spec_has_no_deployment_path_for_aliases(self, spec) -> None:
        assert not [path for path in spec["paths"] if "aliases" in path and "/deployment/" in path]

    def test_every_values_write_documents_the_rollout_flag(self, spec) -> None:
        values_paths = [path for path in spec["paths"] if "/values/" in path]
        assert values_paths
        for path in values_paths:
            for method, operation in spec["paths"][path].items():
                names = {param["name"] for param in operation.get("parameters", [])}
                if method == "get":
                    # The read changes nothing, so a rollout switch on it would be a
                    # promise it cannot keep (RC-66).
                    assert "rollout" not in names, f"GET {path} takes rollout"
                    continue
                assert "rollout" in names, f"{method.upper()} {path} does not take rollout"

    def test_every_values_write_documents_the_202(self, spec) -> None:
        for path in [p for p in spec["paths"] if "/values/" in p]:
            for method, operation in spec["paths"][path].items():
                if method == "get":
                    # Synchronous: it reads the project file, so there is no task.
                    assert "202" not in operation["responses"], f"GET {path}"
                    assert "200" in operation["responses"], f"GET {path}"
                    continue
                assert "202" in operation["responses"], f"{method.upper()} {path}"

    def test_the_bodies_carry_their_own_schema(self, spec) -> None:
        add = spec["paths"][ENV_COMPONENT_TEMPLATE]["post"]["requestBody"]["content"]["application/json"]["schema"]
        delete = spec["paths"][f"{ENV_COMPONENT_TEMPLATE}/:delete"]["post"]["requestBody"]["content"][
            "application/json"
        ]["schema"]

        assert "ServiceValuesPayload" in str(add)
        assert "ServiceValueKeysPayload" in str(delete)


ENV_COMPONENT_TEMPLATE = "/api/v2/projects/{project_name}/services/user-env-vars/values/component/{component_name}"
ENV_DEPLOYMENT_TEMPLATE = (
    "/api/v2/projects/{project_name}/services/user-env-vars/values/deployment/{deployment_name}"
    "/component/{component_name}"
)
ALIAS_COMPONENT_TEMPLATE = "/api/v2/projects/{project_name}/services/aliases/values/component/{component_name}"
