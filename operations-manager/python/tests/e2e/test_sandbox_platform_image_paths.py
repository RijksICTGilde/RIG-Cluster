"""Live sandbox E2E: verify console, backup, and wall pods run their declared images.

Each test asserts the image matches the declaration in images.yaml and the path works.
"""

from __future__ import annotations

import base64
import json
import logging
import subprocess
import threading
import time
from typing import TYPE_CHECKING, Any

import httpx
import pytest
import yaml
from opi.services.services import service_entry_config
from tests.e2e.conftest import (
    FORGEJO_PASSWORD,
    FORGEJO_PROJECTS_REPO,
    FORGEJO_URL,
    FORGEJO_USER,
    FORGEJO_VERIFY_SSL,
    SANDBOX_ACTIE_BUDGET_MS,
    SANDBOX_TEST_USER,
)
from tests.e2e.helpers import cluster, keycloak, sandbox_api
from tests.e2e.helpers.lifecycle import CreatedProject, create_project_with_services
from tests.e2e.helpers.tekst import veld
from tests.e2e.helpers.wizard import unique_project_name
from tests.image_pins import declared_platform_image

if TYPE_CHECKING:
    from collections.abc import Generator

    from playwright.sync_api import BrowserContext
    from tests.e2e.helpers.forgejo import ForgejoClient

logger = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.slow,
    pytest.mark.own_project(reason="needs the platform services, which is not the shared shape"),
]

_VERIFY_SSL = FORGEJO_VERIFY_SSL

#: How long a console or backup pod may take to appear on a loaded cluster.
_POD_TIMEOUT_S = 420.0

#: The wall renews its cookie at `--cookie-refresh=3m`, so the probe has to wait past that.
_COOKIE_REFRESH_WAIT_S = 200.0


@pytest.fixture(scope="module")
def database_project(
    sandbox_context: BrowserContext,
    sandbox_url: str,
    forgejo: ForgejoClient,
) -> Generator[CreatedProject]:
    """One project with a PostgreSQL database: the console and the backup both need one."""
    page = sandbox_context.new_page()
    created: CreatedProject | None = None
    try:
        created = create_project_with_services(
            page,
            sandbox_url,
            forgejo,
            unique_project_name(prefix="rc566db"),
            user_email=SANDBOX_TEST_USER["email"],
            services=["postgresql-database"],
            create_timeout=900.0,
        )
        logger.info("Project with a database: %s (deployment %s)", created.name, created.deployment_name)
        yield created
    finally:
        page.close()
        if created is not None:
            sandbox_api.delete_project_via_api(sandbox_url, created.name, created.api_key, verify_ssl=_VERIFY_SSL)


def _api(sandbox_url: str, method: str, path: str, api_key: str, **kwargs: Any) -> httpx.Response:
    with httpx.Client(verify=_VERIFY_SSL, timeout=900.0) as client:
        return client.request(
            method,
            f"{sandbox_url.rstrip('/')}{path}",
            headers={"X-API-Key": api_key, "Content-Type": "application/json"},
            **kwargs,
        )


def _namespace(project: str) -> str:
    return f"rig-{project}"


