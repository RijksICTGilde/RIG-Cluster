"""The socket way in: one TCP listener per source that writes lines over a socket.

A raw socket has no authentication, so the guard is the NetworkPolicy on OPI that admits
only the sender the source declares. Without that declared sender the listener does not
start: an open port without a guard is worse than a source that does not work.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING

from opi.services.incoming_events.declaration import MAX_MESSAGE_BYTES
from opi.services.incoming_events.sources import event_sources

if TYPE_CHECKING:
    from opi.services.incoming_events.declaration import EventSource
    from opi.services.incoming_events.runner import IncomingEvents

logger = logging.getLogger(__name__)

#: How many senders may be connected at the same time. A source has one sender; the
#: margin is for a reconnect while the old connection is still being closed.
MAX_CONNECTIONS = 4


class EventSocketListener:
    """Reads one message per line off a socket and hands each to ``IncomingEvents``."""

    def __init__(self, source: EventSource, events: IncomingEvents) -> None:
        self._source = source
        self._events = events
        self._server: asyncio.Server | None = None
        self._connections = 0

    async def start(self) -> None:
        """Open the port, unless the source declared no sender for the NetworkPolicy."""
        port = self._source.socket_port
        if port is None:
            return
        if not self._source.socket_sender:
            logger.error(
                "Event source '%s' wants port %d but declares no sender; "
                "a socket without a NetworkPolicy is not opened",
                self._source.name,
                port,
            )
            return

        # Every interface: the sender is another pod, and the NetworkPolicy is what keeps
        # the rest of the cluster out.
        self._server = await asyncio.start_server(self._serve, host="0.0.0.0", port=port, limit=MAX_MESSAGE_BYTES)
        logger.info(
            "Event source '%s' listens on port %d, open to pods with %s",
            self._source.name,
            port,
            self._source.socket_sender,
        )

    async def stop(self) -> None:
        if self._server is None:
            return
        self._server.close()
        with contextlib.suppress(asyncio.CancelledError):
            await self._server.wait_closed()
        self._server = None
        logger.info("Event source '%s' stopped listening", self._source.name)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """One connection: a message per line, until the sender closes it."""
        if self._connections >= MAX_CONNECTIONS:
            logger.warning(
                "Event source '%s' refuses a connection: %d already open", self._source.name, self._connections
            )
            await _close(writer)
            return

        self._connections += 1
        try:
            while True:
                try:
                    line = await reader.readline()
                except ValueError:
                    # Longer than MAX_MESSAGE_BYTES, so the reader lost the line boundary:
                    # this connection ends, and the listener stays up for the next one.
                    logger.warning("Event source '%s' got a line over %d bytes", self._source.name, MAX_MESSAGE_BYTES)
                    return
                except (ConnectionError, TimeoutError) as dropped:
                    logger.info("Event source '%s' lost its connection: %s", self._source.name, dropped)
                    return
                if not line:
                    return
                message = line.decode("utf-8", errors="replace").strip()
                if message:
                    await self._events.accept(self._source, message)
        finally:
            self._connections -= 1
            await _close(writer)


async def _close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(ConnectionError, asyncio.CancelledError):
        await writer.wait_closed()


async def start_socket_listeners(events: IncomingEvents) -> list[EventSocketListener]:
    """Start a listener for every source of this instance that declares a port."""
    listeners = []
    for source in event_sources():
        if source.socket_port is None:
            continue
        listener = EventSocketListener(source, events)
        await listener.start()
        listeners.append(listener)
    return listeners
