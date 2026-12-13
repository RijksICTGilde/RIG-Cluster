"""A new wizard step starts at the top, a swap inside a step keeps its place.

Reported on the create wizard: Next, Previous and a click in the step bar left you at the
scroll position of the PREVIOUS screen, so on a long step you landed halfway down a form
you had never seen. Two scripts restore the old position after every htmx swap on purpose
(static/js/htmx-formgedrag.js for the page, static/js/edit_modal.js for the modal), and
they were written for a swap INSIDE one screen: tick a service and its config block
appears.

Both halves are measured here, because fixing one by breaking the other is what the
restore exists to prevent: a swap to another screen starts at the top, a swap inside the
same screen keeps its position. Which of the two it is, the fragment states itself with
``data-scroll-key``.

The viewport is deliberately small, so a step is guaranteed to be longer than the screen.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from tests.e2e.helpers.edit_modal import EditModalHelper
from tests.e2e.helpers.scroll import (
    VIEWPORT,
    modal_scroll_position,
    scroll_modal_to_bottom,
    scroll_position,
    scroll_to_bottom,
)
from tests.e2e.helpers.wizard import WizardHelper, unique_project_name, voeg_reeksitem_toe

if TYPE_CHECKING:
    from playwright.sync_api import Page

pytestmark = [pytest.mark.e2e]

#: A project that exists on the detail page; the modal wizard is opened on it.
PROJECT_NAME = "test-project-detail"

#: How an invalid control marks itself in the light DOM; see htmx-formgedrag.js.
INVALID_FIELD = '[invalid], [aria-invalid="true"]'


def on_the_components_step(page: Page, base_url: str) -> WizardHelper:
    """A fresh wizard up to the components step, the longest step of the flow."""
    page.set_viewport_size(VIEWPORT)
    wizard = WizardHelper(page, base_url)
    wizard.open_create_wizard()
    wizard.fill_identity(display_name=unique_project_name(), description="scroll position")
    wizard.click_next()
    wizard.fill_services([])
    wizard.click_next()
    wizard.fill_team(email="test@example.com")
    wizard.click_next()
    wizard.assert_on_step("Componenten")
    page.wait_for_load_state("networkidle")
    return wizard


def test_next_starts_at_the_top(app_server: str, auth_page: Page) -> None:
    auth_page.set_viewport_size(VIEWPORT)
    wizard = WizardHelper(auth_page, app_server)
    wizard.open_create_wizard()
    wizard.fill_identity(display_name=unique_project_name(), description="next at top")
    wizard.click_next()
    wizard.assert_on_step("Services")
    auth_page.wait_for_load_state("networkidle")

    bottom = scroll_to_bottom(auth_page)
    wizard.click_next()
    wizard.assert_on_step("Projectleden")
    auth_page.wait_for_timeout(600)

    assert scroll_position(auth_page) <= 2, (
        f"the new step starts at {scroll_position(auth_page)}px instead of at the top "
        f"(the previous step was at {bottom}px)"
    )


def test_previous_starts_at_the_top(app_server: str, auth_page: Page) -> None:
    wizard = on_the_components_step(auth_page, app_server)

    scroll_to_bottom(auth_page)
    wizard.click_previous()
    wizard.assert_on_step("Projectleden")
    auth_page.wait_for_timeout(600)

    assert scroll_position(auth_page) <= 2, f"after Previous the page is at {scroll_position(auth_page)}px"


def test_a_step_from_the_step_bar_starts_at_the_top(app_server: str, auth_page: Page) -> None:
    wizard = on_the_components_step(auth_page, app_server)

    scroll_to_bottom(auth_page)
    wizard.click_step("Services")
    wizard.assert_on_step("Services")
    auth_page.wait_for_timeout(600)

    assert scroll_position(auth_page) <= 2, f"after the step bar the page is at {scroll_position(auth_page)}px"


def test_a_validation_error_stays_with_the_field(app_server: str, auth_page: Page) -> None:
    """The same step with an error in it must NOT start at the top.

    Measured on the field's position in the viewport and not on the scroll position: the
    latter says nothing as long as you do not know where the invalid field sits.
    """
    wizard = on_the_components_step(auth_page, app_server)

    scroll_to_bottom(auth_page)
    # Leaving the components step empty and submitting anyway yields a required field.
    wizard.click_next()
    auth_page.locator(INVALID_FIELD).first.wait_for(state="visible", timeout=10000)
    auth_page.wait_for_timeout(1500)

    wizard.assert_on_step("Componenten")
    spot = auth_page.evaluate(
        f"""() => {{
            const r = document.querySelector('{INVALID_FIELD}').getBoundingClientRect();
            return {{top: Math.round(r.top), viewport: window.innerHeight}};
        }}"""
    )
    assert 0 <= spot["top"] <= spot["viewport"], (
        f"the invalid field sits at y={spot['top']} in a {spot['viewport']}px viewport, so out of sight"
    )


def test_a_swap_inside_the_step_keeps_the_position(app_server: str, auth_page: Page) -> None:
    """The behaviour the scroll restore was written for, and that had to survive.

    An extra sequence row replaces the content of the same step: the key does not change,
    so the position must stay where it was.
    """
    on_the_components_step(auth_page, app_server)

    before = scroll_to_bottom(auth_page)
    voeg_reeksitem_toe(auth_page, "components")
    auth_page.wait_for_timeout(1500)

    after = scroll_position(auth_page)
    assert abs(after - before) <= 5, f"the position moved from {before}px to {after}px on a swap inside the step"


def test_the_modal_wizard_starts_at_the_top(app_server: str, auth_page: Page) -> None:
    auth_page.set_viewport_size(VIEWPORT)
    modal = EditModalHelper(auth_page, app_server, PROJECT_NAME)
    modal.open_detail_page()
    modal.open_edit_modal("modal-edit-services", "Services beheren")

    bottom = scroll_modal_to_bottom(auth_page)
    modal.submit_step()
    auth_page.wait_for_timeout(1000)

    assert modal_scroll_position(auth_page) <= 2, (
        f"the next step starts at {modal_scroll_position(auth_page)}px in the modal "
        f"(the previous one was at {bottom}px)"
    )


def test_a_swap_inside_a_modal_step_does_not_go_to_the_top(app_server: str, auth_page: Page) -> None:
    """An extra sequence row in the modal keeps its place, just as on the page.

    Not to the pixel: the focus restore brings the new row into view, so the modal moves
    back a stretch (measured 1588px to 958px, and the same on the code before this
    change). What counts is that it does not start over at the top.
    """
    auth_page.set_viewport_size(VIEWPORT)
    modal = EditModalHelper(auth_page, app_server, PROJECT_NAME)
    modal.open_detail_page()
    modal.open_edit_modal("modal-edit-services", "Services beheren")
    modal.submit_step()
    auth_page.wait_for_timeout(1000)

    before = scroll_modal_to_bottom(auth_page)
    voeg_reeksitem_toe(auth_page, "_services-config")
    auth_page.wait_for_timeout(1500)

    after = modal_scroll_position(auth_page)
    assert after > 0, f"the modal is back at the top after a swap inside the step (from {before}px to {after}px)"
