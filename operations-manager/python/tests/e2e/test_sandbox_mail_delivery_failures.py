"""Live sandbox E2E: a refusal by the upstream ends up on the deployment page.

The whole path in one test, because every step in it only means something together with the
next: the relay accepts the message (``250 OK``), the sink refuses the recipient (Mailpit
Chaos, ``550``), the relay reports that refusal over its webhook, OPI recognises the
signature, places the envelope label with the deployment, and the block on the deployment
page shows it.

Two guards are measured next to it: a POST without a valid signature writes nothing, and a
signed POST with an invented label writes nothing either.

Needs the branch rolled out AND the infrastructure synced (``task sandbox:sync``): the
webhook, the two network-policy sides and the Chaos switch on the sink come from
``infrastructure/``. Skips without E2E_BASE_URL.

Run:

    eval "$(sandbox-gegevens --env)"
    uv run pytest tests/e2e/test_sandbox_mail_delivery_failures.py -m "e2e and sandbox" -q
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import smtplib
import socket
import subprocess
import time
from email.message import EmailMessage
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from tests.e2e.helpers import sandbox_api
from tests.e2e.helpers.lifecycle import create_project_with_services
from tests.e2e.helpers.step_up import context_with_fresh_step_up

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator

    from playwright.sync_api import Browser, BrowserContext, Page
    from tests.e2e.helpers.forgejo import ForgejoClient
    from tests.e2e.helpers.lifecycle import CreatedProject

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.timeout(2400),
    pytest.mark.own_project(reason="sends mail as the project it measures and switches Chaos on the shared sink"),
]

logger = logging.getLogger(__name__)

_API_VERIFY_SSL = os.environ.get("E2E_API_VERIFY_SSL", "false").lower() in ("1", "true", "yes")
_USER_EMAIL = os.environ.get("E2E_SANDBOX_USER", "admin@sandbox.rijksapp.dev")

RELAY_NAMESPACE = "rig-ron"

#: A domain that exists nowhere, so a refusal is the only possible outcome anyway.
REFUSED_RECIPIENT = "iemand@weiger.example"

#: How many refused messages the measurement sends after Chaos is on.
REFUSED_COUNT = 3

ROLLOUT_TIMEOUT_S = 900.0

#: The relay bundles its events per second and OPI writes them straight away; a minute is
#: room for the queue run that produces the DSN, not a guess at the latency.
BLOCK_TIMEOUT_S = 120.0


def _kubectl(args: list[str]) -> str:
    result = subprocess.run(
        ["kubectl", *args, "--request-timeout=60s"], capture_output=True, text=True, timeout=90.0, check=False
    )
    if result.returncode != 0:
        raise AssertionError(f"kubectl {' '.join(args)} failed: {result.stderr.strip()[:400]}")
    return result.stdout.strip()


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@contextlib.contextmanager
def _port_forward(namespace: str, target: str, remote_port: int) -> Iterator[int]:
    """A port-forward to one service, on a free local port, for as long as the block runs."""
    local = _free_port()
    process = subprocess.Popen(
        ["kubectl", "-n", namespace, "port-forward", target, f"{local}:{remote_port}"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise AssertionError(
                    f"port-forward to {target} stopped: {(process.stdout.read() if process.stdout else '')[:400]}"
                )
            with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", local), timeout=1.0):
                break
            time.sleep(0.5)
        else:
            raise AssertionError(f"port-forward to {target} did not answer on {local}")
        yield local
    finally:
        process.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=10.0)


def _smtp_account(project_name: str, deployment_name: str) -> dict[str, str]:
    """The SMTP credentials of this deployment, read from its own Kubernetes secret.

    The keys are the variable names the service declares (``SendEmailSecret`` writes
    ``var_def.name``), not the field names of the dataclass behind them.
    """
    raw = _kubectl(["-n", f"rig-{project_name}", "get", "secret", f"{deployment_name}-send-email", "-o", "json"])
    data = json.loads(raw)["data"]
    decoded = {key: base64.b64decode(value).decode() for key, value in data.items()}
    missing = {"SMTP_USERNAME", "SMTP_PASSWORD", "SMTP_FROM"} - decoded.keys()
    assert not missing, f"the send-email secret misses {sorted(missing)}, it holds {sorted(decoded)}"
    return decoded


def _chaos(sink_port: int, *, reject_recipients: bool) -> None:
    """Switch the sink's refusal of recipients on or off (Mailpit Chaos)."""
    probability = 100 if reject_recipients else 0
    answer = httpx.put(
        f"http://127.0.0.1:{sink_port}/api/v1/chaos",
        json={"Recipient": {"ErrorCode": 550, "Probability": probability}},
        timeout=30.0,
    )
    assert answer.status_code == 200, f"Chaos gave {answer.status_code}: {answer.text[:300]}"
    # Mailpit answers 200 on an unknown key too, so read back what it actually stored.
    stored = answer.json()["Recipient"]
    assert stored["Probability"] == probability, f"Chaos did not take: {stored}"


