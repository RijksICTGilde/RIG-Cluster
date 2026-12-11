"""What a service declares so another system can report a change.

An event source names the way in, who may use it, and the handler that turns a raw
message into what ZAD must do. Generic code reads these declarations and never names a
source.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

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
    """One system that may report a change, with its way in and its translation.

    A source declares at least one of the two ways in:

    * ``service_accounts`` opens the HTTP way in (``POST /api/internal/events/{name}``) to
      those accounts, as ``namespace/name``. The TokenReview is the guard there.
    * ``socket_port`` opens a TCP listener that reads one message per line, for a system
      that can only write lines over a socket. A raw socket has no authentication, so
      ``socket_sender`` declares the pod labels of the only permitted sender and the
      NetworkPolicy on OPI is the guard. The listener refuses to start without it.
    """

    name: str
    translate: Callable[[str], list[RestartRequest]]
    service_accounts: tuple[str, ...] = ()
    socket_port: int | None = None
    socket_sender: dict[str, str] = field(default_factory=dict)
