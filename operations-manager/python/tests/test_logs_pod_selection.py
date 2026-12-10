"""De podkeuze in de logstroom: de kiezer, en de grendel eronder (RC-162).

WAAROM DIT DE BELANGRIJKSTE TOETS VAN DEZE TAAK IS

``kubectl logs <pod>`` kijkt niet naar welk component een pod hoort. Een projectnamespace
draagt de deployments van het hele team, dus een lid dat een podnaam raadt zou zonder deze
grendel de logs van een collega kunnen meelezen. De naam komt van de client en mag daarom
nooit rechtstreeks in een commando belanden - hij wordt eerst teruggezocht tussen de pods
die bij DIT project, DEZE deployment en DIT component horen.

En dat op twee plekken: bij het openen en bij ``switch``. Een verbinding die met een geldige
pod opende en daarna een andere naam meestuurt, is precies de weg die je overhoudt als je
alleen het openen toetst.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opi.api.logs_router import component_container_names, get_component_pods, resolve_component_pods
from opi.api.logs_websocket_router import logs_websocket_router
from opi.connectors.kubectl import KubectlConnector
from opi.core.config import settings
from opi.services import project_authorization
from opi.services.step_up import STEP_UP_SESSION_KEY
from opi.services.user_service import UserService
from starlette.websockets import WebSocketDisconnect

PROJECT = "psd-law"
DEPLOYMENT = "pr-114"
COMPONENT = "profielservice"
#: Het cluster dat deze instantie beheert. Uit de instellingen en niet verzonnen: de
#: handler weigert een deployment van een ander cluster VOOR hij naar de pod kijkt, en een
#: verzonnen naam zou de podtoets daarmee stil overslaan - de test was dan groen op de
#: verkeerde weigering.
CLUSTER = settings.CLUSTER_MANAGER

EIGEN_POD = "pr-114-profielservice-58cb9567c5-9t87d"
POD_VAN_EEN_COLLEGA = "pr-114-betaalservice-77d9f8b4c-mmmmm"


def _pod(
    name: str, app: str, *, ready: bool = True, restarts: int = 0, containers: list[str] | None = None
) -> dict[str, Any]:
    return {
        "name": name,
        "app": app,
        "containers": containers or ["app"],
        "pod_template_hash": "58cb9567c5",
        "deleting": False,
        "ready": ready,
        "image": "rcr.rijksapps.nl/ghcr-rig/minbzk/moza-profiel-service@sha256:2c0728ed",
        "restart_count": restarts,
        "started_at": "2026-08-18T11:59:12Z" if ready else None,
        "has_previous_attempt": restarts > 0,
    }


def _project_store(components: list[str] | None = None, cluster: str = CLUSTER) -> MagicMock:
    info = MagicMock()
    info.data = {
        "name": PROJECT,
        "deployments": [
            {
                "name": DEPLOYMENT,
                "cluster": cluster,
                "namespace": PROJECT,
                "components": [{"reference": ref} for ref in (components or [COMPONENT])],
            }
        ],
    }
    store = MagicMock()
    store.get = MagicMock(return_value=info)
    return store


# ---------------------------------------------------------------------------
# resolve_component_pods: het ENE antwoord op "welke pods mag dit component lezen"
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_returns_only_the_pods_of_this_component():
    kubectl = MagicMock()
    kubectl.get_application_pods = AsyncMock(
        return_value=[
            _pod(EIGEN_POD, "pr-114-profielservice"),
            _pod(POD_VAN_EEN_COLLEGA, "pr-114-betaalservice"),
        ]
    )

    with patch("opi.api.logs_router.get_project_store", return_value=_project_store()):
        pods = await resolve_component_pods(
            kubectl, project_name=PROJECT, deployment_name=DEPLOYMENT, component=COMPONENT
        )

    assert [p["name"] for p in pods or []] == [EIGEN_POD]


@pytest.mark.asyncio
async def test_resolve_returns_none_for_an_unknown_component():
    """Geen lege lijst maar None: 'dit component bestaat niet' is iets anders dan 'geen pods'."""
    kubectl = MagicMock()
    kubectl.get_application_pods = AsyncMock(return_value=[])

    with patch("opi.api.logs_router.get_project_store", return_value=_project_store()):
        assert (
            await resolve_component_pods(
                kubectl, project_name=PROJECT, deployment_name=DEPLOYMENT, component="bestaat-niet"
            )
            is None
        )


@pytest.mark.asyncio
async def test_resolve_returns_none_for_a_deployment_on_another_cluster():
    kubectl = MagicMock()
    kubectl.get_application_pods = AsyncMock(return_value=[])

    with patch("opi.api.logs_router.get_project_store", return_value=_project_store(cluster="ergens-anders")):
        assert (
            await resolve_component_pods(kubectl, project_name=PROJECT, deployment_name=DEPLOYMENT, component=COMPONENT)
            is None
        )


# ---------------------------------------------------------------------------
# Het endpoint dat de kiezer vult
# ---------------------------------------------------------------------------


def _request(email: str | None) -> MagicMock:
    """Een verzoek met (of zonder) sessie. ``login_at`` hoort erbij: zonder inlogtijdstip
    is een sessie voorbij haar absolute levensduur (opi/http/auth/session_guard.py)."""
    request = MagicMock()
    request.session = {"user": {"email": email, "login_at": time.time()}} if email else {}
    return request


@pytest.mark.asyncio
async def test_endpoint_refuses_a_user_without_rights_on_the_project():
    from fastapi import HTTPException

    with (
        patch("opi.api.logs_router.get_user_service") as user_service,
        patch("opi.api.logs_router.is_user_authorized_for_project", return_value=False),
    ):
        user_service.return_value.is_email_allowed.return_value = True
        with pytest.raises(HTTPException) as excinfo:
            await get_component_pods(
                _request("buitenstaander@rijksoverheid.nl"),
                PROJECT,
                deployment=DEPLOYMENT,
                component=COMPONENT,
            )

    assert excinfo.value.status_code == 403


@pytest.mark.asyncio
async def test_endpoint_refuses_without_a_session():
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as excinfo:
        await get_component_pods(_request(None), PROJECT, deployment=DEPLOYMENT, component=COMPONENT)

    assert excinfo.value.status_code == 401


@pytest.mark.asyncio
async def test_endpoint_gives_a_404_for_an_unknown_component_and_not_another_ones_pods():
    from fastapi import HTTPException

    with (
        patch("opi.api.logs_router.get_user_service") as user_service,
        patch("opi.api.logs_router.is_user_authorized_for_project", return_value=True),
        patch("opi.api.logs_router.resolve_component_pods", AsyncMock(return_value=None)),
    ):
        user_service.return_value.is_email_allowed.return_value = True
        with pytest.raises(HTTPException) as excinfo:
            await get_component_pods(
                _request("lid@rijksoverheid.nl"), PROJECT, deployment=DEPLOYMENT, component="bestaat-niet"
            )

    assert excinfo.value.status_code == 404


@pytest.mark.asyncio
async def test_endpoint_lists_the_pods_with_the_source_registry_image():
    import json

    with (
        patch("opi.api.logs_router.get_user_service") as user_service,
        patch("opi.api.logs_router.is_user_authorized_for_project", return_value=True),
        patch(
            "opi.api.logs_router.resolve_component_pods",
            AsyncMock(return_value=[_pod(EIGEN_POD, "pr-114-profielservice", ready=False, restarts=5)]),
        ),
        # De regels komen sinds RC-177 van de dienst image-registries; door het cluster te
        # zetten wordt de echte tabel gemeten in plaats van een gemockte mapping.
        patch("opi.api.logs_router.settings.CLUSTER_MANAGER", "odcn-production"),
    ):
        user_service.return_value.is_email_allowed.return_value = True
        response = await get_component_pods(
            _request("lid@rijksoverheid.nl"), PROJECT, deployment=DEPLOYMENT, component=COMPONENT
        )

    payload = json.loads(response.body)
    assert payload["pods"] == [
        {
            "name": EIGEN_POD,
            "ready": False,
            "image": "ghcr.io/minbzk/moza-profiel-service@sha256:2c0728ed",
            "running_since": None,
            "restart_count": 5,
            "has_previous_attempt": True,
        }
    ]
    assert payload["containers"] == ["app"]


@pytest.mark.asyncio
async def test_endpoint_lists_the_sidecars_the_log_panel_may_offer():
    """RC-565: the container picker fills itself with whatever comes back here."""
    import json

    with (
        patch("opi.api.logs_router.get_user_service") as user_service,
        patch("opi.api.logs_router.is_user_authorized_for_project", return_value=True),
        patch(
            "opi.api.logs_router.resolve_component_pods",
            AsyncMock(
                return_value=[_pod(EIGEN_POD, "pr-114-profielservice", containers=["app", "web-application-firewall"])]
            ),
        ),
    ):
        user_service.return_value.is_email_allowed.return_value = True
        response = await get_component_pods(
            _request("lid@rijksoverheid.nl"), PROJECT, deployment=DEPLOYMENT, component=COMPONENT
        )

    payload = json.loads(response.body)
    assert payload["containers"] == ["app", "web-application-firewall"]


# ---------------------------------------------------------------------------
# RC-565: ``/api/logs/{project}``, the API-key-authenticated route. The same
# guard as on the WebSocket, but without an exception here: a container this
# component may not read yields no result instead of an error, because this
# route loops over every component of the project.
# ---------------------------------------------------------------------------

API_KEY = "test-api-key"


class _ProjectStoreWithAPIKey:
    def __init__(self, data: dict[str, Any]) -> None:
        project = MagicMock()
        project.name = PROJECT
        project.api_key = API_KEY
        project.filename = f"{PROJECT}.yaml"
        project.data = data
        self._project = project

    def get(self, project_name: str) -> Any:
        return self._project if project_name == PROJECT else None


def _logs_rest_client(allowed_containers: list[str] | None, log_lines: list[str] | None = None) -> Any:
    """A client on the API-key route, with the container guard mocked on its answer.

    ``resolve_component_containers`` has its own tests (via ``resolve_component_pods`` and
    ``component_container_names``); this only measures what the ROUTE does with what that
    function returns.
    """
    from opi.api.logs_router import logs_router

    data = {
        "deployments": [
            {
                "name": DEPLOYMENT,
                "cluster": settings.CLUSTER_MANAGER,
                "namespace": PROJECT,
                "components": [{"reference": COMPONENT}],
            }
        ]
    }
    store = _ProjectStoreWithAPIKey(data)
    kubectl = MagicMock()
    kubectl.get_deployment_logs = AsyncMock(return_value=log_lines or ["line"])

    app = FastAPI()
    app.include_router(logs_router)
    return (
        TestClient(app),
        patch.multiple(
            "opi.api.logs_router",
            get_project_store=MagicMock(return_value=store),
            KubectlConnector=MagicMock(return_value=kubectl),
            get_prefixed_namespace=MagicMock(side_effect=lambda cluster, ns: f"rig-{ns}"),
            resolve_component_containers=AsyncMock(return_value=allowed_containers),
        ),
        patch("opi.http.auth.endpoint_util.get_project_store", return_value=store),
        kubectl,
    )


def test_a_container_this_component_does_not_have_yields_no_result_for_it():
    """No error, simply no line: the route loops over components."""
    import json

    client, router_patch, authz_patch, kubectl = _logs_rest_client(allowed_containers=["app"])

    with router_patch, authz_patch:
        response = client.get(
            f"/api/logs/{PROJECT}",
            params={"deployment": DEPLOYMENT, "component": COMPONENT, "container": "authorization-wall"},
            headers={"X-API-Key": API_KEY},
        )

    payload = json.loads(response.text)
    assert payload["results"] == []
    kubectl.get_deployment_logs.assert_not_called()


def test_a_container_without_any_allowed_list_yields_no_result_either():
    """``resolve_component_containers`` returns ``None`` when the component does not exist
    or runs on another cluster; that must not read as "everything is allowed"."""
    import json

    client, router_patch, authz_patch, kubectl = _logs_rest_client(allowed_containers=None)

    with router_patch, authz_patch:
        response = client.get(
            f"/api/logs/{PROJECT}",
            params={"deployment": DEPLOYMENT, "component": COMPONENT, "container": "web-application-firewall"},
            headers={"X-API-Key": API_KEY},
        )

    payload = json.loads(response.text)
    assert payload["results"] == []
    kubectl.get_deployment_logs.assert_not_called()


def test_a_sidecar_container_that_belongs_to_the_component_reaches_kubectl():
    import json

    client, router_patch, authz_patch, kubectl = _logs_rest_client(
        allowed_containers=["app", "web-application-firewall"], log_lines=["hit: rule 932"]
    )

    with router_patch, authz_patch:
        response = client.get(
            f"/api/logs/{PROJECT}",
            params={"deployment": DEPLOYMENT, "component": COMPONENT, "container": "web-application-firewall"},
            headers={"X-API-Key": API_KEY},
        )

    payload = json.loads(response.text)
    (result,) = payload["results"]
    assert result["container"] == "web-application-firewall"
    assert result["lines"] == ["hit: rule 932"]
    assert kubectl.get_deployment_logs.call_args.kwargs["container"] == "web-application-firewall"


def test_the_default_container_is_never_checked_against_the_allowed_list():
    """``app`` is always allowed: the guard only applies to a container someone ASKS for."""
    import json

    client, router_patch, authz_patch, kubectl = _logs_rest_client(allowed_containers=None)

    with router_patch, authz_patch:
        response = client.get(
            f"/api/logs/{PROJECT}",
            params={"deployment": DEPLOYMENT, "component": COMPONENT},
            headers={"X-API-Key": API_KEY},
        )

    payload = json.loads(response.text)
    (result,) = payload["results"]
    assert result["container"] == "app"
    kubectl.get_deployment_logs.assert_called_once()


# ---------------------------------------------------------------------------
# RC-431: een platformbeheerder zonder lidmaatschap komt er pas door met een
# verse step-up. Dit mag niet via een gemockte ``is_user_authorized_for_project``
# gemeten worden, want dan toetst de test de mock en niet de verbinding tussen
# de route en het echte rechtensysteem.
# ---------------------------------------------------------------------------

BEHEERDER = "beheer@rijksoverheid.nl"


def _platform_admin() -> UserService:
    service = UserService()
    service.add_allowed_email(BEHEERDER)
    service.add_platform_admins([BEHEERDER])
    return service


@pytest.mark.asyncio
async def test_a_platform_admin_without_a_fresh_step_up_is_refused_pods_of_a_project_they_are_not_a_member_of():
    from fastapi import HTTPException

    users = _platform_admin()
    with (
        patch("opi.api.logs_router.get_user_service", return_value=users),
        patch.object(project_authorization, "get_user_service", return_value=users),
        patch.object(project_authorization, "get_project_users", return_value=[]),
        pytest.raises(HTTPException) as excinfo,
    ):
        await get_component_pods(_request(BEHEERDER), PROJECT, deployment=DEPLOYMENT, component=COMPONENT)

    assert excinfo.value.status_code == 403


@pytest.mark.asyncio
async def test_a_platform_admin_with_a_fresh_step_up_sees_pods_of_a_project_they_are_not_a_member_of():
    users = _platform_admin()
    request = _request(BEHEERDER)
    request.session[STEP_UP_SESSION_KEY] = datetime.now(UTC).isoformat()
    with (
        patch("opi.api.logs_router.get_user_service", return_value=users),
        patch.object(project_authorization, "get_user_service", return_value=users),
        patch.object(project_authorization, "get_project_users", return_value=[]),
        patch("opi.api.logs_router.get_project_store", return_value=_project_store()),
        patch("opi.api.logs_router.resolve_component_pods", AsyncMock(return_value=[])),
    ):
        response = await get_component_pods(request, PROJECT, deployment=DEPLOYMENT, component=COMPONENT)

    assert response.status_code == 200


# ---------------------------------------------------------------------------
# De WebSocket: een podnaam van de client komt er niet zomaar in
# ---------------------------------------------------------------------------


def _stdout_met(regels: list[bytes]) -> Any:
    """Een stdout die deze regels levert en daarna EOF blijft geven, zoals kubectl doet."""
    resterend = list(regels)

    async def readline() -> bytes:
        if resterend:
            return resterend.pop(0)
        await asyncio.sleep(0.05)
        return b""

    stdout = MagicMock()
    stdout.readline = readline
    return stdout


@pytest.fixture
def stream_start() -> Any:
    """Een nagebootste ``stream_deployment_logs``, zodat er nooit een kubectl start."""
    process = MagicMock()
    process.stdout = MagicMock()
    process.stderr = MagicMock()
    process.pid = 4242
    process.returncode = None
    # wait() wordt afgewacht bij een omschakeling en bij het opruimen; een kale MagicMock
    # is daar niet awaitable en laat de omschakeling stil stranden.
    process.wait = AsyncMock(return_value=0)
    return AsyncMock(return_value=process)


def _client(stream_start: Any, toegestane_pods: list[dict[str, Any]]) -> Any:
    """Een app met alleen de logrouter erin, met de authenticatie afgevangen.

    De sessiecontrole zelf is hier niet aan de beurt en heeft zijn eigen toetsen; wat hier
    gemeten wordt is wat er NA het inloggen met een podnaam gebeurt.
    """
    app = FastAPI()
    app.include_router(logs_websocket_router)

    return (
        TestClient(app),
        patch.multiple(
            "opi.api.logs_websocket_router",
            _get_session_from_scope=MagicMock(
                return_value={"user": {"email": "lid@rijksoverheid.nl", "login_at": time.time()}}
            ),
            get_user_service=MagicMock(return_value=MagicMock(is_email_allowed=MagicMock(return_value=True))),
            is_user_authorized_for_project=MagicMock(return_value=True),
            get_project_store=MagicMock(return_value=_project_store()),
            resolve_component_pods=AsyncMock(return_value=toegestane_pods),
        ),
        patch.object(KubectlConnector, "stream_deployment_logs", stream_start),
        # Not mocking out the container check itself: it DERIVES its list from these pods,
        # and that is exactly what is measured here.
        patch("opi.api.logs_router.resolve_component_pods", AsyncMock(return_value=toegestane_pods)),
    )


URL = f"/api/logs/stream/{PROJECT}?deployment={DEPLOYMENT}&component={COMPONENT}"


def test_a_pod_that_is_not_this_components_starts_no_process(stream_start: Any):
    """De naam van een pod van een collega wordt geweigerd voordat kubectl iets ziet."""
    client, auth, kubectl, pods_lookup = _client(stream_start, [_pod(EIGEN_POD, "pr-114-profielservice")])

    with auth, kubectl, pods_lookup, client.websocket_connect(f"{URL}&pod={POD_VAN_EEN_COLLEGA}") as ws:
        bericht = ws.receive_json()

    assert bericht["type"] == "error"
    assert bericht["message"] == "Resource not found"
    stream_start.assert_not_called()


def test_a_valid_pod_is_followed_by_name(stream_start: Any):
    client, auth, kubectl, pods_lookup = _client(stream_start, [_pod(EIGEN_POD, "pr-114-profielservice")])

    with auth, kubectl, pods_lookup, client.websocket_connect(f"{URL}&pod={EIGEN_POD}") as ws:
        assert ws.receive_json()["status"] == "connected"
        assert ws.receive_json()["status"] == "streaming"

    stream_start.assert_called_once()
    assert stream_start.call_args.kwargs["pod_name"] == EIGEN_POD
    assert stream_start.call_args.kwargs["previous"] is False


def test_the_previous_attempt_is_requested_when_asked_for(stream_start: Any):
    client, auth, kubectl, pods_lookup = _client(stream_start, [_pod(EIGEN_POD, "pr-114-profielservice")])

    with auth, kubectl, pods_lookup, client.websocket_connect(f"{URL}&pod={EIGEN_POD}&previous=true") as ws:
        assert ws.receive_json()["status"] == "connected"
        assert ws.receive_json()["status"] == "streaming"

    assert stream_start.call_args.kwargs["previous"] is True


def test_without_a_pod_the_label_selector_stays(stream_start: Any):
    """Het gedrag van vandaag blijft het gedrag van vandaag."""
    client, auth, kubectl, pods_lookup = _client(stream_start, [_pod(EIGEN_POD, "pr-114-profielservice")])

    with auth, kubectl, pods_lookup, client.websocket_connect(URL) as ws:
        assert ws.receive_json()["status"] == "connected"
        assert ws.receive_json()["status"] == "streaming"

    assert stream_start.call_args.kwargs["pod_name"] is None


def test_a_switch_to_a_foreign_pod_is_refused_and_starts_no_process(stream_start: Any):
    """Dezelfde grendel op switch: anders is een geopende verbinding de omweg eromheen."""
    client, auth, kubectl, pods_lookup = _client(stream_start, [_pod(EIGEN_POD, "pr-114-profielservice")])

    with auth, kubectl, pods_lookup, client.websocket_connect(URL) as ws:
        ws.receive_json()
        ws.receive_json()
        stream_start.reset_mock()

        ws.send_json({"action": "switch", "component": COMPONENT, "pod": POD_VAN_EEN_COLLEGA})
        bericht = ws.receive_json()

    assert bericht["type"] == "error"
    stream_start.assert_not_called()


def test_a_switch_to_an_own_pod_restarts_the_stream_on_that_pod(stream_start: Any):
    client, auth, kubectl, pods_lookup = _client(stream_start, [_pod(EIGEN_POD, "pr-114-profielservice")])

    with auth, kubectl, pods_lookup, client.websocket_connect(URL) as ws:
        ws.receive_json()
        ws.receive_json()
        stream_start.reset_mock()

        ws.send_json({"action": "switch", "component": COMPONENT, "pod": EIGEN_POD, "previous": True})
        assert ws.receive_json()["status"] == "switching"
        gestroomd = ws.receive_json()

    assert gestroomd["status"] == "streaming"
    assert gestroomd["pod"] == EIGEN_POD
    assert gestroomd["previous"] is True
    assert stream_start.call_args.kwargs["pod_name"] == EIGEN_POD
    assert stream_start.call_args.kwargs["previous"] is True


def test_the_previous_attempt_actually_delivers_its_lines(stream_start: Any):
    """Een afgesloten logboek moet WEL binnenkomen; alleen het opnieuw aanhaken vervalt.

    Deze toets bestaat omdat het mis ging. De voorwaarde die het aanhaken uitzet stond
    boven aan de leeslus in plaats van bij het aanhaakbesluit, en sloeg daarmee de
    ``readline`` zelf over: op de sandbox gaf de vorige poging nul regels terwijl
    ``kubectl logs --previous`` er twee had (gemeten 28 augustus 2026). Het commando was
    goed opgebouwd, dus de commandotoets bleef groen - dit is de toets die het wel ziet.
    """
    process = stream_start.return_value
    process.stdout = _stdout_met(
        [b"ERROR Migration checksum mismatch for migration 4\n", b"FATAL Flyway validation failed, shutting down\n"]
    )
    client, auth, kubectl, pods_lookup = _client(
        stream_start, [_pod(EIGEN_POD, "pr-114-profielservice", ready=False, restarts=5)]
    )

    regels = []
    with auth, kubectl, pods_lookup, client.websocket_connect(f"{URL}&pod={EIGEN_POD}&previous=true") as ws:
        while len(regels) < 2:
            bericht = ws.receive_json()
            if bericht["type"] == "log":
                regels.append(bericht["line"])

    assert regels == [
        "ERROR Migration checksum mismatch for migration 4",
        "FATAL Flyway validation failed, shutting down",
    ]


# ---------------------------------------------------------------------------
# RC-431: dezelfde grens als bij ``get_component_pods``, maar op de handshake
# van de WebSocket, met de echte ``is_user_authorized_for_project``.
# ---------------------------------------------------------------------------


def _client_met_echte_autorisatie(stream_start: Any, users: UserService, *, fresh: bool) -> Any:
    app = FastAPI()
    app.include_router(logs_websocket_router)
    session: dict[str, Any] = {"user": {"email": BEHEERDER, "login_at": time.time()}}
    if fresh:
        session[STEP_UP_SESSION_KEY] = datetime.now(UTC).isoformat()

    return (
        TestClient(app),
        patch.multiple(
            "opi.api.logs_websocket_router",
            _get_session_from_scope=MagicMock(return_value=session),
            get_user_service=MagicMock(return_value=users),
            get_project_store=MagicMock(return_value=_project_store()),
            resolve_component_pods=AsyncMock(return_value=[_pod(EIGEN_POD, "pr-114-profielservice")]),
        ),
        patch.object(project_authorization, "get_user_service", return_value=users),
        patch.object(project_authorization, "get_project_users", return_value=[]),
        patch.object(KubectlConnector, "stream_deployment_logs", stream_start),
    )


def test_a_platform_admin_without_a_fresh_step_up_cannot_open_the_log_stream(stream_start: Any):
    users = _platform_admin()
    client, auth, authz_users, authz_members, kubectl = _client_met_echte_autorisatie(stream_start, users, fresh=False)

    with (
        auth,
        authz_users,
        authz_members,
        kubectl,
        pytest.raises(WebSocketDisconnect) as weigering,
        client.websocket_connect(URL),
    ):
        pass

    assert weigering.value.code == 4003
    stream_start.assert_not_called()


def test_a_platform_admin_with_a_fresh_step_up_can_open_the_log_stream(stream_start: Any):
    users = _platform_admin()
    client, auth, authz_users, authz_members, kubectl = _client_met_echte_autorisatie(stream_start, users, fresh=True)

    with auth, authz_users, authz_members, kubectl, client.websocket_connect(URL) as ws:
        assert ws.receive_json()["status"] == "connected"
        assert ws.receive_json()["status"] == "streaming"

    stream_start.assert_called_once()


# ---------------------------------------------------------------------------
# RC-565: the container choice. Same guard as on the pod, and for the same
# reason: ``kubectl logs -c <name>`` does not look at which component a
# container belongs to, so a name from the client is looked up first.
# ---------------------------------------------------------------------------

POD_WITH_SIDECARS = [_pod(EIGEN_POD, "pr-114-profielservice", containers=["app", "web-application-firewall"])]


def test_the_container_list_leads_with_the_application_container():
    """Even without pods: a component scaled to zero keeps the choice it had."""
    assert component_container_names(POD_WITH_SIDECARS) == ["app", "web-application-firewall"]
    assert component_container_names([]) == ["app"]


def test_the_log_of_the_authorization_wall_is_not_offered():
    """Measured on oauth2-proxy v7.7.1: the log names the full request URI, query string
    included.

    That carries values from visitors, so the container cannot be chosen. It is withheld
    here and not only in the picker, because the server decides what may be read.
    """
    pods = [_pod(EIGEN_POD, "pr-114-profielservice", containers=["app", "authorization-wall"])]
    assert component_container_names(pods) == ["app"]


def test_the_sidecar_log_is_followed_by_container_name(stream_start: Any):
    client, auth, kubectl, pods_lookup = _client(stream_start, POD_WITH_SIDECARS)

    with auth, kubectl, pods_lookup, client.websocket_connect(f"{URL}&container=web-application-firewall") as ws:
        assert ws.receive_json()["status"] == "connected"
        assert ws.receive_json()["status"] == "streaming"

    assert stream_start.call_args.kwargs["container"] == "web-application-firewall"


def test_a_container_this_component_does_not_have_starts_no_process(stream_start: Any):
    """An unknown name, and the name of a sidecar this component does not carry."""
    client, auth, kubectl, pods_lookup = _client(stream_start, POD_WITH_SIDECARS)

    for name in ("does-not-exist", "authorization-wall"):
        with auth, kubectl, pods_lookup, client.websocket_connect(f"{URL}&container={name}") as ws:
            message = ws.receive_json()

        assert message["type"] == "error", name
        assert message["message"] == "Resource not found"
    stream_start.assert_not_called()


def test_a_switch_to_a_container_of_another_component_is_refused(stream_start: Any):
    """Same guard on switch: otherwise an open connection is the way around it."""
    client, auth, kubectl, pods_lookup = _client(stream_start, POD_WITH_SIDECARS)

    with auth, kubectl, pods_lookup, client.websocket_connect(URL) as ws:
        ws.receive_json()
        ws.receive_json()
        stream_start.reset_mock()

        ws.send_json({"action": "switch", "component": COMPONENT, "container": "authorization-wall"})
        message = ws.receive_json()

    assert message["type"] == "error"
    stream_start.assert_not_called()


def test_a_switch_to_an_own_container_restarts_the_stream_on_it(stream_start: Any):
    client, auth, kubectl, pods_lookup = _client(stream_start, POD_WITH_SIDECARS)

    with auth, kubectl, pods_lookup, client.websocket_connect(URL) as ws:
        ws.receive_json()
        ws.receive_json()
        stream_start.reset_mock()

        ws.send_json({"action": "switch", "component": COMPONENT, "container": "web-application-firewall"})
        assert ws.receive_json()["status"] == "switching"
        streamed = ws.receive_json()

    assert streamed["container"] == "web-application-firewall"
    assert stream_start.call_args.kwargs["container"] == "web-application-firewall"


def test_a_component_switch_falls_back_to_the_application_container(stream_start: Any):
    """A container belongs to ONE component, like a pod does: the new component's sidecars
    can be different ones, so a switch without a container name goes back to app."""
    client, auth, kubectl, pods_lookup = _client(stream_start, POD_WITH_SIDECARS)

    with auth, kubectl, pods_lookup, client.websocket_connect(f"{URL}&container=web-application-firewall") as ws:
        ws.receive_json()
        ws.receive_json()
        stream_start.reset_mock()

        with patch(
            "opi.api.logs_websocket_router.get_project_store",
            MagicMock(return_value=_project_store([COMPONENT, "betaalservice"])),
        ):
            ws.send_json({"action": "switch", "component": "betaalservice"})
            assert ws.receive_json()["status"] == "switching"
            assert ws.receive_json()["status"] == "streaming"

    assert stream_start.call_args.kwargs["container"] == "app"