def _send(relay_port: int, account: dict[str, str], recipient: str) -> None:
    """One message through the relay, as this deployment's own SMTP account."""
    message = EmailMessage()
    message["From"] = account["SMTP_FROM"]
    message["To"] = recipient
    message["Subject"] = "Refused mail probe"
    message.set_content("A message the receiving side is supposed to refuse.")
    with smtplib.SMTP("127.0.0.1", relay_port, timeout=60.0) as smtp:
        smtp.starttls()
        smtp.login(account["SMTP_USERNAME"], account["SMTP_PASSWORD"])
        smtp.send_message(message)


def _approve_every_item(page: Page, sandbox_url: str, project_name: str) -> str:
    """Approve every pending item of ``project_name`` in the portal; return the rollout task id."""
    page.goto(f"{sandbox_url.rstrip('/')}/admin/approvals")
    page.wait_for_load_state("networkidle")
    page.locator(f"[data-project='{project_name}']").first.click()
    page.locator("#approval-modal.is-open").wait_for(state="visible")
    page.locator("#modal-wizard-form").wait_for(state="visible")

    selects = page.locator("#modal-wizard-form select[name^='_approval_items']")
    assert selects.count() > 0, "the approval dialog shows no decision to take"
    for index in range(selects.count()):
        selects.nth(index).select_option("approved")

    page.locator("#modal-wizard-form button[type='submit']").last.click()
    container = page.locator("#modal-progress-container")
    container.wait_for(state="attached")
    poll_url = container.get_attribute("hx-get") or ""
    task_id = re.search(r"/progress/([0-9a-f-]+)", poll_url)
    assert task_id, f"no task id in the progress fragment: {poll_url!r}"
    return task_id.group(1)


def _block_html(page: Page, sandbox_url: str, project: CreatedProject) -> str:
    """The fragment of the block, fetched with the session of the page.

    From the deployment page itself: a fetch from ``about:blank`` has no origin and fails
    before it reaches the route.
    """
    details = f"{sandbox_url.rstrip('/')}/projects/details/{project.name}"
    if not page.url.startswith(details):
        page.goto(details)
        page.wait_for_load_state("domcontentloaded")
    path = f"/projects/details/{project.name}/deployments/{project.deployment_name}/mail-failures"
    return str(
        page.evaluate(
            "async (url) => (await fetch(url, {credentials: 'same-origin'})).text()",
            f"{sandbox_url.rstrip('/')}{path}",
        )
    )


def _post_event(sandbox_url: str, body: dict[str, Any], *, key: str | None) -> httpx.Response:
    """One POST on the way in, signed with ``key`` or not signed at all."""
    raw = json.dumps(body).encode()
    headers = {"Content-Type": "application/json"}
    if key is not None:
        headers["X-Signature"] = base64.b64encode(hmac.new(key.encode(), raw, hashlib.sha256).digest()).decode()
    return httpx.post(
        f"{sandbox_url.rstrip('/')}/api/internal/events/send-email",
        content=raw,
        headers=headers,
        verify=_API_VERIFY_SSL,
        timeout=60.0,
    )


def _failure_event(sender: str) -> dict[str, Any]:
    return {
        "events": [
            {
                "createdAt": "2026-12-15T22:00:00Z",
                "type": "delivery.dsn-perm-fail",
                "data": {"from": sender, "to": REFUSED_RECIPIENT, "code": 550, "details": "refused"},
            }
        ]
    }


