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

import httpx
import pytest
from opi.core.config import settings
from opi.middleware.rate_limit import RateLimitArea
from tests.e2e.helpers import cluster

logger = logging.getLogger(__name__)

pytestmark = [pytest.mark.e2e, pytest.mark.sandbox]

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
