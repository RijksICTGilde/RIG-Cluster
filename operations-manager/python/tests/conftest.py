"""
Shared pytest fixtures for all tests.

This module provides common fixtures used across unit and integration tests.
"""

# LOTC_STRICT and ENVIRONMENT are set in the root conftest.py: this one is too late for a
# run that collects security_tests beside tests, because that directory's conftest imports
# opi.core.config first.

import asyncio
import os
import subprocess
import time
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from opi.core.db import Base

# Load every app module with the real settings before any test patches them. A module first
# imported while mock_settings is active binds `settings` to the MagicMock for the rest of the
# session, so a later test fails or passes depending on which tests ran before it.
from opi.server import create_app
from opi.services.user_otp_service import OtpStatus, OtpVerification
from opi.utils.age import generate_age_key_pair
from sqlalchemy import Engine, create_engine, text
from tests.docker_runtime import DockerError, container_state, docker
from tests.image_pins import REPO_ROOT, pinned_image
from tests.kubectl_probe import kubectl_arrangement_for
from tests.platform_image_fixtures import IMAGE_SETTINGS, TEST_IMAGES

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterator

    from fastapi import FastAPI


def write_private_file(path: Path, content: str) -> Path:
    """Write a key or token file the way ``age-keygen -o`` leaves one: owner-readable only.

    ``require_private_file`` refuses anything wider, so a test that writes one with the
    default umask is testing a file no tool here accepts.
    """
    path.write_text(f"{content}\n")
    path.chmod(0o600)
    return path


@pytest.fixture(scope="session")
def make_age_keypair() -> Callable[[], tuple[str, str]]:
    """A factory that mints a throwaway AGE keypair, generated for this test run only.

    A test that needs a key makes one, so no fixed key has to sit in the tree. That is what keeps
    the scanner believable: it alarms on any valid ``AGE-SECRET-KEY-``, and an alarm with known
    findings in it is one people learn to walk around. A working private key in the tree also
    opens the encrypted values that sit elsewhere in it, and pytest prints the decrypted value
    on a red assertion.

    Session scope, because ``age-keygen`` is a subprocess and the pair is immutable -- but the
    factory is called per test that wants one, so a test needing two distinct keys just calls it
    twice.

    Requires the ``age-keygen`` binary. Tests that use this should skip without it, the way
    ``test_sops_skip_unchanged`` and the rotation tests do.
    """

    def make() -> tuple[str, str]:
        """Returns (private_key, public_key)."""
        return generate_age_key_pair()

    return make


