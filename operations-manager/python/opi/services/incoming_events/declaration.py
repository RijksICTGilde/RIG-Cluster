"""What a service declares so another system can report a change.

An event source names the way in, who may use it, and the handler that turns a raw
message into what ZAD must do. Generic code reads these declarations and never names a
source.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

#: Max bytes per message; an event is a notification, not a payload to process.
MAX_MESSAGE_BYTES = 8192


class EventTranslationError(Exception):
    """The message is not one this source understands."""


@dataclass(frozen=True)
class RestartRequest:
    """Restart this deployment, or these components of it, because of ``cause``.

    ``components`` narrows the restart to those component references; without it every
    component of the deployment restarts. ``cause`` is plain language for the audit trail
    and never carries a value out of the message.
    """

    project: str
    deployment: str
    cause: str
    components: tuple[str, ...] | None = None


@dataclass(frozen=True)
class EventSource:
    """One system that may report a change, with its way in and what it leads to.

    A source declares at least one of the three ways in:

    * ``service_accounts`` opens the HTTP way in (``POST /api/internal/events/{name}``) to
      those accounts, as ``namespace/name``. The TokenReview is the guard there.
    * ``signature_key`` opens the same HTTP way in to a sender that signs its body with a
      shared key instead, in the header it names in ``signature_header``. The HMAC-SHA256
      over the body is the guard, which is what a sender outside Kubernetes (or one without
      a service-account token of its own) has.
    * ``socket_port`` opens a TCP listener that reads one message per line, for a system
      that can only write lines over a socket. A raw socket has no authentication, so
      ``socket_sender`` declares the pod labels of the only permitted sender and the
      NetworkPolicy on OPI is the guard. The listener refuses to start without it.

    And exactly one of the two outcomes: ``translate`` turns the message into restarts,
    ``record`` writes it down and restarts nothing.
    """

    name: str
    translate: Callable[[str], list[RestartRequest]] | None = None
    #: Writes the message down and says how many rows it was; an alternative to ``translate``.
    record: Callable[[str], Awaitable[int]] | None = None
    service_accounts: tuple[str, ...] = ()
    #: The shared key of the HMAC guard, read when a message arrives so a rotation lands.
    signature_key: Callable[[], Awaitable[str]] | None = None
    #: The header the sender puts base64(HMAC-SHA256(body)) in; only along with a key.
    signature_header: str | None = None
    socket_port: int | None = None
    socket_sender: dict[str, str] = field(default_factory=dict)
    #: A limit of its own for this source, for a sender that bundles events into one POST.
    max_message_bytes: int | None = None

    def __post_init__(self) -> None:
        if (self.translate is None) == (self.record is None):
            raise ValueError(f"Event source '{self.name}' declares exactly one of translate and record")
        if (self.signature_key is None) != (self.signature_header is None):
            raise ValueError(f"Event source '{self.name}' declares a signature key and its header together")

    @property
    def body_limit(self) -> int:
        """The limit on one message of this source."""
        return self.max_message_bytes or MAX_MESSAGE_BYTES
