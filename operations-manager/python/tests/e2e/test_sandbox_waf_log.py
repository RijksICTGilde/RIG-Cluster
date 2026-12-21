"""Sandbox acceptance for the web-application-firewall: the pinned image, and no request
value in its logs.

A marker goes into a password field that trips SQLi, XSS and path traversal, into a JSON
field, a cookie, the Authorization header and the query string. The firewall has to report
the rule and the field NAME, and never the value.

Requires a running sandbox and E2E_BASE_URL. Run with:

    E2E_BASE_URL=https://zad.sandbox.rijksapp.dev \
    uv run pytest tests/e2e/test_sandbox_waf_log.py -m "e2e and sandbox" --timeout=1800
"""

from __future__ import annotations

import logging
import re
import subprocess
from typing import TYPE_CHECKING

import httpx
import pytest
from tests.e2e.conftest import FORGEJO_VERIFY_SSL, SANDBOX_TEST_USER
from tests.e2e.helpers import cluster, sandbox_api
from tests.e2e.helpers.lifecycle import CreatedProject, create_project_with_services
from tests.image_pins import declared_platform_image

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from collections.abc import Generator

    from playwright.sync_api import BrowserContext
    from tests.e2e.helpers.forgejo import ForgejoClient

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.own_project(reason="needs the firewall service in front of the component"),
]

MARKER = "zadwafmarker9"
_USER_EMAIL = SANDBOX_TEST_USER["email"]


@pytest.fixture(scope="module")
def chain_project(
    sandbox_context: BrowserContext, sandbox_url: str, forgejo: ForgejoClient
) -> Generator[CreatedProject]:
    """One project whose component carries both the authorization wall and the firewall."""
    page = sandbox_context.new_page()
    created: CreatedProject | None = None
    try:
        created = create_project_with_services(
            page,
            sandbox_url,
            forgejo,
            "rc560wall",
            user_email=_USER_EMAIL,
            services=["publish-on-web", "keycloak", "authorization-wall", "web-application-firewall"],
            create_timeout=900.0,
        )
        yield created
    finally:
        page.close()
        if created is not None:
            sandbox_api.delete_project_via_api(
                sandbox_url,
                created.name,
                created.api_key,
                verify_ssl=FORGEJO_VERIFY_SSL,
            )


@pytest.fixture(scope="module")
def waf_project(sandbox_context: BrowserContext, sandbox_url: str, forgejo: ForgejoClient) -> Generator[CreatedProject]:
    """One project whose single component carries the firewall, created via the wizard."""
    page = sandbox_context.new_page()
    created: CreatedProject | None = None
    try:
        created = create_project_with_services(
            page,
            sandbox_url,
            forgejo,
            "rc560waf",
            user_email=_USER_EMAIL,
            services=["publish-on-web", "web-application-firewall"],
            create_timeout=900.0,
        )
        yield created
    finally:
        page.close()
        if created is not None:
            sandbox_api.delete_project_via_api(
                sandbox_url,
                created.name,
                created.api_key,
                verify_ssl=FORGEJO_VERIFY_SSL,
            )


def _namespace(project: str) -> str:
    return f"rig-{project}"


def _waf_pod(project: str) -> str:
    pods = cluster.get_json("pods", _namespace(project)).get("items", [])
    for pod in pods:
        containers = [c["name"] for c in pod.get("spec", {}).get("containers", [])]
        if "web-application-firewall" in containers and pod["status"].get("phase") == "Running":
            return pod["metadata"]["name"]
    raise AssertionError(f"No running pod with a firewall sidecar in {_namespace(project)}")


def _public_url(project: str) -> str:
    """The host the router publishes for this component, read off its Ingress or HTTPRoute."""
    namespace = _namespace(project)
    ingresses = cluster.get_json("ingress", namespace).get("items", [])
    for ingress in ingresses:
        for rule in ingress["spec"].get("rules", []):
            if rule.get("host"):
                return f"https://{rule['host']}/"
    routes = cluster.get_json("httproutes.gateway.networking.k8s.io", namespace).get("items", [])
    for route in routes:
        for host in route["spec"].get("hostnames", []):
            return f"https://{host}/"
    raise AssertionError(f"No published host for {project} in {namespace}")


def _exec(namespace: str, pod: str, *args: str) -> str:
    result = subprocess.run(
        ["kubectl", "-n", namespace, "exec", pod, "-c", "web-application-firewall", "--", *args],
        capture_output=True,
        text=True,
        timeout=120,
    )
    return result.stdout + result.stderr