@pytest.fixture(scope="session")
def age_keypair(make_age_keypair: Callable[[], tuple[str, str]]) -> tuple[str, str]:
    """One throwaway AGE keypair as ``(private_key, public_key)``, for the whole run."""
    return make_age_keypair()


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Captures asyncio.sleep durations without actually waiting."""
    captured: list[float] = []
    real_sleep = asyncio.sleep

    async def _fake_sleep(delay: float, *args: Any, **kwargs: Any) -> None:
        captured.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)
    return captured


@pytest.fixture
def mock_kubectl_connected() -> Any:
    """Mock KubectlConnector to appear connected without actual cluster."""
    with patch("opi.connectors.kubectl.KubectlConnector.is_connected", True):
        yield


@pytest.fixture
def mock_kubectl_logs() -> Any:
    """Mock kubectl log streaming for testing without a real cluster."""

    async def mock_get_logs(deployment_name: str, namespace: str, lines: int = 100) -> list[str]:
        return [f"2024-01-01T00:00:0{i}Z INFO: Log line {i} from {deployment_name}" for i in range(min(lines, 10))]

    # Patch where it's used (in logs_router), not where it's defined
    with patch("opi.api.logs_router.KubectlConnector") as mock_class:
        mock_instance = MagicMock()
        mock_instance.get_deployment_logs = mock_get_logs
        mock_class.return_value = mock_instance
        yield mock_class


@pytest.fixture
def mock_kubectl_command() -> Any:
    """Mock kubectl command execution."""

    async def mock_run(
        args: list[str],
        env: dict[str, str] | None = None,
        stdin_input: str | None = None,
    ) -> tuple[str, str, int]:
        return ("Success", "", 0)

    with patch("opi.connectors.kubectl.KubectlConnector._run_kubectl_command") as mock:
        mock.side_effect = mock_run
        yield mock


@pytest.fixture
def mock_session() -> dict[str, Any]:
    """Mock authenticated session for testing protected endpoints."""
    return {
        "user_id": "test-user-id",
        "email": "test@example.com",
        "projects": ["test-project"],
        "created_at": "2024-01-01T00:00:00Z",
        "roles": ["admin"],
    }


@pytest.fixture
def mock_project_service() -> Any:
    """Mock project service for testing without database."""

    class MockProjectInfo:
        def __init__(self, name: str, api_key: str = "test-api-key-12345") -> None:
            self.name = name
            self.api_key = api_key
            # Leden en hun tokens (RC-322): het handhavingspunt zoekt hier eerst, en valt
            # pas daarna terug op de oude projectsleutel hierboven.
            self.users: list[Any] = []
            self.data = {
                "deployments": [
                    {
                        "name": "main",
                        "cluster": "local",
                        "components": [
                            {"reference": "web"},
                            {"reference": "api"},
                        ],
                    }
                ]
            }

    class MockProjectStore:
        """Mirrors the ProjectStore read interface.

        Deliberately does NOT expose the old ProjectService methods
        (get_project/get_all_projects). This fixture patches get_project_store,
        so offering both interfaces would let production drift onto one of them
        while the tests keep passing against the other -- which is exactly how
        the logs endpoints ended up broken behind a green suite.
        """

        def __init__(self) -> None:
            self._projects = {
                "test-project": MockProjectInfo("test-project", "test-api-key-12345"),
            }

        def get(self, project_name: str) -> MockProjectInfo | None:
            return self._projects.get(project_name)

        def get_all(self) -> list[MockProjectInfo]:
            return list(self._projects.values())

    # Patch in both locations: endpoint_util (for auth) and logs_router (for usage)
    mock_service = MockProjectStore()
    with (
        patch("opi.http.auth.endpoint_util.get_project_store", return_value=mock_service),
        patch("opi.api.logs_router.get_project_store", return_value=mock_service),
    ):
        yield mock_service


@pytest.fixture(autouse=True)
def no_open_project_deletion() -> Any:
    """The default state of every test: no project deletion is on its way.

    ``edit_project_file`` asks the task queue before it accepts a change (RC-598), and
    without an answer here every API write test would need a task service of its own. A
    test that measures the guard patches the same name with its own answer.
    """
    service = MagicMock()
    service.has_open_task = AsyncMock(return_value=False)
    with patch("opi.http.project_edit.get_task_service", return_value=service):
        yield service


@pytest.fixture
def mock_settings() -> Any:
    """Mock settings for testing."""
    with patch("opi.core.config.settings") as mock_settings:
        mock_settings.CLUSTER_MANAGER = "local"
        mock_settings.DEBUG = True
        mock_settings.SECRET_KEY = "test-secret-key-for-testing-only"
        mock_settings.OIDC_DISABLED = True
        mock_settings.KEYCLOAK_URL = ""
        mock_settings.PROMETHEUS_EXTERNAL_URL = ""
        mock_settings.PROMETHEUS_URL = ""
        # Real int, not a bare MagicMock: create_app() reads this to wire SessionMiddleware,
        # and numeric comparisons on it must work even when this mock is in effect.
        mock_settings.SESSION_MAX_AGE_SECONDS = 28800
        # De body-limit (RC-367) rekent met deze twee bij elk verzoek op een uploadroute.
        mock_settings.ATTACHMENT_BODY_LIMIT_FACTOR = 16
        mock_settings.IMAGE_UPLOAD_MAX_SIZE_MB = 5120
        # Een echte lege string: /health zet het proefdoel-token als responseheader zodra
        # het waar-achtig is, en een kale MagicMock is dat. Starlette weigerde die header
        # met een TypeError, waardoor /health onder deze fixture niet te meten was.
        mock_settings.SECURITY_PROOF_TOKEN = ""
        # Ook echte ints, om dezelfde reden: opi/http/rate_limiter.py rekent bij import met
        # deze waarden om zijn emmers te bouwen, en retry_after_seconds vergelijkt met de
        # max. Een kale MagicMock gaf een TypeError bij de import van de module, en dan
        # viel elke test die create_app() bouwt om op de fixture.
        mock_settings.AUTH_FAILURE_LIMIT_PER_MINUTE = 10
        mock_settings.API_RATE_LIMIT_PER_MINUTE = 600
        mock_settings.API_RATE_LIMIT_BURST = 120
        mock_settings.RATE_LIMIT_RETRY_AFTER_MAX_SECONDS = 60
        # Zelfde reden: opi/utils/client_ip.py vergelijkt TRUSTED_PROXY_HOPS met een int
        # (`hops > 0`), en een kale MagicMock geeft daar dezelfde TypeError.
        mock_settings.TRUSTED_PROXY_HOPS = 0
        yield mock_settings


@pytest.fixture
def clone_route_without_guard_and_encryption() -> Iterator[None]:
    """Een kloonroute toetsen op haar payload, niet op de bron-guard en de versleuteling.

    De guard doet een naamsopzoeking en de versleuteling vraagt de AGE-sleutel van het
    cluster. Beide hebben hun eigen tests in ``test_external_clone_source.py``.

    v1 heeft geen ``clone_source_refusal`` meer zodra zijn kloonroutes weg zijn (RC-530,
    B12); ``_encrypt_for_task`` blijft wel, want de v2-kloonroutes hergebruiken v1's
    requestmodellen (en daarmee die versleuteling).
    """

    async def _unencrypted(secret: str) -> str:
        return secret

    with (
        patch("opi.api.v2.router.clone_source_refusal", AsyncMock(return_value=None)),
        patch("opi.api.router._encrypt_for_task", _unencrypted),
    ):
        yield


@pytest.fixture
def api_key() -> str:
    """API key for testing authenticated endpoints."""
    return "test-api-key-12345"


@pytest.fixture(scope="session")
def app_eenmaal() -> FastAPI:
    """Build create_app() once per session; reuse across tests to avoid rebuild cost."""
    return create_app()


@pytest.fixture
def app_schoon(app_eenmaal: FastAPI) -> Iterator[FastAPI]:
    """De gedeelde app met app.state teruggezet na de toets.

    Zonder dit lekt een mock die een toets op app.state zet naar elke volgende toets in
    hetzelfde proces, en CI shardt, dus die verzameling is daar anders dan lokaal.
    """
    bewaard = dict(app_eenmaal.state._state)
    yield app_eenmaal
    app_eenmaal.state._state.clear()
    app_eenmaal.state._state.update(bewaard)


@pytest.fixture
def test_client(mock_settings: Any, app_schoon: FastAPI) -> TestClient:
    """
    Synchronous test client for simple API tests.

    Note: For WebSocket tests, use async_client instead.
    """
    return TestClient(app_schoon)


@pytest.fixture
async def async_client(mock_settings: Any, app_schoon: FastAPI) -> AsyncGenerator[AsyncClient]:
    """
    Async test client for WebSocket and async endpoint tests.

    Example usage:
        async def test_endpoint(async_client):
            response = await async_client.get("/api/health")
            assert response.status_code == 200
    """
    transport = ASGITransport(app=app_schoon)
    async with AsyncClient(transport=transport, base_url="http://test", timeout=30.0) as client:
        yield client


@pytest.fixture
def temp_kubeconfig(tmp_path: Any) -> str:
    """Create a temporary kubeconfig file for testing."""
    kubeconfig_content = """
