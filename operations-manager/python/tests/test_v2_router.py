"""
Tests for V2 async API endpoints.

All V2 endpoints should:
- Return 202 Accepted with task_id, task_type, poll_url
- Include Location header pointing to /api/tasks/{task_id}
- Require valid X-API-Key for protected endpoints
- Validate input (project names, deployment names)
- Not block / wait for task completion
"""

from __future__ import annotations

import copy
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from opi.services.project_service import ProjectSummary, ProjectUser
from opi.services.project_store import GitProjectStore
from opi.services.services import service_entry_config, service_entry_name

if TYPE_CHECKING:
    from collections.abc import Iterator

    from fastapi import FastAPI

SAMPLE_TASK_ID = "550e8400-e29b-41d4-a716-446655440000"
API_KEY = "test-api-key-12345"


def _test_project_data() -> dict[str, Any]:
    """The project file behind ``test-project``: the components and deployments the
    config-write routes here address, so their existence check passes."""
    return {
        "name": "test-project",
        # A create fills cluster, namespace and repository in from the project, and refuses
        # to guess when there is more than one of either.
        "clusters": ["local"],
        "repositories": [{"name": "main-repo"}],
        # attachments cannot be selected on a project by assumption, so a component-layer
        # write for it is refused until the project itself carries the service. The keycloak
        # entry carries the platform's own ``realms``, the field the incident below destroyed.
        "services": [
            "attachments",
            # The image routes below link a component to a registry, and a name that is not
            # in the project is refused.
            {"name": "image-registries", "config": {"registries": [{"name": "my-registry", "upstream": "ghcr.io"}]}},
            {
                "name": "keycloak",
                "config": {
                    "template": "algoritmeregister",
                    "realms": [
                        {
                            "host": "https://keycloak.example",
                            "realm": "test-project",
                            "username": "admin",
                            "password": "base64+age:Y2lwaGVydGV4dA==",
                        }
                    ],
                },
            },
        ],
        "components": [
            {"name": "backend", "type": "single"},
            {"name": "api", "type": "single"},
            {"name": "web", "type": "single"},
        ],
        "deployments": [
            {
                "name": "main",
                "cluster": "local",
                "components": [{"reference": "backend"}, {"reference": "api"}, {"reference": "web"}],
            },
            {"name": "staging", "cluster": "local", "components": [{"reference": "web"}]},
            {"name": "production", "cluster": "local", "components": [{"reference": "web"}]},
        ],
    }


def _make_task(
    *,
    task_id: str = SAMPLE_TASK_ID,
    task_type: str = "upsert_deployment",
    status: str = "pending",
) -> dict[str, Any]:
    """Build a minimal task dict as returned by the mock task service."""
    return {
        "task_id": task_id,
        "task_type": task_type,
        "status": status,
    }


@pytest.fixture
def mock_task_service() -> AsyncMock:
    """Provide a fully-mocked async task service."""
    service = AsyncMock()
    service.create_task.return_value = _make_task()
    service.get_task.return_value = None
    return service


@pytest.fixture
def mock_auth_project_service() -> Any:
    """Mock project service for API key authentication.

    Patches endpoint_util (for V2 endpoint auth), task_router (for task polling auth)
    and the V2 router itself, since they import get_project_store separately. The
    project carries ``data``: the config-write routes read it to answer "is this
    deployment/component there at all" before they enqueue, so a store without it
    turns every write here into a 404.
    """
    mock_service = MagicMock(spec=GitProjectStore)
    test_project = ProjectSummary(
        name="test-project",
        api_key=API_KEY,
        filename="test-project.yaml",
        users=[ProjectUser(email="user@example.com", role="Developer")],
        data=_test_project_data(),
    )

    def get_project(name: str) -> ProjectSummary | None:
        if name == "test-project":
            return test_project
        return None

    mock_service.get = get_project

    with (
        patch("opi.http.auth.endpoint_util.get_project_store", return_value=mock_service),
        patch("opi.api.task_router.get_project_store", return_value=mock_service),
        patch("opi.api.v2.router.get_project_store", return_value=mock_service),
        # The removal guard (RC-484) reads the store from its own module.
        patch("opi.http.task_helpers.get_project_store", return_value=mock_service),
    ):
        yield mock_service


@pytest.fixture(autouse=True)
def saved() -> Iterator[list[dict[str, Any]]]:
    """The write boundary: since RC-530 a project-file route writes in the request itself.

    Yields the project as each save offered it, so a test can read what really landed
    instead of what a task payload said. Without this the route reaches the real git clone.
    """
    writes: list[dict[str, Any]] = []

    async def _save(data: dict[str, Any], _message: str, **_kw: Any) -> None:
        writes.append(copy.deepcopy(data))

    manager = MagicMock()
    manager.get_contents = AsyncMock(side_effect=lambda **_kw: _test_project_data())
    manager.save_and_commit_project = AsyncMock(side_effect=_save)
    manager.close = AsyncMock(return_value=None)
    with (
        patch("opi.http.project_edit.ProjectManager", return_value=manager),
        patch("opi.http.project_edit.require_api_action"),
    ):
        yield writes


def _last_save(writes: list[dict[str, Any]]) -> dict[str, Any]:
    assert writes, "the route saved nothing, so this test measures nothing"
    return writes[-1]


def _written_config(writes: list[dict[str, Any]], service_name: str, *, component: str | None = None) -> Any:
    """The config of *service_name* as the last save left it, on the project or a component."""
    saved = _last_save(writes)
    if component is None:
        entries = saved.get("services") or []
    else:
        entries = next(c for c in saved["components"] if c["name"] == component).get("services") or []
    entry = next(e for e in entries if service_entry_name(e) == service_name)
    return service_entry_config(entry)


@pytest.fixture(scope="module")
def v2_app() -> FastAPI:
    """Build the app once for this module: `create_app` costs half a second per call.

    The per-test mocks hang off the app state and off module-level patches, not off the
    app itself, so one app is enough for the whole module.
    """
    from opi.server import create_app

    return create_app()


@pytest.fixture
def v2_client(
    mock_settings: Any,
    mock_task_service: AsyncMock,
    mock_auth_project_service: Any,
    v2_app: FastAPI,
) -> TestClient:
    """Create a TestClient with task_service on app state for V2 testing."""
    v2_app.state.task_service = mock_task_service
    return TestClient(v2_app)


def _assert_rollout_accepted(response: Any) -> dict:
    """Assert the answer of a route that writes inline and queues only the rollout."""
    return _assert_accepted(response, "rollout_project")


def _assert_accepted(response: Any, expected_task_type: str) -> dict:
    """Assert a 202 Accepted response with standard fields."""
    assert response.status_code == 202, f"Expected 202, got {response.status_code}: {response.text}"
    data = response.json()
    assert data["status"] == "accepted"
    assert data["task_id"] == SAMPLE_TASK_ID
    assert data["task_type"] == expected_task_type
    assert data["poll_url"] == f"/api/tasks/{SAMPLE_TASK_ID}"
    assert response.headers.get("location") == f"/api/tasks/{SAMPLE_TASK_ID}"
    return data


# ---------------------------------------------------------------------------
# V2 Upsert Deployment
# ---------------------------------------------------------------------------


