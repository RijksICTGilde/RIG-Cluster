"""Adding a component while the previous add is still running (RC-593).

The reproduction from the card: add a component, close the progress dialog with "Sluiten"
in the header while the task is still running, and click "Component toevoegen" again. That
used to open the EDIT screen of the component just added, because the button carries the
component count from the moment the page rendered and the server read the add intent off
that index. Both components must end up in the project file.

Needs a running sandbox and ``E2E_BASE_URL``:

    task test-e2e-sandbox
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest
from tests.e2e.conftest import FORGEJO_VERIFY_SSL, SANDBOX_TEST_USER
from tests.e2e.helpers import sandbox_api
from tests.e2e.helpers.edit_modal import EditModalHelper
from tests.e2e.helpers.lifecycle import CreatedProject, create_project_via_wizard
from tests.e2e.helpers.wizard import unique_project_name

if TYPE_CHECKING:
    from collections.abc import Generator

    from playwright.sync_api import BrowserContext, Page
    from tests.e2e.helpers.forgejo import ForgejoClient

logger = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.own_project(reason="adds components to the project it measures"),
]

_API_VERIFY_SSL = FORGEJO_VERIFY_SSL

#: The sandbox is slow under load: a step swap can take well over the local default.
_ACTION_TIMEOUT_MS = 60000


@pytest.fixture(scope="module")
def add_project(
    sandbox_context: BrowserContext,
    sandbox_url: str,
    forgejo: ForgejoClient,
) -> Generator[CreatedProject]:
    """One project with a component and a deployment, shared by the tests in this module."""
    page = sandbox_context.new_page()
    created: CreatedProject | None = None
    try:
        created = create_project_via_wizard(
            page,
            sandbox_url,
            forgejo,
            unique_project_name(),
            user_email=SANDBOX_TEST_USER["email"],
        )
        yield created
    finally:
        page.close()
        if created is not None:
            sandbox_api.delete_project_via_api(sandbox_url, created.name, created.api_key, verify_ssl=_API_VERIFY_SSL)


def _open_components_tab(page: Page, sandbox_url: str, project_name: str) -> None:
    page.goto(f"{sandbox_url}/projects/{project_name}/componenten")
    page.wait_for_load_state("networkidle")


def _click_add_component(page: Page) -> None:
    """Click the real button, so the index it carries is the one the server gets."""
    page.locator("#tab-componenten nldd-button[text='Component toevoegen']").first.click()
    page.locator("#edit-section-modal.is-open").wait_for(state="visible", timeout=10000)
    page.locator("#modal-wizard-form").wait_for(state="visible", timeout=_ACTION_TIMEOUT_MS)


def _assert_empty_add_form(page: Page) -> None:
    """The dialog adds a component: its title says so and the name is empty and editable."""
    title = page.locator("#edit-section-title-text").inner_text()
    assert title == "Component toevoegen", f"the dialog is not an add: '{title}'"
    name_field = page.locator("#modal-wizard-form input[name$='/name']").first
    assert name_field.input_value() == "", "the name field carries an existing component"
    assert name_field.is_enabled(), "the name field of an add must be editable"


def _add_component_through_the_modal(page: Page, modal: EditModalHelper, name: str) -> None:
    """Fill in the name, walk to the summary and submit; leaves the progress view open."""
    page.locator("#modal-wizard-form input[name$='/name']").first.fill(name)
    modal.advance_to_review()
    modal.confirm_review()
    page.locator(".edit-progress-view").wait_for(state="visible", timeout=_ACTION_TIMEOUT_MS)


def _close_from_the_header(page: Page) -> None:
    """Close with "Sluiten" in the header: it closes while the task runs and reloads the page."""
    page.locator(".edit-modal-close-btn").click()
    page.wait_for_load_state("networkidle")
    assert page.locator("#edit-section-modal.is-open").count() == 0, "the dialog stayed open"


def test_add_right_after_closing_the_progress_opens_an_empty_form(
    add_project: CreatedProject,
    sandbox_url: str,
    sandbox_page: Page,
    forgejo: ForgejoClient,
) -> None:
    modal = EditModalHelper(sandbox_page, sandbox_url, add_project.name, action_timeout_ms=_ACTION_TIMEOUT_MS)

    _open_components_tab(sandbox_page, sandbox_url, add_project.name)
    _click_add_component(sandbox_page)
    _assert_empty_add_form(sandbox_page)
    _add_component_through_the_modal(sandbox_page, modal, "extra-a")

    _close_from_the_header(sandbox_page)

    # The reload that closing brings: the component is saved before the rollout starts, so
    # the list behind the dialog already carries it.
    sandbox_page.locator("#tab-componenten").get_by_text("extra-a").first.wait_for(
        state="visible", timeout=_ACTION_TIMEOUT_MS
    )

    # The second click, on the page the first add left behind: the button still carries the
    # old count, and this is where the edit screen of 'extra-a' used to appear.
    _click_add_component(sandbox_page)
    _assert_empty_add_form(sandbox_page)
    _add_component_through_the_modal(sandbox_page, modal, "extra-b")
    modal.wait_for_progress_complete(timeout=_ACTION_TIMEOUT_MS * 5)

    for name in ("extra-a", "extra-b"):
        assert forgejo.wait_for_component(add_project.name, name, timeout=300), (
            f"component '{name}' did not land in the project file"
        )
    assert forgejo.component_names(add_project.name)[0] == "web", "the component that was already there changed"


def test_a_tab_that_was_not_reloaded_still_opens_an_add(
    add_project: CreatedProject,
    sandbox_url: str,
    sandbox_context: BrowserContext,
    forgejo: ForgejoClient,
) -> None:
    """Two tabs: the one that stayed open carries a stale index and must still add."""
    tab_a = sandbox_context.new_page()
    tab_b = sandbox_context.new_page()
    try:
        _open_components_tab(tab_a, sandbox_url, add_project.name)
        _open_components_tab(tab_b, sandbox_url, add_project.name)

        modal_a = EditModalHelper(tab_a, sandbox_url, add_project.name, action_timeout_ms=_ACTION_TIMEOUT_MS)
        _click_add_component(tab_a)
        _add_component_through_the_modal(tab_a, modal_a, "extra-c")
        modal_a.wait_for_progress_complete(timeout=_ACTION_TIMEOUT_MS * 5)
        assert forgejo.wait_for_component(add_project.name, "extra-c", timeout=300)

        # Tab B has not been reloaded, so its button still points at the old index.
        modal_b = EditModalHelper(tab_b, sandbox_url, add_project.name, action_timeout_ms=_ACTION_TIMEOUT_MS)
        _click_add_component(tab_b)
        _assert_empty_add_form(tab_b)
        _add_component_through_the_modal(tab_b, modal_b, "extra-d")
        modal_b.wait_for_progress_complete(timeout=_ACTION_TIMEOUT_MS * 5)

        assert forgejo.wait_for_component(add_project.name, "extra-d", timeout=300)
        names = forgejo.component_names(add_project.name)
        assert "extra-c" in names, names
        assert "extra-d" in names, names
    finally:
        tab_a.close()
        tab_b.close()