def test_the_sidecar_runs_the_pinned_image_with_its_rules_loaded(waf_project: CreatedProject) -> None:
    """Step 1: the sidecar comes up on the pinned image, and nginx loads its rule set."""
    namespace = _namespace(waf_project.name)
    assert cluster.wait_for(
        lambda: "web-application-firewall" in cluster.pod_container_names(namespace), timeout=900.0
    ), f"No firewall sidecar appeared in {namespace}"
    pod = _waf_pod(waf_project.name)
    images = {
        container["name"]: container["image"]
        for container in cluster.get_json_strict("get", "pod", pod, "-n", namespace)["spec"]["containers"]
    }
    # Exactly the reference in catalog/web_application_firewall/images.yaml, not just any
    # digest: that file is the one place the version lives (features/renovate.md).
    assert images["web-application-firewall"] == declared_platform_image("web-application-firewall"), images
    logger.info("Firewall sidecar image: %s", images["web-application-firewall"])

    check = _exec(namespace, pod, "nginx", "-t", "-g", "error_log stderr notice;")
    logger.info("nginx -t: %s", check)
    assert "syntax is ok" in check, check
    assert "ModSecurity" in check, check


def test_a_request_value_never_reaches_the_firewall_log(waf_project: CreatedProject) -> None:
    """Step 2: a marker in a password field, a JSON field, a cookie, Authorization and the
    query string trips the rules, and none of it lands in the log."""
    namespace = _namespace(waf_project.name)
    pod = _waf_pod(waf_project.name)
    url = _public_url(waf_project.name)
    attack = f"{MARKER}' OR 1=1-- <script>alert(1)</script>../../etc/passwd"

    with httpx.Client(verify=FORGEJO_VERIFY_SSL, timeout=30.0, follow_redirects=False) as client:
        client.post(
            f"{url}?q={attack}",
            data={"password": attack},
            headers={"Authorization": f"Bearer {attack}", "Cookie": f"session={attack}"},
        )
        client.post(url, json={"password": attack})

    logs = subprocess.run(
        ["kubectl", "-n", namespace, "logs", pod, "-c", "web-application-firewall", "--tail=400"],
        capture_output=True,
        text=True,
        timeout=120,
    ).stdout
    hits = [line for line in logs.splitlines() if '"ruleId"' in line]
    assert hits, f"No rule hit in the firewall log at all:\n{logs[-2000:]}"
    assert MARKER not in logs, [line for line in logs.splitlines() if MARKER in line]
    logger.info("Rule hits (%d) in the firewall log: %s", len(hits), hits[:10])
    assert any("ARGS:password" in line or "REQUEST_COOKIES" in line or "REQUEST_HEADERS" in line for line in hits), (
        f"No hit names the field it fired on:\n{hits[:5]}"
    )


def _set_firewall_config(base_url: str, project: str, api_key: str, config: dict) -> None:
    """Write the firewall's component config over the v2 API.

    Only the acceptance of the write is asserted here. Whether it ARRIVED is read off the
    pod by ``_wait_for_rule_engine``: the task poll of a loaded sandbox times out on its own
    request long before the rollout is late.
    """
    path = f"/api/v2/projects/{project}/services/web-application-firewall/config/component/web"
    with httpx.Client(verify=FORGEJO_VERIFY_SSL, timeout=180.0) as client:
        response = client.put(f"{base_url.rstrip('/')}{path}", json=config, headers={"X-API-Key": api_key})
    assert response.status_code == 202, f"{response.status_code}: {response.text}"


def _rule_engines(namespace: str) -> set[str]:
    """``MODSEC_RULE_ENGINE`` of every running firewall sidecar in the namespace."""
    engines: set[str] = set()
    for pod in cluster.get_json("pods", namespace).get("items", []):
        if pod.get("status", {}).get("phase") != "Running":
            continue
        for container in pod["spec"]["containers"]:
            if container["name"] != "web-application-firewall":
                continue
            for env in container.get("env", []):
                if env["name"] == "MODSEC_RULE_ENGINE":
                    engines.add(env.get("value", ""))
    return engines


def _wait_for_rule_engine(namespace: str, expected: str, *, timeout: float = 600.0) -> None:
    """Wait until EVERY running sidecar reports ``expected``: a RollingUpdate keeps the old pod
    serving until the new one is ready, so one pod on the new engine says nothing about which
    pod the Service answers from."""
    assert cluster.wait_for(lambda: _rule_engines(namespace) == {expected}, timeout=timeout), (
        f"The firewall in {namespace} is still at MODSEC_RULE_ENGINE={_rule_engines(namespace)}, not {expected}"
    )


def _rule_ids(namespace: str, pod: str, since: str = "60s") -> tuple[list[str], str]:
    logs = subprocess.run(
        ["kubectl", "-n", namespace, "logs", pod, "-c", "web-application-firewall", f"--since={since}"],
        capture_output=True,
        text=True,
        timeout=120,
    ).stdout
    return re.findall(r'"ruleId":"(\d+)"', logs), logs


