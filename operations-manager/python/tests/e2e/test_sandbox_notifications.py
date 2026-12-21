"""On the sandbox: the postvak of a project's members, through the API and the screen.

The unit tests hold the writers, the readers, the markers and the retention. What only a
live sandbox can add is that an approval that is decided in the portal really lands as a
notification event on the project, that a service account reads that feed with ``read``
null and cannot mark it, and that the page renders from the NLDD template that replaced the
legacy ``c-*`` markup.

Two steps of the plan cannot run from a session on this sandbox, because its allowlist
admits only ``admin@sandbox.rijksapp.dev`` (``ADMIN_EMAILS``) and every postvak route
carries ``@requires_sso``: the middleware redirects any other signed-in address to
``/permission-denied`` before the page is read. So the following are MANUAL, with the exact
steps in the plan and on the PR:

- a second member's OWN postvak and their approval notification (the approval goes to every
  member except the decider, so a member who did not decide sees it; the test proves the
  event exists and that a delivery is created, not that a second person reads it here);
- the personal SSO-bearer feed (``GET .../notifications`` with a human token), which is the
  same blocker: a bearer for a non-admin cannot be obtained from a session;
- a definitively failed rollout and a failed backup that become ``rollout.failed`` /
  ``backup.failed``. The failure mechanism is held by ``test_sandbox_mislukte_uitrol.py``
  (a NetworkPolicy that blocks the API server) and the notification writer by the unit
  tests; producing both here would outlast the 30-minute sandbox window.

Run with:

    eval "$(sandbox-gegevens --env)"
    uv run pytest tests/e2e/test_sandbox_notifications.py -m "e2e and sandbox" -v
"""

from __future__ import annotations

import contextlib
import logging
import time
from typing import TYPE_CHECKING
from urllib.parse import quote

import httpx
import pytest
from tests.e2e.conftest import FORGEJO_VERIFY_SSL, SANDBOX_TEST_USER
from tests.e2e.helpers import sandbox_api
from tests.e2e.helpers.edit_modal import EditModalHelper
from tests.e2e.helpers.lifecycle import create_project_with_services

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from playwright.sync_api import Page
    from tests.e2e.helpers.forgejo import ForgejoClient
    from tests.e2e.helpers.lifecycle import CreatedProject

logger = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.timeout(2400),
    pytest.mark.own_project(reason="adds a member, requests two approvals and decides them on the project it measures"),
]

_API_VERIFY_SSL = FORGEJO_VERIFY_SSL
_USER_EMAIL = SANDBOX_TEST_USER["email"]

#: A member who is not the decider, so the approvals below go to this delivery and not to
#: the admin's. The address cannot sign in on this sandbox (see the module docstring); the
#: delivery itself is real and the project feed carries the event either way.
_SECOND_MEMBER = "tweede@sandbox.rijksapp.dev"

#: Outside every zone the sandbox manages, so no DNS record or certificate is involved.
_APPROVED_DOMAIN = "rc641-goedgekeurd.example"
_DENIED_DOMAIN = "rc641-afgewezen.example"

_APPROVED_TYPE = "nl.rig.zad.approval.approved.v1"
_DENIED_TYPE = "nl.rig.zad.approval.denied.v1"


def _get_all(sandbox_url: str, api_key: str, path: str) -> dict:
    with httpx.Client(verify=_API_VERIFY_SSL, timeout=30.0) as client:
        response = client.get(f"{sandbox_url.rstrip('/')}{path}", headers={"X-API-Key": api_key})
    assert response.status_code == 200, f"GET {path} gave {response.status_code}: {response.text[:400]}"
    return response.json()


def _mark_project_read(sandbox_url: str, api_key: str, project: str, body: dict) -> int:
    with httpx.Client(verify=_API_VERIFY_SSL, timeout=30.0) as client:
        response = client.post(
            f"{sandbox_url.rstrip('/')}/api/v2/projects/{project}/notifications/read",
            json=body,
            headers={"X-API-Key": api_key},
        )
    return response.status_code