apiVersion: v1
kind: Config
clusters:
- cluster:
    server: https://test-cluster:6443
    certificate-authority-data: dGVzdC1jYQ==
  name: test-cluster
contexts:
- context:
    cluster: test-cluster
    user: test-user
  name: test-context
current-context: test-context
users:
- name: test-user
  user:
    token: test-token
"""
    kubeconfig_path = tmp_path / "kubeconfig"
    kubeconfig_path.write_text(kubeconfig_content)
    return str(kubeconfig_path)


@pytest.fixture
def mock_cluster_config() -> Any:
    """Mock cluster configuration for testing."""
    # Patch where it's used (in logs_router), not where it's defined
    with patch("opi.api.logs_router.get_prefixed_namespace") as mock:
        mock.return_value = "test-namespace"
        yield mock


@pytest.fixture
def stub_platform_repo_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep a refresh handler's git sync out of a test that does not measure it.

    ``handle_refresh_project`` and ``handle_refresh_deployment`` pull in external commits
    in the deployments repo and the argo repo (RC-423), and that is real network.
    """

    async def nothing() -> None:
        return None

    monkeypatch.setattr("opi.runtime.tasks.task_handlers_operations.sync_platform_repos", nothing)


@pytest.fixture(autouse=True)
def platform_images_for_tests() -> Any:
    """Let every render and every setting use the test versions instead of the real ones."""
    from opi.core.config import settings

    # Its own context and not the `monkeypatch` fixture: that fixture would then exist for
    # every test, and its undo runs after `reset_kubectl_singleton` closes the cluster gate,
    # which leaves the gate's subprocess wrapper in place for the rest of the session.
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("opi.core.platform_images.platform_images", lambda: dict(TEST_IMAGES))
        for setting, key in IMAGE_SETTINGS.items():
            mp.setattr(settings, setting, TEST_IMAGES[key])
        yield


@pytest.fixture(autouse=True)
def reset_kubectl_singleton(request: pytest.FixtureRequest) -> Any:
    """Reset the KubectlConnector singleton between tests, and keep its cluster probe out of
    the layers that have no cluster (see ``tests/kubectl_probe.py``)."""
    from opi.connectors.kubectl import KubectlConnector

    KubectlConnector._instance = None
    with kubectl_arrangement_for(request.node):
        yield
    KubectlConnector._instance = None


@pytest.fixture(autouse=True)
def reset_readiness_state() -> Any:
    """Reset readiness singleton and mark all services as ready for tests."""
    import opi.core.readiness as readiness_module

    # Reset the singleton so each test starts fresh
    readiness_module._state = None
    state = readiness_module.get_readiness_state()
    state.database.mark_ready()
    state.keycloak.mark_ready()
    state.oauth.mark_ready()
    state.projects.mark_ready()
    yield
    # Clean up after test
    readiness_module._state = None


@pytest.fixture(autouse=True)
def elevated_by_default() -> Any:
    """A test of what a platform admin may do starts elevated; a test of the opposite says so.

    ``tests/test_elevated_platform_admin.py`` covers the admin without a step-up. The state
    is only set here for calls that skip the middleware, which sets it on every request.
    """
    from opi.services.step_up import step_up_fresh

    token = step_up_fresh.set(True)
    yield
    step_up_fresh.reset(token)


@pytest.fixture
def api_step_up() -> Any:
    """The bearer token of this test carries a fresh step-up, for a token with a ``sid``."""
    with patch("opi.services.api_step_up_service.ApiStepUpService.is_fresh", AsyncMock(return_value=True)):
        yield


@pytest.fixture(autouse=True)
def no_api_step_up() -> Any:
    """No API caller has a step-up unless a test gives it one, and no test needs the table for that."""
    with patch("opi.services.api_step_up_service.ApiStepUpService.is_fresh", AsyncMock(return_value=False)):
        yield


@pytest.fixture(autouse=True)
def reset_actor_context() -> Any:
    """Reset the actor contextvar between tests, so one test's set_actor call can never
    leak into another test's assertions."""
    from opi.core.actor import ACTOR_UNKNOWN, actor

    token = actor.set(ACTOR_UNKNOWN)
    yield
    actor.reset(token)


@pytest.fixture(autouse=True)
def reset_mark_audit_run() -> Any:
    """Reset the reconciliation-run contextvar between tests, so one test's ``set_run``
    (a dry-run, a grace period) can never leak into another test's audit rows."""
    from opi.services.mark_audit import _run

    token = _run.set(None)
    yield
    _run.reset(token)


