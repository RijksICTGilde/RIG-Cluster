"""The HTTP way in for an incoming event: ``POST /api/internal/events/{source}``.

The caller proves who it is with its service account token (TokenReview), or with an
HMAC-SHA256 over the body when the source declares a shared key. Out of the OpenAPI
document on purpose, since the senders are systems on the platform.
See features/inkomende-events.md for the full architecture.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import JSONResponse
from starlette.requests import Request

from opi.connectors.kubectl import KubectlConnectionError, create_kubectl_connector
from opi.http.rate_limiter import (
    refuse_after_auth_failure,
    refuse_when_client_failures_exhausted,
    refuse_when_key_failures_exhausted,
)
from opi.services.incoming_events.runner import incoming_events
from opi.services.incoming_events.sources import find_source
from opi.utils.age import AgeDecryptionError

if TYPE_CHECKING:
    from opi.services.incoming_events.declaration import EventSource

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


async def _verify_signature(request: Request, source: EventSource, body: bytes) -> None:
    """Refuse with a 401 unless the source's header holds the HMAC-SHA256 of ``body``."""
    if source.signature_key is None or source.signature_header is None:  # pragma: no cover -- guarded
        return
    presented = request.headers.get(source.signature_header)
    refuse_when_key_failures_exhausted(presented)
    try:
        key = await source.signature_key()
    except (ValueError, AgeDecryptionError) as unreadable:
        # A key OPI cannot read is our own misconfiguration, and refusing is the only safe
        # answer: without it every signature would compare against nothing.
        logger.error(f"The signing key of source '{source.name}' could not be read: {unreadable}")
        key = ""
    expected = base64.b64encode(hmac.new(key.encode(), body, hashlib.sha256).digest())
    # Compared on bytes: compare_digest on two str refuses a non-ASCII character with a
    # TypeError, and the header comes from outside with arbitrary bytes.
    if not key or not presented or not hmac.compare_digest(expected, presented.encode()):
        refuse_after_auth_failure(request, presented)
        logger.warning(f"An event for source '{source.name}' carried no valid signature")
        raise HTTPException(status_code=401, detail="Invalid signature")


async def _body_within_limit(request: Request, source: EventSource) -> bytes:
    """The raw body, or a 413 when it exceeds this source's limit.

    Raw bytes, not text: the signature is over the bytes as they arrived."""
    body = await request.body()
    if len(body) > source.body_limit:
        raise HTTPException(status_code=413, detail=f"An event is at most {source.body_limit} bytes")
    return body


@internal_events_router.post("/{source_name}", status_code=202, include_in_schema=False)
async def receive_event(
    source_name: str,
    request: Request,
    authorization: AuthorizationHeader = None,
) -> JSONResponse:
    """Take one message in and answer 202: the outcome follows after the merge window."""
    # Before any verification: naming a source costs a lookup in memory, reviewing a token
    # costs a subprocess and a call to the API server.
    source = find_source(source_name)
    if source is None or not (source.service_accounts or source.signature_key):
        # A source without accepted accounts and without a key has no HTTP way in, so this
        # path is as absent as one of a source that does not exist.
        raise HTTPException(status_code=404, detail=f"No event source '{source_name}'")

    if source.signature_key is not None:
        # The body is the signed material, so it is read before the guard rather than after.
        body = await _body_within_limit(request, source)
        await _verify_signature(request, source, body)
        sender = "the signed sender"
    else:
        token = _bearer_token(authorization)
        account = await _calling_service_account(request, token)
        if account not in source.service_accounts:
            # Counts down like any other failed attempt: the token is valid, so the buckets of
            # _calling_service_account find it full again on every try, while each try costs a
            # TokenReview. An accepted account never passes here.
            refuse_after_auth_failure(request, token)
            logger.warning(f"Service account '{account}' may not report an event to source '{source_name}'")
            raise HTTPException(status_code=403, detail=f"Not allowed to report an event to '{source_name}'")
        body = await _body_within_limit(request, source)
        sender = account

    queued = await incoming_events().accept(source, body.decode("utf-8", errors="replace"))
    logger.info(f"Event from '{source_name}' accepted from {sender}: {queued} outcome(s) queued")
    return JSONResponse(status_code=202, content={"queued": queued})