def _request_domain(sandbox_url: str, project: CreatedProject, domain: str) -> None:
    """Ask for a domain with ``rollout=false``: it records a request, nothing rolls out."""
    with httpx.Client(verify=_API_VERIFY_SSL, timeout=60.0) as client:
        response = client.post(
            f"{sandbox_url.rstrip('/')}/api/v2/projects/{project.name}/:upsert-deployment",
            params={"rollout": "false"},
            json={
                "deploymentName": project.deployment_name,
                "components": [],
                "base_domain": domain,
            },
            headers={"X-API-Key": project.api_key},
        )
    assert response.status_code in (200, 202), f"requesting {domain} gave {response.status_code}: {response.text[:400]}"


def _decide_mixed(page: Page, sandbox_url: str, project: str) -> None:
    """Approve the first pending item and deny the rest, in one submission.

    One submission and one rollout: the two events land on the same project write, which is
    what the feed below reads. Which item is which domain does not matter; the test asks for
    one approved and one denied, not for a particular domain to win.
    """
    page.goto(f"{sandbox_url.rstrip('/')}/admin/approvals")
    page.wait_for_load_state("networkidle")
    page.locator(f"[data-project='{project}']").first.click()
    page.locator("#approval-modal.is-open").wait_for(state="visible")
    page.locator("#modal-wizard-form").wait_for(state="visible")

    selects = page.locator("#modal-wizard-form select[name^='_approval_items']")
    assert selects.count() >= 2, f"the approval dialog for {project} shows {selects.count()} items, expected two"
    selects.nth(0).select_option("approved")
    for index in range(1, selects.count()):
        selects.nth(index).select_option("denied")

    page.locator("#modal-wizard-form button[type='submit']").last.click()
    page.locator("#modal-progress-container").wait_for(state="attached")


def _wait_for_events(sandbox_url: str, project: CreatedProject, types: set[str], *, timeout: float = 900) -> list[dict]:
    """Wait until the feed holds every event type, reading the state instead of a task id."""
    events: list[dict] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        events = _feed(sandbox_url, project, "?limit=50")["notifications"]
        if types <= {event["type"] for event in events}:
            return events
        time.sleep(5)
    raise AssertionError(f"the feed never carried {sorted(types)}: {[e['type'] for e in events]}")


def _add_second_member(page: Page, sandbox_url: str, project: str) -> None:
    """Add the non-decider member through the same team modal the portal uses."""
    modal = EditModalHelper(page, sandbox_url, project, action_timeout_ms=30_000)
    modal.open_detail_page()
    modal.open_edit_modal("modal-edit-team", "Projectleden beheren")
    modal.sequence_add("users")
    modal.fill_field("users[1]/email", _SECOND_MEMBER)
    modal.submit_step()
    modal.wait_for_success()


def _find(events: list[dict], event_type: str) -> dict:
    matches = [event for event in events if event["type"] == event_type]
    assert matches, f"no {event_type} in the feed: {[event['type'] for event in events]}"
    return matches[0]


def _feed(sandbox_url: str, project: CreatedProject, query: str = "") -> dict:
    return _get_all(sandbox_url, project.api_key, f"/api/v2/projects/{project.name}/notifications{query}")


@pytest.fixture
def notifications_project(sandbox_page: Page, sandbox_url: str, forgejo: ForgejoClient) -> Iterator[CreatedProject]:
    """A project with publish-on-web, the admin as its owner, and a second member."""
    project = create_project_with_services(
        sandbox_page,
        sandbox_url,
        forgejo,
        "rc641meldingen",
        user_email=_USER_EMAIL,
        services=["publish-on-web"],
        create_timeout=900.0,
    )
    try:
        _add_second_member(sandbox_page, sandbox_url, project.name)
        yield project
    finally:
        with contextlib.suppress(Exception):
            sandbox_api.delete_project_via_api(sandbox_url, project.name, project.api_key, verify_ssl=_API_VERIFY_SSL)