@pytest.fixture(autouse=True)
def reset_rate_limiters() -> Any:
    """Leegt de emmers van de limiters tussen tests.

    De faaltellers en de grove grens staan op moduleniveau, dus zonder dit telt een test
    de mislukte authenticatiepogingen van de vorige mee en krijgt hij een 429 waar hij een
    401 toetst. Het aantal tests dat met een foute sleutel klopt ligt boven de grens.
    """
    from opi.http.rate_limiter import API_FLOOD_LIMITER, AUTH_FAILURE_PER_CLIENT, AUTH_FAILURE_PER_KEY

    limiters = (AUTH_FAILURE_PER_CLIENT, AUTH_FAILURE_PER_KEY, API_FLOOD_LIMITER)

    def leeg() -> None:
        for limiter in limiters:
            limiter._tokens.clear()
            limiter._last_update.clear()
            limiter._ip_tokens.clear()
            limiter._ip_last_update.clear()
            limiter._new_client_timestamps.clear()

    leeg()
    yield
    leeg()


# --- Real Postgres for ORM-backed repository tests (RC-5 persistence phase 2) --------
# Een ECHTE Postgres, zodat de ORM-repositories van de diensten tegen echt SQL draaien
# (ON CONFLICT-uniciteit, transacties) en niet tegen mocks.
#
# Eén server met een vaste naam, die blijft staan; per pytest-sessie een eigen database
# erin. Dat is de hele regeling, en ze vervangt drie mechanismen die er eerder omheen
# stonden (een wegwerpcontainer per run, een label met de pid van de maker, een veeg over
# achtergebleven containers, en Ryuk met een socket-override). Wat die moesten dekken was
# steeds hetzelfde: een run die hard eindigt laat zijn Postgres draaien, want die container
# hangt onder de Docker-daemon en niet onder pytest. Gemeten op 20 augustus 2026 stonden er
# elf, de oudste 45 uur.
#
# Een container die per definitie blijft staan kan dat niet lekken. Er is er één per
# sessie, zijn naam volgt uit de sessie, en opruimen is gewoon werk dat een mens doet:
#
#     task test-db-stop     # docker rm -f <de container van deze sessie>
#     task test-db-reset    # weg en opnieuw
#
# Het lek verhuist daarmee naar de databases IN die server, en dat is een ruil die de
# moeite waard is: die kosten niets, zijn onzichtbaar, en de veeg hieronder haalt ze weg
# zodra hun maker dood is.

#: A fixed name, because that is what this whole design relies on: what a human can name,
#: a human can clean up. In a dclaude session it gets the session name appended, because
#: those sessions share the docker daemon and the host network, and a container belongs to
#: the session that started it.
_SESSION_HOST = os.environ.get("HOSTNAME", "")
ZAD_TEST_PG_CONTAINER = os.environ.get("ZAD_TEST_PG_CONTAINER") or (
    f"zad-test-postgres-{_SESSION_HOST}" if _SESSION_HOST.startswith("dclaude-") else "zad-test-postgres"
)
#: Het manifest dat de PostgreSQL van het platform pint.
PLATFORM_POSTGRES_CLUSTER = "infrastructure/bootstrap/infrastructure/postgresql/database/base/cluster.yaml"
#: Een ORM-toets meet alleen tegen wat productie draait (ZAD_TEST_PG_IMAGE in de omgeving overschrijft dit).
ZAD_TEST_PG_IMAGE = os.environ.get("ZAD_TEST_PG_IMAGE") or pinned_image(PLATFORM_POSTGRES_CLUSTER)
ZAD_TEST_PG_PASSWORD = "zadtest"
#: The CNPG image does not start on its own; this script does what the operator does. See
#: there. The text travels as an argument rather than a mount: a session talks to the
#: host's daemon, and a path from this worktree does not exist there.
ZAD_TEST_PG_START = REPO_ROOT / "scripts/postgres-standalone-start.sh"
#: Only matters when CREATING. If the container already exists, we read its real port
#: from Docker; that is authoritative, otherwise a second run talks to a port nothing
#: listens on. Unset means a free port, so two sessions on the same host network do not
#: collide.
ZAD_TEST_PG_PORT = os.environ.get("ZAD_TEST_PG_PORT")
#: Prefix van de database per run: ``zadtest_<namespace>_<pid>_<epoch>``. De pid maakt een
#: verweesde database herkenbaar, de namespace zegt of we die pid mogen geloven.
#: Bewust niet ``zad_test_``: de veeg van oudere takken leest die naam als ``zad_test_<pid>``,
#: crasht op deze vorm in ``os.kill`` en geeft alle ORM-tests van die run een ERROR.
ZAD_TEST_DB_PREFIX = "zadtest_"
#: Een database uit een VREEMDE pid-namespace mag pas weg als geen enkele run nog zo lang
#: kan draaien. De volledige suite doet zo'n 27 minuten.
ZAD_TEST_DB_MAX_LEEFTIJD_S = 12 * 3600


class TestPostgresError(DockerError):
    """De test-Postgres is er niet en kan er niet komen. Luid falen, nooit stil."""


_docker = partial(docker, fout=TestPostgresError)


def _container_staat() -> tuple[bool, str]:
    """(draait hij, op welk image). Bestaat hij niet, dan (False, "")."""
    return container_state(ZAD_TEST_PG_CONTAINER, fout=TestPostgresError)