def test_the_chain_shows_the_wall_and_still_blocks_an_attack(chain_project: CreatedProject, sandbox_url: str) -> None:
    """Steps 4 and 5: with the wall behind it the firewall answers first. Without a session
    the wall's login card comes back, and in block an attack never reaches it."""
    namespace = _namespace(chain_project.name)
    assert cluster.wait_for(
        lambda: "web-application-firewall" in cluster.pod_container_names(namespace), timeout=900.0
    ), f"No firewall sidecar in {namespace}"
    url = _public_url(chain_project.name)

    with httpx.Client(verify=FORGEJO_VERIFY_SSL, timeout=30.0, follow_redirects=False) as client:
        anonymous = client.get(url)
    logger.info("Anonymous GET %s -> %s, body: %s", url, anonymous.status_code, anonymous.text[:600])
    assert "Sign in" in anonymous.text or "oauth2" in anonymous.text.lower() or anonymous.status_code == 302, (
        f"No sign-in from the wall without a session: {anonymous.status_code} {anonymous.text[:300]}"
    )

    _set_firewall_config(sandbox_url, chain_project.name, chain_project.api_key, {"mode": "block"})
    _wait_for_rule_engine(namespace, "On")
    pod = _waf_pod(chain_project.name)

    with httpx.Client(verify=FORGEJO_VERIFY_SSL, timeout=30.0, follow_redirects=False) as client:
        attack = client.get(f"{url}?id=1%27%20OR%201%3D1--%20{MARKER}")
        dotenv = client.get(f"{url}.env")
    logger.info("Attack in block -> %s, /.env -> %s", attack.status_code, dotenv.status_code)
    assert attack.status_code == 403, f"The firewall let an SQLi through in block: {attack.status_code}"

    ids, logs = _rule_ids(namespace, pod)
    assert ids, f"No rule hit in block:\n{logs[-2000:]}"
    assert MARKER not in logs, [line for line in logs.splitlines() if MARKER in line]
    logger.info("Rule ids in block: %s", sorted(set(ids)))


def test_the_wall_sidecar_runs_the_image_from_its_images_yaml(chain_project: CreatedProject) -> None:
    """The authorization wall runs exactly the oauth2-proxy from its own images.yaml.

    The pin used to sit in the sidecar template, where no Renovate manager reads it, and so
    oauth2-proxy stayed on v7.7.1 while CVE-2026-40575 went by.
    """
    namespace = _namespace(chain_project.name)
    assert cluster.wait_for(lambda: "authorization-wall" in cluster.pod_container_names(namespace), timeout=900.0), (
        f"No wall sidecar appeared in {namespace}"
    )
    pod = _waf_pod(chain_project.name)
    images = {
        container["name"]: container["image"]
        for container in cluster.get_json_strict("get", "pod", pod, "-n", namespace)["spec"]["containers"]
    }

    assert images["authorization-wall"] == declared_platform_image("oauth2-proxy"), images
    logger.info("Wall sidecar image: %s", images["authorization-wall"])


def test_the_wall_answers_a_sessionless_request_without_ever_passing_it_on(
    chain_project: CreatedProject,
) -> None:
    """A fetch gets a 401, a stylesheet gets a 401, and the CVE-2026-40575 request never
    reaches the app.

    That CVE let a crafted `X-Forwarded-Uri` slip past `--skip-auth-regex`. We set neither
    that flag nor `--reverse-proxy`, so the header is ignored, and this measures it instead
    of assuming it.
    """
    url = _public_url(chain_project.name)

    with httpx.Client(verify=FORGEJO_VERIFY_SSL, timeout=30.0, follow_redirects=False) as client:
        navigation = client.get(url)
        api = client.get(f"{url}api/status")
        stylesheet = client.get(f"{url}static/app.css")
        forwarded = client.get(url, headers={"X-Forwarded-Uri": "/api/status"})

    # 403 and not 200: oauth2-proxy serves the sign-in page with the upstream status code
    # (`SignInPage(rw, req, http.StatusForbidden)` in oauthproxy.go), in 7.7.1 as well as in
    # 7.15.6. A browser renders the card all the same.
    assert navigation.status_code == 403, navigation.status_code
    assert "<title>Inloggen</title>" in navigation.text, navigation.text[:400]

    logger.info(
        "api -> %s, stylesheet -> %s, X-Forwarded-Uri -> %s",
        api.status_code,
        stylesheet.status_code,
        forwarded.status_code,
    )
    assert api.status_code == 401, f"a sessionless fetch has to get a 401, got {api.status_code}"
    assert stylesheet.status_code == 401, f"a sessionless stylesheet has to get a 401, got {stylesheet.status_code}"
    assert forwarded.status_code != 200, (
        f"X-Forwarded-Uri reached the application: {forwarded.status_code} {forwarded.text[:300]}"
    )
