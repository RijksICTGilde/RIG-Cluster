"""Navigating the wizard in a real browser, now that a GET changes nothing (RC-609).

The unit guard (``tests/forms/test_wizard_get_changes_nothing.py``) measures the state
files; this measures what a user sees: beginning, back and forward, reloading, the step bar,
the summary, and a loose GET from a second tab, which must neither move nor wipe the wizard
of the first tab.

The create wizard is walked but never submitted, so no project is made. The modal half uses
the shared project of the suite.

Needs a running sandbox and ``E2E_BASE_URL``:

    task test-e2e-sandbox
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from tests.e2e.helpers.edit_modal import EditModalHelper
from tests.e2e.helpers.wizard import WizardHelper, unique_project_name, veldbesturing

if TYPE_CHECKING:
    from playwright.sync_api import BrowserContext, Page
    from tests.e2e.helpers.lifecycle import CreatedProject

pytestmark = [pytest.mark.e2e, pytest.mark.sandbox]

#: The sandbox answers slower than the local harness; a step swap may take this long.
ACTION_TIMEOUT_MS = 60000

STEP_SERVICES = "Services"


def _two_steps_filled(page: Page, sandbox_url: str) -> WizardHelper:
    """A wizard standing on the services step, with the identity step filled in."""
    wizard = WizardHelper(page, sandbox_url)
    wizard.open_create_wizard()
    wizard.fill_identity(display_name=unique_project_name("getnix"), description="RC-609")
    wizard.click_next()
    wizard.assert_on_step(STEP_SERVICES)
    return wizard


def test_beginning_a_wizard_runs_through_the_start_page(sandbox_page: Page, sandbox_url: str) -> None:
    """Dashboard -> "Nieuw Project" -> start page -> "Start de wizard" -> the first step."""
    sandbox_page.goto(f"{sandbox_url}/dashboard")
    # The host element, not the <a>/<button> in its shadow root; see WizardHelper.SUBMIT_BUTTON.
    sandbox_page.locator("nldd-button[text='Nieuw Project']").first.click()
    sandbox_page.wait_for_url("**/forms/wizard/start**")

    sandbox_page.locator(".lotc-action-group [type='submit']").first.click()
    sandbox_page.wait_for_url("**/forms/wizard/create-project")
    sandbox_page.wait_for_load_state("networkidle")

    wizard = WizardHelper(sandbox_page, sandbox_url)
    wizard.assert_on_step(wizard.STEP_IDENTITY)


def test_back_forward_and_reload_keep_the_step_and_its_values(sandbox_page: Page, sandbox_url: str) -> None:
    """Browser back, browser forward and a reload all land on the step of their URL."""
    wizard = _two_steps_filled(sandbox_page, sandbox_url)

    sandbox_page.go_back()
    sandbox_page.wait_for_load_state("networkidle")
    wizard.assert_on_step(wizard.STEP_IDENTITY)
    assert wizard.field("display-name").first.input_value(), "going back lost what was typed"

    sandbox_page.reload()
    sandbox_page.wait_for_load_state("networkidle")
    wizard.assert_on_step(wizard.STEP_IDENTITY)
    assert wizard.field("display-name").first.input_value(), "the reload lost what was typed"

    sandbox_page.go_forward()
    sandbox_page.wait_for_load_state("networkidle")
    wizard.assert_on_step(STEP_SERVICES)


def test_the_step_bar_jumps_back_and_forth(sandbox_page: Page, sandbox_url: str) -> None:
    """A jump through the step bar marks the step that is on screen."""
    wizard = _two_steps_filled(sandbox_page, sandbox_url)

    wizard.click_step(wizard.STEP_IDENTITY)
    wizard.assert_on_step(wizard.STEP_IDENTITY)
    assert wizard.field("display-name").first.input_value(), "the jump lost what was typed"

    wizard.click_next()
    wizard.assert_on_step(STEP_SERVICES)


def test_a_loose_get_in_another_tab_moves_nothing(
    sandbox_context: BrowserContext, sandbox_page: Page, sandbox_url: str
) -> None:
    """Rendering another step in a second tab does not move the wizard of the first.

    Next in the first tab lands on the step AFTER its own step, not after the one the
    second tab happened to render last.
    """
    wizard = _two_steps_filled(sandbox_page, sandbox_url)

    second = sandbox_context.new_page()
    try:
        second.goto(f"{sandbox_url}/forms/wizard/create-project/step/identity")
        second.wait_for_load_state("networkidle")

        sandbox_page.bring_to_front()
        wizard.assert_on_step(STEP_SERVICES)
        wizard.click_next()
        assert wizard.get_current_step_title() != STEP_SERVICES, "the first tab did not advance"
        assert wizard.get_current_step_title() != wizard.STEP_IDENTITY, (
            "the first tab advanced from the step of the SECOND tab"
        )
    finally:
        second.close()


def test_a_loose_get_in_another_tab_wipes_nothing(
    sandbox_context: BrowserContext, sandbox_page: Page, sandbox_url: str
) -> None:
    """``/forms/wizard/restart`` in a second tab leaves the wizard of the first standing."""
    wizard = _two_steps_filled(sandbox_page, sandbox_url)

    second = sandbox_context.new_page()
    try:
        second.goto(f"{sandbox_url}/forms/wizard/restart")
        second.wait_for_load_state("networkidle")
        assert second.url.endswith("/forms/wizard/start"), second.url
    finally:
        second.close()

    sandbox_page.bring_to_front()
    sandbox_page.reload()
    sandbox_page.wait_for_load_state("networkidle")
    wizard.assert_on_step(STEP_SERVICES)

    wizard.click_step(wizard.STEP_IDENTITY)
    assert wizard.field("display-name").first.input_value(), "the restart in the other tab wiped the wizard"


def test_the_summary_leads_back_to_a_step_with_its_values(sandbox_page: Page, sandbox_url: str) -> None:
    """From the summary back into a step through "Bewerken": that step, with its values."""
    _two_steps_filled(sandbox_page, sandbox_url)

    sandbox_page.goto(f"{sandbox_url}/forms/wizard/create-project/review")
    sandbox_page.wait_for_load_state("networkidle")
    bewerken = sandbox_page.get_by_role("button", name="Bewerken").first
    bewerken.click()
    sandbox_page.wait_for_load_state("networkidle")

    assert veldbesturing(sandbox_page, "display-name").first.input_value(), "the edit lost what was typed"


def test_a_modal_step_back_keeps_the_step_and_its_values(
    sandbox_page: Page, sandbox_url: str, shared_project: CreatedProject
) -> None:
    """Next and then Previous (the GET route) in a modal with more than one step."""
    modal = EditModalHelper(sandbox_page, sandbox_url, shared_project.name, action_timeout_ms=ACTION_TIMEOUT_MS)
    modal.open_detail_page()
    modal.open_edit_modal("modal-edit-services", "Services")

    labels = modal.get_step_labels()
    if len(labels) < 2:
        pytest.skip(f"this flow has one step on the shared project: {labels}")

    modal.submit_step()
    previous = sandbox_page.get_by_role("button", name="Vorige").first
    previous.click()
    sandbox_page.wait_for_load_state("networkidle")

    assert modal.get_step_labels() == labels, "the step bar lost a step on the way back"
    assert not modal.has_validation_errors(), modal.get_body_text()[:400]


def test_switching_the_restore_mode_renders_the_other_half(
    sandbox_page: Page, sandbox_url: str, shared_project: CreatedProject
) -> None:
    """The mode toggle in the restore dialog is a POST now; it must still switch the step."""
    modal = EditModalHelper(sandbox_page, sandbox_url, shared_project.name, action_timeout_ms=ACTION_TIMEOUT_MS)
    modal.open_detail_page()
    modal.open_edit_modal("modal-restore", "Herstellen")

    new_mode = sandbox_page.locator("input[name='restore_mode'][value='new']")
    if new_mode.count() == 0:
        pytest.skip("the restore dialog does not reach the target step without a backup run")

    new_mode.first.click()
    sandbox_page.wait_for_load_state("networkidle")
    assert "Nieuwe deployment aanmaken" in modal.get_body_text()

    sandbox_page.locator("input[name='restore_mode'][value='existing']").first.click()
    sandbox_page.wait_for_load_state("networkidle")
    assert "Doel deployment" in modal.get_body_text()
