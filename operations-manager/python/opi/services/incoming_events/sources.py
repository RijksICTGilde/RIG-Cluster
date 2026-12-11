"""The event sources of this instance: the declarations of the services it can deliver."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from opi.core.config import settings
from opi.services.registry import SERVICES

if TYPE_CHECKING:
    from opi.services.incoming_events.declaration import EventSource

logger = logging.getLogger(__name__)


def event_sources() -> list[EventSource]:
    """Every source this instance offers, in registry order.

    A service that this cluster cannot deliver brings no source: the system that would
    report the change is not there either.
    """
    sources: list[EventSource] = []
    for service in SERVICES.values():
        if not service.available_on_cluster(settings.CLUSTER_MANAGER):
            continue
        sources.extend(service.event_sources())
    return sources


def find_source(name: str) -> EventSource | None:
    """The source by that name, or None when this instance does not offer it."""
    return next((source for source in event_sources() if source.name == name), None)
