"""
E2E test fixtures: app server, session signing, authenticated browser context.

Supports two modes:
- Local: starts FastAPI on a free port with mocked startup (default)
- Sandbox: connects to a running sandbox cluster via E2E_BASE_URL env var

The app starts with a known SECRET_KEY. We pre-sign a session cookie containing
a test user, injecting it into the Playwright browser context. No production
code changes needed.
"""

import contextlib
import faulthandler
import os
import secrets
import socket
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse

import pytest
import uvicorn
from itsdangerous import TimestampSigner
from tests.e2e.helpers.forgejo import ForgejoClient
from tests.e2e.helpers.sandbox_api import delete_project_via_api, make_session_cookie
from tests.e2e.testserver import (
    SECRET_KEY,
    create_test_app,
    get_in_memory_session_store,
)
from tests.kubectl_probe import preinitialize_kubectl_without_probing

if TYPE_CHECKING:
    from collections.abc import Generator

    from playwright.sync_api import BrowserContext, Page
    from tests.e2e.helpers.lifecycle import CreatedProject

# Sandbox config - override via environment variables
E2E_BASE_URL = os.environ.get("E2E_BASE_URL", "")
# Sandbox tests sign cookies for an already-running cluster, so the secret
# must match what that cluster uses. The default is only useful when no
# sandbox tests are actually run.
E2E_SECRET_KEY = os.environ.get("E2E_SECRET_KEY", "sandbox-e2e-test-secret-key-min32chars")

# Forgejo (zad-projects repo) - the primary "did it work?" verification source.
# Defaults match the sandbox cluster configmap.
FORGEJO_URL = os.environ.get("FORGEJO_URL", "https://forgejo.sandbox.rijksapp.dev")
FORGEJO_USER = os.environ.get("FORGEJO_USER", "rig-admin")
FORGEJO_PASSWORD = os.environ.get("FORGEJO_PASSWORD", "admin1234")
FORGEJO_PROJECTS_REPO = os.environ.get("FORGEJO_PROJECTS_REPO", "rig-admin/zad-projects")
FORGEJO_VERIFY_SSL = os.environ.get("FORGEJO_VERIFY_SSL", "true").lower() not in ("0", "false", "no")

# Playwright tracing / screenshots of events. Trace defaults on for sandbox runs.
E2E_TRACE = os.environ.get("E2E_TRACE", "1").lower() not in ("0", "false", "no")

#: Marker in project descriptions so the sweep recognizes test projects (the name shape is not unique).
#: The wizard helper writes it; keep it when replacing a description.
E2E_PROJECT_MARKER = "[zad-e2e]"

TEST_USER = {
    "sub": "e2e-user",
    "email": "test@example.com",
    "name": "E2E Test User",
}

SANDBOX_TEST_USER = {
    "sub": "sandbox-e2e-user",
    "email": "admin@sandbox.rijksapp.dev",
    "name": "Sandbox E2E User",
}


def _sign_session(data: dict, secret: str = SECRET_KEY) -> str:
    """Maak een LOKALE server-side sessie (in-memory store) en teken alleen het id.

    Sinds RC-390 draagt de cookie geen inhoud meer maar een id; de inhoud woont in de
    store die de testserver aansluit. De sessiegebruiker krijgt een vers ``login_at``:
    een sessie zonder inlogtijdstip is voorbij haar absolute levensduur en wordt
    geweigerd (opi/http/auth/session_guard.py).
    """
    user = data.get("user")
    if user is not None:
        data = {**data, "user": {**user, "login_at": time.time()}}
    session_id = secrets.token_urlsafe(32)
    get_in_memory_session_store().seed(session_id, data)
    return TimestampSigner(str(secret)).sign(session_id.encode()).decode()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(autouse=True)
def _quiet_faulthandler_for_e2e() -> None:
    """Disarm pytest's per-test faulthandler timer for E2E tests.

    The repo sets ``faulthandler_timeout = 60`` globally, which is a useful hang
    net for the fast unit tests. But sandbox E2E tests legitimately run for
    minutes (they wait on real ArgoCD sync and CNPG clusters coming up), so that
    timer fires mid-test and dumps every thread's stack -- pure noise that reads
    like a failure ("Timeout (0:01:00)!"). pytest arms the timer once for the whole
    test protocol; cancelling it here (during setup) leaves it disarmed through the
    long call phase, for E2E only, leaving the stricter unit-test setting untouched.

    Wat de grens dan nog wel trekt: pytest-timeout (``--timeout`` op de taak) voor de test
    als geheel, de eigen begrensde wachtlussen van de helpers, en voor de browserkant het
    budget uit ``SANDBOX_ACTIE_BUDGET_MS`` op de sandbox-context."""
    faulthandler.cancel_dump_traceback_later()


