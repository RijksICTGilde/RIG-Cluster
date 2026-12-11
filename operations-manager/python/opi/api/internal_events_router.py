"""The HTTP way in for an incoming event: ``POST /api/internal/events/{source}``.

The caller proves who it is with its service account token (TokenReview). Out of the
OpenAPI document on purpose, since the senders are systems on the platform.
See features/inkomende-events.md for the full architecture.
"""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import JSONResponse
from starlette.requests import Request

from opi.connectors.kubectl import KubectlConnectionError, create_kubectl_connector
from opi.http.rate_limiter import (
    refuse_after_auth_failure,
    refuse_when_client_failures_exhausted,
    refuse_when_key_failures_exhausted,
)
from opi.services.incoming_events.declaration import MAX_MESSAGE_BYTES
from opi.services.incoming_events.runner import incoming_events
from opi.services.incoming_events.sources import find_source

logger = logging.getLogger(__name__)

internal_events_router: APIRouter = APIRouter(prefix="/api/internal/events", tags=["internal"])

#: How the cluster names a service account in a TokenReview answer.
_SERVICE_ACCOUNT_PREFIX = "system:serviceaccount:"

AuthorizationHeader = Annotated[
    str | None,
    Header(alias="Authorization", description="Bearer <the service account token of the sending pod>"),
]


def _bearer_token(authorization: str | None) -> str:
    """The token out of the header, or a 401 when there is none."""
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(status_code=401, detail="Bearer token required")
    return token.strip()


async def _calling_service_account(request: Request, token: str) -> str:
    """The ``namespace/name`` of the caller, or a 401 when the cluster does not know it."""
    refuse_when_key_failures_exhausted(token)
    refuse_when_client_failures_exhausted(request, token)
    try:
        username = await create_kubectl_connector().review_token(token)
    except KubectlConnectionError as unreachable:
        logger.error(f"Could not review the token of an incoming event: {unreachable}")
        raise HTTPException(status_code=503, detail="Could not verify the token") from unreachable

    if not username or not username.startswith(_SERVICE_ACCOUNT_PREFIX):
        # Anything else is a person or a node, and no source accepts one of those.
        refuse_after_auth_failure(request, token)
        raise HTTPException(status_code=401, detail="Invalid token")

    namespace, _, name = username.removeprefix(_SERVICE_ACCOUNT_PREFIX).partition(":")
    return f"{namespace}/{name}"


@internal_events_router.post("/{source_name}", status_code=202, include_in_schema=False)
async def receive_event(source_name: str, request: Request, authorization: AuthorizationHeader = None) -> JSONResponse:
    """Take one message in and answer 202: the restart happens after the merge window."""
    token = _bearer_token(authorization)

    # Before the TokenReview: naming a source costs a lookup in memory, reviewing a token
    # costs a subprocess and a call to the API server.
    source = find_source(source_name)
    if source is None or not source.service_accounts:
        # A source without accepted accounts has no HTTP way in, so this path is as absent
        # as one of a source that does not exist.
        raise HTTPException(status_code=404, detail=f"No event source '{source_name}'")

    account = await _calling_service_account(request, token)
    if account not in source.service_accounts:
        # Counts down like any other failed attempt: the token is valid, so the buckets of
        # _calling_service_account find it full again on every try, while each try costs a
        # TokenReview. An accepted account never passes here.
        refuse_after_auth_failure(request, token)
        logger.warning(f"Service account '{account}' may not report an event to source '{source_name}'")
        raise HTTPException(status_code=403, detail=f"Not allowed to report an event to '{source_name}'")

    # The backstop: BodyLimitMiddleware already refuses this while reading, so a body of
    # megabytes never gets this far.
    body = await request.body()
    if len(body) > MAX_MESSAGE_BYTES:
        raise HTTPException(status_code=413, detail=f"An event is at most {MAX_MESSAGE_BYTES} bytes")

    queued = await incoming_events().accept(source, body.decode("utf-8", errors="replace"))
    logger.info(f"Event from '{source_name}' accepted from {account}: {queued} restart(s) queued")
    return JSONResponse(status_code=202, content={"queued": queued})
