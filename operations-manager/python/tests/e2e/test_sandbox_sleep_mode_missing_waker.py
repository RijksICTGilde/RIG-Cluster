"""Live sandbox E2E for RC-625: a deployment without a waker says so on its page.

A deployment with two web components and no waker-component gets a notice while awake,
every hostname answers 503 while asleep, and the notice disappears once a waker-component
is chosen. Has its own timeout (2400s) due to sleep/wake waits.
"""

from __future__ import annotations

import os
import subprocess
import time
from typing import TYPE_CHECKING

import httpx
import pytest
from tests.e2e.helpers import sandbox_api, service_config
from tests.e2e.helpers.lifecycle import RUNNABLE_IMAGE, create_project_with_services

if TYPE_CHECKING:
    from playwright.sync_api import Page
    from tests.e2e.helpers.forgejo import ForgejoClient

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.own_project(reason="adds a component and rewrites the sleep-mode config"),
]

_API_VERIFY_SSL = os.environ.get("E2E_API_VERIFY_SSL", "false").lower() in ("1", "true", "yes")
_USER_EMAIL = os.environ.get("E2E_SANDBOX_USER", "admin@sandbox.rijksapp.dev")

#: The second web component: the same image the wizard uses, so it really serves.
_SECOND_COMPONENT = "tweede"
_SECOND_IMAGE = os.environ.get("E2E_SANDBOX_IMAGE", RUNNABLE_IMAGE)
#: ``publish-on-web`` demands a port, and RUNNABLE_IMAGE binds :8080 (see lifecycle.py).
_SECOND_PORT = 8080

_SLEEP_WAIT_S = float(os.environ.get("E2E_SLEEP_WAIT_S", "360"))
_RERENDER_WAIT_S = float(os.environ.get("E2E_RERENDER_WAIT_S", "300"))

_NO_WAKER = "krijgt geen wekker"


def _service_name(entry: object) -> str | None:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        return entry.get("name") or next(iter(entry), None)
    return None


def _enable_sleep_mode_without_a_waker_component(
    forgejo: ForgejoClient, project_name: str, deployment_name: str
) -> None:
    def mutate(data: dict) -> None:
        services = [s for s in (data.get("services") or []) if _service_name(s) != "sleep-mode"]
        services.append(
            {
                "name": "sleep-mode",
                "config": {
                    "enabled": True,
                    "wake-mode": "confirm",
                    # Long on purpose: the button sleeps it, not the sweeper.
                    "sleep-after-deploy": "48h",
                    "sleep-after-wake": "48h",
                    "match": [deployment_name],
                    "title": "Missing waker E2E",
                },
            }
        )
        data["services"] = services

    forgejo.commit_project_yaml(project_name, mutate, "test: enable sleep-mode without a waker-component")


def _refresh_project(sandbox_url: str, project_name: str, api_key: str) -> None:
    with httpx.Client(verify=_API_VERIFY_SSL, timeout=60.0) as client:
        client.post(
            f"{sandbox_url}/api/v2/projects/{project_name}/:refresh",
            headers={"X-API-Key": api_key},
            json={},
        )


def _sleep_state(forgejo: ForgejoClient, project_name: str, deployment_name: str) -> str:
    data = forgejo.get_project_yaml(project_name) or {}
    for deployment in data.get("deployments", []) or []:
        if deployment.get("name") == deployment_name:
            return (deployment.get("sleep") or {}).get("state", "-")
    return "-"


