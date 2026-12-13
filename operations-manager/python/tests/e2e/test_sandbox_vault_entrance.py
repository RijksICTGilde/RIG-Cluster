"""The bare entrance of the vault, measured in a real browser (RC-580).

A contract test on the wall config cannot see this regression: the webapp of OpenBao jumps
to ``/ui/vault/auth`` in the BROWSER, so the wall never sees that path, and a bare ``/`` or
``/ui/`` used to end up on "Sign in to OpenBao".

Needs a live sandbox and the local admin of the realm ZAD logs in with::

    eval "$(sandbox-gegevens --env)"
    uv run pytest tests/e2e/test_sandbox_vault_entrance.py -m "e2e and sandbox"
"""

from __future__ import annotations

import contextlib
import os
from typing import TYPE_CHECKING

import pytest
from opi.services.services import service_entry_name
from tests.e2e.conftest import SANDBOX_ACTIE_BUDGET_MS

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from playwright.sync_api import Browser, Locator, Page
    from tests.e2e.helpers.forgejo import ForgejoClient

pytestmark = [pytest.mark.e2e, pytest.mark.sandbox]

VAULT_URL = os.environ.get("E2E_VAULT_URL", "https://vault.sandbox.rijksapp.dev")
#: The local admin of the realm ZAD logs in with. The wall admits every member of that realm.
WALL_USER = os.environ.get("E2E_WALL_USER", "admin")
WALL_PASSWORD = os.environ.get("E2E_WALL_PASSWORD", "admin1234")
WALL_EMAIL = os.environ.get("E2E_WALL_EMAIL", "admin@sandbox.rijksapp.dev")

#: The explanation page of the login step, and the screen it has to keep out of sight.
EXPLANATION = "We weten niet welke vault je wilt openen"
EXPLANATION_TITLE = "Vault niet geopend"
OPENBAO_SIGN_IN = "Sign in to OpenBao"


@pytest.fixture
def clean_page(
    browser: Browser, sandbox_url: str, artifact_dir: Path, request: pytest.FixtureRequest
) -> Generator[Page]:
    """A fresh profile per test: the bare entrance only means something without a session."""
    context = browser.new_context(ignore_https_errors=True)
    context.set_default_timeout(SANDBOX_ACTIE_BUDGET_MS)
    context.set_default_navigation_timeout(SANDBOX_ACTIE_BUDGET_MS)
    page = context.new_page()
    try:
        yield page
    finally:
        if getattr(request.node, "rep_call", None) is not None and request.node.rep_call.failed:
            safe_name = request.node.name.replace("/", "_").replace("::", "_")
            with contextlib.suppress(Exception):
                page.screenshot(path=str(artifact_dir / f"FAILED-{safe_name}.png"), full_page=True)
        context.close()


@pytest.fixture(scope="session")
def vault_project(forgejo: ForgejoClient) -> str:
    """A project on this sandbox that has the vault and the login user as a member."""
    for name in sorted(forgejo.list_project_names()):
        project = forgejo.get_project_yaml(name) or {}
        members = {user.get("email") for user in project.get("users") or []}
        services = {service_entry_name(entry) for entry in project.get("services") or []}
        if "vault" in services and WALL_EMAIL in members:
            return name
    pytest.skip(f"no project with the vault and {WALL_EMAIL} as a member on this sandbox")


def _sign_in(page: Page) -> None:
    """Walk the Keycloak form the wall sends a visitor to."""
    page.locator("#username").wait_for(timeout=SANDBOX_ACTIE_BUDGET_MS)
    _field(page, "#username").fill(WALL_USER)
    _field(page, "#password").fill(WALL_PASSWORD)
    page.click("#kc-login")
    page.wait_for_load_state("load")


def _field(page: Page, selector: str) -> Locator:
    """The control to type in. The login theme of ZAD wraps it in an <nldd-text-field>, and
    filling the wrapper is a hard error instead of an empty field."""
    inner = page.locator(f"{selector} input")
    return inner.first if inner.count() else page.locator(selector)


@pytest.mark.parametrize("entrance", ["/", "/ui", "/ui/"])
def test_the_bare_entrance_gets_the_explanation_of_the_login_step(clean_page: Page, entrance: str) -> None:
    page = clean_page
    page.goto(f"{VAULT_URL}{entrance}")
    _sign_in(page)

    body = page.text_content("body") or ""
    assert EXPLANATION in body, f"{entrance} did not reach the login step, the browser is on {page.url}"
    # The title, because the UI of OpenBao renders in a shadow DOM: its own screen is not in
    # the body text either, so the absence of that one line proves little on its own.
    assert page.title() == EXPLANATION_TITLE, f"{entrance} is on {page.title()!r} at {page.url}"
    assert OPENBAO_SIGN_IN not in page.content(), f"{entrance} ended up on the login screen of OpenBao"
    assert page.get_by_role("link", name="Ga naar ZAD").count() == 1, "the explanation has no link to ZAD"


def test_the_button_from_zad_opens_the_project_and_survives_a_reload(clean_page: Page, vault_project: str) -> None:
    """The route of the button "Vault openen", and what a reload and a fresh tab do after it."""
    page = clean_page
    page.goto(f"{VAULT_URL}/zad/vault/{vault_project}")
    _sign_in(page)

    namespace = f"zad/{vault_project}"
    page.wait_for_url(lambda url: "/ui/vault/secrets/" in url, timeout=SANDBOX_ACTIE_BUDGET_MS)
    assert f"namespace={namespace.replace('/', '%2F')}" in page.url or f"namespace={namespace}" in page.url, page.url
    assert OPENBAO_SIGN_IN not in (page.text_content("body") or ""), "the UI asked for a login anyway"

    deep_url = page.url
    page.reload()
    page.wait_for_load_state("load")
    assert page.url == deep_url, f"the reload moved the browser to {page.url}"
    assert OPENBAO_SIGN_IN not in (page.text_content("body") or ""), "the reload lost the token"

    # A consequence of RC-580: /ui/ goes to the login step even with a token in the browser.
    fresh_tab = page.context.new_page()
    fresh_tab.goto(f"{VAULT_URL}/ui/")
    assert EXPLANATION in (fresh_tab.text_content("body") or ""), f"the fresh tab is on {fresh_tab.url}"