def _wacht_tot_hij_luistert(seconden: int = 60) -> None:
    """Wacht tot de ECHTE server luistert, niet tot de init-server van de opstart.

    De toets gaat over TCP (``-h 127.0.0.1``) en niet over de unix-socket. Dat is het hele
    punt: bij een koude start zet de opstart eerst een tijdelijke server op om initdb en de
    init-stappen te draaien, en die start hij met ``listen_addresses=''``, dus alleen op de
    socket. Een ``pg_isready`` zonder host slaagt daar al tegen, waarna de
    entrypoint hem stopt en de echte server start. In dat gat verdwijnt de socket, en de
    eerste query erna valt erin met "No such file or directory". Dat kostte op een koude
    runner alle ORM-tests in een keer, en viel lokaal nooit op omdat de container daar al
    warm stond.
    """
    import time

    einde = time.monotonic() + seconden
    while time.monotonic() < einde:
        klaar = _docker("exec", ZAD_TEST_PG_CONTAINER, "pg_isready", "-U", "postgres", "-h", "127.0.0.1", check=False)
        if klaar.returncode == 0:
            return
        time.sleep(0.5)
    logboek = _docker("logs", "--tail", "20", ZAD_TEST_PG_CONTAINER, check=False).stdout
    raise TestPostgresError(f"'{ZAD_TEST_PG_CONTAINER}' werd niet klaar binnen {seconden}s. Laatste regels:\n{logboek}")


def _zorg_voor_container() -> str:
    """Start de vaste Postgres als hij er niet is, en geef zijn poort op de host terug.

    Draait hij al, dan blijft hij draaien: hergebruik is het punt. Draait hij op een ander
    image dan we hier vragen, dan gaat hij eraf en komt hij terug -- anders test een
    volgende versie stilzwijgend tegen de oude.
    """
    draait, image = _container_staat()
    if draait and image != ZAD_TEST_PG_IMAGE:
        _docker("rm", "-f", ZAD_TEST_PG_CONTAINER)
        draait = False
    elif not draait and image:
        # Bestaat maar staat stil (machine herstart, handmatig gestopt): opnieuw beginnen
        # is voorspelbaarder dan een oude container weer aanzetten.
        _docker("rm", "-f", ZAD_TEST_PG_CONTAINER)

    if not draait:
        gemaakt = _docker(
            "run",
            "-d",
            "--name",
            ZAD_TEST_PG_CONTAINER,
            "-e",
            f"POSTGRES_PASSWORD={ZAD_TEST_PG_PASSWORD}",
            "-p",
            f"127.0.0.1:{ZAD_TEST_PG_PORT}:5432" if ZAD_TEST_PG_PORT else "127.0.0.1::5432",
            ZAD_TEST_PG_IMAGE,
            "bash",
            "-c",
            ZAD_TEST_PG_START.read_text(),
            check=False,
            timeout=180,
        )
        # Twee suites die tegelijk beginnen zien allebei geen container en doen allebei dit
        # commando; een van de twee krijgt "name already in use". Dat is geen fout maar het
        # antwoord: de ander was eerder. Alleen als er daarna nog steeds niets draait, is er
        # echt iets mis.
        if gemaakt.returncode != 0 and not _container_staat()[0]:
            raise TestPostgresError(
                f"'{ZAD_TEST_PG_CONTAINER}' kon niet starten: {gemaakt.stderr.strip()}\n"
                f"Zit poort {ZAD_TEST_PG_PORT or '(vrij gekozen)'} bezet, zet dan ZAD_TEST_PG_PORT."
            )

    _wacht_tot_hij_luistert()
    poort = _docker("port", ZAD_TEST_PG_CONTAINER, "5432/tcp").stdout.strip().splitlines()[0]
    return poort.rsplit(":", 1)[1]


def _psql(sql: str) -> str:
    """Eén statement op de onderhoudsdatabase, via de container zelf.

    Bewust met ``docker exec`` en niet met een driver: dit draait in een sessie-fixture,
    die synchroon is, en zo hoeft er geen tweede verbindingsweg (en geen event loop) naast
    die van de tests te bestaan.
    """
    klaar = _docker(
        "exec",
        "-e",
        f"PGPASSWORD={ZAD_TEST_PG_PASSWORD}",
        ZAD_TEST_PG_CONTAINER,
        "psql",
        "-U",
        "postgres",
        "-d",
        "postgres",
        "-tAc",
        sql,
    )
    return klaar.stdout.strip()


def _maker_leeft(pid_tekst: str) -> bool:
    """Leeft het proces dat dit maakte nog?

    Geen leesbare pid betekent iets van voor deze regeling, en die run is hoe dan ook
    voorbij: niet levend dus. Een pid die we niet mogen signaleren (PermissionError) leeft
    wel; alleen kijken mag altijd, dus die fout betekent "bestaat, maar is niet van ons".
    """
    try:
        pid = int(pid_tekst)
    except ValueError:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _pid_namespace() -> str:
    """Alleen binnen deze namespace zegt ``os.kill`` iets over een pid."""
    try:
        return str(os.stat("/proc/self/ns/pid").st_ino)
    except OSError:
        return "0"


def _is_wees(naam: str, nu: float) -> bool:
    """Bij twijfel nee: een wees kost niets, een weggehaalde levende database alle ORM-tests.

    Databases met het oude prefix ``zad_test_`` ziet de veeg niet; die haalt
    ``task test-db-reset`` weg.
    """
    namespace, _, rest = naam.removeprefix(ZAD_TEST_DB_PREFIX).partition("_")
    pid, _, gemaakt = rest.partition("_")
    if not pid or not gemaakt:
        return False
    if namespace == _pid_namespace():
        return not _maker_leeft(pid)
    try:
        return nu - float(gemaakt) > ZAD_TEST_DB_MAX_LEEFTIJD_S
    except ValueError:
        return False