@pytest.fixture(autouse=True)
def _keep_kubectl_from_probing() -> None:
    """Re-arm the no-probe kubectl singleton that the root conftest resets each test.

    ``tests/conftest.py`` has an autouse ``reset_kubectl_singleton`` that sets
    ``KubectlConnector._instance = None`` around every test. For the unit tests that is
    right. For E2E it is not: the app under test keeps running across tests, so the next
    route that constructs a connector runs ``__init__`` again -- and that does a BLOCKING
    ``subprocess.run(["kubectl", "auth", "whoami"], timeout=10)`` on the uvicorn event
    loop. With no cluster but a kubectl binary present (any dev box with kind, and the
    shared dev server) that hangs the full 10 seconds and stalls every request in flight.

    That is what made this suite look order-dependent: the stall lands on whichever test
    is unlucky in that shuffle, and its neighbour's own 10s wait expires with it. Rooted
    here rather than in ``create_test_app`` precisely because the reset is per test, so
    doing it once at startup does not hold.

    Root-conftest fixtures are set up before package-level ones, so this runs after the
    reset and puts the initialised singleton back.
    """
    preinitialize_kubectl_without_probing()


@pytest.fixture(scope="session")
def browser_type_launch_args(browser_type_launch_args: dict) -> dict:
    """Add --no-sandbox for running in containers (e.g. Docker as root)."""
    args = ["--no-sandbox", "--disable-setuid-sandbox"]
    # ZAD_RESOLVE_HOST laat Chromium namen naar een adres wijzen zonder /etc/hosts of een
    # poortforward, dus zonder root. Nodig zodra de sandbox niet op 127.0.0.1 staat maar op
    # een server: de ingress routeert op de Host-header, dus rechtstreeks het IP aanroepen
    # levert de default backend op. Komma-gescheiden, want een run raakt meerdere namen:
    #   "zad.sandbox.rijksapp.dev=100.65.119.96,forgejo.sandbox.rijksapp.dev=100.65.119.96"
    # Let op: dit dekt alleen de browser. Aanroepen die de test zelf doet (httpx naar
    # Forgejo) gaan hier niet doorheen en hebben hun eigen weg nodig.
    resolve = os.environ.get("ZAD_RESOLVE_HOST")
    if resolve:
        rules = ", ".join(
            f"MAP {host} {addr}" for host, _, addr in (m.partition("=") for m in resolve.split(",")) if addr
        )
        args.append(f"--host-resolver-rules={rules}")
    return {**browser_type_launch_args, "args": args}


@pytest.fixture(scope="session")
def app_server() -> Generator[str]:
    """Start the real FastAPI app on a free TCP port, yield the base URL."""
    port = _free_port()

    ctx = create_test_app()
    with ctx() as app:
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        server = uvicorn.Server(config)

        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()

        # Wait for server to start
        import time

        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                    break
            except OSError:
                time.sleep(0.1)
        else:
            raise RuntimeError(f"Server did not start on port {port}")

        yield f"http://127.0.0.1:{port}"

        server.should_exit = True
        thread.join(timeout=5)


@pytest.fixture
def authenticated_context(app_server: str, browser: BrowserContext) -> Generator[BrowserContext]:
    """Browser context with a pre-signed session cookie containing a test user."""
    parsed = urlparse(app_server)
    context = browser.new_context()
    signed = _sign_session({"user": TEST_USER})
    domein = parsed.hostname or "127.0.0.1"
    context.add_cookies(
        [
            {
                "name": "session",
                "value": signed,
                "domain": domein,
                "path": "/",
            },
            # Hier stond een tweede koekje, zad_layout=roos, dat de bestaande e2e-tests
            # op de oude vormgeving pinde: ze klikken op .rvo-knoppen en roepen switchTab()
            # aan, en die bestaan alleen daar. Er is nog een vormgeving, dus dat koekje
            # doet niets meer en is weg; wat die tests toetsten meten ze nu op de pagina
            # die de gebruiker ook krijgt.
        ]
    )
    yield context
    context.close()


@pytest.fixture
def auth_page(authenticated_context: BrowserContext) -> Generator[Page]:
    """New page from the authenticated browser context."""
    page = authenticated_context.new_page()
    yield page
    page.close()