@pytest.fixture(scope="module")
def mail_project(
    sandbox_context: BrowserContext, sandbox_url: str, forgejo: ForgejoClient
) -> Generator[CreatedProject]:
    page = sandbox_context.new_page()
    try:
        project = create_project_with_services(
            page, sandbox_url, forgejo, "rc649", user_email=_USER_EMAIL, services=["send-email"]
        )
    finally:
        page.close()
    try:
        yield project
    finally:
        with contextlib.suppress(Exception):
            sandbox_api.delete_project_via_api(sandbox_url, project.name, project.api_key, verify_ssl=_API_VERIFY_SSL)


def test_a_refused_message_shows_up_on_the_deployment_page(
    mail_project: CreatedProject,
    sandbox_url: str,
    sandbox_page: Page,
    browser: Browser,
) -> None:
    approver_context = context_with_fresh_step_up(browser, sandbox_url)
    approver = approver_context.new_page()
    try:
        approval_task = _approve_every_item(approver, sandbox_url, mail_project.name)
    finally:
        approver.close()
        approver_context.close()
    sandbox_api.wait_for_task(
        sandbox_url, approval_task, mail_project.api_key, verify_ssl=_API_VERIFY_SSL, timeout=ROLLOUT_TIMEOUT_S
    )

    account = _smtp_account(mail_project.name, mail_project.deployment_name)
    assert account["SMTP_FROM"].startswith("noreply-rijksapp+"), (
        f"the envelope carries no deployment label: {account['SMTP_FROM']}"
    )

    with (
        _port_forward(RELAY_NAMESPACE, "svc/rig-mail-sink", 8025) as sink_port,
        _port_forward(RELAY_NAMESPACE, "svc/rig-mail-relay", 587) as relay_port,
    ):
        # Before Chaos: this one is delivered, so it may not show up in the block.
        _send(relay_port, account, "delivered@weiger.example")
        _chaos(sink_port, reject_recipients=True)
        try:
            for number in range(REFUSED_COUNT):
                _send(relay_port, account, f"nummer-{number}-{REFUSED_RECIPIENT}")
        finally:
            _chaos(sink_port, reject_recipients=False)

    deadline = time.monotonic() + BLOCK_TIMEOUT_S
    html = ""
    while time.monotonic() < deadline:
        html = _block_html(sandbox_page, sandbox_url, mail_project)
        if REFUSED_RECIPIENT in html:
            break
        time.sleep(5.0)

    assert REFUSED_RECIPIENT in html, f"the block shows no refusal after {BLOCK_TIMEOUT_S}s: {html[:600]}"
    assert str(REFUSED_COUNT) in html, f"the block does not name the number: {html[:600]}"
    assert "delivered@weiger.example" not in html, "a delivered message may not show up as refused"
    assert "250 OK" in html


def test_an_unsigned_or_wrongly_signed_post_writes_nothing(sandbox_url: str) -> None:
    """The guard on the way in, measured on the real instance."""
    body = _failure_event("noreply-rijksapp+made-up-label@rijksoverheid.nl")

    assert _post_event(sandbox_url, body, key=None).status_code == 401
    assert _post_event(sandbox_url, body, key="not-the-key").status_code == 401


def test_a_signed_post_with_an_invented_label_writes_nothing(sandbox_url: str) -> None:
    """A valid signature is not enough: the label has to belong to a deployment of this instance."""
    key = base64.b64decode(
        _kubectl(
            [
                "-n",
                RELAY_NAMESPACE,
                "get",
                "secret",
                "mail-relay-credentials",
                "-o",
                "jsonpath={.data.MAIL_RELAY_ADMIN_PASSWORD}",
            ]
        )
    ).decode()

    answer = _post_event(sandbox_url, _failure_event("noreply-rijksapp+made-up-label@rijksoverheid.nl"), key=key)

    assert answer.status_code == 202, f"a signed POST is accepted: {answer.status_code} {answer.text[:300]}"
    assert answer.json() == {"queued": 0}, "an unplaceable label writes no row"