class TestV2ComponentPorts:
    """V2 multi-port: add forwards ports[], and PATCH is async and forwards ports[]."""

    def test_add_writes_every_port(self, v2_client: TestClient, saved: list[dict[str, Any]]) -> None:
        v2_client.post(
            "/api/v2/projects/test-project/components",
            headers={"X-API-Key": API_KEY},
            json={
                "name": "mgr",
                "image": "example.com/mgr:v1",
                "ports": [8443, 9443, 9444],
                "deployment_names": ["main"],
            },
        )

        written = next(c for c in _last_save(saved)["components"] if c["name"] == "mgr")
        assert written["ports"]["inbound"] == [8443, 9443, 9444]

    def test_patch_returns_202_and_writes_every_port(self, v2_client: TestClient, saved: list[dict[str, Any]]) -> None:
        response = v2_client.patch(
            "/api/v2/projects/test-project/components/backend",
            headers={"X-API-Key": API_KEY},
            json={"ports": [8443, 9443, 9444]},
        )

        _assert_rollout_accepted(response)
        written = next(c for c in _last_save(saved)["components"] if c["name"] == "backend")
        assert written["ports"]["inbound"] == [8443, 9443, 9444]

    def test_patch_adds_and_removes_the_named_services(
        self, v2_client: TestClient, saved: list[dict[str, Any]]
    ) -> None:
        response = v2_client.patch(
            "/api/v2/projects/test-project/components/backend",
            headers={"X-API-Key": API_KEY},
            json={"add_services": ["redis"], "remove_services": ["attachments"]},
        )

        _assert_rollout_accepted(response)
        written = next(c for c in _last_save(saved)["components"] if c["name"] == "backend")
        names = [service_entry_name(entry) for entry in written.get("services") or []]
        assert "redis" in names
        assert "attachments" not in names

    def test_add_writes_the_description(self, v2_client: TestClient, saved: list[dict[str, Any]]) -> None:
        v2_client.post(
            "/api/v2/projects/test-project/components",
            headers={"X-API-Key": API_KEY},
            json={
                "name": "mgr",
                "image": "example.com/mgr:v1",
                "description": "Wat dit component doet",
                "deployment_names": ["main"],
            },
        )

        written = next(c for c in _last_save(saved)["components"] if c["name"] == "mgr")
        assert written["description"] == "Wat dit component doet"

    def test_patch_writes_the_description(self, v2_client: TestClient, saved: list[dict[str, Any]]) -> None:
        response = v2_client.patch(
            "/api/v2/projects/test-project/components/backend",
            headers={"X-API-Key": API_KEY},
            json={"description": "Nieuwe omschrijving"},
        )

        _assert_rollout_accepted(response)
        written = next(c for c in _last_save(saved)["components"] if c["name"] == "backend")
        assert written["description"] == "Nieuwe omschrijving"

    def test_patch_rejects_services_with_add_services(
        self, v2_client: TestClient, mock_task_service: AsyncMock
    ) -> None:
        response = v2_client.patch(
            "/api/v2/projects/test-project/components/mgr",
            headers={"X-API-Key": API_KEY},
            json={"services": ["redis"], "add_services": ["minio-storage"]},
        )

        assert response.status_code == 422
        mock_task_service.create_task.assert_not_called()


