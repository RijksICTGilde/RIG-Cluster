"""The coarse limit holds on the portal too, measured against the live sandbox (RC-642).

A unit test can show that the middleware counts a portal path; it cannot show that the
refusal survives the ingress, that the probes and the static files stay open while the same
client is refused, and that the counter on ``/metrics`` moves. That is what this measures.

The test waits out the ``Retry-After`` before it ends, so the client address it shares with
the rest of the suite is not left refused.
"""

from __future__ import annotations

import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

import httpx
import pytest
from opi.core.config import settings
from opi.middleware.rate_limit import RateLimitArea
from tests.e2e.helpers import cluster
from tests.e2e.helpers.lifecycle import create_project_with_services
from tests.e2e.helpers.sandbox_api import delete_project_via_api

if TYPE_CHECKING:
    from playwright.sync_api import Page
    from tests.e2e.helpers.forgejo import ForgejoClient

logger = logging.getLogger(__name__)

#: The address the wizard puts in the team of the test project.
_USER_EMAIL = os.environ.get("E2E_SANDBOX_USER", "admin@sandbox.rijksapp.dev")

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.own_project(reason="measures a wizard round as a user, which creates a project"),
]

_VERIFY_SSL = os.environ.get("E2E_API_VERIFY_SSL", "false").lower() in ("1", "true", "yes")

#: The counter the middleware raises on every refusal.
REFUSALS_METRIC = "opi_rate_limit_refusals_total"

#: A portal route without a session, and the two kinds of path that stay uncounted.
PORTAL_PATH = "/projects"
OPEN_PATHS = ("/healthz", "/static/css/base.css")

#: The flood: rounds of parallel requests, together well above the burst.
_WORKERS = 10
_PER_ROUND = 40
_ROUNDS = 10


def _refusals_on_the_portal() -> float:
    return cluster.opi_metric(REFUSALS_METRIC, {"area": RateLimitArea.PORTAL}) or 0.0


def test_a_flood_on_a_portal_route_is_refused_and_recovers(sandbox_url: str) -> None:
    if not cluster.kubectl_available():
        pytest.skip("kubectl cannot reach the cluster, so /metrics cannot be read")

    before = _refusals_on_the_portal()
    with httpx.Client(base_url=sandbox_url, verify=_VERIFY_SSL, timeout=30.0, follow_redirects=False) as client:
        first = client.get(PORTAL_PATH)
        assert first.status_code != 429, "this attempt still has to pass the coarse limit"

        # In parallel, because the bucket refills at ten tokens a second: a sequential
        # series against a live cluster can stay under that and never reach the limit.
        refused = None
        with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
            for _ in range(_ROUNDS):
                responses = list(pool.map(lambda _: client.get(PORTAL_PATH), range(_PER_ROUND)))
                refused = next((one for one in responses if one.status_code == 429), None)
                if refused is not None:
                    break

        assert refused is not None, f"no 429 within {_ROUNDS * _PER_ROUND} requests"
        retry_after = int(refused.headers["Retry-After"])
        assert 1 <= retry_after <= settings.RATE_LIMIT_RETRY_AFTER_MAX_SECONDS

        # The same client in the same second: what is not counted stays open.
        for path in OPEN_PATHS:
            assert client.get(path).status_code == 200, path

        assert _refusals_on_the_portal() > before

        logger.info("Waiting out Retry-After of %ss before the next test uses this address", retry_after)
        time.sleep(retry_after + 1)
        assert client.get(PORTAL_PATH).status_code == first.status_code


#: How long a person is followed around the portal after the wizard. Five minutes, because
#: that is a realistic stretch of watching a project come up and reading its pages, and it
#: is far more requests than a bucket that refills at ten a second would ever hold.
ORDINARY_USE_SECONDS = 300.0

#: Between two page loads, the way a reader pauses.
_READING_PAUSE_MS = 3000

#: The pages a person reads while a project comes up.
_PROJECT_PAGES = ("details", "componenten", "deployments")


@pytest.mark.serial
@pytest.mark.timeout(1800)
def test_ordinary_portal_use_is_never_refused(sandbox_page: Page, sandbox_url: str, forgejo: ForgejoClient) -> None:
    """The whole wizard plus five minutes of reading costs the coarse limit nothing.

    The other test here shows that the limit holds; this one shows what it is worth, and it
    is the half that can break silently. Every response the browser receives is read, the
    polling of the progress page and the assets of each page included, and the counter of
    refusals on the portal has to stand still over all of it.

    A 429 is a finding and not something to tune away: it says the limit sits below ordinary
    use, which is the one thing it may never do.
    """
    if not cluster.kubectl_available():
        pytest.skip("kubectl cannot reach the cluster, so /metrics cannot be read")

    refused: list[str] = []
    sandbox_page.on("response", lambda response: refused.append(response.url) if response.status == 429 else None)

    before = _refusals_on_the_portal()
    project = None
    try:
        project = create_project_with_services(
            sandbox_page,
            sandbox_url,
            forgejo,
            "rc652rust",
            user_email=_USER_EMAIL,
            services=["publish-on-web"],
            create_timeout=900.0,
        )
        deadline = time.monotonic() + ORDINARY_USE_SECONDS
        loads = 0
        while time.monotonic() < deadline:
            for page_name in _PROJECT_PAGES:
                sandbox_page.goto(
                    f"{sandbox_url.rstrip('/')}/projects/{project.name}/{page_name}", wait_until="domcontentloaded"
                )
                sandbox_page.wait_for_timeout(_READING_PAUSE_MS)
                loads += 1
        logger.info("%d page loads on top of the wizard, %d refused", loads, len(refused))

        assert refused == [], f"ordinary use was refused on {len(refused)} request(s): {refused[:5]}"
        assert _refusals_on_the_portal() == before, "the portal refused something that was not in this browser"
    finally:
        if project is not None:
            delete_project_via_api(sandbox_url, project.name, project.api_key, verify_ssl=_VERIFY_SSL)
