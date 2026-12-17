"""A coarse upper bound on the number of requests per client, on every HTTP path.

Flattens the peak: a flood of well-formed requests is refused before session, authorization
and the route itself have work to do. The limit is wide, so normal use does not touch it,
and the refusal is immediate (429 with ``Retry-After``), never a delay: a request held open
is exactly what takes OPI down.

Probes, the metrics scrape and static files are not counted, so a page load with its assets
and a kubelet cost the bucket nothing. Websockets are not counted either.

The login paths get no extra brake of their own here. Password guessing is already throttled
at the source, by ``bruteForceProtected`` on the Keycloak realms.
"""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING

from starlette.requests import Request
from starlette.responses import JSONResponse

from opi.core.metrics import rate_limit_refusals_total
from opi.http.rate_limiter import (
    API_FLOOD_LIMITER,
    FLOOD_COUNTED_IN_SCOPE,
    IPRateLimiter,
    retry_after_header,
)
from opi.middleware.authorization import SKIP_AUTH_EXACT, SKIP_AUTH_PREFIXES

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Receive, Scope, Send


class RateLimitArea(StrEnum):
    """The part of the app a refusal is counted under, so a dashboard can tell a flood on
    the machine API from one on the portal."""

    API = "api"
    PORTAL = "portal"


def _area(path: str) -> RateLimitArea:
    """Which part of the app this path belongs to."""
    return RateLimitArea.API if path.startswith("/api/") else RateLimitArea.PORTAL


class RateLimitMiddleware:
    """Refuses a request with 429 as soon as the client is over its coarse limit."""

    def __init__(self, app: ASGIApp, limiter: IPRateLimiter = API_FLOOD_LIMITER) -> None:
        self.app = app
        self.limiter = limiter

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path: str = scope.get("path", "")
        if scope["type"] != "http" or path in SKIP_AUTH_EXACT or path.startswith(SKIP_AUTH_PREFIXES):
            await self.app(scope, receive, send)
            return

        # A middleware outside this one already counted the request (the image push
        # pre-check, which weighs before the body and so sits outside this middleware).
        if scope.get(FLOOD_COUNTED_IN_SCOPE):
            await self.app(scope, receive, send)
            return

        client_id = IPRateLimiter.get_client_identifier(Request(scope))
        if self.limiter.is_allowed(client_id):
            await self.app(scope, receive, send)
            return

        rate_limit_refusals_total.labels(_area(path)).inc()
        response = JSONResponse(
            {"detail": "Too many requests"},
            status_code=429,
            headers=retry_after_header(self.limiter, client_id),
        )
        await response(scope, receive, send)