class TestServiceConfigPatch:
    """The PATCH sibling on list-shaped service configs (RC: vraag 18).

    Exists per (service, target) exactly when the config model is a keyed list, with a
    typed body per service; forwards operation/add/remove into the configure_service task.
    """

    def test_patch_route_only_for_keyed_list_models(self, v2_client: TestClient) -> None:
        spec = v2_client.get("/openapi.json").json()
        for service_name in ("persistent-storage", "temp-storage", "attachments"):
            path = f"/api/v2/projects/{{project_name}}/services/{service_name}/config/component/{{component_name}}"
            assert "patch" in spec["paths"][path], f"{service_name} has no PATCH on its config route"
        # keycloak's config is an object, not a keyed list: no PATCH
        assert "patch" not in spec["paths"]["/api/v2/projects/{project_name}/services/keycloak/config/project"]

    def test_patch_body_is_typed_per_service(self, v2_client: TestClient) -> None:
        spec = v2_client.get("/openapi.json").json()
        patch = spec["paths"][
            "/api/v2/projects/{project_name}/services/persistent-storage/config/component/{component_name}"
        ]["patch"]
        ref = patch["requestBody"]["content"]["application/json"]["schema"]["$ref"]
        assert ref.endswith("StorageConfigPatch")
        add_items = spec["components"]["schemas"]["StorageConfigPatch"]["properties"]["add"]["anyOf"][0]["items"]
        assert add_items["$ref"].endswith("StorageEntry")

    def test_patch_adds_and_removes_on_the_named_component(
        self, v2_client: TestClient, saved: list[dict[str, Any]]
    ) -> None:
        response = v2_client.patch(
            "/api/v2/projects/test-project/services/persistent-storage/config/component/backend",
            headers={"X-API-Key": API_KEY},
            json={"add": [{"name": "data2", "size": "1Gi", "mount-path": "/data2"}], "remove": ["data1"]},
        )

        _assert_rollout_accepted(response)
        written = _written_config(saved, "persistent-storage", component="backend")
        assert written == [{"name": "data2", "size": "1Gi", "mount-path": "/data2"}]

    def test_patch_without_add_or_remove_is_a_422(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        response = v2_client.patch(
            "/api/v2/projects/test-project/services/attachments/config/component/backend",
            headers={"X-API-Key": API_KEY},
            json={},
        )

        assert response.status_code == 422
        mock_task_service.create_task.assert_not_called()


class TestPlatformOwnedFieldsAreNotTheApiS:
    """The API can never clear and never change config data OPI sets itself.

    Regression cover for the incident: a `PUT .../services/keycloak/config/project` with
    only `{"template": "sso-only"}` replaced the whole block and took `realms` with it --
    the realm, the admin credentials and the OTP seed, AGE-encrypted and stored nowhere
    else. The project then wedged on the duplicate-admin guard in `keycloak_manager`, with
    only the git history of the project file or an administrator on the master realm left
    as a way back.

    Two halves, and both are needed. A body that LEAVES the field out must not lose it
    (proved on the mutator in tests/test_service_config_api.py). A body that CARRIES it is
    refused here rather than silently ignored -- a write that reports success while
    dropping part of the body lies about what it did.
    """

    _KEYCLOAK = "/api/v2/projects/test-project/services/keycloak/config/project"

    def test_the_incident_body_is_accepted_and_keeps_the_realms(
        self, v2_client: TestClient, saved: list[dict[str, Any]]
    ) -> None:
        """THE regression test: the exact request that destroyed a project file.

        It stays a normal, successful write -- the caller wanted to set `template` and
        that is what happens. What must never again be in the payload is `realms`, and
        `set_service_config` carries the stored one over untouched.
        """
        response = v2_client.put(self._KEYCLOAK, headers={"X-API-Key": API_KEY}, json={"template": "sso-only"})

        _assert_rollout_accepted(response)
        written = _written_config(saved, "keycloak")
        assert written["template"] == "sso-only"
        assert written["realms"] == [
            {
                "host": "https://keycloak.example",
                "realm": "test-project",
                "username": "admin",
                "password": "base64+age:Y2lwaGVydGV4dA==",
            }
        ], "the platform's own realms must survive a PUT that replaces the block"

    def test_a_body_carrying_realms_is_refused_and_nothing_is_enqueued(
        self, v2_client: TestClient, mock_task_service: AsyncMock
    ) -> None:
        response = v2_client.put(
            self._KEYCLOAK,
            headers={"X-API-Key": API_KEY},
            json={
                "template": "sso-only",
                # A shape-valid password, so the refusal is the platform-owned one and not
                # the pattern on the field (schema version 2.18).
                "realms": [
                    {
                        "host": "http://elders",
                        "realm": "x",
                        "username": "u",
                        "password": "base64+age:Y2lwaGVydGV4dA==",
                    }
                ],
            },
        )

        assert response.status_code == 422
        # The platform-owned refusal, not the pattern on the field: the password above is
        # shape-valid on purpose.
        assert "'realms'" in response.json()["detail"]
        mock_task_service.create_task.assert_not_called()

    def test_an_empty_realms_list_is_refused_too(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        """Clearing is the same forbidden act as changing, and the emptiest possible body
        is how a client would clear it."""
        response = v2_client.put(
            self._KEYCLOAK, headers={"X-API-Key": API_KEY}, json={"template": "sso-only", "realms": []}
        )

        assert response.status_code == 422
        mock_task_service.create_task.assert_not_called()

    def test_the_refusal_is_derived_from_the_registry_not_from_a_service_name(self, v2_client: TestClient) -> None:
        """The inventory of what the platform owns, so a new declaration is not a silent
        one and a disappearing one is not either.

        `publish-on-web.domains` is in here without a route to refuse it on: that service
        has no project-level config endpoint today, so the approval verdicts are not
        reachable by any generic write. The declaration is deliberate anyway -- the model
        for that layer exists, the guidance is to give a layer with a model an endpoint,
        and the day someone does, the verdict history must not be in the blast radius.
        """
        from opi.services.catalog.base import ConfigLayer
        from opi.services.registry import SERVICES

        declared = {
            service_type.value: sorted(
                {field for layer in ConfigLayer for field in service.platform_managed_fields(layer)}
            )
            for service_type, service in SERVICES.items()
            if any(service.platform_managed_fields(layer) for layer in ConfigLayer)
        }
        # De kloonstatus staat erbij sinds punt 28 van de zad-cli: ``generation`` en
        # ``revisions`` zeiden alleen in hun beschrijving dat het platform ze schrijft, en
        # proza is geen regel. Ze komen uit ``CloneState``, dus elke dienst die dat
        # meemengt staat hier, op elke laag waar dat model dienstdoet.
        assert declared == {
            # The verdict per registry on a quota above the free range, kept beside the
            # registries because a field inside a list item is not protected.
            "image-registries": ["quota-gib-approval"],
            "keycloak": ["realms"],
            "minio-storage": ["generation", "revisions"],
            # RC-502: the verdict on the size ceiling of the service, on the project layer
            # and once more per deployment. The clone state comes from the layer below.
            "persistent-storage": ["generation", "revisions", "size-approval"],
            "postgresql-database": ["generation", "revisions"],
            "publish-on-web": ["domains"],
            # RC-338: het besluit over een Redis-gebruiker zonder sleutelprefix. Zelfde
            # reden als bij send-email: een project dat zijn eigen status mag zetten
            # keurt zichzelf goed.
            "redis": ["acl-key-prefix-approval"],
            # RC-114: the approval is written by the approver flow -- a project that could
            # set its own status to approved would make the approval no approval at all.
            # RC-399 added the second verdict: a project DOES choose its sender address now,
            # but the verdict on that value is the platform's to write, not the applicant's.
            # RC-400 added a third, same shape: the verdict on a requested daily budget.
            # RC-401 took ``accounts`` out: the account's password lives in the deployment's
            # own Secret, so there is nothing of the account left in the project file. The
            # two value verdicts also exist on the DEPLOYMENT layer, which overrides them.
            "send-email": ["approval", "from-address-approval", "messages-per-day-approval"],
            "temp-storage": ["generation", "revisions", "size-approval"],
        }

        # keycloak answers "realms" at every layer because it serves one model to all of
        # them; only the project layer has a config block, and only it has routes.
        spec = v2_client.get("/openapi.json").json()
        with_a_put = {
            (name, layer.value)
            for name in declared
            for layer in ConfigLayer
            if "put" in spec["paths"].get(f"/api/v2/projects/{{project_name}}/services/{name}/config/{layer.value}", {})
        }
        # publish-on-web heeft geen PUT op projectniveau (zijn config leeft per deployment).
        # minio-storage en postgresql-database staan erbij omdat hun projectlaag die wel
        # heeft: daar zet een gebruiker zijn eigen instellingen, en de kloonstatus uit
        # CloneState reist met hetzelfde model mee. send-email hoort in datzelfde rijtje:
        # ook die draagt een platform-managed veld in een blok waar een PUT op zit, en dat
        # is precies het geval dat de weigering moet dekken.
        assert with_a_put == {
            ("image-registries", "project"),
            ("keycloak", "project"),
            ("minio-storage", "project"),
            ("postgresql-database", "project"),
            ("redis", "project"),
            ("send-email", "project"),
        }

    def test_a_service_without_platform_fields_is_unaffected(
        self, v2_client: TestClient, saved: list[dict[str, Any]]
    ) -> None:
        response = v2_client.put(
            "/api/v2/projects/test-project/services/sleep-mode/config/project",
            headers={"X-API-Key": API_KEY},
            json={"enabled": True, "match": ["acc-*"]},
        )

        _assert_rollout_accepted(response)
        assert _written_config(saved, "sleep-mode") == {"enabled": True, "match": ["acc-*"]}

    def test_the_read_leaves_the_platform_fields_out(self, v2_client: TestClient) -> None:
        """So refusing can never punish a read-modify-write client: it is never handed
        the value it would be refused for sending back."""
        from unittest.mock import MagicMock, patch

        project = MagicMock()
        project.data = {
            "name": "test-project",
            "services": [
                {
                    "name": "keycloak",
                    "config": {
                        "template": "sso-only",
                        "realms": [{"host": "h", "realm": "r", "username": "u", "password": "AGE-VERSLEUTELD"}],
                    },
                }
            ],
            "components": [],
            "deployments": [],
        }
        store = MagicMock()
        store.get.return_value = project

        with patch("opi.api.v2.router.get_project_store", return_value=store):
            response = v2_client.get(
                "/api/v2/projects/test-project/services/keycloak/config", headers={"X-API-Key": API_KEY}
            )

        assert response.status_code == 200
        config = response.json()["configurations"][0]["config"]
        assert config == {"template": "sso-only"}
        assert "realms" not in config

    def test_no_patch_route_is_generated_for_a_platform_owned_list(self, v2_client: TestClient) -> None:
        """add/remove is a change like any other, so a list OPI owns gets no PATCH."""
        spec = v2_client.get("/openapi.json").json()
        assert "/api/v2/projects/{project_name}/services/keycloak/config/project/realms" not in spec["paths"]

    def test_the_spec_marks_the_field_so_a_client_can_see_it(self, v2_client: TestClient) -> None:
        spec = v2_client.get("/openapi.json").json()
        realms = spec["components"]["schemas"]["KeycloakConfig"]["properties"]["realms"]
        assert realms["x-platform-managed"] is True


#: One valid body per service whose config IS a list, for the PUT, and one entry to add
#: for the PATCH. Kept beside the tests that use it because the bodies genuinely differ
#: per service; ``test_every_list_shaped_service_is_covered_here`` pins that this map is
#: the complete set, so a new list-shaped service cannot slip past this cover unnoticed.
LIST_SHAPED_CONFIGS: dict[str, dict[str, Any]] = {
    "persistent-storage": {
        "put": [{"name": "data", "size": "1Gi", "mount-path": "/data"}],
        "add": [{"name": "extra", "size": "500Mi", "mount-path": "/extra"}],
    },
    "temp-storage": {
        "put": [{"name": "scratch", "size": "1Gi", "mount-path": "/scratch"}],
        "add": [{"name": "cache", "size": "500Mi", "mount-path": "/cache"}],
    },
    "attachments": {
        "put": [{"reference": "cert", "provide-as": "file", "path": "/etc/ssl/cert.pem"}],
        "add": [{"reference": "key", "provide-as": "env-var", "env-name": "KEY"}],
    },
}


class TestListShapedConfigWrites:
    """A config that IS a list is written through the generated PUT like any other.

    Regression cover for the reported storing. `PUT
    .../services/persistent-storage/config/component/api` with exactly the documented body
    -- `[{"name": "data", "size": "1Gi", "mount-path": "/data"}]` -- answered 500 while the
    PATCH beside it, same entry and same moment, answered 200. That pair is the fingerprint:
    the two routes share everything except the check that broke.

    `_refuse_platform_managed` (ba6f15d1) does `managed & config.keys()` on the dumped body.
    For `persistent-storage`, `temp-storage` and `attachments` the config model is a
    `RootModel[list[...]]`, so the body dumps to a LIST and `.keys()` raised
    `AttributeError` -- a 500 on a documented endpoint, thrown by a check that has nothing
    to say about a list: a list has no named top-level fields, so the platform can own none
    of them. The read side of that same commit guarded on `isinstance(config, dict)` from
    the start; the write side did not, and no test wrote a list-shaped config through a
    route, so nothing caught it.

    Both component states are asserted at the mutator instead (a component that already has
    the service and one that does not, in tests/test_service_config_api.py); what is measured
    here is the write the route performs on a component that does not have the service yet.
    """

    @pytest.mark.parametrize("service_name", sorted(LIST_SHAPED_CONFIGS))
    def test_put_a_list_config_is_accepted(self, service_name: str, v2_client: TestClient) -> None:
        response = v2_client.put(
            f"/api/v2/projects/test-project/services/{service_name}/config/component/api",
            headers={"X-API-Key": API_KEY},
            json=LIST_SHAPED_CONFIGS[service_name]["put"],
        )

        _assert_rollout_accepted(response)

    @pytest.mark.parametrize("service_name", sorted(LIST_SHAPED_CONFIGS))
    def test_put_writes_the_whole_list_verbatim(
        self, service_name: str, v2_client: TestClient, saved: list[dict[str, Any]]
    ) -> None:
        """The PUT promises to replace the block with the list it was sent, so the list has
        to land as it was sent: same entries, same order, same on-disk keys."""
        sent = LIST_SHAPED_CONFIGS[service_name]["put"]

        v2_client.put(
            f"/api/v2/projects/test-project/services/{service_name}/config/component/api",
            headers={"X-API-Key": API_KEY},
            json=sent,
        )

        assert _written_config(saved, service_name, component="api") == sent

    @pytest.mark.parametrize("service_name", sorted(LIST_SHAPED_CONFIGS))
    def test_patch_a_list_config_keeps_working(
        self, service_name: str, v2_client: TestClient, saved: list[dict[str, Any]]
    ) -> None:
        """The half that never broke, asserted next to the half that did: the reporter's
        workaround must keep working after the fix."""
        response = v2_client.patch(
            f"/api/v2/projects/test-project/services/{service_name}/config/component/api",
            headers={"X-API-Key": API_KEY},
            json={"add": LIST_SHAPED_CONFIGS[service_name]["add"]},
        )

        _assert_rollout_accepted(response)
        assert _written_config(saved, service_name, component="api") == LIST_SHAPED_CONFIGS[service_name]["add"]

    def test_every_list_shaped_service_is_covered_here(self) -> None:
        """Read from the registry, so a service that starts keeping its config in a list
        joins this cover by existing instead of by someone remembering."""
        from opi.services.catalog.base import ConfigLayer
        from opi.services.config_lists import list_item_type
        from opi.services.registry import SERVICES
        from pydantic import RootModel

        list_shaped = set()
        for service_type, service in SERVICES.items():
            for layer in ConfigLayer:
                model = service.config_model_for(layer)
                if not (isinstance(model, type) and issubclass(model, RootModel)):
                    continue
                if list_item_type(model.model_fields["root"].annotation) is not None:
                    list_shaped.add(service_type.value)

        assert list_shaped == set(LIST_SHAPED_CONFIGS)

    def test_the_platform_check_has_nothing_to_say_about_a_list(self) -> None:
        """The guard itself, at the unit: a list carries no named field to own, so the
        check returns instead of reaching for keys that a list does not have."""
        from opi.api.v2.router import _refuse_platform_managed

        _refuse_platform_managed("persistent-storage", [{"name": "data"}], frozenset({"realms"}))


class TestListInsideObjectConfigPatch:
    """The same PATCH on a list that sits inside an object-shaped config.

    ``invite.active``, ``cross-domain-access.inbound``/``outbound`` and
    ``sleep-mode.match`` are lists with only a PUT to reach them, so putting one entry in
    meant resending all the others -- and the invite key, which no read response gives
    back. Each list gets its own route (the two directions of cross-domain-access hold
    different entries, so one body could not be typed for both), with the same add/remove
    body as storage and attachments.
    """

    _INVITE = "/api/v2/projects/{project_name}/services/invite/config/project/active"
    _MATCH = "/api/v2/projects/{project_name}/services/sleep-mode/config/project/match"

    def test_every_list_config_has_its_own_patch_route(self, v2_client: TestClient) -> None:
        spec = v2_client.get("/openapi.json").json()
        for path in (
            self._INVITE,
            self._MATCH,
            "/api/v2/projects/{project_name}/services/cross-domain-access/config/project/inbound",
            "/api/v2/projects/{project_name}/services/cross-domain-access/config/project/outbound",
            "/api/v2/projects/{project_name}/services/cross-domain-access/config/deployment/{deployment_name}/inbound",
        ):
            assert "patch" in spec["paths"].get(path, {}), f"no PATCH on {path}"

    def test_body_is_typed_per_list(self, v2_client: TestClient) -> None:
        spec = v2_client.get("/openapi.json").json()
        schemas = spec["components"]["schemas"]

        invite_ref = spec["paths"][self._INVITE]["patch"]["requestBody"]["content"]["application/json"]["schema"][
            "$ref"
        ]
        assert invite_ref.endswith("InviteConfigActivePatch")
        assert schemas["InviteConfigActivePatch"]["properties"]["add"]["anyOf"][0]["items"]["$ref"].endswith(
            "InviteEntry"
        )

        # a list of plain strings has no item model: the value itself is the entry
        match_ref = spec["paths"][self._MATCH]["patch"]["requestBody"]["content"]["application/json"]["schema"]["$ref"]
        assert match_ref.endswith("SleepModeConfigMatchPatch")
        assert schemas["SleepModeConfigMatchPatch"]["properties"]["add"]["anyOf"][0]["items"] == {"type": "string"}

    def test_adding_an_invite_writes_only_that_entry(self, v2_client: TestClient, saved: list[dict[str, Any]]) -> None:
        response = v2_client.patch(
            "/api/v2/projects/test-project/services/invite/config/project/active",
            headers={"X-API-Key": API_KEY},
            json={"add": [{"key": "tweede-geheim", "realm-roles": ["editor"]}]},
        )

        _assert_rollout_accepted(response)
        written = _written_config(saved, "invite")
        assert written["active"] == [{"key": "tweede-geheim", "realm-roles": ["editor"]}]

    def test_removing_a_cross_domain_rule_touches_only_that_direction(
        self, v2_client: TestClient, saved: list[dict[str, Any]]
    ) -> None:
        response = v2_client.patch(
            "/api/v2/projects/test-project/services/cross-domain-access/config/project/outbound",
            headers={"X-API-Key": API_KEY},
            json={"remove": ["naar-api"]},
        )

        answer = _assert_rollout_accepted(response)
        assert answer["removed_count"] == 0, "there was nothing by that name to remove"
        # The addressed direction is the only one the write may touch, so the other one is
        # not created along the way.
        assert "inbound" not in (_written_config(saved, "cross-domain-access") or {})

    def test_a_plain_value_list_writes_the_values_themselves(
        self, v2_client: TestClient, saved: list[dict[str, Any]]
    ) -> None:
        response = v2_client.patch(
            "/api/v2/projects/test-project/services/sleep-mode/config/project/match",
            headers={"X-API-Key": API_KEY},
            json={"add": ["test-*"], "remove": ["acc-*"]},
        )

        _assert_rollout_accepted(response)
        assert _written_config(saved, "sleep-mode")["match"] == ["test-*"]

    def test_a_list_the_service_does_not_have_is_a_404(
        self, v2_client: TestClient, mock_task_service: AsyncMock
    ) -> None:
        response = v2_client.patch(
            "/api/v2/projects/test-project/services/invite/config/project/niet-bestaand",
            headers={"X-API-Key": API_KEY},
            json={"add": [{"key": "x"}]},
        )

        assert response.status_code == 404
        mock_task_service.create_task.assert_not_called()

    def test_patch_without_add_or_remove_is_a_422(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        response = v2_client.patch(
            "/api/v2/projects/test-project/services/invite/config/project/active",
            headers={"X-API-Key": API_KEY},
            json={},
        )

        assert response.status_code == 422
        mock_task_service.create_task.assert_not_called()


def _store_with_components(names: list[str]) -> Any:
    """A project store whose project file has exactly these components."""
    store = MagicMock(spec=GitProjectStore)
    store.get = lambda name: ProjectSummary(
        name=name,
        api_key=API_KEY,
        filename=f"{name}.yaml",
        data={"name": name, "components": [{"name": n} for n in names]},
    )
    return store


class TestV2UpsertDeployment:
    """Tests for POST /api/v2/projects/{project_name}/:upsert-deployment."""

    def test_an_existing_deployment_is_updated_and_rolled_out(
        self, v2_client: TestClient, mock_task_service: AsyncMock, saved: list[dict[str, Any]]
    ) -> None:
        response = v2_client.post(
            "/api/v2/projects/test-project/:upsert-deployment",
            headers={"X-API-Key": API_KEY},
            json={
                "deploymentName": "production",
                "components": [{"reference": "web", "image": "nginx:1.21"}],
            },
        )

        answer = _assert_rollout_accepted(response)
        assert answer["created"] is False
        production = next(d for d in _last_save(saved)["deployments"] if d["name"] == "production")
        assert production["components"][0]["image"] == "nginx:1.21"

    def test_a_new_deployment_is_created_with_its_settings(
        self, v2_client: TestClient, saved: list[dict[str, Any]]
    ) -> None:
        response = v2_client.post(
            "/api/v2/projects/test-project/:upsert-deployment",
            headers={"X-API-Key": API_KEY},
            json={
                "deploymentName": "pr-123",
                "components": [{"reference": "api", "image": "python:3.11"}],
                "environment": "acceptatie",
            },
        )

        answer = _assert_rollout_accepted(response)
        assert answer["created"] is True
        written = next(d for d in _last_save(saved)["deployments"] if d["name"] == "pr-123")
        assert written["environment"] == "acceptatie"
        assert written["components"] == [{"reference": "api", "image": "python:3.11"}]

    def test_invalid_project_name_returns_400(self, v2_client: TestClient) -> None:
        response = v2_client.post(
            "/api/v2/projects/INVALID!/:upsert-deployment",
            headers={"X-API-Key": API_KEY},
            json={
                "deploymentName": "main",
                "components": [{"reference": "web", "image": "nginx:latest"}],
            },
        )
        assert response.status_code in (400, 401)

    def test_invalid_deployment_name_returns_400(self, v2_client: TestClient) -> None:
        response = v2_client.post(
            "/api/v2/projects/test-project/:upsert-deployment",
            headers={"X-API-Key": API_KEY},
            json={
                "deploymentName": "INVALID_NAME!",
                "components": [{"reference": "web", "image": "nginx:latest"}],
            },
        )
        assert response.status_code == 400

    def test_missing_api_key_returns_401(self, v2_client: TestClient) -> None:
        response = v2_client.post(
            "/api/v2/projects/test-project/:upsert-deployment",
            json={
                "deploymentName": "main",
                "components": [{"reference": "web", "image": "nginx:latest"}],
            },
        )
        assert response.status_code == 401

    def test_wrong_api_key_returns_401(self, v2_client: TestClient) -> None:
        response = v2_client.post(
            "/api/v2/projects/test-project/:upsert-deployment",
            headers={"X-API-Key": "wrong-key"},
            json={
                "deploymentName": "main",
                "components": [{"reference": "web", "image": "nginx:latest"}],
            },
        )
        assert response.status_code == 401

    def test_missing_body_returns_422(self, v2_client: TestClient) -> None:
        response = v2_client.post(
            "/api/v2/projects/test-project/:upsert-deployment",
            headers={"X-API-Key": API_KEY},
        )
        assert response.status_code == 422

    def test_unknown_component_returns_400(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        """Een verwijzing naar een onbekend component is een fout van de aanroeper, geen taak."""
        with patch("opi.api.router.get_project_store", return_value=_store_with_components(["web"])):
            response = v2_client.post(
                "/api/v2/projects/test-project/:upsert-deployment",
                headers={"X-API-Key": API_KEY},
                json={
                    "deploymentName": "production",
                    "components": [{"reference": "logius-fscbootstrap", "image": "nginx:1.21"}],
                },
            )

        assert response.status_code == 400
        assert "logius-fscbootstrap" in response.json()["detail"]
        mock_task_service.create_task.assert_not_awaited()

    def test_known_component_still_returns_202(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        with patch("opi.api.router.get_project_store", return_value=_store_with_components(["web"])):
            response = v2_client.post(
                "/api/v2/projects/test-project/:upsert-deployment",
                headers={"X-API-Key": API_KEY},
                json={
                    "deploymentName": "production",
                    "components": [{"reference": "web", "image": "nginx:1.21"}],
                },
            )

        _assert_rollout_accepted(response)
        mock_task_service.create_task.assert_awaited_once()


# ---------------------------------------------------------------------------
# V2 Create Project
# ---------------------------------------------------------------------------


# NOTE: TestV2CreateProject removed - create_project_v2 endpoint was removed
# (project creation is handled exclusively through the web UI wizard).


# ---------------------------------------------------------------------------
# V2 Delete Deployment
# ---------------------------------------------------------------------------


class TestV2DeleteDeployment:
    """Tests for DELETE /api/v2/projects/{project_name}/{deployment_name}."""

    def test_returns_202_with_task_id(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        mock_task_service.create_task.return_value = _make_task(task_type="delete_deployment")

        response = v2_client.delete(
            "/api/v2/projects/test-project/staging",
            headers={"X-API-Key": API_KEY},
        )

        _assert_accepted(response, "delete_deployment")

    def test_passes_correct_payload(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        mock_task_service.create_task.return_value = _make_task(task_type="delete_deployment")

        v2_client.delete(
            "/api/v2/projects/test-project/production",
            headers={"X-API-Key": API_KEY},
        )

        call_kwargs = mock_task_service.create_task.call_args[1]
        assert call_kwargs["payload"]["project_name"] == "test-project"
        assert call_kwargs["payload"]["deployment_name"] == "production"

    def test_an_unknown_deployment_is_a_404_and_queues_nothing(
        self, v2_client: TestClient, mock_task_service: AsyncMock
    ) -> None:
        """RC-484, D7: every entrance 404's in the request instead of a task that fails later."""
        response = v2_client.delete(
            "/api/v2/projects/test-project/bestaat-niet",
            headers={"X-API-Key": API_KEY},
        )

        assert response.status_code == 404
        mock_task_service.create_task.assert_not_called()

    def test_missing_api_key_returns_401(self, v2_client: TestClient) -> None:
        response = v2_client.delete("/api/v2/projects/test-project/staging")
        assert response.status_code == 401


# ---------------------------------------------------------------------------
# V2 Update Image
# ---------------------------------------------------------------------------


class TestV2UpdateImage:
    """Tests for PUT /api/v2/projects/{project_name}/deployments/{deployment_name}/image."""

    def test_returns_202_with_the_rollout_task(self, v2_client: TestClient, saved: list[dict[str, Any]]) -> None:
        response = v2_client.put(
            "/api/v2/projects/test-project/deployments/main/image",
            headers={"X-API-Key": API_KEY},
            json={
                "componentName": "web",
                "newImageUrl": "nginx:1.22",
            },
        )

        _assert_rollout_accepted(response)
        deployment = next(d for d in _last_save(saved)["deployments"] if d["name"] == "main")
        assert next(c for c in deployment["components"] if c["reference"] == "web")["image"] == "nginx:1.22"

    def test_the_registry_is_written_on_that_component(
        self, v2_client: TestClient, saved: list[dict[str, Any]]
    ) -> None:
        response = v2_client.put(
            "/api/v2/projects/test-project/deployments/main/image",
            headers={"X-API-Key": API_KEY},
            json={
                "componentName": "api",
                "newImageUrl": "registry.example.com/api:v2.0",
                "registry": "my-registry",
            },
        )

        assert response.status_code == 202, response.text
        deployment = next(d for d in _last_save(saved)["deployments"] if d["name"] == "main")
        entry = next(c for c in deployment["components"] if c["reference"] == "api")
        assert entry["image"] == "registry.example.com/api:v2.0"
        assert "my-registry" in str(entry)

    def test_a_registry_the_project_does_not_have_is_refused(self, v2_client: TestClient, saved) -> None:
        """A name that is not in the project would leave the component without a pull secret."""
        response = v2_client.put(
            "/api/v2/projects/test-project/deployments/main/image",
            headers={"X-API-Key": API_KEY},
            json={"componentName": "api", "newImageUrl": "nginx:1", "registry": "niet-bestaand"},
        )

        assert response.status_code == 422
        assert not saved, "a refused replacement writes nothing"

    def test_missing_api_key_returns_401(self, v2_client: TestClient) -> None:
        response = v2_client.put(
            "/api/v2/projects/test-project/deployments/main/image",
            json={"componentName": "web", "newImageUrl": "nginx:latest"},
        )
        assert response.status_code == 401


# ---------------------------------------------------------------------------
# V2 Clone Database
# ---------------------------------------------------------------------------


class TestV2CloneDatabase:
    """Tests for POST /api/v2/projects/{project_name}/deployments/{deployment_name}/:clone-database."""

    def test_returns_202_with_task_id(
        self, v2_client: TestClient, mock_task_service: AsyncMock, clone_route_without_guard_and_encryption: None
    ) -> None:
        mock_task_service.create_task.return_value = _make_task(task_type="clone_database")

        response = v2_client.post(
            "/api/v2/projects/test-project/deployments/staging/:clone-database",
            headers={"X-API-Key": API_KEY},
            json={
                "sourceHost": "localhost",
                "sourcePort": 15432,
                "sourceUsername": "postgres",
                "sourcePassword": "password",
                "sourceDatabase": "mydb",
                "sourceSchema": "public",
            },
        )

        _assert_accepted(response, "clone_database")

    def test_passes_clone_data_in_payload(
        self, v2_client: TestClient, mock_task_service: AsyncMock, clone_route_without_guard_and_encryption: None
    ) -> None:
        mock_task_service.create_task.return_value = _make_task(task_type="clone_database")

        v2_client.post(
            "/api/v2/projects/test-project/deployments/production/:clone-database",
            headers={"X-API-Key": API_KEY},
            json={
                "sourceHost": "db.example.com",
                "sourcePort": 5432,
                "sourceUsername": "admin",
                "sourcePassword": "secret",
                "sourceDatabase": "appdb",
                "sourceSchema": "app",
                "forceClone": True,
            },
        )

        call_kwargs = mock_task_service.create_task.call_args[1]
        assert call_kwargs["payload"]["source_host"] == "db.example.com"
        assert call_kwargs["payload"]["force_clone"] is True


# ---------------------------------------------------------------------------
# V2 Clone Bucket
# ---------------------------------------------------------------------------


class TestV2CloneBucket:
    """Tests for POST /api/v2/projects/{project_name}/deployments/{deployment_name}/:clone-bucket."""

    def test_returns_202_with_task_id(
        self, v2_client: TestClient, mock_task_service: AsyncMock, clone_route_without_guard_and_encryption: None
    ) -> None:
        mock_task_service.create_task.return_value = _make_task(task_type="clone_bucket")

        response = v2_client.post(
            "/api/v2/projects/test-project/deployments/staging/:clone-bucket",
            headers={"X-API-Key": API_KEY},
            json={
                "sourceHost": "localhost",
                "sourcePort": 9000,
                "sourceAccessKey": "minioadmin",
                "sourceSecretKey": "minioadmin",
                "sourceBucket": "my-bucket",
            },
        )

        _assert_accepted(response, "clone_bucket")

    def test_missing_api_key_returns_401(self, v2_client: TestClient) -> None:
        response = v2_client.post(
            "/api/v2/projects/test-project/deployments/staging/:clone-bucket",
            json={
                "sourceHost": "localhost",
                "sourcePort": 9000,
                "sourceAccessKey": "minioadmin",
                "sourceSecretKey": "minioadmin",
                "sourceBucket": "bucket",
            },
        )
        assert response.status_code == 401


# ---------------------------------------------------------------------------
# V2 Refresh Deployment
# ---------------------------------------------------------------------------


class TestV2RefreshDeployment:
    """Tests for POST /api/v2/projects/{project_name}/deployments/{deployment_name}/:refresh."""

    def test_returns_202_with_task_id(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        mock_task_service.create_task.return_value = _make_task(task_type="refresh_deployment")

        response = v2_client.post(
            "/api/v2/projects/test-project/deployments/main/:refresh",
            headers={"X-API-Key": API_KEY},
        )

        _assert_accepted(response, "refresh_deployment")

    def test_passes_force_clone_param(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        mock_task_service.create_task.return_value = _make_task(task_type="refresh_deployment")

        v2_client.post(
            "/api/v2/projects/test-project/deployments/staging/:refresh?force_clone=true",
            headers={"X-API-Key": API_KEY},
        )

        call_kwargs = mock_task_service.create_task.call_args[1]
        assert call_kwargs["payload"]["force_clone"] is True

    def test_invalid_project_name_returns_400(self, v2_client: TestClient) -> None:
        response = v2_client.post(
            "/api/v2/projects/INVALID!!/deployments/main/:refresh",
            headers={"X-API-Key": API_KEY},
        )
        assert response.status_code in (400, 401)

    def test_missing_api_key_returns_401(self, v2_client: TestClient) -> None:
        response = v2_client.post(
            "/api/v2/projects/test-project/deployments/main/:refresh",
        )
        assert response.status_code == 401


# ---------------------------------------------------------------------------
# V2 Task Service Unavailable
# ---------------------------------------------------------------------------


class TestV2TaskServiceUnavailable:
    """V2 endpoints should return 503 when task_service is not on app state."""

    @pytest.fixture
    def v2_client_no_task_service(self, mock_settings: Any, mock_auth_project_service: Any) -> TestClient:
        from opi.server import create_app

        app: FastAPI = create_app()
        if hasattr(app.state, "task_service"):
            delattr(app.state, "task_service")
        return TestClient(app)

    def test_upsert_returns_503(self, v2_client_no_task_service: TestClient) -> None:
        response = v2_client_no_task_service.post(
            "/api/v2/projects/test-project/:upsert-deployment",
            headers={"X-API-Key": API_KEY},
            json={
                "deploymentName": "main",
                "components": [{"reference": "web", "image": "nginx:latest"}],
            },
        )
        assert response.status_code == 503

    def test_delete_returns_503(self, v2_client_no_task_service: TestClient) -> None:
        response = v2_client_no_task_service.delete(
            "/api/v2/projects/test-project/staging",
            headers={"X-API-Key": API_KEY},
        )
        assert response.status_code == 503


# ---------------------------------------------------------------------------
# V2 Task Polling (end-to-end flow)
# ---------------------------------------------------------------------------


class TestV2TaskPolling:
    """Test the full V2 flow: create task -> poll -> get result."""

    def test_create_then_poll_pending(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        """After creating a task via V2, polling should return 202 while pending."""
        mock_task_service.create_task.return_value = _make_task(task_type="upsert_deployment")

        # Step 1: Create task via V2 endpoint
        response = v2_client.post(
            "/api/v2/projects/test-project/:upsert-deployment",
            headers={"X-API-Key": API_KEY},
            json={
                "deploymentName": "main",
                "components": [{"reference": "web", "image": "nginx:latest"}],
            },
        )
        assert response.status_code == 202
        task_id = response.json()["task_id"]
        poll_url = response.json()["poll_url"]

        # Step 2: Poll for task status (still pending)
        mock_task_service.get_task.return_value = {
            "task_id": task_id,
            "task_type": "upsert_deployment",
            "status": "running",
            "progress_percent": 50,
            "current_step": "Deploying manifests",
            "subtasks": None,
            "result": None,
            "error_message": None,
            "created_at": "2026-03-01T10:00:00+00:00",
            "started_at": "2026-03-01T10:00:02+00:00",
            "completed_at": None,
            "project_name": "test-project",
        }

        poll_response = v2_client.get(poll_url, headers={"X-API-Key": API_KEY})
        assert poll_response.status_code == 202
        assert poll_response.json()["status"] == "running"
        assert poll_response.json()["progress_percent"] == 50

    def test_create_then_poll_completed(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        """After task completes, polling should return 200 with result."""
        mock_task_service.create_task.return_value = _make_task(task_type="upsert_deployment")

        # Step 1: Create task
        response = v2_client.post(
            "/api/v2/projects/test-project/:upsert-deployment",
            headers={"X-API-Key": API_KEY},
            json={
                "deploymentName": "main",
                "components": [{"reference": "web", "image": "nginx:latest"}],
            },
        )
        task_id = response.json()["task_id"]
        poll_url = response.json()["poll_url"]

        # Step 2: Poll - now completed
        mock_task_service.get_task.return_value = {
            "task_id": task_id,
            "task_type": "upsert_deployment",
            "status": "completed",
            "progress_percent": 100,
            "current_step": "Done",
            "subtasks": None,
            "result": {
                "deployment_name": "main",
                "web_addresses": ["https://web-main-test.example.com"],
            },
            "error_message": None,
            "created_at": "2026-03-01T10:00:00+00:00",
            "started_at": "2026-03-01T10:00:02+00:00",
            "completed_at": "2026-03-01T10:05:00+00:00",
            "project_name": "test-project",
        }

        poll_response = v2_client.get(poll_url, headers={"X-API-Key": API_KEY})
        assert poll_response.status_code == 200
        data = poll_response.json()
        assert data["status"] == "completed"
        assert data["result"]["deployment_name"] == "main"
        assert "web-main-test.example.com" in data["result"]["web_addresses"][0]

    def test_create_then_poll_failed(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        """After task fails, polling should return 200 with error."""
        mock_task_service.create_task.return_value = _make_task(task_type="delete_deployment")

        response = v2_client.delete(
            "/api/v2/projects/test-project/staging",
            headers={"X-API-Key": API_KEY},
        )
        task_id = response.json()["task_id"]
        poll_url = response.json()["poll_url"]

        mock_task_service.get_task.return_value = {
            "task_id": task_id,
            "task_type": "delete_deployment",
            "status": "failed",
            "progress_percent": 30,
            "current_step": "Deleting namespace",
            "subtasks": None,
            "result": None,
            "error_message": "Namespace deletion timed out",
            "created_at": "2026-03-01T10:00:00+00:00",
            "started_at": "2026-03-01T10:00:02+00:00",
            "completed_at": "2026-03-01T10:03:00+00:00",
            "project_name": "test-project",
        }

        poll_response = v2_client.get(poll_url, headers={"X-API-Key": API_KEY})
        assert poll_response.status_code == 200
        assert poll_response.json()["status"] == "failed"
        assert "timed out" in poll_response.json()["error_message"]


# ---------------------------------------------------------------------------
# rollout=false (RC-46)
# ---------------------------------------------------------------------------


class TestV2RolloutFlag:
    """The flag must reach the task payload, and be refused where it cannot be honoured."""

    def test_a_write_queues_the_rollout_by_default(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        v2_client.post(
            "/api/v2/projects/test-project/components",
            headers={"X-API-Key": API_KEY},
            json={"name": "mgr", "image": "example.com/mgr:v1", "deployment_names": ["main"]},
        )

        assert mock_task_service.create_task.call_args[1]["task_type"] == "rollout_project"

    def test_add_component_with_rollout_false_defers_the_round(
        self, v2_client: TestClient, mock_task_service: AsyncMock, saved: list[dict[str, Any]]
    ) -> None:
        """The write still happens in the request; the task reports the skipped round.

        The flag travels in the payload because that is what makes the change count towards
        ``pending_rollout`` until a refresh reads the file.
        """
        response = v2_client.post(
            "/api/v2/projects/test-project/components?rollout=false",
            headers={"X-API-Key": API_KEY},
            json={"name": "mgr", "image": "example.com/mgr:v1", "deployment_names": ["main"]},
        )

        assert response.status_code == 202, response.text
        assert any(c["name"] == "mgr" for c in _last_save(saved)["components"])
        payload = mock_task_service.create_task.call_args[1]["payload"]
        assert payload["rollout"] is False

    def test_update_image_with_rollout_false_defers_the_round(
        self, v2_client: TestClient, mock_task_service: AsyncMock, saved: list[dict[str, Any]]
    ) -> None:
        response = v2_client.put(
            "/api/v2/projects/test-project/deployments/main/image?rollout=false",
            headers={"X-API-Key": API_KEY},
            json={"componentName": "web", "newImageUrl": "example.com/web:v2"},
        )

        assert response.status_code == 202, response.text
        assert _last_save(saved), "the image is still written; only the rollout is left out"
        assert mock_task_service.create_task.call_args[1]["payload"]["rollout"] is False

    def test_service_config_route_with_rollout_false_defers_the_round(
        self, v2_client: TestClient, mock_task_service: AsyncMock
    ) -> None:
        """The generated per-service config routes take the flag too."""
        response = v2_client.delete(
            "/api/v2/projects/test-project/services/keycloak/config/project?rollout=false",
            headers={"X-API-Key": API_KEY},
        )

        assert response.status_code == 202, response.text
        assert response.json()["changed"] is True, "the config was there, so clearing it changed something"
        assert mock_task_service.create_task.call_args[1]["payload"]["rollout"] is False

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("post", "/api/v2/projects/test-project/:refresh?rollout=false"),
            ("post", "/api/v2/projects/test-project/deployments/main/:refresh?rollout=false"),
            ("delete", "/api/v2/projects/test-project/staging?rollout=false"),
        ],
    )
    def test_refused_where_it_cannot_be_honoured(
        self, v2_client: TestClient, mock_task_service: AsyncMock, method: str, path: str
    ) -> None:
        response = getattr(v2_client, method)(path, headers={"X-API-Key": API_KEY})

        assert response.status_code == 422, response.text
        assert "rollout=false is not supported" in response.json()["detail"]
        # Refused, not quietly rolled out anyway.
        mock_task_service.create_task.assert_not_awaited()

    def test_clone_endpoints_refuse(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        response = v2_client.post(
            "/api/v2/projects/test-project/deployments/main/:clone-database?rollout=false",
            headers={"X-API-Key": API_KEY},
            json={
                "sourceHost": "db.example.com",
                "sourcePort": 5432,
                "sourceDatabase": "app",
                "sourceUsername": "u",
                "sourcePassword": "p",
            },
        )

        assert response.status_code == 422
        mock_task_service.create_task.assert_not_awaited()

    def test_refusal_still_allows_the_normal_call(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        """rollout unset (or true) on a non-deferrable endpoint behaves exactly as before."""
        mock_task_service.create_task.return_value = _make_task(task_type="refresh_project")

        response = v2_client.post(
            "/api/v2/projects/test-project/:refresh",
            headers={"X-API-Key": API_KEY},
        )

        _assert_accepted(response, "refresh_project")
        assert "rollout" not in mock_task_service.create_task.call_args[1]["payload"]

    def test_pending_rollout_endpoint_reports_the_drift(
        self, v2_client: TestClient, mock_task_service: AsyncMock
    ) -> None:
        mock_task_service.get_deferred_rollouts.return_value = {
            "count": 2,
            "since": "2026-08-01T09:30:00+00:00",
            "task_types": ["add_component", "configure_service"],
            "rollout_in_progress": True,
        }

        response = v2_client.get(
            "/api/v2/projects/test-project/pending-rollout",
            headers={"X-API-Key": API_KEY},
        )

        assert response.status_code == 200, response.text
        assert response.json() == {
            "project": "test-project",
            "count": 2,
            "failed": 0,
            "since": "2026-08-01T09:30:00+00:00",
            "task_types": ["add_component", "configure_service"],
            "rollout_in_progress": True,
        }

    def test_pending_rollout_endpoint_defaults_to_no_rollout_running(
        self, v2_client: TestClient, mock_task_service: AsyncMock
    ) -> None:
        """Het veld is bijgekomen; een antwoord zonder mag geen 500 geven."""
        mock_task_service.get_deferred_rollouts.return_value = {
            "count": 1,
            "since": None,
            "task_types": ["add_component"],
        }

        response = v2_client.get(
            "/api/v2/projects/test-project/pending-rollout",
            headers={"X-API-Key": API_KEY},
        )

        assert response.status_code == 200, response.text
        assert response.json()["rollout_in_progress"] is False

    def test_pending_rollout_endpoint_reports_a_failed_rollout(
        self, v2_client: TestClient, mock_task_service: AsyncMock
    ) -> None:
        """RC-585: a reader has to tell "went wrong" from "deliberately not rolled out"."""
        mock_task_service.get_deferred_rollouts.return_value = {
            "count": 1,
            "failed": 1,
            "since": None,
            "task_types": ["rollout_project"],
        }

        response = v2_client.get(
            "/api/v2/projects/test-project/pending-rollout",
            headers={"X-API-Key": API_KEY},
        )

        assert response.status_code == 200, response.text
        assert response.json()["failed"] == 1

    def test_pending_rollout_endpoint_reports_being_in_sync(
        self, v2_client: TestClient, mock_task_service: AsyncMock
    ) -> None:
        mock_task_service.get_deferred_rollouts.return_value = {"count": 0, "since": None, "task_types": []}

        response = v2_client.get(
            "/api/v2/projects/test-project/pending-rollout",
            headers={"X-API-Key": API_KEY},
        )

        assert response.status_code == 200
        assert response.json()["count"] == 0
        assert response.json()["since"] is None


# ---------------------------------------------------------------------------
# Een dienstconfiguratie draagt alleen wat de aanroeper stuurde (RC-99)
# ---------------------------------------------------------------------------


class TestServiceConfigWritesOnlyWhatWasSent:
    """De schrijfroute mag geen modelstandaard materialiseren.

    Een projectbestand kreeg ``enable-versioning: true`` te zien terwijl niemand daarom
    vroeg. Voor de API is de poort deze: het lichaam wordt met ``exclude_unset``
    uitgeschreven, dus een veld dat de aanroeper NIET stuurde levert geen sleutel op --
    ook niet de standaard uit ``MinioStorageConfig`` (``None``) en al helemaal geen
    verzonnen ``true``. Andersom: wat hij wel stuurt gaat mee, ``false`` incluis, want
    "uit" is een keuze en geen afwezigheid.

    Op het opgeslagen bestand: sinds RC-530 schrijft de route in het verzoek, dus daar is te
    zien wat er werkelijk landde. De schrijver zelf ligt vast in
    tests/test_service_config_api.py.
    """

    def test_empty_body_writes_no_field(self, v2_client: TestClient, saved: list[dict[str, Any]]) -> None:
        response = v2_client.put(
            "/api/v2/projects/test-project/services/minio-storage/config/project?rollout=false",
            headers={"X-API-Key": API_KEY},
            json={},
        )

        assert response.status_code == 202, response.text
        assert _written_config(saved, "minio-storage") == {}

    def test_explicit_false_is_kept(self, v2_client: TestClient, saved: list[dict[str, Any]]) -> None:
        v2_client.put(
            "/api/v2/projects/test-project/services/minio-storage/config/project?rollout=false",
            headers={"X-API-Key": API_KEY},
            json={"enable-versioning": False},
        )

        assert _written_config(saved, "minio-storage") == {"enable-versioning": False}

    def test_explicit_true_is_kept(self, v2_client: TestClient, saved: list[dict[str, Any]]) -> None:
        v2_client.put(
            "/api/v2/projects/test-project/services/minio-storage/config/project?rollout=false",
            headers={"X-API-Key": API_KEY},
            json={"enable-versioning": True},
        )

        assert _written_config(saved, "minio-storage") == {"enable-versioning": True}

    def test_de_kloonstatus_is_niet_van_de_aanroeper(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        """``generation`` was hier het deelbericht waarmee dit geval werd gemeten, en dat
        kan niet meer: sinds punt 28 van de zad-cli dragen ``generation`` en ``revisions``
        de markering ``x-platform-managed``. OPI schrijft ze, dus een schrijfactie erop
        wordt geweigerd in plaats van uitgevoerd.

        Het oorspronkelijke onderwerp (een deelbericht materialiseert geen standaard) staat
        hierboven al op ``test_empty_body_writes_no_field``; wat hier overblijft is de
        weigering zelf, op de laag waar de kloonstatus werkelijk staat.
        """
        mock_task_service.create_task.return_value = _make_task(task_type="configure_service")

        response = v2_client.put(
            "/api/v2/projects/test-project/services/minio-storage/config/deployment/main?rollout=false",
            headers={"X-API-Key": API_KEY},
            json={"generation": 2},
        )

        assert response.status_code == 422, response.text
        mock_task_service.create_task.assert_not_called()


# ---------------------------------------------------------------------------
# V2 Rotate Credentials
# ---------------------------------------------------------------------------


def _rotatable_project_data(clone_from: dict[str, Any] | None = None) -> dict[str, Any]:
    """Een project waarvan deployment 'main' een database, een bucket en een client heeft."""
    deployment: dict[str, Any] = {
        "name": "main",
        "cluster": "local",
        "components": [{"reference": "backend"}],
    }
    if clone_from is not None:
        deployment["clone-from"] = clone_from
    return {
        "name": "test-project",
        "components": [
            {
                "name": "backend",
                "type": "single",
                "services": ["postgresql-database", "minio-storage", "keycloak"],
            }
        ],
        "deployments": [deployment],
    }


@contextmanager
def _client_for_project(mock_task_service: AsyncMock, project_data: dict[str, Any]) -> Iterator[TestClient]:
    """Een TestClient waarvan de store dit projectbestand teruggeeft."""
    from opi.server import create_app

    mock_service = MagicMock(spec=GitProjectStore)
    project = ProjectSummary(
        name="test-project",
        api_key=API_KEY,
        filename="test-project.yaml",
        users=[ProjectUser(email="user@example.com", role="Developer")],
        data=project_data,
    )
    mock_service.get = lambda name: project if name == "test-project" else None

    with (
        patch("opi.http.auth.endpoint_util.get_project_store", return_value=mock_service),
        patch("opi.api.v2.router.get_project_store", return_value=mock_service),
    ):
        app: FastAPI = create_app()
        app.state.task_service = mock_task_service
        yield TestClient(app)


class TestV2RotateCredentials:
    """Tests voor POST /api/v2/projects/{project}/deployments/{deployment}/:rotate-credentials."""

    def test_missing_api_key_returns_401(self, v2_client: TestClient) -> None:
        response = v2_client.post(
            "/api/v2/projects/test-project/deployments/main/:rotate-credentials",
            json={"services": ["postgresql-database"]},
        )
        assert response.status_code == 401

    def test_service_the_deployment_does_not_use_returns_422(
        self, mock_settings: Any, mock_task_service: AsyncMock
    ) -> None:
        with _client_for_project(mock_task_service, _test_project_data()) as client:
            response = client.post(
                "/api/v2/projects/test-project/deployments/main/:rotate-credentials",
                headers={"X-API-Key": API_KEY},
                json={"services": ["postgresql-database"]},
            )

        assert response.status_code == 422, response.text
        assert "postgresql-database" in response.json()["detail"]
        mock_task_service.create_task.assert_not_called()

    def test_payload_carries_the_requested_services(self, mock_settings: Any, mock_task_service: AsyncMock) -> None:
        mock_task_service.create_task.return_value = _make_task(task_type="rotate_credentials")

        with _client_for_project(mock_task_service, _rotatable_project_data()) as client:
            response = client.post(
                "/api/v2/projects/test-project/deployments/main/:rotate-credentials",
                headers={"X-API-Key": API_KEY},
                json={"services": ["minio-storage", "keycloak", "minio-storage"]},
            )

        _assert_accepted(response, "rotate_credentials")
        payload = mock_task_service.create_task.call_args[1]["payload"]
        assert payload["rotate_credentials"] == ["minio-storage", "keycloak"]
        assert payload["deployment_name"] == "main"

    @pytest.mark.parametrize(
        ("clone_from", "service"),
        [
            ({"type": "remote-source", "reference": "bron", "mode": "once"}, "postgresql-database"),
            ({"type": "remote-source", "reference": "bron", "mode": "always"}, "minio-storage"),
            ({"type": "deployment", "reference": "acc", "mode": "once"}, "minio-storage"),
        ],
    )
    def test_pending_clone_returns_422(
        self,
        mock_settings: Any,
        mock_task_service: AsyncMock,
        clone_from: dict[str, Any],
        service: str,
    ) -> None:
        """De klooproute bepaalt het geheim zelf, dus vervangen kan daar niet naast."""
        with _client_for_project(mock_task_service, _rotatable_project_data(clone_from)) as client:
            response = client.post(
                "/api/v2/projects/test-project/deployments/main/:rotate-credentials",
                headers={"X-API-Key": API_KEY},
                json={"services": [service]},
            )

        assert response.status_code == 422, response.text
        assert "clone-from" in response.json()["detail"]
        mock_task_service.create_task.assert_not_called()

    def test_completed_once_clone_rotates(self, mock_settings: Any, mock_task_service: AsyncMock) -> None:
        """Een afgeronde 'once'-kloon valt door naar de gewone tak, dus rotatie kan weer."""
        mock_task_service.create_task.return_value = _make_task(task_type="rotate_credentials")
        clone_from = {"type": "remote-source", "reference": "bron", "mode": "once", "status": {"completed": True}}

        with _client_for_project(mock_task_service, _rotatable_project_data(clone_from)) as client:
            response = client.post(
                "/api/v2/projects/test-project/deployments/main/:rotate-credentials",
                headers={"X-API-Key": API_KEY},
                json={"services": ["postgresql-database"]},
            )

        _assert_accepted(response, "rotate_credentials")

    def test_keycloak_rotates_next_to_a_pending_clone(self, mock_settings: Any, mock_task_service: AsyncMock) -> None:
        """De kloon raakt het clientsecret niet, dus die dienst blijft te vervangen."""
        mock_task_service.create_task.return_value = _make_task(task_type="rotate_credentials")
        clone_from = {"type": "remote-source", "reference": "bron", "mode": "always"}

        with _client_for_project(mock_task_service, _rotatable_project_data(clone_from)) as client:
            response = client.post(
                "/api/v2/projects/test-project/deployments/main/:rotate-credentials",
                headers={"X-API-Key": API_KEY},
                json={"services": ["keycloak"]},
            )

        _assert_accepted(response, "rotate_credentials")


class TestHetAfzenderadresLangsDeApi:
    """RC-399, toetsen 1 en 2 uit het plan: beide poorten op het adres, over HTTP.

    De modeltoetsen staan in tests/test_send_email_service.py. Deze twee staan hier omdat
    het plan ze expliciet LANGS DE API vraagt: het model is de ene helft, de route die hem
    als body gebruikt en de weigering van het goedkeuringsblok de andere.
    """

    _URL = "/api/v2/projects/test-project/services/send-email/config/project"

    def test_een_adres_buiten_ons_domein_is_een_422(self, v2_client: TestClient, mock_task_service: AsyncMock) -> None:
        response = v2_client.put(self._URL, headers={"X-API-Key": API_KEY}, json={"from-address": "noreply@minbzk.nl"})

        assert response.status_code == 422
        assert "DMARC" in response.text
        mock_task_service.create_task.assert_not_called()

    def test_het_goedkeuringsblok_is_niet_van_de_aanvrager(
        self, v2_client: TestClient, mock_task_service: AsyncMock
    ) -> None:
        """Een project dat zijn eigen oordeel op ``approved`` kan zetten heeft geen
        goedkeuring, en dan is de poort op de schrijfweg naar de relay er geen."""
        response = v2_client.put(
            self._URL,
            headers={"X-API-Key": API_KEY},
            json={
                "from-address": "noreply@rijksoverheid.nl",
                "from-address-approval": {"value": "noreply@rijksoverheid.nl", "status": "approved", "history": []},
            },
        )

        assert response.status_code == 422
        assert "from-address-approval" in response.json()["detail"]
        mock_task_service.create_task.assert_not_called()

    def test_een_geldig_adres_gaat_gewoon_door(self, v2_client: TestClient, saved: list[dict[str, Any]]) -> None:
        """De tegenproef: zonder deze blijven de twee hierboven groen als de route elke
        body zou weigeren."""
        response = v2_client.put(
            self._URL, headers={"X-API-Key": API_KEY}, json={"from-address": "noreply@rijksoverheid.nl"}
        )

        _assert_rollout_accepted(response)
        written = _written_config(saved, "send-email")
        assert written["from-address"] == "noreply@rijksoverheid.nl"
        # The caller does not write a verdict, but asking for the address does make the
        # request for one: the approval guard runs on every entrance since RC-530.
        assert written["from-address-approval"]["status"] == "requested"