@pytest.fixture(scope="session")
def screenshot_dir() -> Path:
    """Directory for saving E2E screenshots.

    Uses E2E_SCREENSHOT_DIR env var, or defaults to a temp directory.
    """
    env_dir = os.environ.get("E2E_SCREENSHOT_DIR")
    path = Path(env_dir) if env_dir else Path(__file__).parent / "screenshots"
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture(scope="session")
def artifact_dir() -> Path:
    """Directory for saving traces and event screenshots (E2E_ARTIFACT_DIR)."""
    env_dir = os.environ.get("E2E_ARTIFACT_DIR")
    path = Path(env_dir) if env_dir else Path(__file__).parent / "artifacts"
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(items: list) -> None:
    """Twee correcties op de volgorde die pytest oplevert.

    ``trylast`` omdat pytest-randomly en de fixture-groepering van pytest zelf in dezelfde
    hook zitten: wij moeten daarna.
    """
    _houd_sandboxmodules_bij_elkaar(items)
    _serial_op_bestandsvolgorde(items)


def _houd_sandboxmodules_bij_elkaar(items: list) -> None:
    """Zet de toetsen van een sandboxmodule weer achter elkaar.

    pytest groepeert de toetsen op de parameters van fixtures met een scope boven function
    (``_pytest.fixtures.reorder_items``), en verliest daarbij de modulegrens. De enige zo'n
    parameter is hier ``browser_name`` van pytest-playwright, en de toetsen die GEEN browser
    vragen dragen hem niet. Gemeten op deze suite: twee parametrisaties van dezelfde toets
    liepen bijna zeven minuten na elkaar, met toetsen uit een andere module ertussen.

    Een module-fixture wordt afgebroken zodra de volgende toets uit een andere module komt.
    Elke onderbreking is dus nog een volledige projectlevenscyclus op het gedeelde cluster,
    en nog een kans op de ordeningsstoring van RC-229. Wat pytest met die groepering wil
    besparen is hier niets: ``task test-e2e-sandbox`` draait een browser, dus er is geen
    tweede parameterwaarde om syncs op te sparen.

    De POSITIES blijven wat ze waren: alleen de toetsen die op een sandbox-positie staan
    worden onderling herschikt, zodat een gemengde selectie er verder niets van merkt.
    """
    posities = [positie for positie, item in enumerate(items) if item.get_closest_marker("sandbox") is not None]

    per_module: dict[str, list] = {}
    for positie in posities:
        per_module.setdefault(items[positie].module.__name__, []).append(items[positie])

    op_module = [item for groep in per_module.values() for item in groep]
    for positie, item in zip(posities, op_module, strict=True):
        items[positie] = item


def _serial_op_bestandsvolgorde(items: list) -> None:
    """Geef modules met de marker ``serial`` hun bestandsvolgorde terug.

    pytest-randomly schudt de tests binnen een module, en dat is precies de bedoeling:
    een test die van zijn buurman afhangt hoort om te vallen. Voor een enkele suite is
    die afhankelijkheid het onderwerp zelf: ``test_sandbox_reallife`` bouwt vijf
    projectbestanden in ronden op en de slotronde meet wat alle voorgaande ronden samen
    hebben achtergelaten. Elke ronde zijn eigen uitgangspunt laten maken zou de meting
    kapotmaken (dan is er geen geschiedenis meer om in te verliezen) en kost per ronde
    minuten aan echte provisioning.

    Zo'n module zegt dat expliciet met ``pytest.mark.serial``, en hier zetten we hem
    terug op zijn bestandsvolgorde.
    """
    serial_positions: dict[str, list[int]] = {}
    for position, item in enumerate(items):
        if item.get_closest_marker("serial") is not None:
            serial_positions.setdefault(item.module.__name__, []).append(position)

    for positions in serial_positions.values():
        in_file_order = sorted((items[p] for p in positions), key=lambda i: i.reportinfo()[1] or 0)
        for position, item in zip(sorted(positions), in_file_order, strict=True):
            items[position] = item


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """Expose each phase's result on the item so fixtures can react to failures."""
    outcome = yield
    rep = outcome.get_result()
    setattr(item, f"rep_{rep.when}", rep)


# --- Sandbox fixtures ---


@pytest.fixture(scope="session")
def forgejo() -> ForgejoClient:
    """Read-only Forgejo client for verifying project files in zad-projects."""
    return ForgejoClient(
        base_url=FORGEJO_URL,
        username=FORGEJO_USER,
        password=FORGEJO_PASSWORD,
        repo=FORGEJO_PROJECTS_REPO,
        verify_ssl=FORGEJO_VERIFY_SSL,
    )


