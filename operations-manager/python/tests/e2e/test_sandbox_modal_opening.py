"""Edit modals open against a real sandbox, and team saves preserve service accounts (RC-546).

Measurements: modal opening times and service account token hash preservation on team save.
Skips when E2E_BASE_URL is unset.
"""

from __future__ import annotations

import contextlib
import os
import time
from typing import TYPE_CHECKING

import httpx
import pytest
from playwright.sync_api import Error as PlaywrightError
from tests.e2e.helpers import sandbox_api
from tests.e2e.helpers.edit_modal import EditModalHelper
from tests.e2e.helpers.lifecycle import RUNNABLE_IMAGE, naam_en_sleutel_na_de_wizard
from tests.e2e.helpers.step_up import context_with_fresh_step_up, fresh_step_up_session
from tests.e2e.helpers.wizard import WizardHelper, veldbesturing

if TYPE_CHECKING:
    from playwright.sync_api import Browser, BrowserContext, Page
    from tests.e2e.helpers.forgejo import ForgejoClient

pytestmark = [pytest.mark.e2e, pytest.mark.sandbox, pytest.mark.own_project(reason="walks the create wizard itself")]

_API_VERIFY_SSL = os.environ.get("E2E_API_VERIFY_SSL", "false").lower() in ("1", "true", "yes")
_USER_EMAIL = os.environ.get("E2E_SANDBOX_USER", "admin@sandbox.rijksapp.dev")
_SECOND_EMAIL = "tweede@sandbox.rijksapp.dev"

#: Above this, opening a dialog is a hang and not a slow cluster.
OPEN_BUDGET_S = 20.0

#: A mount above the free ceiling, so writing it records an approval request for an
#: administrator to decide on. That request is what the approval dialog shows.
BIG_MOUNT = {"name": "groot", "size": "5Gi", "mount-path": "/groot"}


def _walk_create_wizard(page: Page, sandbox_url: str, forgejo: ForgejoClient) -> tuple[str, str]:
    """Create a minimal one-component project; return (project_name, api_key)."""
    wizard = WizardHelper(page, sandbox_url)
    wizard.open_create_wizard()
    wizard.fill_identity(display_name="modopen", description="modal opening e2e")
    wizard.click_next()
    page.locator("[data-service='publish-on-web']").first.click()
    wizard.click_next()

    reached_component = False
    for _ in range(16):
        page.wait_for_load_state("networkidle")
        if page.locator("button:has-text('Project aanmaken'), button:has-text('Indienen')").count() > 0:
            break
        email = veldbesturing(page, "users[0]/email")
        if email.count() > 0 and (email.first.input_value() or "") == "":
            wizard.fill_team(email=_USER_EMAIL)
        if page.locator("[name='components[0]/name']").count() > 0:
            wizard.fill_component(name="web", image=RUNNABLE_IMAGE)
            reached_component = True
        wizard.click_next()

    assert reached_component, "never reached the component step"
    wizard.submit_wizard()
    return naam_en_sleutel_na_de_wizard(page, sandbox_url, forgejo, timeout=600)


@pytest.fixture(scope="module")
def modopen_project(sandbox_context: BrowserContext, sandbox_url: str, forgejo: ForgejoClient):
    """A project with a person and a service account that holds a token."""
    name: str | None = None
    api_key: str | None = None
    last_error: Exception | None = None
    for _ in range(3):
        page = sandbox_context.new_page()
        try:
            name, api_key = _walk_create_wizard(page, sandbox_url, forgejo)
            break
        except PlaywrightError as error:
            last_error = error
        finally:
            page.close()
    if not name or not api_key:
        pytest.fail(f"create wizard did not complete after retries: {last_error}")

    # The wizard receives no credential, so the service account stands there without a
    # token. Issuing one is what makes this the member list the modals have to survive.
    sandbox_api.geef_projecttoken(sandbox_url, name, sessie_cookie=fresh_step_up_session(), verify_ssl=_API_VERIFY_SSL)
    try:
        yield name, api_key
    finally:
        with contextlib.suppress(Exception):
            sandbox_api.delete_project_via_api(sandbox_url, name, api_key, verify_ssl=_API_VERIFY_SSL)


