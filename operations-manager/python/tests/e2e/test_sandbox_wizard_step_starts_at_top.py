"""The same scroll measurement as test_wizard_step_starts_at_top.py, against a live sandbox.

Same behaviour, but on the cluster: the real theme, the real shell and the real heights of
the web components. The wizard is never submitted, so no test project is left behind; the
modal wizard is opened on a project that already exists and is not saved.

Skips without ``E2E_BASE_URL``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from tests.e2e.helpers.edit_modal import EditModalHelper
from tests.e2e.helpers.scroll import (
    VIEWPORT,
    modal_scroll_position,
    scroll_area,
    scroll_modal_to_bottom,
    scroll_position,
    scroll_to_bottom,
)
from tests.e2e.helpers.wizard import WizardHelper, unique_project_name, voeg_reeksitem_toe

if TYPE_CHECKING:
    from playwright.sync_api import Page

pytestmark = [pytest.mark.e2e, pytest.mark.sandbox]

#: A live cluster renders slower than the local harness: room for the swap plus the
#: components settling before the position is measured.
SETTLE_MS = 1500

#: How an invalid control marks itself in the light DOM; see htmx-formgedrag.js.
INVALID_FIELD = '[invalid], [aria-invalid="true"]'


def _on_the_services_step(page: Page, sandbox_url: str) -> WizardHelper:
    page.set_viewport_size(VIEWPORT)
    wizard = WizardHelper(page, sandbox_url)
    wizard.open_create_wizard()
    wizard.fill_identity(display_name=unique_project_name("scroll"), description="scroll position e2e")
    wizard.click_next()
    wizard.assert_on_step("Services")
    page.wait_for_load_state("networkidle")
    return wizard


def test_the_next_step_starts_at_the_top(sandbox_page: Page, sandbox_url: str) -> None:
    wizard = _on_the_services_step(sandbox_page, sandbox_url)
    print(f"scroll area on the sandbox: {scroll_area(sandbox_page)}")

    bottom = scroll_to_bottom(sandbox_page)
    wizard.click_next()
    sandbox_page.wait_for_timeout(SETTLE_MS)

    assert scroll_position(sandbox_page) <= 2, (
        f"the new step starts at {scroll_position(sandbox_page)}px instead of at the top "
        f"(the previous step was at {bottom}px)"
    )


def test_previous_and_the_step_bar_start_at_the_top(sandbox_page: Page, sandbox_url: str) -> None:
    wizard = _on_the_services_step(sandbox_page, sandbox_url)
    wizard.click_next()
    sandbox_page.wait_for_timeout(SETTLE_MS)

    scroll_to_bottom(sandbox_page)
    wizard.click_previous()
    wizard.assert_on_step("Services")
    sandbox_page.wait_for_timeout(SETTLE_MS)
    assert scroll_position(sandbox_page) <= 2, f"after Previous the page is at {scroll_position(sandbox_page)}px"

    scroll_to_bottom(sandbox_page)
    wizard.click_step("Projectgegevens")
    wizard.assert_on_step("Projectgegevens")
    sandbox_page.wait_for_timeout(SETTLE_MS)
    assert scroll_position(sandbox_page) <= 2, f"after the step bar the page is at {scroll_position(sandbox_page)}px"


def test_a_validation_error_stays_with_the_field(sandbox_page: Page, sandbox_url: str) -> None:
    """Leaving a required field empty keeps you on the same step, with the error in sight."""
    wizard = _on_the_services_step(sandbox_page, sandbox_url)
    wizard.click_next()
    sandbox_page.wait_for_timeout(SETTLE_MS)

    # On to the step that has an empty required field: without services that is the
    # components step.
    wizard.fill_team(email="admin@sandbox.rijksapp.dev")
    wizard.click_next()
    wizard.assert_on_step("Componenten")
    sandbox_page.wait_for_timeout(SETTLE_MS)

    scroll_to_bottom(sandbox_page)
    wizard.click_next()
    sandbox_page.locator(INVALID_FIELD).first.wait_for(state="visible", timeout=20000)
    sandbox_page.wait_for_timeout(SETTLE_MS)

    wizard.assert_on_step("Componenten")
    spot = sandbox_page.evaluate(
        f"""() => {{
            const r = document.querySelector('{INVALID_FIELD}').getBoundingClientRect();
            return {{top: Math.round(r.top), viewport: window.innerHeight}};
        }}"""
    )
    assert 0 <= spot["top"] <= spot["viewport"], (
        f"the invalid field sits at y={spot['top']} in a {spot['viewport']}px viewport, so out of sight"
    )


def test_a_swap_inside_the_step_keeps_the_position(sandbox_page: Page, sandbox_url: str) -> None:
    """The behaviour the scroll restore was written for, measured on the cluster too."""
    wizard = _on_the_services_step(sandbox_page, sandbox_url)
    wizard.click_next()
    wizard.fill_team(email="admin@sandbox.rijksapp.dev")
    wizard.click_next()
    wizard.assert_on_step("Componenten")
    sandbox_page.wait_for_load_state("networkidle")

    before = scroll_to_bottom(sandbox_page)
    voeg_reeksitem_toe(sandbox_page, "components")
    sandbox_page.wait_for_timeout(SETTLE_MS)

    after = scroll_position(sandbox_page)
    assert abs(after - before) <= 5, f"the position moved from {before}px to {after}px on a swap inside the step"


def test_the_modal_wizard_starts_at_the_top(sandbox_page: Page, sandbox_url: str) -> None:
    """A next step in the edit modal starts at the top of the modal.

    On a project that already exists, and without saving: the modal only writes when the
    review is confirmed.
    """
    sandbox_page.set_viewport_size(VIEWPORT)
    sandbox_page.goto(f"{sandbox_url}/projects")
    sandbox_page.wait_for_load_state("networkidle")
    href = sandbox_page.locator("a[href^='/projects/'][href$='/details']").first.get_attribute("href") or ""
    project = href.removeprefix("/projects/").removesuffix("/details")
    assert project, "no project on the sandbox to open the modal on"

    modal = EditModalHelper(sandbox_page, sandbox_url, project)
    modal.open_detail_page()
    modal.open_edit_modal("modal-edit-services", "Services beheren")

    bottom = scroll_modal_to_bottom(sandbox_page)
    modal.submit_step()
    sandbox_page.wait_for_timeout(SETTLE_MS)

    assert modal_scroll_position(sandbox_page) <= 2, (
        f"the next step starts at {modal_scroll_position(sandbox_page)}px in the modal "
        f"(the previous one was at {bottom}px)"
    )
