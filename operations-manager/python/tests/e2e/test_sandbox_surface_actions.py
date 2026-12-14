"""The four behaviours the surface gate stopped guarding, measured on a real cluster (RC-588).

The gate reads HTML, so it says nothing about whether a menu actually opens or a dialog
actually appears. These do: the appearance choice in the toolbar, the identity edit dialog
in the Acties card, and the confirmation dialog for reprocessing and for deleting a
component. Skips when E2E_BASE_URL is unset.
"""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING

import pytest
from tests.e2e.helpers import sandbox_api
from tests.e2e.helpers.lifecycle import CreatedProject, create_project_via_wizard
from tests.e2e.helpers.tabs import open_tab
from tests.e2e.helpers.wizard import unique_project_name

if TYPE_CHECKING:
    from collections.abc import Generator

    from playwright.sync_api import BrowserContext, Page
    from tests.e2e.helpers.forgejo import ForgejoClient

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.own_project(reason="deletes a component and reprocesses the project it measures"),
]

logger = logging.getLogger(__name__)

_VERIFY_SSL = os.environ.get("E2E_API_VERIFY_SSL", "false").lower() in ("1", "true", "yes")
_USER_EMAIL = os.environ.get("E2E_SANDBOX_USER", "admin@sandbox.rijksapp.dev")

#: The user menu in the toolbar. Its items only become clickable once it is expanded, and
#: Weergave is a submenu inside it.
USER_MENU = "nldd-toolbar-item[slot=end] > nldd-icon-button"


@pytest.fixture(scope="module")
def surface_project(
    sandbox_context: BrowserContext,
    sandbox_url: str,
    forgejo: ForgejoClient,
) -> Generator[CreatedProject]:
    """One minimal project through the real wizard, shared by the tests below."""
    page = sandbox_context.new_page()
    created: CreatedProject | None = None
    try:
        created = create_project_via_wizard(
            page,
            sandbox_url,
            forgejo,
            unique_project_name(prefix="surf"),
            user_email=_USER_EMAIL,
        )
        logger.info("Created surface-actions project: %s", created.name)
        yield created
    finally:
        page.close()
        if created is not None:
            sandbox_api.delete_project_via_api(sandbox_url, created.name, created.api_key, verify_ssl=_VERIFY_SSL)


def _scheme_cookie(page: Page) -> str:
    """The zad_scheme value, with the quotes off that an empty cookie carries on the wire.

    "Systeem" writes an empty value, and Starlette sends that as ``zad_scheme=""``; the
    server's own cookie parser strips those quotes again, so empty means system.
    """
    for cookie in page.context.cookies():
        if cookie["name"] == "zad_scheme":
            return cookie["value"].strip('"')
    return ""


def _pick_appearance(page: Page, label: str) -> None:
    """Open the user menu, open Weergave, and click one of its radio items."""
    menu = page.locator(USER_MENU)
    assert menu.count() == 1, "the user menu is not in the toolbar"

    menu.click()
    page.locator(f"{USER_MENU} nldd-menu-item[text='Weergave']").first.click()
    item = page.locator(f"{USER_MENU} nldd-menu-item[text='{label}']").first
    item.wait_for(state="visible", timeout=10000)
    item.click()
    page.wait_for_load_state("networkidle")


def _scheme_attribute(page: Page) -> str | None:
    return page.evaluate("() => document.documentElement.getAttribute('data-scheme')")


@pytest.mark.timeout(300)
def test_the_appearance_choice_returns_to_the_same_page(sandbox_url: str, sandbox_page: Page) -> None:
    """Donker and Systeem both come back to the page you were on, with the cookie set and cleared.

    This is the behaviour the gate measured as 57 lost destinations: the menu item navigates
    from an onclick, not from an href.
    """
    sandbox_page.goto(f"{sandbox_url}/projects")
    sandbox_page.wait_for_load_state("networkidle")

    _pick_appearance(sandbox_page, "Donker")

    assert sandbox_page.url.rstrip("/").endswith("/projects"), f"ended up elsewhere: {sandbox_page.url}"
    assert _scheme_attribute(sandbox_page) == "dark", "data-scheme is not dark on <html>"
    assert _scheme_cookie(sandbox_page) == "dark", "the zad_scheme cookie is not dark"

    _pick_appearance(sandbox_page, "Systeem")

    assert _scheme_attribute(sandbox_page) is None, "data-scheme is still set after Systeem"
    assert _scheme_cookie(sandbox_page) == "", "the zad_scheme cookie still holds a choice"