def _pod_images(namespace: str, label_selector: str) -> dict[str, dict[str, str]]:
    """Per pod with this label the image of every container, init containers included."""
    raw = subprocess.run(
        ["kubectl", "-n", namespace, "get", "pod", "-l", label_selector, "-o", "json", "--request-timeout=60s"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if raw.returncode != 0:
        return {}
    found: dict[str, dict[str, str]] = {}
    for pod in json.loads(raw.stdout or "{}").get("items", []):
        spec = pod.get("spec", {})
        containers = [*spec.get("initContainers", []), *spec.get("containers", [])]
        found[pod["metadata"]["name"]] = {c["name"]: c["image"] for c in containers}
    return found


def _wait_for_pod_images(namespace: str, label_selector: str) -> dict[str, dict[str, str]]:
    seen: dict[str, dict[str, str]] = {}

    def appeared() -> bool:
        nonlocal seen
        seen = _pod_images(namespace, label_selector)
        return bool(seen)

    assert cluster.wait_for(appeared, timeout=_POD_TIMEOUT_S, interval=5.0), (
        f"no pod with {label_selector} appeared in {namespace} within {_POD_TIMEOUT_S:.0f}s"
    )
    return seen


class TestDatabaseConsole:
    """Step 4: a pgweb console starts on the declared image and answers a query."""

    def test_the_console_runs_the_image_from_the_platform_images_yaml(
        self, sandbox_page: Any, sandbox_url: str, database_project: CreatedProject
    ) -> None:
        project, deployment = database_project.name, database_project.deployment_name
        namespace = _namespace(project)

        sandbox_page.goto(f"{sandbox_url.rstrip('/')}/projects/{project}/deployments")
        modal = f"/projects/{project}/db-console/{deployment}/modal"
        sandbox_page.goto(f"{sandbox_url.rstrip('/')}{modal}")
        assert "pgweb" in sandbox_page.content(), "the console modal does not offer pgweb"

        # The same double-submit the HTMX layer sends: the cookie the page just set, back
        # as the header. A POST without it is a 403 from the CSRF middleware.
        token = next(c["value"] for c in sandbox_page.context.cookies() if c["name"] == "csrf_token")
        start = sandbox_page.request.post(
            f"{sandbox_url.rstrip('/')}/projects/{project}/db-console/{deployment}",
            form={"tool": "pgweb"},
            headers={
                "HX-Request": "true",
                "x-csrf-token": token,
                # validate_csrf_origin rejects a POST without them; a browser sends both.
                "Origin": sandbox_url.rstrip("/"),
                "Referer": f"{sandbox_url.rstrip('/')}{modal}",
            },
        )
        assert start.status == 200, f"starting the console gave {start.status}: {start.text()[:600]}"

        pods = _wait_for_pod_images(namespace, "rig.zad/run-kind=db-console")
        logger.info("Console pods: %s", pods)
        containers = next(iter(pods.values()))
        # The console pod carries the wall in front of it, so both containers are checked
        # against the images.yaml of their own service.
        assert containers["console"] == declared_platform_image("pgweb"), containers
        assert containers["authorization-wall"] == declared_platform_image("oauth2-proxy"), containers

        pod = next(iter(pods))
        assert cluster.wait_for(
            lambda: pod in cluster.running_pod_names(namespace, pod), timeout=_POD_TIMEOUT_S, interval=5.0
        ), f"console pod {pod} never reached Running"

        answer = _query_via_pgweb(namespace, pod)
        assert answer is not None, "pgweb did not answer the query"
        logger.info("pgweb answered the query: %s", answer[:200])


def _query_via_pgweb(namespace: str, pod: str) -> str | None:
    """Run `select 1` through pgweb's own API, past the wall that sits in front of it."""
    with cluster.port_forward(namespace, pod, 8081) as local, httpx.Client(timeout=60.0) as client:
        for _ in range(12):
            try:
                response = client.post(f"{local}/api/query", data={"query": "select 1 as een"})
            except httpx.HTTPError as error:
                logger.info("pgweb not answering yet: %s", error)
                time.sleep(5.0)
                continue
            if response.status_code == 200:
                return response.text
            logger.info("pgweb /api/query gave %s: %s", response.status_code, response.text[:200])
            time.sleep(5.0)
    return None


class _BackupPodWatcher:
    """Keeps the image of every backup pod in the namespace while the backup runs.

    The manager removes its pods, so afterwards there is nothing left to read.
    """

    def __init__(self, namespace: str) -> None:
        self.namespace = namespace
        self.seen: dict[str, str] = {}
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._poll, daemon=True)

    def _poll(self) -> None:
        while not self._stop.is_set():
            result = subprocess.run(
                [
                    "kubectl",
                    "-n",
                    self.namespace,
                    "get",
                    "pods",
                    "-l",
                    "app.kubernetes.io/managed-by=opi-backup",
                    "-o",
                    "jsonpath={range .items[*]}{.metadata.name} {.spec.containers[0].image}{'\\n'}{end}",
                    "--request-timeout=30s",
                ],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            for line in result.stdout.splitlines():
                name, _, image = line.partition(" ")
                if name:
                    self.seen[name] = image
            self._stop.wait(1.0)

    def __enter__(self) -> _BackupPodWatcher:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        self._thread.join(timeout=60)


class TestDatabaseBackup:
    """Step 5: the backup pod runs the image the sandbox overrides to, and the backup succeeds."""

    @pytest.mark.timeout(1800)
    def test_a_database_backup_runs_on_the_expected_image_and_succeeds(
        self, sandbox_url: str, database_project: CreatedProject
    ) -> None:
        project, deployment, key = (
            database_project.name,
            database_project.deployment_name,
            database_project.api_key,
        )
        expected = _backup_image_setting()
        logger.info("BACKUP_IMAGE on this cluster: %s", expected)

        with _BackupPodWatcher(_namespace(project)) as watcher:
            backup = _api(
                sandbox_url,
                "POST",
                f"/api/v1/backup/project/{project}/deployment/{deployment}",
                key,
                json={"resource_types": ["database"]},
            )
            logger.info("BACKUP %s %s", backup.status_code, backup.text[:500])
            assert backup.status_code == 200, backup.text

        runs = _api(sandbox_url, "GET", f"/api/v1/backup/runs/{project}/{deployment}", key)
        assert runs.status_code == 200, runs.text
        found = sorted(runs.json()["runs"], key=lambda run: run.get("timestamp", ""))
        assert found, f"no backup run after a backup that reported success: {runs.text[:1000]}"
        logger.info("Backup run: %s", found[-1])

        logger.info("Backup pods seen: %s", watcher.seen)
        assert watcher.seen, "no backup pod was ever visible; did the backup run on this cluster?"
        assert set(watcher.seen.values()) == {expected}, watcher.seen


def _backup_image_setting() -> str:
    """What this cluster resolves BACKUP_IMAGE to: its override, or the declared default.

    The sandbox overrides it in `operations-manager-config` to a `:latest` that
    `task build-backup-image` loads into kind, so the digest in the images.yaml is not what
    runs here.
    """
    raw = subprocess.run(
        [
            "kubectl",
            "-n",
            "rig-system",
            "get",
            "configmap/operations-manager-config",
            "-o",
            "jsonpath={.data}",
            "--request-timeout=60s",
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    for line in raw.stdout.replace("\\n", "\n").splitlines():
        key, separator, value = line.partition("=")
        if separator and key.strip().endswith("BACKUP_IMAGE"):
            return value.strip().strip('"')
    return declared_platform_image("rig-backup")


#: The realm template that gives the realm local accounts: SSO Rijk does not work on the
#: sandbox, so a member can only reach the wall with a password in the project realm.
_LOCAL_ONLY = "local-only"

_MEMBER_PASSWORD = "Wall-session-Probe-1!"

_APP_PAGE = "the application"

#: What each page that can appear behind the wall says about itself. The wall serves two
#: of its own (`sidecar-authorization-wall.yaml.jinja`), so a check on the Keycloak form
#: alone passes on either of those; only the title of the app proves the member is through.
_PAGE_MARKERS = {
    "<title>e2e-allservices</title>": _APP_PAGE,
    'id="kc-form-login"': "the login form of Keycloak",
    "<title>Inloggen</title>": "the sign-in card of the wall",
    "<title>Inloggen niet gelukt</title>": "the error page of the wall",
}

#: The realm role the project's role gate demands; the wizard writes this name into
#: `restrict-access`. A member created straight through the admin API misses it.
_MEMBER_REALM_ROLE = "allowed-user"

#: A refresh reprovisions the realm and waits for ArgoCD, so it needs the same room as a create.
_REFRESH_TIMEOUT_S = 900.0


def _keycloak_url() -> str:
    return os.environ.get("E2E_KEYCLOAK_URL", "https://keycloak.sandbox.rijksapp.dev")


def _realm(project: str) -> str:
    return f"{project}-sandboxed-local"


@pytest.fixture(scope="module")
def wall_project(
    sandbox_context: BrowserContext,
    sandbox_url: str,
    forgejo: ForgejoClient,
) -> Generator[CreatedProject]:
    """A project behind the wall, with a realm that accepts a password."""
    page = sandbox_context.new_page()
    created: CreatedProject | None = None
    try:
        created = create_project_with_services(
            page,
            sandbox_url,
            forgejo,
            unique_project_name(prefix="rc566wall"),
            user_email=SANDBOX_TEST_USER["email"],
            services=["publish-on-web", "keycloak", "authorization-wall"],
            create_timeout=900.0,
        )
        _switch_realm_to_local_accounts(created.name)
        _refresh_project(sandbox_url, created.name, created.api_key)
        _assert_realm_has_local_accounts(_keycloak_url(), _realm(created.name))
        logger.info("Project behind the wall: %s", created.name)
        yield created
    finally:
        page.close()
        if created is not None:
            sandbox_api.delete_project_via_api(sandbox_url, created.name, created.api_key, verify_ssl=_VERIFY_SSL)


def _switch_realm_to_local_accounts(project_name: str) -> None:
    """Change only the template of the keycloak service, in the project file.

    The rest of its config stays: `realms` holds the realm OPI created, with the admin
    account it generated. Drop that, and the refresh takes the project for one without a
    realm and refuses to re-create it, so the realm keeps the template it had.
    """

    def mutate(data: dict[str, Any]) -> None:
        services = []
        for entry in data.get("services") or []:
            name = entry if isinstance(entry, str) else next(iter(entry)) if len(entry) == 1 else entry.get("name")
            if name == "keycloak":
                raw = service_entry_config(entry)
                config: dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}
                config["template"] = _LOCAL_ONLY
                services.append({"name": "keycloak", "config": config})
            else:
                services.append(entry)
        data["services"] = services

    _edit_project_file(project_name, mutate, "test: realm with local accounts for the wall probe")


def _edit_project_file(project_name: str, mutate: Any, message: str) -> None:
    """Read the project file from Forgejo, let `mutate` change it, and commit it back."""
    auth = (FORGEJO_USER, FORGEJO_PASSWORD)
    path = f"{FORGEJO_URL}/api/v1/repos/{FORGEJO_PROJECTS_REPO}/contents/projects/{project_name}.yaml"
    with httpx.Client(verify=_VERIFY_SSL, timeout=60.0) as client:
        meta = client.get(f"{path}?ref=main", auth=auth)
        meta.raise_for_status()
        blob = meta.json()
        data = yaml.safe_load(base64.b64decode(blob["content"]).decode())
        mutate(data)
        put = client.put(
            path,
            json={
                "content": base64.b64encode(yaml.safe_dump(data, sort_keys=False).encode()).decode(),
                "sha": blob["sha"],
                "message": message,
                "branch": "main",
            },
            auth=auth,
        )
        put.raise_for_status()


def _refresh_project(sandbox_url: str, project_name: str, api_key: str) -> None:
    """Reprocess the project and wait for the task, so a failed run names its own reason."""
    task_id = sandbox_api.start_task(
        sandbox_url,
        "POST",
        f"/api/v2/projects/{project_name}/:refresh",
        api_key,
        {},
        verify_ssl=_VERIFY_SSL,
    )
    sandbox_api.wait_for_task(sandbox_url, task_id, api_key, verify_ssl=_VERIFY_SSL, timeout=_REFRESH_TIMEOUT_S)


def _assert_realm_has_local_accounts(keycloak_url: str, realm: str) -> None:
    """The realm accepts a password: no identity provider left, and the plain browser flow."""
    token = _keycloak_admin_token(keycloak_url)
    headers = {"Authorization": f"Bearer {token}"}
    with httpx.Client(verify=False, timeout=60.0) as client:  # noqa: S501 - sandbox certificate
        providers = client.get(f"{keycloak_url}/admin/realms/{realm}/identity-provider/instances", headers=headers)
        providers.raise_for_status()
        realm_settings = client.get(f"{keycloak_url}/admin/realms/{realm}", headers=headers)
        realm_settings.raise_for_status()
    aliases = [provider.get("alias") for provider in providers.json()]
    assert not aliases, f"realm {realm} still has identity providers {aliases} after the refresh"
    browser_flow = realm_settings.json().get("browserFlow")
    assert browser_flow == "browser", f"realm {realm} has browserFlow {browser_flow!r} after the refresh"


def _create_realm_member(keycloak_url: str, realm: str, email: str) -> None:
    """A realm user with a verified email and a known password: the wall's allowlist is by email."""
    token = keycloak.admin_token(keycloak_url)
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    with httpx.Client(verify=False, timeout=60.0) as client:  # noqa: S501 - sandbox certificate
        existing = client.get(f"{keycloak_url}/admin/realms/{realm}/users", headers=headers, params={"email": email})
        existing.raise_for_status()
        for user in existing.json():
            client.delete(f"{keycloak_url}/admin/realms/{realm}/users/{user['id']}", headers=headers)
        made = client.post(
            f"{keycloak_url}/admin/realms/{realm}/users",
            headers=headers,
            json={
                "username": email,
                "email": email,
                "emailVerified": True,
                "enabled": True,
                "firstName": "Wall",
                "lastName": "Probe",
                "requiredActions": [],
                "credentials": [{"type": "password", "value": _MEMBER_PASSWORD, "temporary": False}],
            },
        )
        assert made.status_code in (201, 409), f"creating the realm member gave {made.status_code}: {made.text[:400]}"
        _grant_realm_role(client, headers, keycloak_url, realm, email, _MEMBER_REALM_ROLE)


def _grant_realm_role(
    client: httpx.Client, headers: dict[str, str], keycloak_url: str, realm: str, email: str, role: str
) -> None:
    """Give the member the role the gate checks, the way the platform gives it to a team member."""
    found = client.get(f"{keycloak_url}/admin/realms/{realm}/users", headers=headers, params={"email": email})
    found.raise_for_status()
    user_id = found.json()[0]["id"]
    definition = client.get(f"{keycloak_url}/admin/realms/{realm}/roles/{role}", headers=headers)
    definition.raise_for_status()
    granted = client.post(
        f"{keycloak_url}/admin/realms/{realm}/users/{user_id}/role-mappings/realm",
        headers=headers,
        json=[definition.json()],
    )
    assert granted.status_code in (204, 409), f"granting {role} gave {granted.status_code}: {granted.text[:400]}"


@pytest.fixture
def wall_visitor_page(browser: Any) -> Generator[Any]:
    """A browser without a platform session: a member of a local-only realm has none either."""
    context = browser.new_context(ignore_https_errors=True)
    context.set_default_timeout(SANDBOX_ACTIE_BUDGET_MS)
    context.set_default_navigation_timeout(SANDBOX_ACTIE_BUDGET_MS)
    page = context.new_page()
    try:
        yield page
    finally:
        context.close()


class TestWallSession:
    """Step 3: a member logs in at the wall with a password and keeps that session past the
    cookie refresh of the proxy."""

    @pytest.mark.timeout(1800)
    def test_the_session_survives_the_cookie_refresh(
        self, wall_visitor_page: Any, sandbox_url: str, wall_project: CreatedProject
    ) -> None:
        project = wall_project.name
        namespace = _namespace(project)
        assert cluster.wait_for(
            lambda: "authorization-wall" in cluster.pod_container_names(namespace), timeout=900.0
        ), f"no wall sidecar in {namespace}"

        _create_realm_member(_keycloak_url(), _realm(project), SANDBOX_TEST_USER["email"])

        url = _published_url(project)
        page = wall_visitor_page
        page.goto(url)
        # The wall answers with its own card first; its button starts the OIDC flow.
        page.get_by_role("button", name="Inloggen").click()
        page.locator("#username").wait_for(timeout=120_000)
        veld(page, "username").fill(SANDBOX_TEST_USER["email"])
        veld(page, "password").fill(_MEMBER_PASSWORD)
        page.click("#kc-login")
        page.wait_for_load_state("load")
        served = _served_page(page.content())
        logger.info("After login the browser is on %s, serving %s", page.url, served)
        assert served == _APP_PAGE, f"the wall did not let the member in: {served}"

        # --cookie-refresh=3m: past that the proxy renews the cookie on the next request,
        # and a mistake there logs the member out instead.
        time.sleep(_COOKIE_REFRESH_WAIT_S)
        response = page.goto(url)
        served = _served_page(page.content())
        logger.info("After %.0fs the browser is on %s, serving %s", _COOKIE_REFRESH_WAIT_S, page.url, served)
        assert response is not None, "the refreshed request produced no response"
        assert response.status == 200, f"the refreshed request gave {response.status}"
        assert served == _APP_PAGE, f"the session did not survive the cookie refresh: {served}"


def _served_page(content: str) -> str:
    """Name the page behind the wall, so a failure says which one was served."""
    for marker, name in _PAGE_MARKERS.items():
        if marker in content:
            return name
    return f"an unknown page: {content[:300]}"


def _published_url(project: str) -> str:
    """The host the router publishes for this project, read off its Ingress or HTTPRoute."""
    namespace = _namespace(project)
    for ingress in cluster.get_json("ingress", namespace).get("items", []):
        for rule in ingress["spec"].get("rules", []):
            if rule.get("host"):
                return f"https://{rule['host']}/"
    for route in cluster.get_json("httproutes.gateway.networking.k8s.io", namespace).get("items", []):
        for host in route["spec"].get("hostnames", []):
            return f"https://{host}/"
    raise AssertionError(f"no published host for {project} in {namespace}")