def _wait_for_state(forgejo: ForgejoClient, project: str, deployment: str, want: str, timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if _sleep_state(forgejo, project, deployment) == want:
            return True
        time.sleep(10)
    return False


def _waker_component(forgejo: ForgejoClient, project_name: str) -> str | None:
    """The ``waker-component`` the sleep-mode config now carries."""
    data = forgejo.get_project_yaml(project_name) or {}
    for entry in data.get("services") or []:
        if isinstance(entry, dict) and _service_name(entry) == "sleep-mode":
            return (entry.get("config") or {}).get("waker-component")
    return None


def _ingress_hosts(project_name: str, expected: int) -> list[str]:
    """Poll the project namespace until it has ``expected`` publish-on-web hostnames."""
    deadline = time.monotonic() + 180
    hosts: list[str] = []
    while time.monotonic() < deadline:
        out = subprocess.run(
            ["kubectl", "-n", f"rig-{project_name}", "get", "ingress", "-o", "jsonpath={.items[*].spec.rules[*].host}"],
            capture_output=True,
            text=True,
        ).stdout.split()
        hosts = sorted(set(out))
        if len(hosts) >= expected:
            return hosts
        time.sleep(5)
    raise AssertionError(f"only {hosts} for {project_name}, expected {expected} hosts")


def _http_code(url: str) -> str:
    return subprocess.run(
        ["curl", "-sk", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "8", url],
        capture_output=True,
        text=True,
    ).stdout.strip()


def _wait_for_http_code(url: str, want: str, timeout_s: float) -> str:
    deadline = time.monotonic() + timeout_s
    code = ""
    while time.monotonic() < deadline:
        code = _http_code(url)
        if code == want:
            return code
        time.sleep(5)
    return code


def _wait_for_app_gone(project_name: str, timeout_s: float) -> bool:
    """Wait until the app Deployments (the ones without the waker label) have no ready pods."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        ready = subprocess.run(
            [
                "kubectl",
                "-n",
                f"rig-{project_name}",
                "get",
                "deploy",
                "-l",
                "!zad-role",
                "-o",
                "jsonpath={.items[*].status.readyReplicas}",
            ],
            capture_output=True,
            text=True,
        ).stdout.strip()
        if not set(ready.split()) - {"0"}:
            return True
        time.sleep(5)
    return False


def _deployment_page_text(page: Page, base_url: str, project_name: str, deployment_name: str) -> str:
    """The deployment page's text, with the ArgoCD card loaded.

    That card carries the service facts and hangs on ``hx-trigger="intersect once"``, so it
    only fetches once it is scrolled into view.
    """
    page.goto(f"{base_url}/projects/{project_name}/deployments", wait_until="networkidle", timeout=30000)
    card = page.locator(f"#argocd-{deployment_name}")
    if card.count():
        card.scroll_into_view_if_needed(timeout=15000)
    page.wait_for_load_state("networkidle")
    return page.text_content("body") or ""


def _wait_for_notice(page: Page, base_url: str, project_name: str, deployment_name: str, timeout_s: float) -> str:
    """Reload the deployment page until the notice is there; the refresh is asynchronous."""
    deadline = time.monotonic() + timeout_s
    text = ""
    while time.monotonic() < deadline:
        text = _deployment_page_text(page, base_url, project_name, deployment_name)
        if _NO_WAKER in text:
            return text
        page.wait_for_timeout(10000)
    return text


def _wait_for_notice_gone(page: Page, base_url: str, project_name: str, deployment_name: str, timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if _NO_WAKER not in _deployment_page_text(page, base_url, project_name, deployment_name):
            return True
        page.wait_for_timeout(10000)
    return False


@pytest.mark.timeout(2400)
def test_a_deployment_without_a_waker_says_so_and_recovers_when_one_is_chosen(
    sandbox_url: str,
    sandbox_page: Page,
    forgejo: ForgejoClient,
    capture,
) -> None:
    project = create_project_with_services(
        sandbox_page,
        sandbox_url,
        forgejo,
        "nowaker",
        user_email=_USER_EMAIL,
        services=["publish-on-web"],
    )
    deployment = project.deployment_name
    try:
        sandbox_api.add_component(
            sandbox_url,
            project.name,
            project.api_key,
            component_name=_SECOND_COMPONENT,
            image=_SECOND_IMAGE,
            deployment_names=[deployment],
            services=["publish-on-web"],
            port=_SECOND_PORT,
            verify_ssl=_API_VERIFY_SSL,
        )
        hosts = _ingress_hosts(project.name, 2)
        assert len(hosts) == 2, f"two web components should give two hostnames, got {hosts}"

        _enable_sleep_mode_without_a_waker_component(forgejo, project.name, deployment)
        _refresh_project(sandbox_url, project.name, project.api_key)

        # Awake, and already told: knowing before the 503 is the point of the notice.
        text = _wait_for_notice(sandbox_page, sandbox_url, project.name, deployment, _RERENDER_WAIT_S)
        capture(sandbox_page, "no-waker-notice-awake")
        assert _NO_WAKER in text, "the page does not say the deployment gets no waker"
        assert _SECOND_COMPONENT in text, "the notice does not name the candidate components"
        assert "Wekker-component" in text, "the notice does not say what to choose"

        service_config.open_deployments_tab(sandbox_page)
        service_config.click_deployment_action(sandbox_page, "Deployment slapen")
        assert _wait_for_state(forgejo, project.name, deployment, "sleeping", _SLEEP_WAIT_S), (
            "the button did not put the deployment to sleep"
        )
        assert _wait_for_app_gone(project.name, _SLEEP_WAIT_S), "the app never scaled to zero"

        # Every hostname answers 503: there is no waker in front of any of them.
        for host in hosts:
            assert _wait_for_http_code(f"https://{host}", "503", 180) == "503", f"{host} does not answer 503"

        text = _deployment_page_text(sandbox_page, sandbox_url, project.name, deployment)
        capture(sandbox_page, "no-waker-notice-sleeping")
        assert _NO_WAKER in text, "the notice disappeared once the deployment slept"
        assert "eerste bezoek" not in text, "the sleep message still promises a wake on the first visit"
        assert "Applicatie wekken" in text, "the sleep message does not name the way back"

        # Choosing a waker-component is the fix the notice asks for.
        service_config.open_service_config_modal(sandbox_page, "Slaapstand")
        assert service_config.modal_advance_to_field(sandbox_page, "waker-component"), (
            "the sleep-mode config modal has no waker-component field"
        )
        service_config.modal_field(sandbox_page, "waker-component").first.select_option(_SECOND_COMPONENT)
        service_config.modal_submit(sandbox_page)

        assert _wait_for_notice_gone(sandbox_page, sandbox_url, project.name, deployment, _RERENDER_WAIT_S), (
            "the notice stayed after a waker-component was chosen"
        )
        capture(sandbox_page, "no-waker-notice-resolved")
        assert _waker_component(forgejo, project.name) == _SECOND_COMPONENT, (
            "the modal did not store the chosen waker-component"
        )
        # The hostname stays at 503 until the next sleep transition, and that is not this
        # test's subject: ``to_sleeping`` only stores a wake token when a waker was
        # selectable, so a deployment that went to sleep without one has none, and
        # ``emit_waker_manifests`` declines on the missing token however good the config
        # is now. Measured over 13 minutes on the sandbox (RC-625); reported as a separate
        # defect in sleep-mode's token lifecycle.
        second_host = next(host for host in hosts if _SECOND_COMPONENT in host)
        assert _http_code(f"https://{second_host}") == "503", (
            f"{second_host} unexpectedly recovered without a new sleep transition"
        )
    finally:
        sandbox_api.delete_project_via_api(sandbox_url, project.name, project.api_key, verify_ssl=_API_VERIFY_SSL)