@pytest.mark.timeout(300)
def test_the_actions_card_opens_the_identity_dialog(
    sandbox_url: str, sandbox_page: Page, surface_project: CreatedProject
) -> None:
    """Projectgegevens bewerken is the only way to modal-edit-identity since 2cb19fcd4."""
    sandbox_page.goto(f"{sandbox_url}/projects/{surface_project.name}/details")
    sandbox_page.wait_for_load_state("networkidle")

    sandbox_page.locator("button:has-text('Projectgegevens bewerken')").first.click()

    sandbox_page.locator("#edit-section-modal.is-open").wait_for(state="attached", timeout=20000)
    title = sandbox_page.locator("#edit-section-title-text")
    assert (title.inner_text() or "").strip() == "Projectgegevens bewerken"
    sandbox_page.locator("#edit-section-inner [name='display-name']").first.wait_for(state="visible", timeout=20000)


@pytest.mark.timeout(300)
def test_reprocessing_asks_first_and_cancelling_starts_nothing(
    sandbox_url: str, sandbox_page: Page, surface_project: CreatedProject
) -> None:
    """Herverwerken goes through #bevestiging-dialoog since 3d8876210, and Annuleren starts no task."""
    detail = f"{sandbox_url}/projects/{surface_project.name}"
    sandbox_page.goto(f"{detail}/taken")
    sandbox_page.wait_for_load_state("networkidle")
    tasks_before = sandbox_page.locator("#tab-taken tr").count()

    sandbox_page.goto(f"{detail}/details")
    sandbox_page.wait_for_load_state("networkidle")
    sandbox_page.locator("button:has-text('Project herverwerken')").first.click()

    dialog = sandbox_page.locator("#bevestiging-dialoog")
    dialog.wait_for(state="visible", timeout=20000)
    assert "herverwerk" in (dialog.get_attribute("text") or "").lower(), (
        f"the question is about something else: {dialog.get_attribute('text')!r}"
    )
    assert sandbox_page.locator("#edit-section-modal.is-open").count() == 0, "the modal opened before the question"

    sandbox_page.locator("#bevestiging-annuleren").click()
    dialog.wait_for(state="hidden", timeout=10000)

    sandbox_page.goto(f"{detail}/taken")
    sandbox_page.wait_for_load_state("networkidle")
    assert sandbox_page.locator("#tab-taken tr").count() == tasks_before, "cancelling still started a task"


@pytest.mark.timeout(300)
def test_deleting_a_component_asks_in_the_same_dialog(
    sandbox_url: str, sandbox_page: Page, surface_project: CreatedProject
) -> None:
    """The component card's Verwijderen uses the same confirmation, and Annuleren keeps the component."""
    sandbox_page.goto(f"{sandbox_url}/projects/{surface_project.name}/componenten")
    sandbox_page.wait_for_load_state("networkidle")
    open_tab(sandbox_page, "componenten")

    card = sandbox_page.locator(".component-card").first
    card.wait_for(state="visible", timeout=20000)
    card.locator("button:has-text('Verwijderen')").first.click()

    dialog = sandbox_page.locator("#bevestiging-dialoog")
    dialog.wait_for(state="visible", timeout=20000)
    assert "component" in (dialog.get_attribute("text") or "").lower(), (
        f"the question is about something else: {dialog.get_attribute('text')!r}"
    )

    sandbox_page.locator("#bevestiging-annuleren").click()
    dialog.wait_for(state="hidden", timeout=10000)

    sandbox_page.reload()
    sandbox_page.wait_for_load_state("networkidle")
    assert sandbox_page.locator(".component-card").count() >= 1, "the component is gone after cancelling"