def _service_account(forgejo: ForgejoClient, project_name: str) -> dict:
    data = forgejo.get_project_yaml(project_name) or {}
    for member in data.get("users") or []:
        if member.get("name") == sandbox_api.PROJECT_API_ACCOUNT:
            return member
    return {}


def _people(forgejo: ForgejoClient, project_name: str) -> set[str]:
    data = forgejo.get_project_yaml(project_name) or {}
    return {str(member["email"]).lower() for member in data.get("users") or [] if member.get("email")}


def _open_within_budget(page: Page, sandbox_url: str, project_name: str, flow_id: str) -> EditModalHelper:
    """Open one edit modal and hold it to the budget."""
    modal = EditModalHelper(page, sandbox_url, project_name)
    modal.open_detail_page()
    started = time.monotonic()
    modal.open_edit_modal(flow_id, flow_id)
    spent = time.monotonic() - started
    assert spent < OPEN_BUDGET_S, f"the dialog of '{flow_id}' took {spent:.1f}s to open"
    return modal


@pytest.mark.parametrize("flow_id", ["modal-edit-team", "modal-edit-services", "modal-edit-deployment-0"])
def test_an_edit_modal_opens(
    modopen_project: tuple[str, str], sandbox_url: str, sandbox_page: Page, flow_id: str, capture
) -> None:
    """Every dialog the live group opens, in a browser against the real cluster."""
    project_name, _ = modopen_project
    _open_within_budget(sandbox_page, sandbox_url, project_name, flow_id)
    capture(sandbox_page, f"{flow_id}-open")


def test_a_team_save_keeps_the_service_account_and_its_token(
    modopen_project: tuple[str, str], sandbox_url: str, browser: Browser, forgejo: ForgejoClient, capture
) -> None:
    """Add a second person; service account and token hash remain unchanged."""
    project_name, _ = modopen_project
    before = _service_account(forgejo, project_name)
    hashes_before = [token.get("hash") for token in before.get("tokens") or []]
    assert hashes_before, f"the service account holds no token to lose: {before}"

    context = context_with_fresh_step_up(browser, sandbox_url)
    page = context.new_page()
    try:
        modal = _open_within_budget(page, sandbox_url, project_name, "modal-edit-team")
        modal.sequence_add("users")
        page.locator("#modal-wizard-form [name*='email']").last.fill(_SECOND_EMAIL)
        capture(page, "team-filled")
        modal.submit_step()
        modal.wait_for_success()
    finally:
        page.close()
        context.close()

    deadline = time.monotonic() + 120
    while _SECOND_EMAIL not in _people(forgejo, project_name) and time.monotonic() < deadline:
        time.sleep(4)
    assert _SECOND_EMAIL in _people(forgejo, project_name), "the second person never reached the project file"

    after = _service_account(forgejo, project_name)
    assert [token.get("hash") for token in after.get("tokens") or []] == hashes_before, (
        f"the team save changed the tokens of the service account: {after}"
    )
    assert after.get("roles") == before.get("roles"), f"the team save changed its roles: {after}"


def test_the_approval_dialog_opens_for_a_platform_admin(
    modopen_project: tuple[str, str], sandbox_url: str, browser: Browser, capture
) -> None:
    """The approval dialog for a platform admin opens within budget."""
    project_name, api_key = modopen_project
    with httpx.Client(verify=_API_VERIFY_SSL, timeout=120.0) as client:
        asked = client.patch(
            f"{sandbox_url.rstrip('/')}/api/v2/projects/{project_name}"
            f"/services/persistent-storage/config/component/web?rollout=false",
            headers={"X-API-Key": api_key},
            json={"add": [BIG_MOUNT]},
        )
    assert asked.status_code == 202, f"asking for the size gave {asked.status_code}: {asked.text[:400]}"

    context = context_with_fresh_step_up(browser, sandbox_url)
    page = context.new_page()
    try:
        page.goto(f"{sandbox_url.rstrip('/')}/admin/approvals")
        page.wait_for_load_state("networkidle")
        manage = page.locator(f"[data-project='{project_name}']").first
        manage.wait_for(state="visible")
        started = time.monotonic()
        manage.click()
        page.locator("#modal-wizard-form").wait_for(state="visible")
        spent = time.monotonic() - started
        capture(page, "approval-open")
    finally:
        page.close()
        context.close()
    assert spent < OPEN_BUDGET_S, f"the approval dialog took {spent:.1f}s to open"
