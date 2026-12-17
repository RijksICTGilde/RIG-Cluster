"""The dashboard shows a platform admin the usage of the platform itself.

Two steps on a running cluster, in a real browser: the block is there with a row per
platform namespace for an elevated platform admin, and it is absent for anyone else. The
same session, with and without a step-up stamp, so nothing but the elevation differs.

On the sandbox the platform namespaces are the ``service_namespaces`` of
``sandboxed-local``: ``rig-system``, ``rig-backup-destination`` and ``rig-ron``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import pytest
from tests.e2e.conftest import E2E_SECRET_KEY, SANDBOX_TEST_USER
from tests.e2e.helpers import sandbox_api

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from playwright.sync_api import Browser, Page

pytestmark = [pytest.mark.e2e, pytest.mark.sandbox, pytest.mark.timeout(300)]

PLATFORM_NAMESPACES = ("rig-system", "rig-backup-destination", "rig-ron")


def _page(browser: Browser, sandbox_url: str, *, elevated: bool) -> Iterator[Page]:
    """A page signed in as the portal admin, with or without a fresh step-up."""
    data: dict[str, Any] = {"user": SANDBOX_TEST_USER}
    if elevated:
        data[sandbox_api.STEP_UP_SESSION_KEY] = datetime.now(UTC).isoformat()

    context = browser.new_context(ignore_https_errors=True)
    context.set_default_timeout(60_000)
    context.set_default_navigation_timeout(60_000)
    context.add_cookies(
        [
            {
                "name": "session",
                "value": sandbox_api.make_session_cookie(data, secret=E2E_SECRET_KEY),
                "domain": urlparse(sandbox_url).hostname or "localhost",
                "path": "/",
            }
        ]
    )
    page = context.new_page()
    yield page
    page.close()
    context.close()


@pytest.fixture
def elevated_page(browser: Browser, sandbox_url: str) -> Iterator[Page]:
    yield from _page(browser, sandbox_url, elevated=True)


@pytest.fixture
def ordinary_page(browser: Browser, sandbox_url: str) -> Iterator[Page]:
    yield from _page(browser, sandbox_url, elevated=False)


def _open_dashboard(page: Page, sandbox_url: str) -> str:
    """The dashboard with the resource block loaded; the page fetches that over htmx."""
    page.goto(f"{sandbox_url}/dashboard", wait_until="domcontentloaded")
    page.wait_for_selector(".metrics-grid", timeout=60_000)
    return page.content()


def test_an_elevated_platform_admin_sees_the_platform_block(
    elevated_page: Page, sandbox_url: str, artifact_dir: Path
) -> None:
    html = _open_dashboard(elevated_page, sandbox_url)
    elevated_page.screenshot(path=str(artifact_dir / "rc656-platform-usage.png"), full_page=True)

    assert "Gebruik platform" in html
    for namespace in PLATFORM_NAMESPACES:
        assert namespace in html, f"{namespace} ontbreekt in het platformblok"
    assert "De meters tellen ook het platform zelf mee" in html


def test_an_ordinary_user_sees_no_platform_block(ordinary_page: Page, sandbox_url: str) -> None:
    """The same session without a step-up: a platform admin is then an ordinary user."""
    html = _open_dashboard(ordinary_page, sandbox_url)

    assert "Gebruik per project" in html, "het resourceblok hoort er gewoon te staan"
    assert "Gebruik platform" not in html
    assert "rig-backup-destination" not in html