def _ruim_verweesde_databases_op() -> None:
    """Weg met de databases van runs die niet meer draaien.

    Hergebruik van pids kan een wees even laten staan; die valt bij een volgende run
    alsnog om. Een database van een LEVENDE run blijft staan, en dat is niet vrijblijvend:
    hier draaien suites naast elkaar (agents in eigen worktrees en in eigen containers), en
    dat is precies waarom elke run zijn eigen database heeft in plaats van zijn eigen
    container.
    """
    nu = time.time()
    namen = _psql(f"SELECT datname FROM pg_database WHERE datname LIKE '{ZAD_TEST_DB_PREFIX}%'")
    for naam in namen.splitlines():
        naam = naam.strip()
        if naam and _is_wees(naam, nu):
            _psql(f'DROP DATABASE IF EXISTS "{naam}" WITH (FORCE)')


# --- Het harnas voor een migratietoets ------------------------------------------------
#
# Een migratie toets je op een LEGE database met ``alembic upgrade`` erover, en niet op de
# database van ``orm_db``: die krijgt zijn tabellen uit de modellen en zou de migratie
# juist overslaan. Dit staat hier omdat meer dan een migratietoets het nodig heeft.

ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"


def _alembic_config() -> Config:
    config = Config(str(ALEMBIC_INI))
    config.set_main_option("script_location", str(ALEMBIC_INI.parent / "opi" / "migrations"))
    return config


def alembic_script_directory() -> ScriptDirectory:
    """De migratieketen, los van een database. Voor een toets op de revisies zelf."""
    return ScriptDirectory.from_config(_alembic_config())


def _alembic_run(engine: Engine, destination: str, omhoog: bool) -> None:
    """``alembic upgrade`` of ``downgrade`` op deze engine, zonder de URL uit env.py."""
    config = _alembic_config()
    script = ScriptDirectory.from_config(config)

    def steps(rev, _context):
        revs = script._upgrade_revs if omhoog else script._downgrade_revs
        return revs(destination, rev)

    with (
        engine.connect() as connection,
        EnvironmentContext(config, script, fn=steps, destination_rev=destination) as env,
    ):
        env.configure(connection=connection, target_metadata=Base.metadata)
        with env.begin_transaction():
            env.run_migrations()
        connection.commit()


def alembic_upgrade(engine: Engine, destination: str) -> None:
    """``alembic upgrade <destination>``."""
    _alembic_run(engine, destination, omhoog=True)


def alembic_downgrade(engine: Engine, destination: str) -> None:
    """``alembic downgrade <destination>``, bijvoorbeeld ``-1``."""
    _alembic_run(engine, destination, omhoog=False)