@pytest.fixture(scope="session")
def sandbox_url() -> str:
    """Base URL for sandbox cluster. Requires E2E_BASE_URL env var."""
    if not E2E_BASE_URL:
        pytest.skip("E2E_BASE_URL not set - sandbox tests require a running cluster")
    return E2E_BASE_URL


#: Bovengrens voor een losse Playwright-handeling op de sandbox-context, zodat een
#: browserhandeling die niet terugkomt een rode test wordt en niet een vastgelopen suite.
#: Expliciet en met een naam in plaats van de impliciete 30s van Playwright; de ruimte
#: erboven is er omdat een live cluster langzamer antwoordt dan het lokale harnas.
SANDBOX_ACTIE_BUDGET_MS = 60_000


@pytest.fixture(scope="session")
def sandbox_context(browser: BrowserContext, sandbox_url: str) -> Generator[BrowserContext]:
    """Authenticated browser context for sandbox cluster tests.

    When E2E_TRACE is enabled, tracing is started once on the context; per-test
    trace chunks are produced by the sandbox_page fixture.
    """
    context = browser.new_context(ignore_https_errors=True)
    # Beide: set_default_timeout geldt voor handelingen, navigeren heeft zijn eigen grens.
    context.set_default_timeout(SANDBOX_ACTIE_BUDGET_MS)
    context.set_default_navigation_timeout(SANDBOX_ACTIE_BUDGET_MS)
    # Server-side sessies (RC-390): de rij moet op de SANDBOX-database staan, niet in de
    # lokale in-memory store - _sign_session is daarom niet de weg voor deze context.
    signed = make_session_cookie({"user": SANDBOX_TEST_USER}, secret=E2E_SECRET_KEY)
    parsed = urlparse(sandbox_url)
    context.add_cookies(
        [
            {
                "name": "session",
                "value": signed,
                "domain": parsed.hostname or "localhost",
                "path": "/",
            }
        ]
    )
    if E2E_TRACE:
        context.tracing.start(screenshots=True, snapshots=True, sources=True)
    yield context
    if E2E_TRACE:
        context.tracing.stop()
    context.close()


@pytest.fixture
def sandbox_page(
    request: pytest.FixtureRequest,
    sandbox_context: BrowserContext,
    artifact_dir: Path,
) -> Generator[Page]:
    """New page from the sandbox-authenticated browser context.

    Records a per-test Playwright trace chunk (screenshots of every action) and,
    on test failure, saves a full-page screenshot - both into artifact_dir.
    """
    safe_name = request.node.name.replace("/", "_").replace("::", "_")
    if E2E_TRACE:
        sandbox_context.tracing.start_chunk(title=request.node.name)
    page = sandbox_context.new_page()
    try:
        yield page
    finally:
        if getattr(request.node, "rep_call", None) is not None and request.node.rep_call.failed:
            with contextlib.suppress(Exception):
                page.screenshot(path=str(artifact_dir / f"FAILED-{safe_name}.png"), full_page=True)
        if E2E_TRACE:
            sandbox_context.tracing.stop_chunk(path=str(artifact_dir / f"trace-{safe_name}.zip"))
        page.close()


@pytest.fixture(scope="session")
def shared_project(
    sandbox_context: BrowserContext,
    sandbox_url: str,
    forgejo: ForgejoClient,
) -> Generator[CreatedProject]:
    """One project for modules that may share one; see the guard in `tests/test_e2e_project_sharing.py`."""
    # Imported here: ``helpers.step_up`` reads constants from this conftest, so importing
    # lifecycle at the top closes the circle.
    from tests.e2e.helpers.lifecycle import create_project_via_wizard
    from tests.e2e.helpers.wizard import unique_project_name

    page = sandbox_context.new_page()
    created: CreatedProject | None = None
    try:
        created = create_project_via_wizard(
            page,
            sandbox_url,
            forgejo,
            unique_project_name("e2edeel"),
            user_email=SANDBOX_TEST_USER["email"],
        )
        yield created
    finally:
        page.close()
        if created is not None:
            delete_project_via_api(sandbox_url, created.name, created.api_key, verify_ssl=FORGEJO_VERIFY_SSL)


@pytest.fixture
def capture(artifact_dir: Path, request: pytest.FixtureRequest):
    """Return a helper to save a named full-page screenshot at a specific event.

    Usage: capture(page, "before-submit")
    """
    safe_name = request.node.name.replace("/", "_").replace("::", "_")

    def _capture(page: Page, label: str) -> Path:
        path = artifact_dir / f"{safe_name}-{label}.png"
        page.screenshot(path=str(path), full_page=True)
        return path

    return _capture