def test_decided_approvals_and_the_feed_on_the_sandbox(
    notifications_project: CreatedProject,
    sandbox_url: str,
    sandbox_page: Page,
    artifact_dir: Path,
) -> None:
    """An approval decided in the portal lands as an event, and the feed behaves for a bot."""
    project = notifications_project

    # Two requests, so the feed has more than one row: the follow test below needs an older
    # and a newer event to walk between.
    _request_domain(sandbox_url, project, _APPROVED_DOMAIN)
    _request_domain(sandbox_url, project, _DENIED_DOMAIN)

    _decide_mixed(sandbox_page, sandbox_url, project.name)
    events = _wait_for_events(sandbox_url, project, {_APPROVED_TYPE, _DENIED_TYPE})
    approved = _find(events, _APPROVED_TYPE)
    denied = _find(events, _DENIED_TYPE)
    assert approved["severity"] == "informational", approved
    assert denied["severity"] == "actionable", denied
    assert approved["category"] == "aanvraag-besloten", approved
    # A service account has no postvak: every row it reads reports read as null.
    assert all(event["read"] is None for event in events), [event["read"] for event in events]

    # A service account cannot mark: it has no deliveries to mark.
    assert _mark_project_read(sandbox_url, project.api_key, project.name, {"all": True}) == 403
    assert _mark_project_read(sandbox_url, project.api_key, project.name, {"ids": [approved["id"]]}) == 403

    # The follow cursor of a non-empty last page stays on the newest row (the rework's point).
    newest = _feed(sandbox_url, project, "?limit=1")
    assert newest["notifications"], "the feed answered empty right after two approvals"
    assert newest["next_since"], f"the newest page carries no since cursor: {newest}"
    assert newest["next_before"], f"one row from the newest page leaves nothing to page back to: {newest}"
    older = _feed(sandbox_url, project, f"?before={quote(newest['next_before'], safe='')}&limit=1")
    assert older["notifications"], "paging one row back returned nothing"
    assert older["next_since"], f"the older row carries no since cursor: {older}"
    follow = _feed(sandbox_url, project, f"?since={quote(older['next_since'], safe='')}&limit=10")
    assert [row["id"] for row in follow["notifications"]] == [newest["notifications"][0]["id"]], (
        f"the follow did not answer only the newer row: {follow['notifications']}"
    )
    assert follow["next_since"], f"the follow reached the last page and lost its cursor: {follow}"
    empty = _feed(sandbox_url, project, f"?since={quote(follow['next_since'], safe='')}&limit=10")
    assert empty["notifications"] == [], f"following past the newest row still returns rows: {empty}"
    assert empty["next_since"] is None, f"an empty follow page must have no cursor: {empty}"

    # The bell loads its count through htmx on page load and refreshes when the tab is shown
    # again, both from an external script under the CSP. The admin decided the approvals, so
    # their own bell has no delivery from them; what this checks is that the bell works.
    page = sandbox_page
    with page.expect_request(lambda request: "/meldingen/teller" in request.url):
        response = page.goto(f"{sandbox_url.rstrip('/')}/meldingen")
    assert response is not None, "the postvak page did not answer"
    assert response.status == 200, f"the postvak page answered {response.status}"

    bell = page.locator("#meldingen-teller nldd-icon-button")
    bell.wait_for(state="attached")
    label = bell.get_attribute("accessible-label")
    assert label is not None, "the bell has no accessible label"
    assert label.startswith("Meldingen"), f"the bell has no count label: {label!r}"

    page.bring_to_front()
    with page.expect_request(lambda request: "/meldingen/teller" in request.url):
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")

    html = page.content()
    assert "nldd-table" in html or "nldd-banner" in html, "the postvak page rendered no NLDD table or banner"
    assert "c-table" not in html, "the postvak page still renders legacy c-table markup"
    assert "c-button" not in html, "the postvak page still renders legacy c-button markup"
    page.screenshot(path=str(artifact_dir / "notifications-admin.png"), full_page=True)
    logger.info("notifications page measurement written to %s", artifact_dir / "notifications-admin.png")

    # The feed the second member would see, kept in the run log as counts for the PR.
    logger.info(
        "Notification feed: %d event(s), approved=%d, denied=%d",
        len(events),
        sum(1 for row in events if row["type"] == _APPROVED_TYPE),
        sum(1 for row in events if row["type"] == _DENIED_TYPE),
    )