@pytest.fixture
def migration_db(_orm_db_url: str) -> Iterator[str]:
    """An EMPTY database next to the one of this run, as a sync (psycopg2) URL."""
    server, _, _name = _orm_db_url.rpartition("/")
    server = server.replace("postgresql+asyncpg", "postgresql+psycopg2")
    # Eigen prefix: de weesopruimer hierboven leest een pid uit zad_test_<pid> en zou een
    # naam met achtervoegsel als dood opruimen terwijl deze run hem gebruikt.
    name = f"zad_mig_{os.getpid()}"
    admin = create_engine(f"{server}/postgres", isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield f"{server}/{name}"
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


@pytest.fixture(scope="session")
def _orm_db_url() -> Iterator[str]:
    """De verbinding naar de database van DEZE run, in de gedeelde server."""
    poort = _zorg_voor_container()
    _ruim_verweesde_databases_op()

    naam = f"{ZAD_TEST_DB_PREFIX}{_pid_namespace()}_{os.getpid()}_{int(time.time())}"
    # IF EXISTS, want een pid kan hergebruikt zijn en de vorige eigenaar is dan dood.
    _psql(f'DROP DATABASE IF EXISTS "{naam}" WITH (FORCE)')
    _psql(f'CREATE DATABASE "{naam}"')
    try:
        yield f"postgresql+asyncpg://postgres:{ZAD_TEST_PG_PASSWORD}@127.0.0.1:{poort}/{naam}"
    finally:
        _psql(f'DROP DATABASE IF EXISTS "{naam}" WITH (FORCE)')


@pytest.fixture
async def orm_db(_orm_db_url):
    from opi.core.db import Base, configure_engine, create_all_orm_tables, dispose_engine, session_scope
    from sqlalchemy import text

    configure_engine(_orm_db_url)
    await create_all_orm_tables()
    tables = ", ".join(Base.metadata.tables)
    async with session_scope() as session:
        await session.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    yield
    await dispose_engine()


#: Fixtures that run against a real database (broad layer).
BREDE_FIXTURES = frozenset({"orm_db", "migration_db", "_orm_db_url"})

#: Test files that take >2 seconds each (real sops, age, kustomize, git, or scan the tree).
#: Remake via: task test-inventaris; uv run python scripts/suite_inventory.py ... --above 2
#: See docs/development/toetsen.md.
BREDE_BESTANDEN = frozenset(
    {
        "test_actions_map.py",
        "test_admin_diensten_toegang.py",
        "test_api_endpoints.py",
        "test_argo_repository_secrets.py",
        "test_argocd_orphan_sweep.py",
        "test_argocd_stuck_delete.py",
        "test_argocd_trust_signing_key_tasks.py",
        "test_asvs_zelfbeoordeling.py",
        "test_attachment_delete_api.py",
        "test_attachment_rollout_api.py",
        "test_attachment_upload_api.py",
        "test_backup_pod_credentials.py",
        "test_backup_pod_templates.py",
        "test_backup_scheduler.py",
        "test_build_guard.py",
        "test_check_key_file_precondition.py",
        "test_client_error_page.py",
        "test_clone_attempt_flag.py",
        "test_clusterlijst_standaarddomein.py",
        "test_cmp_zonder_exec.py",
        "test_component_delete_api.py",
        "test_component_values_manager.py",
        "test_component_values_read_api.py",
        "test_create_project_api.py",
        "test_e2e_helpers.py",
        "test_eigen_image_pins.py",
        "test_empty_project_api_sweep.py",
        "test_external_clone_source.py",
        "test_gebruikerswens_resources.py",
        "test_geen_geheim_in_een_logregel.py",
        "test_geen_uitzondering_via_de_andere_deuren.py",
        "test_get_all_usage_guard.py",
        "test_git_http_credentials.py",
        "test_git_push_rejection.py",
        "test_git_repo.py",
        "test_git_repo_authenticated_remote.py",
        "test_goedkeuringsbesluit_alleen_via_goedkeuringsroute.py",
        "test_invite_bestemming_meebewegend.py",
        "test_invite_grenzen.py",
        "test_key_rotation_project_round.py",
        "test_keycloak_eigen_image.py",
        "test_keycloak_master_admins_slaan_verificatie_over.py",
        "test_keycloak_versiesprong.py",
        "test_kind_registry.py",
        "test_kubectl_connector.py",
        "test_live_group_coverage.py",
        "test_loop_watchdog.py",
        "test_mock_settings_does_not_leak.py",
        "test_niet_goedgekeurd_domein_adres.py",
        "test_niets_schakelt_uit_op_image_pull.py",
        "test_oom_watcher.py",
        "test_opi_geen_pod_exec.py",
        "test_opi_schone_tag_naar_productie.py",
        "test_orm_database_opruiming.py",
        "test_oud_local_cluster_weg.py",
        "test_platformsleutel_als_bestand.py",
        "test_probe_server.py",
        "test_progress_step_texts.py",
        "test_project_progress_page.py",
        "test_project_schema_versions.py",
        "test_projectsleutels_alleen_via_de_naad.py",
        "test_publish_on_web_aanvraag_via_api.py",
        "test_resource_history.py",
        "test_resource_tuning_service.py",
        "test_rotation_ci_wiring.py",
        "test_sandbox_build_push.py",
        "test_sandbox_configure_coredns.py",
        "test_sandbox_routing_apply.py",
        "test_sandbox_routing_kustomize.py",
        "test_schema_migration.py",
        "test_schrijvers_inventaris.py",
        "test_schrijvers_tegen_het_schema.py",
        "test_secret_file_keep_existing.py",
        "test_secret_rotate.py",
        "test_secret_scan.py",
        "test_server_error_page.py",
        "test_sops_filenames.py",
        "test_sops_rotation_round.py",
        "test_source_code_links.py",
        "test_start_dicht.py",
        "test_subdomein_check_endpoint.py",
        "test_template_injection_sweep.py",
        "test_test_images_follow_pins.py",
        "test_typed_call_sites.py",
        "test_v2_deployment_read.py",
        "test_v2_flow.py",
        "test_v2_responses.py",
        "test_v2_router.py",
        "test_vault_wall_config_per_overlay.py",
        "test_voortgang_na_verwijderen.py",
        "test_wizardtoken_eigenaar_en_project.py",
        "test_zad_platform_whitelist_dekt_de_render.py",
    }
)


def _current_kube_context() -> str:
    """The context kubectl would use with this process's KUBECONFIG, or "" if there is none."""
    try:
        result = subprocess.run(
            ["kubectl", "config", "current-context"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def pytest_configure(config: pytest.Config) -> None:
    """A test run may only reach a kind cluster.

    KubectlConnector runs `kubectl auth whoami` when it is created and the e2e helpers use
    whatever context is active, so with a shared kubeconfig pointing at production a unit test
    talks to production (and hangs ten seconds per ProjectManager when it is unreachable). The
    live tasks pass their own kind kubeconfig and keep it; any other active context is swapped
    for an empty kubeconfig.
    """
    if not _current_kube_context().startswith("kind-"):
        os.environ["KUBECONFIG"] = os.devnull


def pytest_itemcollected(item: pytest.Item) -> None:
    """Mark tests from the broad layer as wide (real database, slow files)."""
    if BREDE_FIXTURES & set(getattr(item, "fixturenames", ())) or item.path.name in BREDE_BESTANDEN:
        item.add_marker("wide")


# --- Live voortgang van een lange run ------------------------------------------------
#
# Een sandboxrun duurt bijna een uur en pytest zegt tot het EIND niets bruikbaars: met -q
# krijg je punten, met -v een regel zonder tijd, en de samenvatting pas na afloop. Wie de
# run niet zelf voor zich heeft (een dispatchte sessie, een collega die meekijkt) ziet dus
# niets en kan niet beoordelen of het loopt, hoe snel, of waar het strandde. Dat kostte in
# RC-108 meerdere keren de verkeerde conclusie: een suite die gewoon vorderde werd voor
# vastgelopen aangezien, en een afgebroken run liet geen enkele oorzaak achter.
#
# Dit schrijft per afgeronde test EEN regel weg, met de gegevens die pytest zelf levert:
# ``report.outcome``, ``report.duration`` en ``report.nodeid``. Geen tekst uit de uitvoer
# raden - dat is precies de onbetrouwbaarheid die deze doorloop op meer plekken opleverde.
#
#     PYTEST_VOORTGANG=/tmp/voortgang.txt uv run pytest ...
#     tail -f /tmp/voortgang.txt
#
# Zonder die variabele doet dit niets, dus een gewone run verandert er niet van.

_VOORTGANG_PAD = os.environ.get("PYTEST_VOORTGANG")
_voortgang_stand = {"klaar": 0, "totaal": 0, "rood": 0}


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list) -> None:
    """Keep only this shard's files under TEST_SHARDS/TEST_SHARD, and remember how many tests
    will run, so every progress line can show 'n of total'.

    Per file and not per test: module scoped fixtures then stay in one run. Done here and not
    with a file list in the CI step, so that step still calls ``tests/`` and
    test_rotation_ci_wiring can keep reading it.

    ``trylast``, because marker deselection (``-m e2e``) also happens in this hook: counting
    earlier shows 9054 as the total while 462 tests run.
    """
    shards = int(os.environ.get("TEST_SHARDS", "1"))
    if shards > 1:
        shard = int(os.environ["TEST_SHARD"])
        files = sorted({item.path for item in items})
        mine = {path for index, path in enumerate(files) if index % shards == shard}
        config.hook.pytest_deselected(items=[item for item in items if item.path not in mine])
        items[:] = [item for item in items if item.path in mine]
    _voortgang_stand["totaal"] = len(items)


def pytest_runtest_logreport(report: Any) -> None:
    """Schrijf een regel zodra een test klaar is.

    Alleen op de call-fase, behalve als setup of teardown faalt (dan is DAT de uitkomst en
    zou een test anders stil ontbreken in de lijst - wat bij een module-scoped fixture de
    hele groep onzichtbaar maakt) en behalve een skip in setup, want dat is de gewone vorm
    van overslaan.

    Alleen een echte failure telt als rood: een skip en een verwachte failure zijn een
    groene run, en een meetinstrument dat die rood meldt is precies de faalmodus die deze
    tak opruimt.
    """
    if not _VOORTGANG_PAD:
        return
    if report.when != "call" and not (report.failed or report.skipped):
        return
    _voortgang_stand["klaar"] += 1
    if report.skipped:
        uitslag = "XFAIL" if hasattr(report, "wasxfail") else "SKIP"
    elif report.passed:
        uitslag = "XPASS" if hasattr(report, "wasxfail") else "PASSED"
    else:
        uitslag = "FAILED" if report.when == "call" else "ERROR"
        _voortgang_stand["rood"] += 1
    regel = (
        f"{datetime.now(UTC).strftime('%H:%M:%S')}  "
        f"{_voortgang_stand['klaar']:3d}/{_voortgang_stand['totaal']:<3d}  "
        f"{report.duration:6.1f}s  "
        f"rood={_voortgang_stand['rood']:<2d} "
        f"{uitslag:<6} {report.nodeid}\n"
    )
    with open(_VOORTGANG_PAD, "a", encoding="utf-8") as bestand:
        bestand.write(regel)


PLATFORMBEHEERDER_EMAIL = "beheerder@example.test"


@pytest.fixture
def platformbeheerder_token() -> Iterator[dict[str, Any]]:
    """Laat ``validate_platform_admin_token`` een vast e-mailadres aannemen.

    De tokenverificatie zelf staat in ``tests/test_user_token_auth.py``; een route achter
    de decorator heeft alleen de uitkomst nodig. ``headers`` legitimeert een
    platformbeheerder, ``headers_gewone_gebruiker`` een ingelogde niet-beheerder.
    """
    claims = {
        "sub": "beheerder-1",
        "sid": "sso-sessie-1",
        "email": PLATFORMBEHEERDER_EMAIL,
        "email_verified": True,
        "preferred_username": "beheerder",
    }

    def _claims_van(token: str) -> dict[str, Any]:
        return claims if token == "beheerder-token" else {**claims, "email": "iemand@example.test"}

    with (
        patch("opi.http.auth.user_token_auth.verify_user_token", AsyncMock(side_effect=_claims_van)),
        patch("opi.http.auth.user_token_auth.get_user_service") as get_service,
    ):
        get_service.return_value.is_email_allowed.return_value = True
        get_service.return_value.is_platform_admin.side_effect = lambda email: email == PLATFORMBEHEERDER_EMAIL
        yield {
            "email": PLATFORMBEHEERDER_EMAIL,
            "headers": {"Authorization": "Bearer beheerder-token"},
            "headers_gewone_gebruiker": {"Authorization": "Bearer gewone-gebruiker-token"},
        }


#: De enige code die :func:`verse_otp` aanneemt, en maar een keer.
OTP_CODE = "123456"


@pytest.fixture
def verse_otp() -> Iterator[dict[str, Any]]:
    """Laat de step-up van de API een code eenmalig aannemen.

    De OTP-dienst zelf staat in ``tests/test_user_otp_service.py``; een route achter
    ``requires_step_up`` heeft alleen de uitkomst nodig. Een tweede aanroep met dezelfde
    code is ongeldig, zoals bij een echte authenticator.
    """
    gebruikt: set[tuple[str, str]] = set()

    async def _verify(email: str, code: str) -> OtpVerification:
        if code != OTP_CODE or (email, code) in gebruikt:
            return OtpVerification.INVALID
        gebruikt.add((email, code))
        return OtpVerification.OK

    service = MagicMock(
        verify=AsyncMock(side_effect=_verify),
        status=AsyncMock(return_value=OtpStatus(registered=True)),
    )
    with (
        patch("opi.http.auth.otp_step_up.UserOtpService", return_value=service),
        patch("opi.services.api_step_up_service.ApiStepUpService.is_fresh", AsyncMock(return_value=True)),
    ):
        yield {"headers": {}, "code": OTP_CODE}
